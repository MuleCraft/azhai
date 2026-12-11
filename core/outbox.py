"""Outbox + relay worker (LLD §11): fulfillment runs off the voice path.

The caller never waits on SMS or a CRM. The turn loop enqueues a FulfillmentRequest after
the record is saved; this worker calls each adapter the pack binds, retries transient
failures with exponential backoff, and dead-letters permanent ones.

Each adapter's success is remembered on the item, so a retry never re-sends an SMS that
already went out (request_id is the idempotency key end to end).

This MVP queue is in-process (the Sheets store has no transactions to share). The
transactional Postgres outbox from LLD §11/§12 replaces it when the Postgres store lands.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Dict, List, Optional

log = logging.getLogger("azhai.outbox")

MAX_ATTEMPTS = 8


def backoff(attempts: int) -> float:
    return min(5.0 * (2 ** attempts), 600.0)     # 5s, 10s, 20s ... capped at 10 minutes


class Outbox:
    def __init__(self) -> None:
        self.items: List[Dict[str, Any]] = []     # {"req", "attempts", "due", "done"}
        self.dead: List[Dict[str, Any]] = []

    async def enqueue(self, req: Dict[str, Any]) -> None:
        self.items.append({"req": req, "attempts": 0, "due": 0.0, "done": []})

    def take_due(self, now: Optional[float] = None) -> List[Dict[str, Any]]:
        now = time.monotonic() if now is None else now
        due = [i for i in self.items if i["due"] <= now]
        self.items = [i for i in self.items if i["due"] > now]
        return due


class FulfillmentWorker:
    def __init__(self, outbox: Outbox, adapters: Dict[str, Any], storage: Any, poll_s: float = 1.0) -> None:
        self.outbox, self.adapters, self.storage, self.poll_s = outbox, adapters, storage, poll_s
        self._task: Optional[asyncio.Task] = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _loop(self) -> None:
        while True:
            try:
                await self.run_once()
            except Exception:
                log.exception("outbox worker error")
            await asyncio.sleep(self.poll_s)

    async def run_once(self, now: Optional[float] = None) -> int:
        items = self.outbox.take_due(now)
        for item in items:
            await self._process(item)
        return len(items)

    async def _process(self, item: Dict[str, Any]) -> None:
        req = item["req"]
        errors, permanent, ext_ref = [], False, None
        for name in req.get("fulfillment", []):
            if name in item["done"]:
                continue
            adapter = self.adapters.get(name)
            if adapter is None:
                errors.append(f"{name}: not configured"); permanent = True
                continue
            try:
                res = await adapter.deliver(req)
            except Exception as e:      # an adapter bug must not kill the worker
                errors.append(f"{name}: {e!r}")
                continue
            if res.ok:
                item["done"].append(name)
                ext_ref = ext_ref or res.external_ref
            else:
                errors.append(f"{name}: {res.error}")
                permanent = permanent or not res.retryable
        if not errors:
            # status stays as it is: after capture it belongs to the shop's staff (e.g. In progress -> Completed)
            await self.storage.update_status(req["request_id"], None, ext_ref or "sent")
            log.info("notified %s", req.get("ref"))
            return
        item["attempts"] += 1
        if permanent or item["attempts"] >= MAX_ATTEMPTS:
            self.outbox.dead.append({**item, "error": "; ".join(errors)})
            await self.storage.update_status(req["request_id"], None, f"failed: {'; '.join(errors)}"[:200])
            log.error("dead-letter %s: %s", req.get("ref"), "; ".join(errors))
        else:
            item["due"] = time.monotonic() + backoff(item["attempts"] - 1)
            self.outbox.items.append(item)
            log.warning("retrying %s: %s", req.get("ref"), "; ".join(errors))
