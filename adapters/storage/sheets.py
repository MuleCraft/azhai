"""Google Sheets store (LLD §10): zero infrastructure, and the owner's dashboard.

One tab per service_type. Columns: the generic record fields, then one column per payload
field (added as they first appear), then raw_json. request_id is the dedupe key.
All Sheet calls go through ONE serialized writer (Sheets rate-limits and races on
concurrent writes — see CLAUDE.md known quirks). Sheets cannot check-and-set, so
supports_atomic_reserve is False and slot packs must not bind to it.
"""
from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

from .base import RecordRef

BASE_COLUMNS = ["request_id", "ref", "created_at", "updated_at", "status", "caller", "locale", "external_ref", "tenant_id"]
RAW = "raw_json"


def open_spreadsheet(spreadsheet_id: str, credentials: str):
    import gspread

    if not spreadsheet_id or not credentials:
        raise RuntimeError("Sheets storage needs GOOGLE_SHEET_ID and GOOGLE_SERVICE_ACCOUNT_JSON "
                           "(or set AZHAI_STORAGE=memory for local development)")
    if credentials.strip().startswith("base64:"):          # one-line secret for hosts like Fly.io
        import base64
        credentials = base64.b64decode(credentials.strip()[7:]).decode("utf-8")
    if credentials.strip().startswith("{"):
        return gspread.service_account_from_dict(json.loads(credentials)).open_by_key(spreadsheet_id)
    return gspread.service_account(filename=os.path.expanduser(credentials)).open_by_key(spreadsheet_id)


class SheetTable:
    """Synchronous helpers over a gspread Spreadsheet. Only ever called through SheetsStorage._run."""

    def __init__(self, spreadsheet: Any) -> None:
        self.ss = spreadsheet
        self.tabs: Dict[str, Any] = {}
        self.headers: Dict[str, List[str]] = {}

    def tab(self, name: str):
        if name not in self.tabs:
            try:
                ws = self.ss.worksheet(name)
            except Exception:   # gspread.WorksheetNotFound
                ws = self.ss.add_worksheet(title=name, rows=1000, cols=30)
            header = ws.row_values(1)
            if not header:
                header = BASE_COLUMNS + [RAW]
                ws.update([header], "A1")
            elif any(c not in header for c in BASE_COLUMNS):     # a tab from an older version: add the new columns
                header = header + [c for c in BASE_COLUMNS if c not in header]
                ws.update([header], "A1")
            self.tabs[name], self.headers[name] = ws, header
        return self.tabs[name]

    def header(self, name: str) -> List[str]:
        """The tab's header row as it is in the Sheet now: another instance (or a person) may have added
        columns since this process cached it, and writing an old header back would erase theirs."""
        header = self.tab(name).row_values(1) or self.headers[name]
        self.headers[name] = header
        return header

    def find_tab(self, request_id: str) -> Optional[str]:
        """Which tab holds this request: the request-to-tab map lives only in one process's memory, so after a
        restart or on another instance it is found by looking in the Sheet itself."""
        for ws in self.ss.worksheets():
            try:
                col = ws.col_values(1)
            except Exception:
                continue
            if col and col[0] == "request_id" and request_id in col[1:]:
                self.tabs.setdefault(ws.title, ws)
                return ws.title
        return None

    def find_row(self, name: str, request_id: str) -> Optional[int]:
        col = self.tab(name).col_values(1)
        return next((i for i, v in enumerate(col, start=1) if i > 1 and v == request_id), None)

    def append(self, name: str, rec: Dict[str, Any]) -> bool:
        if self.find_row(name, rec["request_id"]):
            return False                                   # already there: idempotent
        payload = rec.get("payload") or {}
        header = self.header(name)
        missing = [k for k in payload if k not in header]
        if missing:
            header = header + missing
            self.tab(name).update([header], "A1")
            self.headers[name] = header
        values = {**rec, **payload, RAW: json.dumps(payload, ensure_ascii=False)}
        row = ["" if values.get(h) is None else str(values.get(h)) for h in header]
        self.tab(name).append_row(row, value_input_option="RAW")
        return True

    def update(self, name: str, request_id: str, changes: Dict[str, Any]) -> bool:
        r = self.find_row(name, request_id)
        if not r:
            return False
        header = self.header(name)
        for k, v in changes.items():
            if v is not None and k in header:
                self.tab(name).update_cell(r, header.index(k) + 1, str(v))
        return True

    def set_choices(self, name: str, column: str, values: List[str]) -> None:
        """A dropdown on a column (e.g. status: In progress / Completed) for the shop's staff."""
        ws = self.tab(name)
        idx = self.headers[name].index(column)
        self.ss.batch_update({"requests": [{"setDataValidation": {
            "range": {"sheetId": ws.id, "startRowIndex": 1, "startColumnIndex": idx, "endColumnIndex": idx + 1},
            "rule": {"condition": {"type": "ONE_OF_LIST", "values": [{"userEnteredValue": v} for v in values]},
                     "strict": True, "showCustomUi": True}}}]})

    def records(self, name: str) -> List[Dict[str, Any]]:
        # numericise_ignore keeps "+91..." phone numbers and refs as text
        return self.tab(name).get_all_records(numericise_ignore=["all"])


