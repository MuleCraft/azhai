"""US-3: place a water can order through tool calls — read back, explicit confirmation, nothing saved before."""
import json
import os

os.environ["AZHAI_SKIP_SIGNATURE"] = "1"
os.environ["PUBLIC_BASE_URL"] = "https://azhai.example.com"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import core.app as core_app  # noqa: E402
from adapters.storage.memory import MemoryStorage  # noqa: E402
from core.outbox import Outbox  # noqa: E402
from core.packs import load_pack  # noqa: E402
from core.tools import ToolRuntime  # noqa: E402
from core.turn_loop import Session  # noqa: E402
from tests.fakes import ScriptedLLM  # noqa: E402

SETUP = {"type": "setup", "callSid": "CA1", "from": "+919800000001", "to": "+16292844046"}


def app_with(monkeypatch, llm):
    monkeypatch.setenv("AZHAI_STORAGE", "memory")
    monkeypatch.setattr(core_app, "make_llm", lambda settings: llm)
    return core_app.create_app()


def reply(ws, limit=100):
    text, other = "", []
    for _ in range(limit):
        m = json.loads(ws.receive_text())
        if m["type"] == "text":
            text += m["token"]
            if m["last"]:
                return text, other
        else:
            other.append(m)
    raise AssertionError("reply never finished")


def say(ws, words):
    ws.send_text(json.dumps({"type": "prompt", "voicePrompt": words, "lang": "en-IN", "last": True}))


def test_full_order_call(monkeypatch):
    llm = ScriptedLLM(
        ["Sure. ", "What name should the order be under?"],
        [("collect_slots", {"customer_name": "Lakshmi", "quantity": "2", "address": "5 Gandhi Street, near the bus stand"}),
         "Two cans for Lakshmi to 5 Gandhi Street. Shall I place the order?"],
        # (no second round: the question was already asked and the details saved fine)
        [("create_request", {"caller_confirmed": True})],
        ["Done. Your reference is on its way by SMS."],
        ["Thank you, goodbye!", ("end_call", {"reason": "completed"})],
    )
    app = app_with(monkeypatch, llm)
    monkeypatch.setattr("core.turn_loop.speak_seconds", lambda text: 0)
    with TestClient(app) as client, client.websocket_connect("/ws") as ws:
        ws.send_text(json.dumps(SETUP))
        say(ws, "I want water cans")
        assert reply(ws)[0] == "Sure. What name should the order be under?"
        assert {"collect_slots", "create_request", "check_request_status", "end_call"} <= set(llm.calls[0]["tools"])

        say(ws, "Lakshmi, two cans, 5 Gandhi Street near the bus stand")
        assert "Shall I place the order?" in reply(ws)[0]

        say(ws, "Yes")
        assert "reference" in reply(ws)[0]
        [row] = app.state.storage.rows.values()
        assert row["payload"] == {"customer_name": "Lakshmi", "quantity": 2, "address": "5 Gandhi Street, near the bus stand"}
        assert row["caller"] == "+919800000001" and row["status"] == "In progress" and row["ref"].startswith("WC")
        result = json.loads(llm.calls[3]["messages"][-1]["content"])
        assert result["reference"] == row["ref"] and result["reference_spoken"] == " ".join(row["ref"])

        say(ws, "That's all, bye")
        text, other = reply(ws)
        assert text == "Thank you, goodbye!"
        end = other[0] if other else json.loads(ws.receive_text())
        assert end["type"] == "end" and json.loads(end["handoffData"]) == {"reason": "completed"}


def test_interrupt_keeps_only_what_was_heard(monkeypatch):
    long_reply = [w + " " for w in ("We deliver every day in the morning and evening " * 6).split()]
    slow = [item for w in long_reply for item in (("sleep", 0.01), w)]
    llm = ScriptedLLM(slow, ["Yes, Sunday too."])
    app = app_with(monkeypatch, llm)
    with TestClient(app) as client, client.websocket_connect("/ws") as ws:
        ws.send_text(json.dumps(SETUP))
        say(ws, "When do you deliver?")
        assert json.loads(ws.receive_text())["last"] is False
        ws.send_text(json.dumps({"type": "interrupt", "utteranceUntilInterrupt": "We deliver every day"}))
        say(ws, "Sunday also?")
        assert reply(ws, limit=300)[0].endswith("Yes, Sunday too.")
    history = llm.calls[-1]["messages"]
    assert {"role": "assistant", "content": "We deliver every day … (caller interrupted here)"} in history
    assert history[-1] == {"role": "user", "content": "Sunday also?"}


