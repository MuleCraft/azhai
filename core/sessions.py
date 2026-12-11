"""Per-call session state (LLD §4, §13; US-1): saved to Redis so the core holds nothing that only
one worker knows. Any worker can continue a call from its saved state, and a restart mid-call
does not lose what the caller already said.

Saved under `azhai:call:<CallSid>` after every step (setup, menu step, each turn), with a TTL so
finished calls clean themselves up. With no REDIS_URL (local development) an in-memory store
with the same interface is used.
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any, Dict, Optional, Protocol

log = logging.getLogger("azhai.sessions")

KEY = "azhai:call:{sid}"


class SessionStore(Protocol):
    name: str

    async def save(self, call_sid: str, state: Dict[str, Any]) -> None: ...
    async def load(self, call_sid: str) -> Optional[Dict[str, Any]]: ...
    async def delete(self, call_sid: str) -> None: ...


class MemorySessionStore:
    """Same interface, one process only (local development and tests)."""
    name = "memory"

    def __init__(self, ttl_seconds: int = 3600) -> None:
        self.ttl = ttl_seconds
        self.data: Dict[str, tuple] = {}

    async def save(self, call_sid: str, state: Dict[str, Any]) -> None:
        self.data[call_sid] = (time.monotonic() + self.ttl, json.dumps(state, ensure_ascii=False))

    async def load(self, call_sid: str) -> Optional[Dict[str, Any]]:
        item = self.data.get(call_sid)
        if not item or item[0] < time.monotonic():
            self.data.pop(call_sid, None)
            return None
        return json.loads(item[1])

    async def delete(self, call_sid: str) -> None:
        self.data.pop(call_sid, None)


class RedisSessionStore:
    name = "redis"

    def __init__(self, url: str, ttl_seconds: int = 3600, client: Any = None) -> None:
        self.url, self.ttl, self.client = url, ttl_seconds, client

    async def start(self) -> None:
        if self.client is None:
            import redis.asyncio as redis
            self.client = redis.from_url(self.url, decode_responses=True)
        await self.client.ping()          # fail fast at boot if Redis is unreachable

    async def stop(self) -> None:
        if self.client is not None:
            await self.client.aclose()

    async def save(self, call_sid: str, state: Dict[str, Any]) -> None:
        await self.client.set(KEY.format(sid=call_sid), json.dumps(state, ensure_ascii=False), ex=self.ttl)

    async def load(self, call_sid: str) -> Optional[Dict[str, Any]]:
        raw = await self.client.get(KEY.format(sid=call_sid))
        return json.loads(raw) if raw else None

    async def delete(self, call_sid: str) -> None:
        await self.client.delete(KEY.format(sid=call_sid))


def make_session_store(redis_url: str, ttl_seconds: int) -> SessionStore:
    if redis_url:
        return RedisSessionStore(redis_url, ttl_seconds)
    log.info("REDIS_URL not set: call sessions kept in memory (fine for one worker / local development)")
    return MemorySessionStore(ttl_seconds)
