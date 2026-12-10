"""NotifyAdapter (LLD §11): SMS the caller their confirmation through Twilio Messaging.

Runs from the outbox, never on the call path. With SMS_ENABLED=0 the text is only logged,
so local tests never send real messages.
"""
from __future__ import annotations

import logging
from typing import Any, Dict, Optional

import httpx

from .base import FulfillmentResult

log = logging.getLogger("azhai.notify")


def mask(phone: Optional[str]) -> str:
    return f"***{phone[-4:]}" if phone and len(phone) > 4 else "***"


class NotifyAdapter:
    name = "notify"

    def __init__(self, account_sid: str, auth_token: str, from_number: str, enabled: bool,
                 transport: Optional[httpx.AsyncBaseTransport] = None):
        self.sid, self.token, self.from_number, self.enabled = account_sid, auth_token, from_number, enabled
        self.transport = transport

    async def deliver(self, req: Dict[str, Any]) -> FulfillmentResult:
        body, to = req.get("sms_text"), req.get("caller")
        if not body:
            return FulfillmentResult(ok=True, error="pack has no confirmation_sms")
        if not self.enabled:
            log.info("[sms dry-run] %s to %s (%d characters; not sent, SMS_ENABLED=0)", req.get("ref"), mask(to), len(body))
            return FulfillmentResult(ok=True, external_ref="dry-run")
        if not (to and to.startswith("+")):
            return FulfillmentResult(ok=False, error="caller number is not E.164", retryable=False)
        url = f"https://api.twilio.com/2010-04-01/Accounts/{self.sid}/Messages.json"
        try:
            async with httpx.AsyncClient(timeout=15, transport=self.transport) as client:
                resp = await client.post(url, auth=(self.sid, self.token),
                                         data={"To": to, "From": self.from_number, "Body": body})
        except httpx.HTTPError as e:
            return FulfillmentResult(ok=False, error=str(e))
        if 200 <= resp.status_code < 300:
            return FulfillmentResult(ok=True, external_ref=resp.json().get("sid"))
        retryable = resp.status_code in (408, 429) or resp.status_code >= 500
        return FulfillmentResult(ok=False, error=f"Twilio {resp.status_code}: {resp.text[:200]}", retryable=retryable)
