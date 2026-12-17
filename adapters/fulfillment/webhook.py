"""WebhookAdapter (LLD §11): POST each captured request as JSON to a URL.

One adapter covers n8n, Make, MuleSoft and any partner API: they all just receive a JSON POST, so a new
destination is configuration (AZHAI_WEBHOOK_URLS), not code.

What the receiver gets:
  POST <url>
  Content-Type: application/json
  Idempotency-Key: <request_id>          the same on every retry: store it and ignore repeats
  Authorization: Bearer <token>          if AZHAI_WEBHOOK_TOKEN is set
  X-Azhai-Signature: sha256=<hex>        if AZHAI_WEBHOOK_SECRET is set: HMAC-SHA256 of the raw body
  {"event": "request.created", "request_id", "ref", "tenant_id", "service_type", "status",
   "caller", "locale", "created_at", "payload": {...the details the caller gave...}}

2xx = delivered. 408, 429, 5xx and network errors are retried by the outbox with backoff; any other
4xx is permanent (dead-letter), because sending the same thing again will not fix it.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
from typing import Any, Dict, Optional

import httpx

from .base import FulfillmentResult

log = logging.getLogger("azhai.webhook")

FIELDS = ("request_id", "ref", "tenant_id", "service_type", "status", "caller", "locale", "created_at", "payload")


def parse_webhook_urls(raw: str) -> Dict[str, str]:
    """AZHAI_WEBHOOK_URLS="doctor=https://...,*=https://..." ("*" = every other pack)."""
    out: Dict[str, str] = {}
    for part in (raw or "").split(","):
        if "=" in part:
            key, url = part.split("=", 1)
            if key.strip() and url.strip():
                out[key.strip()] = url.strip()
    return out


def canonical(req: Dict[str, Any]) -> Dict[str, Any]:
    """The canonical request (LLD §11): what was captured, without our internal job fields (SMS texts…)."""
    return {"event": "request.created", **{k: req.get(k) for k in FIELDS}}


def sign(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


class WebhookAdapter:
    name = "webhook"

    def __init__(self, url: Optional[str], token: str = "", secret: str = "",
                 transport: Optional[httpx.AsyncBaseTransport] = None, timeout: float = 15.0):
        self.url, self.token, self.secret = url, token, secret
        self.transport, self.timeout = transport, timeout

    async def deliver(self, req: Dict[str, Any]) -> FulfillmentResult:
        if not self.url:
            return FulfillmentResult(ok=True, external_ref="no-webhook-url")      # not configured: skip quietly
        body = json.dumps(canonical(req), ensure_ascii=False, default=str).encode("utf-8")
        headers = {"Content-Type": "application/json", "Idempotency-Key": str(req.get("request_id")),
                   "User-Agent": "azhai-webhook/1"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if self.secret:
            headers["X-Azhai-Signature"] = sign(self.secret, body)
        try:
            async with httpx.AsyncClient(timeout=self.timeout, transport=self.transport) as client:
                resp = await client.post(self.url, content=body, headers=headers)
        except httpx.HTTPError as e:
            return FulfillmentResult(ok=False, error=f"webhook unreachable: {type(e).__name__}")
        if 200 <= resp.status_code < 300:
            ext = None
            try:
                data = resp.json()
                ext = str(data.get("id") or data.get("reference") or "") or None if isinstance(data, dict) else None
            except ValueError:
                pass
            log.info("webhook delivered %s (HTTP %s)", req.get("ref"), resp.status_code)
            return FulfillmentResult(ok=True, external_ref=ext)
        retryable = resp.status_code in (408, 429) or resp.status_code >= 500
        return FulfillmentResult(ok=False, retryable=retryable,
                                 error=f"webhook HTTP {resp.status_code}: {resp.text[:200]}")
