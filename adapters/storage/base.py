"""StorageAdapter contract (LLD §10). Implemented from US-4 (Sheets) and the doctor pack (Postgres)."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional, Protocol


@dataclass
class RecordRef:
    request_id: str
    external_ref: Optional[str] = None


class StorageAdapter(Protocol):
    name: str
    # Slot packs (doctor, car service) need atomic reserve; a pack that needs it
    # on an adapter without it must fail at boot, not at call time.
    supports_atomic_reserve: bool

    async def create(self, rec: Dict[str, Any]) -> RecordRef: ...
    async def get(self, request_id: str, tenant_id: Optional[str] = None) -> Optional[Dict[str, Any]]: ...
    # status None keeps the current status (e.g. one the shop's staff set by hand) and only records external_ref.
    async def update_status(self, request_id: str, status: Optional[str], external_ref: Optional[str] = None,
                            tenant_id: Optional[str] = None) -> None: ...
    async def query(self, spec: Dict[str, Any]) -> list[Dict[str, Any]]: ...
    # Hold a slot place for `holder` (the request being placed). The place is taken again only by the same
    # holder, after the holder's booking is cancelled, or once an unsaved hold has expired.
    async def reserve(self, slot_key: str, holder: Optional[str] = None, hold_seconds: float = 600) -> bool: ...
    # Give back an unsaved hold (the caller hung up before confirming).
    async def release(self, slot_key: str, holder: str) -> None: ...
