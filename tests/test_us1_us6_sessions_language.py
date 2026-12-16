"""US-1: the call's session lives in Redis (any worker can continue it).
US-6: callers can switch language mid-call, and the agent falls back to English when it keeps
failing to understand."""
import asyncio
import json
import os

os.environ["AZHAI_SKIP_SIGNATURE"] = "1"
os.environ["PUBLIC_BASE_URL"] = "https://azhai.example.com"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import core.app as core_app  # noqa: E402
from core.packs import load_pack  # noqa: E402
from core.sessions import MemorySessionStore, RedisSessionStore  # noqa: E402
from core.turn_loop import Session  # noqa: E402
from tests.fakes import ScriptedLLM  # noqa: E402

REDIS = os.getenv("AZHAI_TEST_REDIS_URL")
needs_redis = pytest.mark.skipif(not REDIS, reason="set AZHAI_TEST_REDIS_URL to run Redis tests")


@pytest.fixture
def make(monkeypatch):
    def _make(packs="water_can", *replies, redis=""):
        monkeypatch.setenv("AZHAI_PACK", packs)
        monkeypatch.setenv("AZHAI_STORAGE", "memory")
        monkeypatch.setenv("AZHAI_SILENCE_SECONDS", "0")            # no reprompts in these tests
        monkeypatch.setenv("REDIS_URL", redis)
        llm = ScriptedLLM(*replies)
        monkeypatch.setattr(core_app, "make_llm", lambda settings: llm)
        app = core_app.create_app()
        app.state.llm = llm
        return app
    return _make


def reply(ws):
    out, other = "", []
    while True:
        m = json.loads(ws.receive_text())
        if m["type"] == "text":
            out += m["token"]
            if m["last"]:
                return out, other
        else:
            other.append(m)


def say(ws, words):
    ws.send_text(json.dumps({"type": "prompt", "voicePrompt": words, "last": True}))


# ---- US-1

def test_session_is_saved_with_caller_tenant_and_pack(make):
    app = make("water_can", ["Sure, how many cans?"])
    with TestClient(app) as client, client.websocket_connect("/ws") as ws:
        ws.send_text(json.dumps({"type": "setup", "callSid": "CA42", "from": "+919800000001"}))
        say(ws, "I want water cans")
        reply(ws)
    state = asyncio.run(app.state.sessions.load("CA42"))
    assert state["caller"] == "+919800000001" and state["tenant_id"] == "default"
    assert state["session"]["pack"] == "water_can"
    assert {"role": "user", "content": "I want water cans"} in state["session"]["history"]


def test_session_state_round_trip_keeps_details_and_language():
    s = Session("CA1", "ta-IN", load_pack("doctor"), caller="+91", fixed_language=True)
    s.slots, s.reserved, s.refs = {"patient_name": "Meena"}, {"2026-12-11T10:00": ["t:doctor:2026-12-11T10:00", "r1"]}, ["DR1234"]
    back = Session.from_state(json.loads(json.dumps(s.to_state())), load_pack("doctor"))
    assert (back.slots, back.reserved, back.refs, back.locale) == (s.slots, s.reserved, s.refs, "ta-IN")
    assert back.history == s.history


async def test_memory_store_expires():
    store = MemorySessionStore(ttl_seconds=0)
    await store.save("CA1", {"x": 1})
    assert await store.load("CA1") is None


@needs_redis
async def test_redis_store_save_load_delete_and_ttl():
    store = RedisSessionStore(REDIS, ttl_seconds=60)
    await store.start()
    try:
        await store.save("CA-test", {"caller": "+91", "text": "தண்ணீர்"})
        assert await store.load("CA-test") == {"caller": "+91", "text": "தண்ணீர்"}
        assert 0 < await store.client.ttl("azhai:call:CA-test") <= 60
        await store.delete("CA-test")
        assert await store.load("CA-test") is None
    finally:
        await store.stop()


