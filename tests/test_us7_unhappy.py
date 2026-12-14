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
    assert reprompt("ta-IN", "சரி. உங்கள் பெயர் என்ன?") == "லைன்ல இருக்கீங்களா? உங்கள் பெயர் என்ன?"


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
        assert question.startswith("I'm Azhai, an AI assistant. ")
        assert recv(ws)["token"] == ("Are you still there? I can help you with water can delivery and a doctor "
                                     "appointment. What do you need today?")      # no second introduction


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


def test_partial_prompts_mean_the_caller_is_talking(make):
    """On a real call words arrive only when a sentence ends; partial prompts tell us the caller is
    speaking, so "Are you still there?" never cuts in while they talk."""
    import time
    app = make("water_can", ["Sure. How many cans would you like?"])
    with TestClient(app) as client, client.websocket_connect("/ws") as ws:
        ws.send_text(json.dumps(SETUP))
        for _ in range(4):                                  # 4 x 0.1 s > the 0.15 s silence wait
            time.sleep(0.1)
            ws.send_text(json.dumps({"type": "prompt", "voicePrompt": "water", "last": False}))
        ws.send_text(json.dumps({"type": "prompt", "voicePrompt": "water cans please", "last": True}))
        tokens = ""
        while True:
            m = recv(ws)
            tokens += m.get("token", "")
            if m.get("last"):
                break
        assert tokens == "Sure. How many cans would you like?"   # no "still there" while they talked


def test_twiml_asks_twilio_for_partial_prompts(make):
    for packs in ("water_can", "water_can,doctor"):
        app = make(packs)
        with TestClient(app) as client:
            assert 'partialPrompts="true"' in client.post("/voice", data={"From": "+919800000001"}).text


def test_long_replies_get_their_full_speaking_time():
    from core.turn_loop import speak_seconds
    assert speak_seconds("x" * 400) > 25          # was capped at 15 s: the timer started mid-sentence


def test_never_asks_to_spell():
    prompt = Session("CA", "en-IN", load_pack("doctor")).history[0]["content"]
    assert "Never ask the caller to spell anything letter by letter" in prompt


def test_names_never_loop_and_names_never_switch_the_language():
    prompt = Session("CA", "en-IN", load_pack("water_can"), fixed_language=True).history[0]["content"]
    assert "ask for it at most twice" in prompt
    assert "A Tamil, Hindi or English name, place or word is never such a\nrequest" in prompt


def test_the_ai_reads_tamil_letter_english_by_sound():
    prompt = Session("CA", "ta-IN", load_pack("doctor")).history[0]["content"]
    assert "வெட்னஸ்டே/வெண்ணஸ்டே/புதன் = Wednesday" in prompt
    assert "ஈவினிங்/சாயங்காலம் = evening" in prompt and "confirm it in one short question" in prompt
