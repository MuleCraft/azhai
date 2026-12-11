"""Outbox + relay worker (LLD §11, §12): fulfillment runs off the voice path, exactly once.

The caller never waits on SMS, a Sheet view or a CRM. When a request is saved, a
FulfillmentRequest goes into the outbox; a relay worker claims it, calls each adapter the pack
binds, retries transient failures with exponential backoff, and dead-letters permanent ones
(logged as an ALERT).

Two implementations of one interface:
- PostgresOutbox (DATABASE_URL set): the `outbox` table. For packs stored in the same Postgres
  (doctor, car service) the request and its outbox row are written in ONE transaction, so a
  saved booking can never miss its fulfillment even if the process crashes right after. For
  Sheets-stored packs the row is written right after the Sheet row. Workers claim rows with a
  lease (FOR UPDATE SKIP LOCKED), so several workers never deliver the same row twice.
- MemoryOutbox: the same behaviour in one process, for local development and tests.

Each adapter's success is remembered on the row (`done`), so a retry never re-sends an SMS that
already went out; request_id is the idempotency key end to end.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Dict, List, Optional

log = logging.getLogger("azhai.outbox")

MAX_ATTEMPTS = 8
LEASE_SECONDS = 120


def backoff(attempts: int) -> float:
    return min(5.0 * (2 ** attempts), 600.0)     # 5s, 10s, 20s ... capped at 10 minutes


class Outbox:
    """In-process outbox (one per pack). Items: {"req", "attempts", "due", "done"}."""
    name = "memory"

    def __init__(self) -> None:
        self.items: List[Dict[str, Any]] = []
        self.dead: List[Dict[str, Any]] = []

    async def enqueue(self, req: Dict[str, Any]) -> None:
        self.items.append({"req": req, "attempts": 0, "due": 0.0, "done": []})

    def take_due(self, now: Optional[float] = None) -> List[Dict[str, Any]]:
        now = time.monotonic() if now is None else now
        due = [i for i in self.items if i["due"] <= now]
        self.items = [i for i in self.items if i["due"] > now]
        return due

    async def claim(self, service_type: Optional[str] = None, now: Optional[float] = None) -> List[Dict[str, Any]]:
        return self.take_due(now)

    async def sent(self, item: Dict[str, Any]) -> None:
        pass

    async def retry(self, item: Dict[str, Any], error: str, delay: float) -> None:
        item["due"] = time.monotonic() + delay
        self.items.append(item)

    async def give_up(self, item: Dict[str, Any], error: str) -> None:
        self.dead.append({**item, "error": error})


MemoryOutbox = Outbox

SCHEMA = """
CREATE TABLE IF NOT EXISTS outbox (
    id              bigserial PRIMARY KEY,
    request_id      uuid NOT NULL,
    tenant_id       text,
    service_type    text NOT NULL,
    payload         jsonb NOT NULL,                   -- the FulfillmentRequest
    status          text NOT NULL DEFAULT 'pending',  -- pending | sent | dead
    attempts        int  NOT NULL DEFAULT 0,
    done            jsonb NOT NULL DEFAULT '[]'::jsonb,
    next_attempt_at timestamptz NOT NULL DEFAULT now(),
    locked_until    timestamptz,
    last_error      text,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz
);
CREATE UNIQUE INDEX IF NOT EXISTS outbox_request ON outbox (request_id);
CREATE INDEX IF NOT EXISTS outbox_due ON outbox (service_type, status, next_attempt_at);
"""

INSERT = ("INSERT INTO outbox (request_id, tenant_id, service_type, payload) VALUES ($1::uuid, $2, $3, $4::jsonb) "
          "ON CONFLICT (request_id) DO NOTHING")


class PostgresOutbox:
    name = "postgres"

    def __init__(self, dsn: str, storage: Any = None, pool_factory: Any = None) -> None:
        self.dsn, self.storage, self._pool_factory = dsn, storage, pool_factory
        self.pool: Any = None
        self._own_pool = False

    async def start(self) -> None:
        if self.storage is not None and getattr(self.storage, "pool", None) is not None:
            self.pool = self.storage.pool                 # share the Postgres store's pool
        else:
            if not self.dsn:
                raise RuntimeError("the Postgres outbox needs DATABASE_URL")
            if self._pool_factory is None:
                import asyncpg
                self._pool_factory = asyncpg.create_pool
            self.pool = await self._pool_factory(self.dsn, min_size=1, max_size=3, statement_cache_size=0)
            self._own_pool = True
        async with self.pool.acquire() as con:
            await con.execute(SCHEMA)

    async def stop(self) -> None:
        if self._own_pool and self.pool is not None:
            await self.pool.close()
        self.pool = None

    @staticmethod
    def args(req: Dict[str, Any]) -> tuple:
        return (req["request_id"], req.get("tenant_id"), req["service_type"],
                json.dumps(req, ensure_ascii=False, default=str))

    async def enqueue(self, req: Dict[str, Any], con: Any = None) -> None:
        await (con or self.pool).execute(INSERT, *self.args(req))

    async def claim(self, service_type: Optional[str] = None, now: Optional[float] = None) -> List[Dict[str, Any]]:
        rows = await self.pool.fetch(
            "UPDATE outbox SET locked_until = now() + make_interval(secs => $2) "
            "WHERE id IN (SELECT id FROM outbox WHERE status = 'pending' AND service_type = $1 "
            "             AND next_attempt_at <= now() AND (locked_until IS NULL OR locked_until < now()) "
            "             ORDER BY id LIMIT 20 FOR UPDATE SKIP LOCKED) "
            "RETURNING id, payload, attempts, done", service_type, float(LEASE_SECONDS))
        out = []
        for r in rows:
            payload = json.loads(r["payload"]) if isinstance(r["payload"], str) else r["payload"]
            done = json.loads(r["done"]) if isinstance(r["done"], str) else r["done"]
            out.append({"id": r["id"], "req": payload, "attempts": r["attempts"], "done": list(done)})
        return out

    async def sent(self, item: Dict[str, Any]) -> None:
        await self.pool.execute(
            "UPDATE outbox SET status = 'sent', done = $2::jsonb, locked_until = NULL, updated_at = now() WHERE id = $1",
            item["id"], json.dumps(item["done"]))

    async def retry(self, item: Dict[str, Any], error: str, delay: float) -> None:
        await self.pool.execute(
            "UPDATE outbox SET attempts = $2, done = $3::jsonb, last_error = $4, locked_until = NULL, updated_at = now(), "
            "next_attempt_at = now() + make_interval(secs => $5) WHERE id = $1",
            item["id"], item["attempts"], json.dumps(item["done"]), error[:500], float(delay))

    async def give_up(self, item: Dict[str, Any], error: str) -> None:
        await self.pool.execute(
            "UPDATE outbox SET status = 'dead', attempts = $2, done = $3::jsonb, last_error = $4, locked_until = NULL, "
            "updated_at = now() WHERE id = $1", item["id"], item["attempts"], json.dumps(item["done"]), error[:500])


class FulfillmentWorker:
    def __init__(self, outbox: Any, adapters: Dict[str, Any], storage: Any, poll_s: float = 1.0,
                 service_type: Optional[str] = None) -> None:
        self.outbox, self.adapters, self.storage, self.poll_s = outbox, adapters, storage, poll_s
        self.service_type = service_type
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
        items = await self.outbox.claim(self.service_type, now)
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
            await self.outbox.sent(item)
            # status stays as it is: after capture it belongs to the shop's staff (e.g. In progress -> Completed)
            await self.storage.update_status(req["request_id"], None, ext_ref or "sent")
            log.info("notified %s", req.get("ref"))
            return
        item["attempts"] += 1
        error = "; ".join(errors)
        if permanent or item["attempts"] >= MAX_ATTEMPTS:
            await self.outbox.give_up(item, error)
            await self.storage.update_status(req["request_id"], None, f"failed: {error}"[:200])
            log.error("ALERT dead-letter %s (%s): %s", req.get("ref"), req.get("service_type"), error)
        else:
            await self.outbox.retry(item, error, backoff(item["attempts"] - 1))
            log.warning("retrying %s: %s", req.get("ref"), error)
