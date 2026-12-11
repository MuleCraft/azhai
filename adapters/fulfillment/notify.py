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
        return await self.send(to, body, req.get("ref"), "sms")

    async def send(self, to: Optional[str], body: str, ref: Optional[str], kind: str) -> FulfillmentResult:
        if not self.enabled:
            log.info("[%s dry-run] %s to %s (%d characters; not sent, SMS_ENABLED=0)", kind, ref, mask(to), len(body))
            return FulfillmentResult(ok=True, external_ref="dry-run")
        if not (to and to.startswith("+")):
            return FulfillmentResult(ok=False, error="number is not E.164", retryable=False)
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


def parse_owner_phones(raw: str) -> Dict[str, str]:
    """AZHAI_OWNER_PHONES="water_can=+9198...,doctor=+9197...,*=+9196..." ("*" = every other pack)."""
    out: Dict[str, str] = {}
    for part in (raw or "").split(","):
        if "=" in part:
            key, num = part.split("=", 1)
            if key.strip() and num.strip():
                out[key.strip()] = num.strip()
    return out


class OwnerNotifyAdapter:
    """Tell the shop or clinic about a new request (an SMS to the owner's phone).

    The number comes from AZHAI_OWNER_PHONES (never from the repo). No number for this pack:
    the step is skipped with a warning, so a missing setting never dead-letters the order.
    """
    name = "owner"

    def __init__(self, sms: NotifyAdapter, phone: Optional[str]):
        self.sms, self.phone = sms, phone

    async def deliver(self, req: Dict[str, Any]) -> FulfillmentResult:
        body = req.get("owner_text")
        if not body:
            return FulfillmentResult(ok=True, error="pack has no owner_sms")
        if not self.phone:
            log.warning("owner alert for %s skipped: no AZHAI_OWNER_PHONES entry for %s",
                        req.get("ref"), req.get("service_type"))
            return FulfillmentResult(ok=True, external_ref="no-owner-number")
        return await self.sms.send(self.phone, body, req.get("ref"), "owner sms")
