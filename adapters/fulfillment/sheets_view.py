"""Sheets fulfillment adapter (LLD §10, §11): the shop's Google Sheet as a VIEW of bookings.

Slot packs (doctor, car service) keep their record in Postgres, where booking is atomic. This
adapter, run from the outbox, also appends each booking as a row in the pack's tab of the same
Google Sheet, so the owner watches bookings land exactly like orders. Idempotent on request_id
(the Sheets store's append skips a request_id that is already there).
"""
from __future__ import annotations

import logging
from typing import Any, Dict

from .base import FulfillmentResult

log = logging.getLogger("azhai.sheets_view")


class SheetsViewAdapter:
    name = "sheets"

    def __init__(self, sheets_storage: Any) -> None:
        self.sheets = sheets_storage            # the shared SheetsStorage: one serialized writer for the Sheet

    async def deliver(self, req: Dict[str, Any]) -> FulfillmentResult:
        rec = {k: v for k, v in req.items() if k not in ("sms_text", "fulfillment", "idempotency_key")}
        try:
            await self.sheets.create(rec)
        except Exception as e:                  # rate limit, network: retry from the outbox
            return FulfillmentResult(ok=False, error=f"sheet view: {e!r}")
        return FulfillmentResult(ok=True)


class SkippedViewAdapter:
    """Local development without Google settings (AZHAI_STORAGE=memory): log instead of writing."""
    name = "sheets"

    async def deliver(self, req: Dict[str, Any]) -> FulfillmentResult:
        log.info("[sheet view skipped] %s (%s)", req.get("ref"), req.get("service_type"))
        return FulfillmentResult(ok=True)