def test_llm_failure_gives_apology_not_silence(monkeypatch):
    class Broken:
        async def stream_chat(self, messages, tools=None):
            raise RuntimeError("model down")
            yield  # pragma: no cover
    app = app_with(monkeypatch, Broken())
    with TestClient(app) as client, client.websocket_connect("/ws") as ws:
        ws.send_text(json.dumps(SETUP))
        say(ws, "hello")
        assert reply(ws)[0].startswith("Sorry, I had a problem")


# ---- the tool rules, called directly

@pytest.fixture
def runtime():
    return ToolRuntime(load_pack("water_can"), MemoryStorage(), Outbox(), "t1")


def session():
    return Session("CA1", "en-IN", load_pack("water_can"), caller="+919800000001")


async def test_nothing_saved_without_confirmation_or_details(runtime):
    s = session()
    r = await runtime.run("create_request", {"caller_confirmed": True}, s)
    assert not r["ok"] and r["missing"] == ["customer_name", "quantity", "address"]
    await runtime.run("collect_slots", {"customer_name": "Ravi", "quantity": 3, "address": "Main Road"}, s)
    r = await runtime.run("create_request", {"caller_confirmed": False}, s)
    assert not r["ok"] and runtime.storage.rows == {}
    r = await runtime.run("create_request", {"caller_confirmed": True}, s)
    assert r["ok"] and len(runtime.storage.rows) == 1 and len(runtime.outbox.items) == 1


async def test_quantity_must_be_a_positive_whole_number(runtime):
    s = session()
    for bad, problem in [("zero", "whole number"), (0, "at least 1"), (25, "at most 10")]:
        r = await runtime.run("collect_slots", {"quantity": bad}, s)
        assert not r["ok"] and problem in r["problems"][0]
    assert "quantity" not in s.slots
    r = await runtime.run("collect_slots", {"quantity": "4", "time_window": ""}, s)
    assert r["ok"] and s.slots == {"quantity": 4}


async def test_status_lookup_only_shows_the_callers_own_orders(runtime):
    mine = session()
    await runtime.run("collect_slots", {"customer_name": "A", "quantity": 1, "address": "x"}, mine)
    ref = (await runtime.run("create_request", {"caller_confirmed": True}, mine))["reference"]
    stranger = Session("CA2", "en-IN", load_pack("water_can"), caller="+919999999999")
    assert not (await runtime.run("check_request_status", {"reference": ref}, stranger))["ok"]
    r = await runtime.run("check_request_status", {"reference": " ".join(ref.lower())}, mine)
    assert r["ok"] and r["requests"][0]["reference"] == ref


def test_model_cannot_hang_up_silently_or_mid_order(monkeypatch):
    """Seen on a real run: the model saved the quantity and called end_call with no goodbye."""
    llm = ScriptedLLM(
        [("collect_slots", {"quantity": 2}), ("end_call", {"reason": "other"})],     # silent hang-up attempt
        ["Two cans. What name should the order be under?"],
        ["Okay, bye!", ("end_call", {"reason": "other"})],                           # goodbye, but mid-order
        ["What name should the order be under?"],
    )
    app = app_with(monkeypatch, llm)
    with TestClient(app) as client, client.websocket_connect("/ws") as ws:
        ws.send_text(json.dumps(SETUP))
        say(ws, "I want 2 water cans")
        text, other = reply(ws)
        assert text == "Two cans. What name should the order be under?" and other == []
        say(ws, "hmm")
        text, other = reply(ws)
        assert text.endswith("What name should the order be under?") and other == []
    results = [m for m in llm.calls[-1]["messages"] if m["role"] == "tool"]
    assert "say a short goodbye" in results[1]["content"] and "in progress" in results[2]["content"]


async def test_caller_can_still_stop_mid_order(runtime):
    s = session()
    await runtime.run("collect_slots", {"quantity": 2}, s)
    s.reply_text = "No problem, goodbye!"
    assert (await runtime.run("end_call", {"reason": "caller_done"}, s))["ok"] and s.ending


async def test_names_and_addresses_are_stored_in_english(runtime):
    s = session()
    r = await runtime.run("collect_slots", {"customer_name": "கவிதா", "quantity": 2,
                                            "address": "7, அண்ணா நகர், பார்க் எதிரில்"}, s)
    assert not r["ok"] and len(r["problems"]) == 2 and "English letters" in r["problems"][0]
    assert s.slots == {"quantity": 2}
    r = await runtime.run("collect_slots", {"customer_name": "Kavitha", "address": "7 Anna Nagar, opposite the park"}, s)
    assert r["ok"] and s.slots["customer_name"] == "Kavitha"
    assert "English letters" in next(t for t in runtime.definitions() if t["name"] == "collect_slots")["description"]


