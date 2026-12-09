"""Twilio request signature validation (X-Twilio-Signature).

Applied to the /voice webhook and to the /ws handshake. Fail closed: with no auth
token configured, requests are rejected unless AZHAI_SKIP_SIGNATURE=1 (dev/test only).
"""
from __future__ import annotations

from typing import Mapping

from twilio.request_validator import RequestValidator

from .config import Settings


def is_valid(settings: Settings, url: str, params: Mapping[str, str], signature: str | None) -> bool:
    if settings.skip_signature:
        return True
    if not settings.twilio_auth_token or not signature:
        return False
    return RequestValidator(settings.twilio_auth_token).validate(url, dict(params), signature)
