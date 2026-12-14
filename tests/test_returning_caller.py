"""Returning caller (same phone number): recognise them and don't ask the same details again.

Remembered details (name, address, patient) are offered back for a quick yes; quantities,
dates and times are always asked fresh. A hidden number or a failing store means a normal call.
"""
import json
import os

os.environ["AZHAI_SKIP_SIGNATURE"] = "1"
os.environ["PUBLIC_BASE_URL"] = "https://azhai.example.com"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import core.app as core_app  # noqa: E402
from adapters.storage.memory import MemoryStorage  # noqa: E402
from core.menu import CallMenu  # noqa: E402
from core.outbox import Outbox  # noqa: E402
from core.packs import load_pack  # noqa: E402
from core.tools import ToolRuntime  # noqa: E402
from core.turn_loop import Session  # noqa: E402
from tests.fakes import ScriptedLLM  # noqa: E402

LAKSHMI = "+919800000001"
WATER, DOCTOR = load_pack("water_can"), load_pack("doctor")


async def order(rt, caller, locale="ta-IN", **slots):
    s = Session("CA", locale, rt.pack, caller=caller)
    await rt.run("collect_slots", slots, s)
    return await rt.run("create_request", {"caller_confirmed": True}, s)


async def test_recall_returns_only_remembered_details_of_the_latest_order():
    rt = ToolRuntime(WATER, MemoryStorage(), Outbox(), "t1")
    await order(rt, LAKSHMI, customer_name="Lakshmi", quantity=2, address="5 Gandhi Street")
    rt.storage.rows[next(iter(rt.storage.rows))]["created_at"] = "2026-12-01T08:00:00+00:00"
    await order(rt, LAKSHMI, customer_name="Lakshmi", quantity=3, address="12 Nehru Road")
    got = await rt.recall(LAKSHMI)
    assert got["known"] == {"customer_name": "Lakshmi", "address": "12 Nehru Road"}      # no quantity
    assert got["locale"] == "ta-IN" and got["requests"] == 2 and got["ref"].startswith("WC")


@pytest.mark.parametrize("caller", [None, "", "anonymous", "+266696687x", "client:alice"])
async def test_hidden_or_odd_numbers_are_treated_as_new(caller):
    rt = ToolRuntime(WATER, MemoryStorage(), Outbox(), "t1")
    assert await rt.recall(caller) == {}


async def test_other_numbers_other_tenants_and_cancelled_orders_are_not_recalled():
    store = MemoryStorage()
    rt = ToolRuntime(WATER, store, Outbox(), "t1")
    await order(rt, LAKSHMI, customer_name="Lakshmi", quantity=2, address="5 Gandhi Street")
    assert await rt.recall("+919999999999") == {}
    assert await ToolRuntime(WATER, store, Outbox(), "other-shop").recall(LAKSHMI) == {}
    for row in store.rows.values():
        row["status"] = "Cancelled"
    assert await rt.recall(LAKSHMI) == {}


async def test_a_failing_store_never_breaks_the_call():
    class Broken(MemoryStorage):
        async def query(self, spec):
            raise ConnectionError("sheet unavailable")
    assert await ToolRuntime(WATER, Broken(), Outbox(), "t1").recall(LAKSHMI) == {}


def test_system_prompt_offers_known_details_instead_of_asking_again():
    s = Session("CA", "en-IN", WATER, caller=LAKSHMI,
                recalled={"known": {"customer_name": "Lakshmi", "address": "5 Gandhi Street"},
                          "ref": "WC1234", "created_at": "2026-12-01T08:00:00+00:00"})
    system = s.history[0]["content"]
    assert "Returning caller" in system and "WC1234, 2026-12-01" in system
    assert "- customer_name: Lakshmi" in system and "- address: 5 Gandhi Street" in system
    assert "Returning caller" not in Session("CA", "en-IN", WATER, caller=LAKSHMI).history[0]["content"]


def test_personal_greeting_needs_every_placeholder():
    assert WATER.greeting_for("en-IN", {"customer_name": "Lakshmi"}).startswith("Hello Lakshmi, welcome back!")
    assert WATER.greeting_for("en-IN", {"address": "x"}).startswith("Hello, thanks for calling")
    assert "Meena" in DOCTOR.greeting_for("ta-IN", {"patient_name": "Meena"})