async def test_hindi_is_refused_too_and_the_setting_can_be_turned_off():
    from adapters.storage.memory import MemoryStorage
    from core.outbox import Outbox
    from core.packs import load_pack
    s = session()
    on = ToolRuntime(load_pack("water_can"), MemoryStorage(), Outbox(), "t1")
    assert not (await on.run("collect_slots", {"customer_name": "रवि"}, s))["ok"]
    off = ToolRuntime(load_pack("water_can"), MemoryStorage(), Outbox(), "t1", store_english=False)
    assert (await off.run("collect_slots", {"customer_name": "கவிதா"}, s))["ok"]


def test_a_quiet_save_with_a_question_needs_only_one_ai_round(monkeypatch):
    """The common turn: the model saves the details AND asks the next question in one reply. The caller hears
    the question right away; no second round trip to the model."""
    llm = ScriptedLLM(["Sure. What name should the order be under?"],
                      [("collect_slots", {"customer_name": "Lakshmi"}), "Thanks Lakshmi. How many cans?"],
                      ["unused"])
    app = app_with(monkeypatch, llm)
    with TestClient(app) as client, client.websocket_connect("/ws") as ws:
        ws.send_text(json.dumps(SETUP))
        say(ws, "water cans please")
        reply(ws)
        say(ws, "Lakshmi")
        assert reply(ws)[0] == "Thanks Lakshmi. How many cans?"
    assert len(llm.calls) == 2


def test_a_problem_or_no_question_still_gets_a_second_round(monkeypatch):
    llm = ScriptedLLM(["Sure. How many cans?"],
                      [("collect_slots", {"quantity": "50"}), "Okay, 50 cans?"],      # out of range: not ok
                      ["Sorry, we deliver up to 10 cans. How many would you like?"])
    app = app_with(monkeypatch, llm)
    with TestClient(app) as client, client.websocket_connect("/ws") as ws:
        ws.send_text(json.dumps(SETUP))
        say(ws, "water cans")
        reply(ws)
        say(ws, "fifty")
        assert "up to 10 cans" in reply(ws)[0]
    assert len(llm.calls) == 3


def test_an_action_without_words_is_acknowledged_at_once(monkeypatch):
    """The model goes straight to saving: the caller hears "Okay, one moment." right away instead of silence."""
    llm = ScriptedLLM(["Two cans for Lakshmi. Shall I place the order?"],
                      [("create_request", {"caller_confirmed": True})],
                      ["Done, your order is placed."])
    app = app_with(monkeypatch, llm)
    with TestClient(app) as client, client.websocket_connect("/ws") as ws:
        ws.send_text(json.dumps(SETUP))
        say(ws, "two cans for Lakshmi")
        reply(ws)
        say(ws, "yes")
        first = json.loads(ws.receive_text())
        assert first["token"] == "Okay, one moment. "


def test_acknowledgements_in_every_language():
    from core.turn_loop import ack_for
    from core.llm import ToolCall
    assert ack_for("ta-IN", [ToolCall("1", "collect_slots", {})]) == "சரிங்க."
    assert ack_for("hi-IN", [ToolCall("1", "find_free_slots", {})]) == "एक मिनट, चेक करती हूँ।"
    assert ack_for("en-IN", [ToolCall("1", "collect_slots", {}), ToolCall("2", "create_request", {})]) == "Okay, one moment."


def test_hindi_is_everyday_hinglish_not_textbook_hindi():
    from pathlib import Path
    from core import menu, silence
    from core.turn_loop import ACK, APOLOGY, ENGINE_RULES
    assert "everyday Hinglish" in ENGINE_RULES and "never the formal words" in ENGINE_RULES
    spoken = [*menu.TEXT["hi"].values(), *silence.TEXT["hi"].values(), *ACK["hi"].values(), APOLOGY["hi"]]
    for pack in ("water_can", "puncture", "doctor", "car_service"):
        lines = Path(f"packs/{pack}/manifest.yaml").read_text(encoding="utf-8").splitlines()
        spoken += [line for line in lines if "hi-IN:" in line]
    for formal in ("कृपया", "धन्यवाद", "विशेषज्ञ", "संख्या", "उपलब्ध", "समाप्त", "सहायक", "रद्द"):
        assert not [s for s in spoken if formal in s], formal
