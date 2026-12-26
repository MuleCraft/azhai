"""CallbackAdapter: Azhai calls the customer back (Twilio Calls API), e.g. after the shop cancels a booking.

Runs from the outbox, never on a call path. Twilio fetches /voice?rebook=<request_id>&pack=<pack id>
when the customer answers, and the conversation starts there; a voicemail is detected and hung up on. With CALLS_ENABLED=0 (the default)
the call is only logged, so local tests never ring anyone or spend credit.
"""
from __future__ import annotations

import logging
import urllib.parse
from typing import Any, Dict, Optional

import httpx

from .base import FulfillmentResult
from .notify import mask

log = logging.getLogger("azhai.callback")


class CallbackAdapter:
    name = "callback"

    def __init__(self, account_sid: str, auth_token: str, from_number: str, public_base_url: str, pack_id: str,
                 enabled: bool, transport: Optional[httpx.AsyncBaseTransport] = None):
        self.sid, self.token, self.from_number = account_sid, auth_token, from_number
        self.base, self.pack_id, self.enabled, self.transport = public_base_url.rstrip("/"), pack_id, enabled, transport

    def voice_url(self, request_id: str) -> str:
        return f"{self.base}/voice?" + urllib.parse.urlencode({"rebook": request_id, "pack": self.pack_id})

    async def deliver(self, req: Dict[str, Any]) -> FulfillmentResult:
        to, booking = req.get("caller"), req.get("rebook_of")
        if not booking:
            return FulfillmentResult(ok=False, error="no booking to call about", retryable=False)
        if not self.enabled:
            log.info("[call dry-run] %s to %s (not placed, CALLS_ENABLED=0)", req.get("ref"), mask(to))
            return FulfillmentResult(ok=True, external_ref="dry-run")
        if not (to and to.startswith("+")):
            return FulfillmentResult(ok=False, error="number is not E.164", retryable=False)
        if not self.base.startswith("https://"):
            return FulfillmentResult(ok=False, error="PUBLIC_BASE_URL must be https for Twilio", retryable=False)
        url = f"https://api.twilio.com/2010-04-01/Accounts/{self.sid}/Calls.json"
        try:
            async with httpx.AsyncClient(timeout=15, transport=self.transport) as client:
                resp = await client.post(url, auth=(self.sid, self.token), data={
                    "To": to, "From": self.from_number, "Url": self.voice_url(booking), "Method": "POST",
                    # Voicemail: /voice hangs up at once (the SMS already went out), no minutes spent talking
                    # to a recording. 8 s at most to decide; a real "hello" is usually known in 2-3 s.
                    "MachineDetection": "Enable", "MachineDetectionTimeout": "8"})
        except httpx.HTTPError as e:
            return FulfillmentResult(ok=False, error=str(e))
        if 200 <= resp.status_code < 300:
            log.info("call placed for %s to %s", req.get("ref"), mask(to))
            return FulfillmentResult(ok=True, external_ref=resp.json().get("sid"))
        retryable = resp.status_code in (408, 429) or resp.status_code >= 500
        return FulfillmentResult(ok=False, error=f"Twilio {resp.status_code}: {resp.text[:200]}", retryable=retryable)
