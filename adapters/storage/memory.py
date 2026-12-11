"""In-process store for local development and tests (AZHAI_STORAGE=memory). One process only."""
from __future__ import annotations

import asyncio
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
        self.reserved: set = set()
        self._lock = asyncio.Lock()

    async def create(self, rec: Dict[str, Any]) -> RecordRef:
        async with self._lock:
            if rec["request_id"] not in self.rows:          # idempotent on request_id
                self.rows[rec["request_id"]] = dict(rec)
        return RecordRef(rec["request_id"])

    async def get(self, request_id: str) -> Optional[Dict[str, Any]]:
        return self.rows.get(request_id)

    async def update_status(self, request_id: str, status: Optional[str], external_ref: Optional[str] = None) -> None:
        row = self.rows.get(request_id)
        if row:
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

    async def reserve(self, slot_key: str) -> bool:
        async with self._lock:          # atomic within this process
            if slot_key in self.reserved:
                return False
            self.reserved.add(slot_key)
            return True
