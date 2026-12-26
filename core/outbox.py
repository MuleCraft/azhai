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
import re
import time
from typing import Any, Dict, List, Optional

log = logging.getLogger("azhai.outbox")

MAX_ATTEMPTS = 8
LEASE_SECONDS = 120


_NUMBER = re.compile(r"\+?\d[\d\s().-]{6,}\d")


def mask_numbers(text: str) -> str:
    """Phone numbers inside error text (Twilio quotes the destination) -> ***1234, before any log or column."""
    return _NUMBER.sub(lambda m: "***" + re.sub(r"\D", "", m.group())[-4:], text or "")


def dead(name: str) -> str:
    """Marker in `done` for a destination that failed permanently: it is not retried, the others still are."""
    return f"{name}:dead"


def backoff(attempts: int) -> float:
    return min(5.0 * (2 ** attempts), 600.0)     # 5s, 10s, 20s ... capped at 10 minutes


class Outbox:
    """In-process outbox (one per pack). Items: {"req", "attempts", "due", "done"}."""
    name = "memory"

    def __init__(self) -> None:
        self.items: List[Dict[str, Any]] = []
        self.dead: List[Dict[str, Any]] = []
        self._seen: set = set()

    async def enqueue(self, req: Dict[str, Any]) -> bool:
        """Add a job; False when its request_id is already here (idempotent, like the Postgres outbox)."""
        rid = req.get("request_id")
        if rid and (rid in self._seen):
            return False
        if rid:
            self._seen.add(rid)
        self.items.append({"req": req, "attempts": 0, "due": 0.0, "done": []})
        return True

    def take_due(self, now: Optional[float] = None) -> List[Dict[str, Any]]:
        now = time.monotonic() if now is None else now
        due = [i for i in self.items if i["due"] <= now]
        self.items = [i for i in self.items if i["due"] > now]
        return due

    async def claim(self, service_type: Optional[str] = None, now: Optional[float] = None,
                    tenant_id: Optional[str] = None, limit: Optional[int] = None) -> List[Dict[str, Any]]:
        due = self.take_due(now)
        mine = [i for i in due if tenant_id is None or (i["req"].get("tenant_id") or "default") == tenant_id]
        self.items.extend(i for i in due if i not in mine)       # another tenant's: leave it
        if limit is not None:
            self.items.extend(mine[limit:])
            mine = mine[:limit]
        return mine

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

    async def enqueue(self, req: Dict[str, Any], con: Any = None) -> bool:
        """Add a job; False when its request_id is already in the outbox (ON CONFLICT DO NOTHING)."""
        status = await (con or self.pool).execute(INSERT, *self.args(req))
        return str(status).strip().endswith(" 1")           # "INSERT 0 1" added, "INSERT 0 0" already there

    async def claim(self, service_type: Optional[str] = None, now: Optional[float] = None,
                    tenant_id: Optional[str] = None, limit: int = 1) -> List[Dict[str, Any]]:
        # LLD §13: a worker only ever claims its own tenant's rows (rows from before tenants count as default).
        # One row at a time by default: each claim's lease covers one delivery, never a slow batch.
        rows = await self.pool.fetch(
            "UPDATE outbox SET locked_until = now() + make_interval(secs => $2) "
            "WHERE id IN (SELECT id FROM outbox WHERE status = 'pending' AND service_type = $1 "
            "             AND ($3::text IS NULL OR COALESCE(tenant_id, 'default') = $3) "
            "             AND next_attempt_at <= now() AND (locked_until IS NULL OR locked_until < now()) "
            "             ORDER BY id LIMIT $4 FOR UPDATE SKIP LOCKED) "
            "RETURNING id, payload, attempts, done", service_type, float(LEASE_SECONDS), tenant_id, int(limit))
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
    MAX_PER_RUN = 20

    def __init__(self, outbox: Any, adapters: Dict[str, Any], storage: Any, poll_s: float = 1.0,
                 service_type: Optional[str] = None, tenant_id: Optional[str] = None) -> None:
        self.outbox, self.adapters, self.storage, self.poll_s = outbox, adapters, storage, poll_s
        self.service_type, self.tenant_id = service_type, tenant_id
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
        """Claim and deliver one row at a time (up to MAX_PER_RUN), so no claimed row waits out its lease."""
        n = 0
        while n < self.MAX_PER_RUN:
            items = await self.outbox.claim(self.service_type, now, tenant_id=self.tenant_id, limit=1)
            if not items:
                break
            for item in items:
                await self._process(item)
                n += 1
        return n

    async def _status(self, request_id: Optional[str], external_ref: str) -> None:
        if request_id is None:                             # a follow-up job (rebook): it has no record of its own
            return
        try:
            await self.storage.update_status(request_id, None, external_ref, tenant_id=self.tenant_id)
        except TypeError:                                  # a store without tenant scoping
            await self.storage.update_status(request_id, None, external_ref)

    async def _process(self, item: Dict[str, Any]) -> None:
        req = item["req"]
        if self.tenant_id and (req.get("tenant_id") or "default") != self.tenant_id:
            log.error("outbox row for another tenant skipped (%s)", req.get("ref"))      # never deliver it
            return
        temporary, ext_ref = [], None
        record_id = None if req.get("rebook_of") else req["request_id"]
        for name in req.get("fulfillment", []):
            if name in item["done"] or dead(name) in item["done"]:
                continue
            adapter = self.adapters.get(name)
            if adapter is None:
                res_ok, retryable, error = False, False, "not configured"
            else:
                try:
                    res = await adapter.deliver(req)
                    res_ok, retryable, error = res.ok, res.retryable, res.error
                    if res.ok:
                        ext_ref = ext_ref or res.external_ref
                except Exception as e:      # an adapter bug must not kill the worker; retried
                    res_ok, retryable, error = False, True, repr(e)
            if res_ok:
                item["done"].append(name)
                continue
            error = mask_numbers(f"{name}: {error}")
            if retryable:
                temporary.append(error)
            else:
                # Only this destination is given up; the others keep their retries (a bad number for the
                # caller's SMS must not stop the owner alert or the webhook).
                item["done"].append(dead(name))
                item.setdefault("errors", []).append(error)
                log.error("ALERT dead-letter %s -> %s (%s): %s", req.get("ref"), name, req.get("service_type"), error)
        failed = [d for d in item["done"] if d.endswith(":dead")]
        if not temporary:
            if failed:
                error = "; ".join(item.get("errors") or failed)
                await self.outbox.give_up(item, error)
                await self._status(record_id, f"failed: {error}"[:200])
            else:
                await self.outbox.sent(item)
                # status stays as it is: after capture it belongs to the shop's staff (In progress -> Completed)
                await self._status(record_id, ext_ref or "sent")
                log.info("notified %s", req.get("ref"))
            return
        item["attempts"] += 1
        error = "; ".join(temporary + (item.get("errors") or []))
        if item["attempts"] >= MAX_ATTEMPTS:
            await self.outbox.give_up(item, error)
            await self._status(record_id, f"failed: {error}"[:200])
            log.error("ALERT dead-letter %s (%s): %s", req.get("ref"), req.get("service_type"), error)
        else:
            await self.outbox.retry(item, error, backoff(item["attempts"] - 1))
            log.warning("retrying %s: %s", req.get("ref"), error)