class SheetsStorage:
    name = "sheets"
    supports_atomic_reserve = False

    def __init__(self, spreadsheet_id: str, credentials: str, opener: Callable[[str, str], Any] = open_spreadsheet):
        self.spreadsheet_id, self.credentials, self.opener = spreadsheet_id, credentials, opener
        self.table: Optional[SheetTable] = None
        self._queue: Optional[asyncio.Queue] = None
        self._writer: Optional[asyncio.Task] = None
        self._tab_of: Dict[str, str] = {}                  # a cache only: the Sheet is the source of truth

    async def start(self) -> None:
        ss = await asyncio.to_thread(self.opener, self.spreadsheet_id, self.credentials)
        self.table = SheetTable(ss)
        self._queue = asyncio.Queue()
        self._writer = asyncio.create_task(self._drain())

    async def stop(self) -> None:
        if self._writer:
            self._writer.cancel()
            try:
                await self._writer
            except asyncio.CancelledError:
                pass

    async def _drain(self) -> None:
        """The single serialized writer: every Google Sheets call runs here, one after another. A caller that
        stops waiting (a timeout, a hang-up) never lets the next call start while its own is still running."""
        while True:
            fn, args, fut = await self._queue.get()
            try:
                result = await asyncio.to_thread(fn, *args)
                if not fut.done():
                    fut.set_result(result)
            except Exception as e:
                if not fut.done():
                    fut.set_exception(e)

    async def _run(self, fn, *args):
        if self._queue is None:
            raise RuntimeError("SheetsStorage.start() was not called")
        fut = asyncio.get_running_loop().create_future()
        await self._queue.put((fn, args, fut))
        return await fut

    async def _tab_for(self, request_id: str) -> Optional[str]:
        tab = self._tab_of.get(request_id)
        if not tab:
            tab = await self._run(self.table.find_tab, request_id)
            if tab:
                self._tab_of[request_id] = tab
        return tab

    async def create(self, rec: Dict[str, Any]) -> RecordRef:
        await self._run(self.table.append, rec["service_type"], rec)
        self._tab_of[rec["request_id"]] = rec["service_type"]
        return RecordRef(rec["request_id"])

    def _row_to_record(self, tab: str, row: Dict[str, Any]) -> Dict[str, Any]:
        rec = {k: (row.get(k) or None) for k in BASE_COLUMNS}
        rec["service_type"] = tab
        payload = json.loads(row.get(RAW) or "{}")
        # The visible columns win over raw_json: the shop's staff correct details right in the Sheet
        # (a new address, a spelling), and a returning caller should be offered the corrected value.
        for key, value in row.items():
            if key in BASE_COLUMNS or key == RAW or str(value).strip() == "":
                continue
            old = payload.get(key)
            if isinstance(old, int) and not isinstance(old, bool) and str(value).strip().isdigit():
                value = int(str(value).strip())
            payload[key] = value
        rec["payload"] = payload
        return rec

    async def get(self, request_id: str, tenant_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        tab = await self._tab_for(request_id)
        if not tab:
            return None
        for row in await self._run(self.table.records, tab):
            if row.get("request_id") == request_id:
                rec = self._row_to_record(tab, row)
                if tenant_id is not None and (rec.get("tenant_id") or "default") != tenant_id:
                    return None
                return rec
        return None

    async def update_status(self, request_id: str, status: Optional[str], external_ref: Optional[str] = None,
                            tenant_id: Optional[str] = None) -> None:
        tab = await self._tab_for(request_id)
        if tab:
            now = datetime.now(timezone.utc).isoformat(timespec="seconds")
            await self._run(self.table.update, tab, request_id,
                            {"status": status, "external_ref": external_ref, "updated_at": now})

    async def query(self, spec: Dict[str, Any]) -> List[Dict[str, Any]]:
        tab = spec.get("service_type")
        if not tab:
            raise ValueError("Sheets query needs service_type (one tab per service)")
        out = []
        tenant = spec.get("tenant_id")
        for row in await self._run(self.table.records, tab):
            rec = self._row_to_record(tab, row)
            # LLD §13: tenant isolation. Rows written before the tenant column count as the default tenant.
            if tenant and (rec.get("tenant_id") or "default") != tenant:
                continue
            if spec.get("status") and rec["status"] != spec["status"]:
                continue
            if spec.get("caller") and rec["caller"] != spec["caller"]:
                continue
            if spec.get("ref") and str(rec["ref"] or "").upper() != str(spec["ref"]).upper():
                continue
            out.append(rec)
        out.sort(key=lambda r: r.get("created_at") or "", reverse=True)
        return out[: spec.get("limit", 50)]

    async def configure_choices(self, service_type: str, column: str, values: List[str]) -> None:
        await self._run(self.table.set_choices, service_type, column, values)

    async def reserve(self, slot_key: str, holder: Optional[str] = None, hold_seconds: float = 600) -> bool:
        raise NotImplementedError("Sheets cannot reserve slots atomically; bind slot packs to Postgres")

    async def release(self, slot_key: str, holder: str) -> None:
        raise NotImplementedError("Sheets cannot reserve slots atomically; bind slot packs to Postgres")