@needs_redis
def test_another_worker_continues_the_call(make):
    """Worker A takes the first half of an order; worker B (a separate app) finishes it."""
    a = make("water_can", [("collect_slots", {"customer_name": "Lakshmi", "quantity": 2})],
             ["Thanks Lakshmi. What is the address?"], redis=REDIS)
    with TestClient(a) as client, client.websocket_connect("/ws") as ws:
        ws.send_text(json.dumps({"type": "setup", "callSid": "CA-move", "from": "+919800000001"}))
        say(ws, "Lakshmi, two cans")
        assert reply(ws)[0] == "Okay. Thanks Lakshmi. What is the address?"   # acknowledged at once, then the answer
    b = make("water_can", ["Got it, 5 Gandhi Street. Shall I place the order?"], redis=REDIS)
    with TestClient(b) as client, client.websocket_connect("/ws") as ws:
        ws.send_text(json.dumps({"type": "setup", "callSid": "CA-move", "from": "+919800000001"}))
        say(ws, "5 Gandhi Street")
        assert reply(ws)[0] == "Got it, 5 Gandhi Street. Shall I place the order?"
    seen = b.state.llm.calls[0]["messages"]
    assert {"role": "user", "content": "Lakshmi, two cans"} in seen                 # worker B saw worker A's turns
    state = asyncio.run(_load(REDIS, "CA-move"))
    assert state["session"]["slots"] == {"customer_name": "Lakshmi", "quantity": 2}


async def _load(url, sid):
    store = RedisSessionStore(url)
    await store.start()
    try:
        return await store.load(sid)
    finally:
        await store.stop()


def test_boot_fails_fast_when_redis_is_unreachable(make):
    app = make("water_can", redis="redis://127.0.0.1:1/0")
    with pytest.raises(Exception):
        with TestClient(app):
            pass


# ---- US-6

def test_caller_can_switch_language_mid_order(make):
    app = make("water_can,doctor",                                       # "water can" routes by keyword
               [("switch_language", {"locale": "en-IN"})], ["Sure. How many cans would you like?"])
    with TestClient(app) as client, client.websocket_connect("/ws") as ws:
        ws.send_text(json.dumps({"type": "setup", "callSid": "CA7", "from": "+919800000007"}))
        json.loads(ws.receive_text()), json.loads(ws.receive_text())
        ws.send_text(json.dumps({"type": "dtmf", "digit": "1"}))                     # Tamil
        json.loads(ws.receive_text()), json.loads(ws.receive_text())
        say(ws, "water can venum, English la pesunga")
        text, other = reply(ws)
    assert other == [{"type": "language", "ttsLanguage": "en-IN", "transcriptionLanguage": "en-IN"}]
    assert text == "Sure. How many cans would you like?"
    system = app.state.llm.calls[-1]["messages"][0]["content"]
    assert "Call language: English" in system and "Call language: Tamil" not in system


def test_switch_language_is_only_offered_on_a_multi_language_line():
    from adapters.storage.memory import MemoryStorage
    from core.outbox import Outbox
    from core.tools import ToolRuntime
    pack = load_pack("water_can")
    names = lambda rt: [t["name"] for t in rt.definitions()]          # noqa: E731
    assert "switch_language" not in names(ToolRuntime(pack, MemoryStorage(), Outbox(), "t"))
    assert "switch_language" in names(ToolRuntime(pack, MemoryStorage(), Outbox(), "t", languages=["ta-IN", "en-IN"]))


def test_repeated_empty_speech_in_tamil_falls_back_to_english(make):
    app = make("water_can,doctor", ["water_can"], ["சரி, எத்தனை கேன்?"])
    with TestClient(app) as client, client.websocket_connect("/ws") as ws:
        ws.send_text(json.dumps({"type": "setup", "callSid": "CA8", "from": "+919800000008"}))
        json.loads(ws.receive_text()), json.loads(ws.receive_text())
        ws.send_text(json.dumps({"type": "dtmf", "digit": "1"}))
        json.loads(ws.receive_text()), json.loads(ws.receive_text())
        say(ws, "தண்ணீர் கேன் வேணும்")
        reply(ws)
        say(ws, "")
        assert reply(ws)[0] == "சாரி, சரியா கேக்கல. இன்னொரு தடவை சொல்லுங்க."
        say(ws, "")
        text, other = reply(ws)
    assert other == [{"type": "language", "ttsLanguage": "en-IN", "transcriptionLanguage": "en-IN"}]
    assert text.startswith("Sorry, I'm having trouble understanding. Let's continue in English.")


def test_the_prompt_tells_the_model_when_to_fall_back():
    system = Session("CA", "ta-IN", load_pack("water_can"), fixed_language=True).history[0]["content"]
    assert "call switch_language with en-IN" in system
