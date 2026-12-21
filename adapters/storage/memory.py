"""In-process store for local development and tests (AZHAI_STORAGE=memory). One process only."""
from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from .base import RecordRef


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class MemoryStorage:
    name = "memory"
    supports_atomic_reserve = True   # within one process only

    def __init__(self) -> None:
        self.rows: Dict[str, Dict[str, Any]] = {}
        self.reserved: Dict[str, Any] = {}           # slot key -> (holder request_id, hold expiry)
        self._lock = asyncio.Lock()

    async def create(self, rec: Dict[str, Any]) -> RecordRef:
        async with self._lock:
            if rec["request_id"] not in self.rows:          # idempotent on request_id
                self.rows[rec["request_id"]] = dict(rec)
        return RecordRef(rec["request_id"])

    async def get(self, request_id: str, tenant_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
        row = self.rows.get(request_id)
        if row and tenant_id is not None and (row.get("tenant_id") or "default") != tenant_id:
            return None
        return row

    async def update_status(self, request_id: str, status: Optional[str], external_ref: Optional[str] = None,
                            tenant_id: Optional[str] = None) -> None:
        row = self.rows.get(request_id)
        if row and (tenant_id is None or (row.get("tenant_id") or "default") == tenant_id):
            row["updated_at"] = _now()
            if status is not None:
                row["status"] = status
            if external_ref:
                row["external_ref"] = external_ref

    async def query(self, spec: Dict[str, Any]) -> List[Dict[str, Any]]:
        keys = ("tenant_id", "service_type", "status", "caller")
        out = [r for r in self.rows.values() if all(spec.get(k) in (None, r.get(k)) for k in keys)]
        if spec.get("slot_key_prefix"):
            out = [r for r in out if str(r.get("slot_key") or "").startswith(spec["slot_key_prefix"])]
        if spec.get("ref"):
            out = [r for r in out if str(r.get("ref", "")).upper() == str(spec["ref"]).upper()]
        out.sort(key=lambda r: r.get("created_at", ""), reverse=True)
        return out[: spec.get("limit", 50)]

    def _stale(self, slot_key: str) -> bool:
        holder, until = self.reserved[slot_key]
        row = self.rows.get(holder) if holder else None
        if row is not None:
            return str(row.get("status") or "").lower() in ("cancelled", "canceled")   # booking cancelled
        return holder is not None and until < time.monotonic()                          # never finished

    async def reserve(self, slot_key: str, holder: Optional[str] = None, hold_seconds: float = 600) -> bool:
        async with self._lock:          # atomic within this process
            if slot_key in self.reserved:
                same = holder is not None and self.reserved[slot_key][0] == holder
                if not same and not self._stale(slot_key):
                    return False
            self.reserved[slot_key] = (holder, time.monotonic() + hold_seconds)
            return True

    async def release(self, slot_key: str, holder: str) -> None:
        async with self._lock:          # only an unsaved hold of this holder
            if self.reserved.get(slot_key, (None,))[0] == holder and holder not in self.rows:
                del self.reserved[slot_key]
