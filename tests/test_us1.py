"""US-1: the number answers and greets; US-2 groundwork: streamed replies and interrupts."""
import json
import os

os.environ["AZHAI_SKIP_SIGNATURE"] = "1"
os.environ["PUBLIC_BASE_URL"] = "https://azhai.example.com"

from fastapi.testclient import TestClient  # noqa: E402

from core.app import create_app  # noqa: E402
from core.packs import load_pack  # noqa: E402


def client() -> TestClient:
    return TestClient(create_app())


def test_health():
    r = client().get("/healthz")
    assert r.status_code == 200 and r.json()["pack"] == "water_can"


def test_voice_returns_conversationrelay_twiml_with_greeting():
    r = client().post("/voice", data={"CallSid": "CA123"})
    assert r.status_code == 200
    assert "<ConversationRelay" in r.text
    assert 'url="wss://azhai.example.com/ws"' in r.text
    assert "order water cans" in r.text  # en-IN greeting


def test_voice_rejects_bad_signature_when_enforced(monkeypatch):
    monkeypatch.setenv("AZHAI_SKIP_SIGNATURE", "0")
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "secret")
    r = client().post("/voice", data={"CallSid": "CA123"}, headers={"X-Twilio-Signature": "bad"})
    assert r.status_code == 403


def test_pack_greeting_falls_back_by_language():
    pack = load_pack("water_can")
    assert pack.greeting_for("ta-IN").startswith("வணக்கம்")
    assert pack.greeting_for("hi-IN").startswith("नमस्ते")
    assert pack.greeting_for("fr-FR")  # unknown locale falls back to first locale


def test_prompt_streams_tokens_and_ends_with_last():
    c = client()
    with c.websocket_connect("/ws") as ws:
        ws.send_text(json.dumps({"type": "setup", "callSid": "CA123"}))
        ws.send_text(json.dumps({"type": "prompt", "voicePrompt": "two cans please", "lang": "en-US"}))
        text, last = "", False
        while not last:
            m = json.loads(ws.receive_text())
            assert m["type"] == "text"
            text += m["token"]
            last = m["last"]
        assert "two cans please" in text


def test_customer_number_for_incoming_and_outbound_calls():
    from core.app import customer_number
    assert customer_number({"From": "+919800000001", "To": "+15596489267", "Direction": "inbound"}) == "+919800000001"
    assert customer_number({"From": "+15596489267", "To": "+919800000001",
                            "Direction": "outbound-api"}) == "+919800000001"
    assert customer_number({"from": "+15596489267", "to": "+919800000001", "direction": "outbound-api"}) == "+919800000001"
    assert customer_number({"from": "+919800000001"}) == "+919800000001"