def test_menu_skips_the_language_question_for_a_returning_caller():
    m = CallMenu([WATER, DOCTOR], ["ta-IN", "en-IN"], returning_locale="ta-IN")
    switch, ask = m.opening().messages
    assert switch == {"type": "language", "ttsLanguage": "ta-IN", "transcriptionLanguage": "ta-IN"}
    assert ask["token"] == "மறுபடியும் வணக்கம்! நான் அழை, ஒரு AI அசிஸ்டன்ட். வாட்டர் கேன், டாக்டர் அப்பாயின்ட்மென்ட், இதுக்கெல்லாம் நான் ஹெல்ப் பண்ணுவேன். உங்களுக்கு என்ன வேணும்?"


def test_returning_caller_prompt_asks_for_one_read_back_and_greeting_by_name():
    s = Session("CA", "ta-IN", WATER, caller=LAKSHMI, fixed_language=True,
                recalled={"known": {"customer_name": "Lakshmi"}, "ref": "WC1", "created_at": "2026-12-01"})
    system = s.history[0]["content"]
    assert "Greet them by name" in system and "single read-back" in system and "Call language: Tamil" in system


def test_unknown_language_from_history_falls_back_to_asking():
    assert CallMenu([WATER, DOCTOR], ["ta-IN", "en-IN"], returning_locale="hi-IN").phase == "language"


# ---- over Twilio's webhook and WebSocket

@pytest.fixture
def single(monkeypatch):
    monkeypatch.setenv("AZHAI_PACK", "water_can")
    monkeypatch.setenv("AZHAI_STORAGE", "memory")
    llm = ScriptedLLM(["Same address as last time, 5 Gandhi Street?"])
    monkeypatch.setattr(core_app, "make_llm", lambda settings: llm)
    app = core_app.create_app()
    app.state.llm = llm
    return app


async def seed(app, pack_id="water_can", **slots):
    rt = app.state.runtimes[pack_id].tools
    return await order(rt, LAKSHMI, **slots)


def test_twilio_greets_a_returning_caller_by_name(single):
    import asyncio
    asyncio.run(seed(single, customer_name="Lakshmi", quantity=2, address="5 Gandhi Street"))
    client = TestClient(single)
    assert 'welcomeGreeting="Hello Lakshmi, welcome back!' in client.post("/voice", data={"From": LAKSHMI}).text
    assert 'welcomeGreeting="Hello, thanks for calling' in client.post("/voice", data={"From": "+919111111111"}).text


def test_second_call_does_not_ask_again(single):
    import asyncio
    asyncio.run(seed(single, customer_name="Lakshmi", quantity=2, address="5 Gandhi Street"))
    with TestClient(single) as client, client.websocket_connect("/ws") as ws:
        ws.send_text(json.dumps({"type": "setup", "callSid": "CA2", "from": LAKSHMI}))
        ws.send_text(json.dumps({"type": "prompt", "voicePrompt": "three cans please", "last": True}))
        assert json.loads(ws.receive_text())["token"] == "Same address as last time, 5 Gandhi Street?"
    messages = single.state.llm.calls[0]["messages"]
    assert "- address: 5 Gandhi Street" in messages[0]["content"]
    assert messages[1]["content"].startswith("Hello Lakshmi, welcome back!")


def test_menu_call_from_a_known_number_starts_in_their_language(monkeypatch):
    import asyncio
    monkeypatch.setenv("AZHAI_PACK", "water_can,doctor")
    monkeypatch.setenv("AZHAI_STORAGE", "memory")
    llm = ScriptedLLM(["வணக்கம் Lakshmi! 3 கேன், 5 Gandhi Street-க்கு. சரியா?"])   # routed by keyword
    monkeypatch.setattr(core_app, "make_llm", lambda settings: llm)
    app = core_app.create_app()
    asyncio.run(seed(app, "water_can", customer_name="Lakshmi", quantity=2, address="5 Gandhi Street"))
    with TestClient(app) as client, client.websocket_connect("/ws") as ws:
        ws.send_text(json.dumps({"type": "setup", "callSid": "CA3", "from": LAKSHMI}))
        assert json.loads(ws.receive_text())["ttsLanguage"] == "ta-IN"
        assert json.loads(ws.receive_text())["token"].startswith("மறுபடியும் வணக்கம்! நான் அழை, ஒரு AI அசிஸ்டன்ட்.")
        ws.send_text(json.dumps({"type": "prompt", "voicePrompt": "3 கேன் வேணும்", "last": True}))
        assert json.loads(ws.receive_text())["token"].startswith("வணக்கம் Lakshmi!")
    system = llm.calls[0]["messages"][0]["content"]
    assert "- address: 5 Gandhi Street" in system and "Greet them by name" in system
