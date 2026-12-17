"""Webhook adapter (LLD §11): every request as a JSON POST, for n8n / Make / MuleSoft / any API."""
import hashlib
import hmac
import json
import os

os.environ["AZHAI_SKIP_SIGNATURE"] = "1"

import dataclasses  # noqa: E402

import httpx  # noqa: E402
import pytest  # noqa: E402

from adapters.fulfillment.webhook import WebhookAdapter, canonical, parse_webhook_urls  # noqa: E402
from core.app import make_fulfillment  # noqa: E402
from core.config import Settings  # noqa: E402
from core.packs import load_pack  # noqa: E402

JOB = {"request_id": "6f1c-uuid", "ref": "DR4821", "tenant_id": "default", "service_type": "doctor",
       "status": "Booked", "caller": "+919800000001", "locale": "ta-IN", "created_at": "2026-12-14T10:00:00+00:00",
       "payload": {"patient_name": "Lakshmi", "specialty": "cardiology", "appointment_date": "2026-12-16"},
       "sms_text": "internal", "owner_text": "internal", "fulfillment": ["webhook"], "idempotency_key": "6f1c-uuid"}


def capture(status=200, body=None):
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(status, json=body if body is not None else {"id": "MULE-77"})
    return seen, httpx.MockTransport(handler)


async def test_posts_the_canonical_request_with_idempotency_and_auth():
    seen, transport = capture()
    res = await WebhookAdapter("https://hooks.example.com/azhai", token="t0k", transport=transport).deliver(JOB)
    assert res.ok and res.external_ref == "MULE-77"
    req = seen[0]
    assert req.method == "POST" and str(req.url) == "https://hooks.example.com/azhai"
    assert req.headers["Idempotency-Key"] == "6f1c-uuid" and req.headers["Authorization"] == "Bearer t0k"
    body = json.loads(req.content)
    assert body["event"] == "request.created" and body["ref"] == "DR4821" and body["payload"]["specialty"] == "cardiology"
    assert "sms_text" not in body and "owner_text" not in body and "fulfillment" not in body


async def test_signature_lets_the_receiver_check_the_body():
    seen, transport = capture()
    await WebhookAdapter("https://h.example.com", secret="s3cret", transport=transport).deliver(JOB)
    req = seen[0]
    expected = "sha256=" + hmac.new(b"s3cret", req.content, hashlib.sha256).hexdigest()
    assert req.headers["X-Azhai-Signature"] == expected and "Authorization" not in req.headers


@pytest.mark.parametrize("status,retry", [(500, True), (503, True), (429, True), (408, True), (400, False), (401, False)])
async def test_which_failures_are_retried(status, retry):
    _, transport = capture(status, {"error": "x"})
    res = await WebhookAdapter("https://h.example.com", transport=transport).deliver(JOB)
    assert not res.ok and res.retryable is retry and f"HTTP {status}" in res.error


async def test_unreachable_is_retried():
    def boom(request):
        raise httpx.ConnectError("no route")
    res = await WebhookAdapter("https://h.example.com", transport=httpx.MockTransport(boom)).deliver(JOB)
    assert not res.ok and res.retryable


async def test_no_url_skips_quietly():
    res = await WebhookAdapter(None).deliver(JOB)
    assert res.ok and res.external_ref == "no-webhook-url"


def test_canonical_and_url_config():
    assert set(canonical(JOB)) == {"event", "request_id", "ref", "tenant_id", "service_type", "status", "caller",
                                   "locale", "created_at", "payload"}
    assert parse_webhook_urls("doctor=https://a, *=https://b,bad") == {"doctor": "https://a", "*": "https://b"}


def test_every_pack_binds_the_webhook_and_picks_its_url():
    s = dataclasses.replace(Settings(), webhook_urls="doctor=https://a,*=https://b", storage_override="memory")
    for pid in ("water_can", "puncture", "doctor", "car_service", "_template"):
        assert "webhook" in load_pack(pid).fulfillment
    assert make_fulfillment(s, load_pack("doctor"))["webhook"].url == "https://a"
    assert make_fulfillment(s, load_pack("water_can"))["webhook"].url == "https://b"
    unset = dataclasses.replace(Settings(), webhook_urls="", storage_override="memory")
    assert make_fulfillment(unset, load_pack("water_can"))["webhook"].url is None
