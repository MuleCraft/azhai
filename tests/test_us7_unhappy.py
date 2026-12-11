"""US-7 unhappy paths: silence (reprompt, then a polite goodbye), unclear/empty speech (ask again),
off-topic (polite redirect, a prompt rule), and double-save prevention."""
import json
import os

os.environ["AZHAI_SKIP_SIGNATURE"] = "1"
os.environ["PUBLIC_BASE_URL"] = "https://azhai.example.com"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import core.app as core_app  # noqa: E402
from core.packs import load_pack  # noqa: E402
from core.silence import last_question, reprompt  # noqa: E402
from core.turn_loop import Session  # noqa: E402
from tests.fakes import ScriptedLLM  # noqa: E402

SETUP = {"type": "setup", "callSid": "CA1", "from": "+919800000001"}


@pytest.fixture
def make(monkeypatch):
    def _make(packs="water_can", *replies):
        monkeypatch.setenv("AZHAI_PACK", packs)
        monkeypatch.setenv("AZHAI_STORAGE", "memory")
        monkeypatch.setenv("AZHAI_SILENCE_SECONDS", "0.15")
        monkeypatch.setenv("AZHAI_SILENCE_REPROMPTS", "2")
        monkeypatch.setattr(core_app, "speak_seconds", lambda text: 0)
        monkeypatch.setattr("core.turn_loop.speak_seconds", lambda text: 0)
        llm = ScriptedLLM(*replies)
        monkeypatch.setattr(core_app, "make_llm", lambda settings: llm)
        app = core_app.create_app()
        app.state.llm = llm
        return app
    return _make


def recv(ws):
    return json.loads(ws.receive_text())


def test_last_question_and_reprompt_text():
    assert last_question("Two cans, noted. What name should the order be under?") == \
        "What name should the order be under?"
    assert last_question("Your order is placed.") == ""
    assert reprompt("ta-IN", "சரி. உங்கள் பெயர் என்ன?") == "நீங்கள் இன்னும் லைனில் இருக்கிறீர்களா? உங்கள் பெயர் என்ன?"


def test_silence_reprompts_twice_then_says_goodbye_and_ends(make):
    app = make("water_can")
    with TestClient(app) as client, client.websocket_connect("/ws") as ws:
        ws.send_text(json.dumps(SETUP))                     # Twilio plays the welcome greeting
        first = recv(ws)
        assert first["token"] == "Are you still there? How can I help you?"
        assert recv(ws)["token"] == first["token"]
        bye = recv(ws)
        assert bye["token"].startswith("I can't hear you, so I'll end the call now.")
        end = recv(ws)
        assert end["type"] == "end" and json.loads(end["handoffData"]) == {"reason": "silence"}


def test_speaking_resets_the_silence_count(make):
    app = make("water_can", ["Sure. How many cans would you like?"])
    with TestClient(app) as client, client.websocket_connect("/ws") as ws:
        ws.send_text(json.dumps(SETUP))
        recv(ws)                                            # 1st reprompt
        recv(ws)                                            # 2nd reprompt
        ws.send_text(json.dumps({"type": "prompt", "voicePrompt": "water cans please", "last": True}))
        tokens = ""
        while True:
            m = recv(ws)
            tokens += m.get("token", "")
            if m.get("last"):
                break
        assert tokens == "Sure. How many cans would you like?"
        assert recv(ws)["token"] == "Are you still there? How many cans would you like?"   # count starts again
        assert recv(ws)["token"].startswith("Are you still there?")
        assert recv(ws)["token"].startswith("I can't hear you")


def test_empty_speech_asks_again_without_the_model(make):
    app = make("water_can")
    with TestClient(app) as client, client.websocket_connect("/ws") as ws:
        ws.send_text(json.dumps(SETUP))
        ws.send_text(json.dumps({"type": "prompt", "voicePrompt": "  ", "last": True}))
        assert recv(ws)["token"] == "Sorry, I didn't catch that. Could you say it again?"
    assert app.state.llm.calls == []


def test_silence_at_the_language_question_repeats_it_in_both_languages(make):
    app = make("water_can,doctor")
    with TestClient(app) as client, client.websocket_connect("/ws") as ws:
        ws.send_text(json.dumps(SETUP))
        assert [recv(ws)["lang"] for _ in range(2)] == ["ta-IN", "en-IN"]           # the opening
        assert [recv(ws)["lang"] for _ in range(2)] == ["ta-IN", "en-IN"]           # repeated after silence


def test_silence_at_the_service_question_repeats_it(make):
    app = make("water_can,doctor")
    with TestClient(app) as client, client.websocket_connect("/ws") as ws:
        ws.send_text(json.dumps(SETUP))
        recv(ws), recv(ws)
        ws.send_text(json.dumps({"type": "dtmf", "digit": "2"}))
        assert recv(ws)["type"] == "language"
        question = recv(ws)["token"]
        assert recv(ws)["token"] == f"Are you still there? {question}"


def test_empty_speech_in_the_menu_lists_the_services(make):
    app = make("water_can,doctor")
    with TestClient(app) as client, client.websocket_connect("/ws") as ws:
        ws.send_text(json.dumps(SETUP))
        recv(ws), recv(ws)
        ws.send_text(json.dumps({"type": "dtmf", "digit": "2"}))
        recv(ws), recv(ws)
        ws.send_text(json.dumps({"type": "prompt", "voicePrompt": "", "last": True}))
        assert recv(ws)["token"].startswith("Sorry, I didn't catch that. We can help with water can delivery")
    assert app.state.llm.calls == []                       # no router call for empty speech


def test_unclear_and_off_topic_rules_are_in_the_prompt():
    system = Session("CA", "en-IN", load_pack("water_can")).history[0]["content"]
    assert "Never guess a name, a number" in system and "something unrelated to this service" in system


async def test_a_second_create_request_never_saves_a_duplicate():
    from adapters.storage.memory import MemoryStorage
    from core.outbox import Outbox
    from core.tools import ToolRuntime
    rt = ToolRuntime(load_pack("water_can"), MemoryStorage(), Outbox(), "t1")
    s = Session("CA", "en-IN", rt.pack, caller="+919800000001")
    await rt.run("collect_slots", {"customer_name": "Ravi", "quantity": 2, "address": "Main Road"}, s)
    assert (await rt.run("create_request", {"caller_confirmed": True}, s))["ok"]
    again = await rt.run("create_request", {"caller_confirmed": True}, s)          # model repeats itself
    assert not again["ok"] and len(rt.storage.rows) == 1 and len(rt.outbox.items) == 1
