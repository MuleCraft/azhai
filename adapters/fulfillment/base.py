"""FulfillmentAdapter contract (LLD §11). Delivery runs from the outbox, keyed by request_id."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Optional, Protocol


@dataclass
class FulfillmentResult:
    ok: bool
    external_ref: Optional[str] = None
    error: Optional[str] = None
    retryable: bool = True   # False = permanent failure: dead-letter instead of retrying


class FulfillmentAdapter(Protocol):
    name: str

    async def deliver(self, req: Dict[str, Any]) -> FulfillmentResult:
        """Must be idempotent on req['request_id']."""
        ...
