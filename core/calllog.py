"""The call log: one row per call for the owner (a "calls" tab in the Sheet), so every call is visible,
not only the ones that became a request.

A row: when, which service, which language, new or returning caller, how it ended, the reference if a
request was placed, and how long it took. Never what was said: no transcripts, no names or addresses.
The caller's number is kept (like the request tabs) so the shop can call back a caller who hung up.
Writing the row never holds up or breaks a call: it runs after the call and only logs a warning on failure.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Any, Dict, Optional

log = logging.getLogger("azhai.calls")

TAB = "calls"

# How a call ended, in the owner's words.
PLACED = "request placed"
NO_REQUEST = "no request"
HUNG_UP = "caller hung up"
SILENCE = "no answer (silence)"
NOT_UNDERSTOOD = "not understood"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class CallRecord:
    """What we learn about a call while it runs; turned into one log row when it ends."""

    def __init__(self, sid: str, caller: Optional[str], direction: str = "inbound") -> None:
        self.sid, self.caller, self.direction = sid, caller, direction or "inbound"
        self.started_at, self._t0 = _now(), time.monotonic()
        self.service: Optional[str] = None
        self.locale: Optional[str] = None
        self.returning = False
        self.outcome: Optional[str] = None          # set when we end the call ourselves (silence, not understood)

    def row(self, refs: Optional[list] = None, caller_finished: bool = False, tenant: str = "default") -> Dict[str, Any]:
        if refs:
            outcome = PLACED
        elif self.outcome:
            outcome = self.outcome
        elif caller_finished:
            outcome = NO_REQUEST
        else:
            outcome = HUNG_UP
        return {
            "request_id": self.sid, "service_type": TAB, "ref": ", ".join(refs or []),
            "status": outcome, "caller": self.caller, "locale": self.locale, "tenant_id": tenant,
            "created_at": self.started_at, "updated_at": _now(),
            "payload": {"service": self.service or "-", "duration_s": int(time.monotonic() - self._t0),
                        "direction": "outgoing" if self.direction.startswith("outbound") else "incoming",
                        "returning_caller": "yes" if self.returning else "no"},
        }


class CallLog:
    def __init__(self, store: Any, tenant: str = "default") -> None:
        self.store, self.tenant = store, tenant
        self.pending: set = set()

    def finish(self, record: CallRecord, refs: Optional[list] = None, caller_finished: bool = False) -> None:
        """Called when the call's connection closes: write the row in the background."""
        row = record.row(refs, caller_finished, self.tenant)
        p = row["payload"]
        log.info("call sid=%s summary: service=%s outcome=%s duration=%ss", record.sid, p["service"],
                 row["status"], p["duration_s"])
        task = asyncio.create_task(self._write(row))
        self.pending.add(task)
        task.add_done_callback(self.pending.discard)

    async def _write(self, row: Dict[str, Any]) -> None:
        try:
            await self.store.create(row)
            # The same call can reconnect (a network blip): the last ending wins.
            await self.store.update_status(row["request_id"], row["status"])
        except Exception:
            log.warning("could not write the call log row for %s", row["request_id"], exc_info=True)

    async def drain(self) -> None:
        if self.pending:
            await asyncio.gather(*list(self.pending), return_exceptions=True)
