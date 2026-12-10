"""US-6 + routing: one number, the caller picks Tamil or English, then a service, by keypad or voice."""
import json
import os

os.environ["AZHAI_SKIP_SIGNATURE"] = "1"
os.environ["PUBLIC_BASE_URL"] = "https://azhai.example.com"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import core.app as core_app  # noqa: E402
from core.menu import MAX_MISSES, CallMenu, pick  # noqa: E402
from core.packs import load_pack  # noqa: E402
from tests.fakes import ScriptedLLM  # noqa: E402

PACKS = [load_pack("water_can"), load_pack("doctor")]
WATER, DOCTOR = PACKS[0].menu.keywords, PACKS[1].menu.keywords


@pytest.mark.parametrize("said,expected", [
    ("two cans please", 0),            # names win over numbers
    ("Can I see a doctor?", 1),
    ("எனக்கு டாக்டர் பாக்கணும்", 1),
    ("தண்ணீர் கேன் வேணும்", 0),
    ("2", 1), ("rendu", 1), ("option two", 1), ("இரண்டு", 1), ("ஒன்னு", 0),
    ("ஒன்றும் புரியவில்லை", None),     # "I understood nothing" is not option 1
    ("someone told me to call", None),
])
def test_service_choice_by_voice(said, expected):
    assert pick(said, [WATER, DOCTOR]) == expected


def test_opening_speaks_each_language_in_its_own_voice():
    msgs = CallMenu(PACKS, ["ta-IN", "en-IN"]).opening().messages
    assert [(m["lang"], "1" in m["token"] or "2" in m["token"]) for m in msgs] == [("ta-IN", True), ("en-IN", True)]
    assert "தமிழ்" in msgs[0]["token"] and "English" in msgs[1]["token"]


def test_keypad_tamil_then_doctor():
    m = CallMenu(PACKS, ["ta-IN", "en-IN"])
    step = m.on_digit("1")
    assert step.messages[0] == {"type": "language", "ttsLanguage": "ta-IN", "transcriptionLanguage": "ta-IN"}
    assert "டாக்டர் அப்பாயின்ட்மென்ட் – 2" in step.messages[1]["token"] and "lang" not in step.messages[1]
    assert m.on_digit("2").pack.id == "doctor" and m.locale == "ta-IN"


def test_voice_english_then_water():
    m = CallMenu(PACKS, ["ta-IN", "en-IN"])
    step = m.on_speech("English please")
    assert m.locale == "en-IN" and "For water can delivery, press 1." in step.messages[1]["token"]
    assert m.on_speech("I want two cans").pack.id == "water_can"


def test_unclear_input_is_asked_again_then_the_call_ends_politely():
    m = CallMenu(PACKS, ["ta-IN", "en-IN"])
    m.on_digit("1")
    for _ in range(MAX_MISSES - 1):
        step = m.on_digit("9")
        assert not step.end and step.messages[0]["token"].startswith("மன்னிக்கவும்") and len(step.messages) == 2
    step = m.on_speech("hmm")
    assert step.end and "மீண்டும் அழைக்கவும்" in step.messages[0]["token"]


def test_one_language_or_one_service_skips_that_question():
    m = CallMenu(PACKS, ["en-IN"])
    assert "Which service" in m.opening().messages[0]["token"]
    m = CallMenu(PACKS[:1], ["ta-IN", "en-IN"])
    step = m.on_digit("2")
    assert step.pack.id == "water_can" and step.messages == [
        {"type": "language", "ttsLanguage": "en-IN", "transcriptionLanguage": "en-IN"}]


# ---- over the WebSocket, with both packs on one number

@pytest.fixture
def app(monkeypatch):
    monkeypatch.setenv("AZHAI_PACK", "water_can,doctor")
    monkeypatch.setenv("AZHAI_STORAGE", "memory")
    llm = ScriptedLLM(["சரி, எத்தனை கேன் வேண்டும்?"])
    monkeypatch.setattr(core_app, "make_llm", lambda settings: llm)
    a = core_app.create_app()
    a.state.llm = llm
    return a


def test_twiml_sets_up_both_languages_and_the_keypad(app):
    xml = TestClient(app).post("/voice").text
    assert 'language="ta-IN" dtmfDetection="true"' in xml and "welcomeGreeting" not in xml
    assert '<Language code="ta-IN" ttsProvider="Google" transcriptionProvider="Google" speechModel="long" />' in xml
    assert '<Language code="en-IN"' in xml


def test_full_call_routes_to_the_chosen_pack(app):
    with TestClient(app) as client, client.websocket_connect("/ws") as ws:
        ws.send_text(json.dumps({"type": "setup", "callSid": "CA1", "from": "+919800000001"}))
        opening = [json.loads(ws.receive_text()) for _ in range(2)]
        assert [m["lang"] for m in opening] == ["ta-IN", "en-IN"]

        ws.send_text(json.dumps({"type": "dtmf", "digit": "1"}))
        assert json.loads(ws.receive_text())["type"] == "language"
        assert "எந்த சேவை" in json.loads(ws.receive_text())["token"]

        ws.send_text(json.dumps({"type": "prompt", "voicePrompt": "தண்ணீர் கேன்", "last": True}))
        greeting = json.loads(ws.receive_text())
        assert greeting["token"].startswith("வணக்கம், அழைத்ததற்கு நன்றி")      # water_can's Tamil greeting

        ws.send_text(json.dumps({"type": "prompt", "voicePrompt": "ரெண்டு கேன்", "last": True}))
        assert json.loads(ws.receive_text())["token"] == "சரி, எத்தனை கேன் வேண்டும்?"
    sent = app.state.llm.calls[0]
    assert "collect_slots" in sent["tools"] and "find_free_slots" not in sent["tools"]
    assert sent["messages"][1] == {"role": "assistant", "content": greeting["token"]}


def test_both_packs_get_their_own_storage_binding(monkeypatch):
    monkeypatch.setenv("AZHAI_PACK", "water_can,doctor")
    monkeypatch.delenv("AZHAI_STORAGE", raising=False)
    runtimes = core_app.create_app().state.runtimes
    assert runtimes["water_can"].storage.name == "sheets" and runtimes["doctor"].storage.name == "postgres"


def test_unknown_menu_language_fails_at_startup(monkeypatch):
    monkeypatch.setenv("AZHAI_PACK", "water_can,doctor")
    monkeypatch.setenv("AZHAI_STORAGE", "memory")
    monkeypatch.setenv("AZHAI_MENU_LANGUAGES", "ta-IN,fr-FR")
    with pytest.raises(RuntimeError, match="unsupported menu language"):
        core_app.create_app()
