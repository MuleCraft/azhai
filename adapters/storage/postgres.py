"""Postgres store (LLD §10, §12) for slot packs: one `requests` table with a JSONB payload,
and atomic slot reservation through a primary key (INSERT … ON CONFLICT DO NOTHING).

Works with plain Postgres and Supabase. With Supabase, use the connection pooler URL
(see CLAUDE.md); prepared-statement caching is off so the transaction pooler works.
"""
from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Dict, List, Optional

from .base import RecordRef

SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
    request_id   uuid PRIMARY KEY,
    ref          text NOT NULL,
    tenant_id    text NOT NULL,
    service_type text NOT NULL,
    status       text NOT NULL,
    caller       text,
    locale       text,
    payload      jsonb NOT NULL DEFAULT '{}'::jsonb,
    slot_key     text,
    external_ref text,
    created_at   timestamptz NOT NULL DEFAULT now(),
    updated_at   timestamptz
);
CREATE INDEX IF NOT EXISTS requests_by_caller ON requests (tenant_id, service_type, caller, created_at DESC);
CREATE INDEX IF NOT EXISTS requests_by_slot ON requests (tenant_id, service_type, slot_key);
CREATE TABLE IF NOT EXISTS slot_reservations (
    slot_key   text PRIMARY KEY,           -- tenant:service:YYYY-MM-DDTHH:MM
    created_at timestamptz NOT NULL DEFAULT now()
);
"""

COLUMNS = ("request_id", "ref", "tenant_id", "service_type", "status", "caller", "locale",
           "payload", "slot_key", "external_ref", "created_at", "updated_at")


def _ts(value: Any) -> Optional[datetime]:
    if value in (None, ""):
        return None
    return value if isinstance(value, datetime) else datetime.fromisoformat(str(value))


def _row(r: Any) -> Dict[str, Any]:
    d = dict(r)
    d["request_id"] = str(d["request_id"])
    d["payload"] = json.loads(d["payload"]) if isinstance(d["payload"], str) else d["payload"]
    for k in ("created_at", "updated_at"):
        if d.get(k):
            d[k] = d[k].isoformat(timespec="seconds")
    return d


class PostgresStorage:
    name = "postgres"
    supports_atomic_reserve = True

    def __init__(self, dsn: str, pool_factory: Any = None) -> None:
        self.dsn = dsn
        self._pool_factory = pool_factory
        self.pool: Any = None

    async def start(self) -> None:
        if not self.dsn:
            raise RuntimeError("Postgres storage needs DATABASE_URL (or set AZHAI_STORAGE=memory for local dev)")
        if self._pool_factory is None:
            import asyncpg
            self._pool_factory = asyncpg.create_pool
        # statement_cache_size=0: required behind PgBouncer/Supavisor transaction pooling.
        self.pool = await self._pool_factory(self.dsn, min_size=1, max_size=5, statement_cache_size=0)
        async with self.pool.acquire() as con:
            await con.execute(SCHEMA)

    async def stop(self) -> None:
        if self.pool is not None:
            await self.pool.close()
            self.pool = None

    @staticmethod
    async def _insert(con: Any, rec: Dict[str, Any]) -> None:
        values = [rec.get(c) for c in COLUMNS]
        values[COLUMNS.index("payload")] = json.dumps(rec.get("payload") or {}, ensure_ascii=False)
        values[COLUMNS.index("created_at")] = _ts(rec.get("created_at")) or datetime.now().astimezone()
        values[COLUMNS.index("updated_at")] = _ts(rec.get("updated_at"))
        placeholders = ", ".join(f"${i}" + ("::jsonb" if c == "payload" else "") for i, c in enumerate(COLUMNS, 1))
        await con.execute(                # idempotent on request_id
            f"INSERT INTO requests ({', '.join(COLUMNS)}) VALUES ({placeholders}) ON CONFLICT (request_id) DO NOTHING",
            *values)

    async def create(self, rec: Dict[str, Any]) -> RecordRef:
        await self._insert(self.pool, rec)
        return RecordRef(rec["request_id"])

    async def create_with_outbox(self, rec: Dict[str, Any], fulfillment_req: Dict[str, Any], outbox: Any) -> RecordRef:
        """LLD §11: the request and its outbox row in ONE transaction (exactly-once fulfillment)."""
        async with self.pool.acquire() as con:
            async with con.transaction():
                await self._insert(con, rec)
                await outbox.enqueue(fulfillment_req, con=con)
        return RecordRef(rec["request_id"])

    async def get(self, request_id: str) -> Optional[Dict[str, Any]]:
        r = await self.pool.fetchrow("SELECT * FROM requests WHERE request_id = $1::uuid", request_id)
        return _row(r) if r else None

    async def update_status(self, request_id: str, status: Optional[str], external_ref: Optional[str] = None) -> None:
        await self.pool.execute(
            "UPDATE requests SET status = COALESCE($2, status), updated_at = now(), "
            "external_ref = COALESCE($3, external_ref) "
            "WHERE request_id = $1::uuid", request_id, status, external_ref)

    async def query(self, spec: Dict[str, Any]) -> List[Dict[str, Any]]:
        where: List[str] = []
        args: List[Any] = []

        def add(sql: str, value: Any) -> None:
            args.append(value)
            where.append(sql.format(n=f"${len(args)}"))

        for key in ("tenant_id", "service_type", "status", "caller"):
            if spec.get(key) is not None:
                add(f"{key} = {{n}}", spec[key])
        if spec.get("ref"):
            add("upper(ref) = upper({n})", spec["ref"])
        if spec.get("slot_key_prefix"):
            add("slot_key LIKE {n} || '%'", spec["slot_key_prefix"])
        args.append(int(spec.get("limit", 50)))
        sql = (f"SELECT * FROM requests {'WHERE ' + ' AND '.join(where) if where else ''} "
               f"ORDER BY created_at DESC LIMIT ${len(args)}")
        return [_row(r) for r in await self.pool.fetch(sql, *args)]

    async def reserve(self, slot_key: str) -> bool:
        got = await self.pool.fetchval(
            "INSERT INTO slot_reservations (slot_key) VALUES ($1) ON CONFLICT DO NOTHING RETURNING slot_key", slot_key)
        return got is not None
