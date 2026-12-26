"""US-6 + routing: one number. The caller picks Tamil or English (keypad or voice), then says what
they need in their own words; services are not numbered, so there is no limit of 9."""
import json
import os

os.environ["AZHAI_SKIP_SIGNATURE"] = "1"
os.environ["PUBLIC_BASE_URL"] = "https://azhai.example.com"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import core.app as core_app  # noqa: E402
from core.llm import EchoLLM  # noqa: E402
from core.menu import CallMenu, pick  # noqa: E402
from core.packs import load_pack  # noqa: E402
from core.router import ServiceRouter, keyword_label, parse  # noqa: E402
from tests.fakes import ScriptedLLM  # noqa: E402

PACKS = [load_pack("water_can"), load_pack("doctor")]
LANGS = ["ta-IN", "en-IN"]


def router_says(label):
    async def route(utterance):
        return label
    return route


# ---- language step (keypad or voice; two options only)

def test_opening_speaks_each_language_in_its_own_voice():
    msgs = CallMenu(PACKS, LANGS).opening().messages
    assert [m["lang"] for m in msgs] == ["ta-IN", "en-IN"]
    assert "தமிழ்" in msgs[0]["token"] and "English" in msgs[1]["token"]


def test_language_then_a_greeting_question_that_names_our_services():
    m = CallMenu(PACKS, LANGS)
    switch, ask = m.on_digit("1").messages
    assert switch == {"type": "language", "ttsLanguage": "ta-IN", "transcriptionLanguage": "ta-IN"}
    assert ask["token"] == "நான் அழை, ஒரு AI அசிஸ்டன்ட். வாட்டர் கேன், டாக்டர் அப்பாயின்ட்மென்ட், இதுக்கெல்லாம் நான் ஹெல்ப் பண்ணுவேன். உங்களுக்கு என்ன வேணும்?"
    assert not any(ch.isdigit() for ch in ask["token"])


async def test_language_by_voice():
    m = CallMenu(PACKS, LANGS)
    await m.on_speech("English please", router_says("unused"))
    assert m.locale == "en-IN" and m.phase == "service"


# ---- service step

async def test_a_service_we_offer_continues_with_what_the_caller_said():
    m = CallMenu(PACKS, LANGS)
    m.on_digit("2")
    step = await m.on_speech("I need 2 water cans to my house", router_says("water_can"))
    assert step.pack.id == "water_can" and step.utterance == "I need 2 water cans to my house"
    assert step.messages == []                  # no extra greeting: the service answers right away


async def test_a_service_we_do_not_offer_lists_ours_by_name():
    m = CallMenu(PACKS, LANGS)
    m.on_digit("2")
    step = await m.on_speech("I want a plumber", router_says("none"))
    assert step.messages[0]["token"] == ("Sorry, we don't offer that. We can help with water can delivery "
                                         "or a doctor appointment. Which one would you like?")
    assert (await m.on_speech("the doctor one", router_says("doctor"))).pack.id == "doctor"


async def test_tamil_unclear_then_english_fallback_then_polite_end():
    m = CallMenu(PACKS, LANGS)
    m.on_digit("1")
    step = await m.on_speech("ம்ம்", router_says("unclear"))
    assert step.messages[0]["token"].startswith("சாரி, சரியா கேக்கல. எங்ககிட்ட வாட்டர் கேன், இல்லனா")
    switch, line = (await m.on_speech("?", router_says("unclear"))).messages        # US-6: English fallback
    assert switch == {"type": "language", "ttsLanguage": "en-IN", "transcriptionLanguage": "en-IN"}
    assert line["token"].startswith("Sorry, I'm having trouble understanding. Let's continue in English. We can help")
    assert m.locale == "en-IN"
    step = await m.on_speech("?", router_says("unclear"))
    assert step.end and step.messages[0]["token"].startswith("Sorry, I could not understand. Please call again.")


async def test_no_english_fallback_when_english_is_not_offered():
    m = CallMenu(PACKS, ["ta-IN", "hi-IN"])
    m.on_digit("1")
    await m.on_speech("?", router_says("unclear"))
    step = await m.on_speech("?", router_says("unclear"))
    assert m.locale == "ta-IN" and step.messages[0]["type"] == "text"


async def test_keypad_numbers_are_not_used_for_services():
    m = CallMenu(PACKS, LANGS)
    m.on_digit("2")
    step = m.on_digit("1")
    assert step.pack is None and "We can help with" in step.messages[0]["token"]


async def test_caller_can_ask_for_another_language_at_the_service_question():
    m = CallMenu(PACKS, LANGS)
    m.on_digit("1")
    switch, ask = (await m.on_speech("English la pesunga", router_says("language:en-IN"))).messages
    assert switch["ttsLanguage"] == "en-IN" and ask["token"] == "I can help you with water can delivery and a doctor appointment. What do you need today?"


def test_menu_is_not_limited_to_nine_services():
    many = [PACKS[0].model_copy(update={"id": f"svc{i}"}) for i in range(12)]
    m = CallMenu(many, ["en-IN"])
    assert m.offer().count(",") == 10 and m.question().count(",") == 10


def test_one_language_or_one_service_skips_that_question():
    assert CallMenu(PACKS, ["en-IN"]).opening().messages[0]["token"] == "Thanks for calling! I'm Azhai, an AI assistant. I can help you with water can delivery and a doctor appointment. What do you need today?"
    step = CallMenu(PACKS[:1], LANGS).on_digit("2")
    assert step.pack.id == "water_can" and step.utterance is None


# ---- router

@pytest.mark.parametrize("said,label", [
    ("two cans please", "water_can"), ("Can I see a doctor?", "doctor"), ("எனக்கு டாக்டர் பாக்கணும்", "doctor"),
    ("தண்ணீர் கேன் வேணும்", "water_can"), ("english", "language:en-IN"), ("hello", "unclear"),
])
def test_keyword_fallback(said, label):
    assert keyword_label(said, PACKS, LANGS) == label


def test_model_answers_are_checked_against_a_closed_list():
    assert parse(" Doctor.", PACKS, LANGS) == "doctor"
    assert parse("language:en-in", PACKS, LANGS) == "language:en-IN"
    assert parse("none", PACKS, LANGS) == "none"
    assert parse("I think you want the doctor", PACKS, LANGS) is None
    assert parse("language:fr-FR", PACKS, LANGS) is None


async def test_router_uses_the_model_and_falls_back_to_keywords():
    model = ScriptedLLM(["doctor"])
    r = ServiceRouter(model, PACKS, LANGS)
    assert await r.route("my child has fever, need to show") == "doctor"   # no keyword: the model knows
    assert "- doctor:" in model.calls[0]["messages"][0]["content"] and model.calls[0]["tools"] == []
    assert await ServiceRouter(EchoLLM(), PACKS, LANGS).route("two cans please") == "water_can"

    class Broken:
        async def stream_chat(self, messages, tools=None):
            raise TimeoutError
            yield  # pragma: no cover
    assert await ServiceRouter(Broken(), PACKS, LANGS).route("doctor please") == "doctor"


# ---- over the WebSocket, with both packs on one number

@pytest.fixture
def app(monkeypatch):
    monkeypatch.setenv("AZHAI_PACK", "water_can,doctor")
    monkeypatch.setenv("AZHAI_STORAGE", "memory")
    llm = ScriptedLLM(["சரி, 2 கேன். ஆர்டர் எந்த பெயரில்?"])          # "கேன்" routes by keyword: no router call
    monkeypatch.setattr(core_app, "make_llm", lambda settings: llm)
    a = core_app.create_app()
    a.state.llm = llm
    return a


def test_twiml_sets_up_both_languages_and_the_keypad(app):
    xml = TestClient(app).post("/voice").text
    assert 'language="ta-IN" dtmfDetection="true"' in xml and "welcomeGreeting" not in xml
    assert ('<Language code="ta-IN" ttsProvider="Google" voice="ta-IN-Chirp3-HD-Aoede" '
            'transcriptionProvider="Deepgram" />') in xml               # Twilio's default Deepgram model
    assert ('<Language code="en-IN" ttsProvider="Google" voice="en-IN-Chirp3-HD-Aoede" '
            'transcriptionProvider="Google" speechModel="telephony" />') in xml


def test_full_call_goes_straight_into_the_service_with_the_callers_words(app):
    with TestClient(app) as client, client.websocket_connect("/ws") as ws:
        ws.send_text(json.dumps({"type": "setup", "callSid": "CA1", "from": "+919800000001"}))
        assert [json.loads(ws.receive_text())["lang"] for _ in range(2)] == ["ta-IN", "en-IN"]
        ws.send_text(json.dumps({"type": "dtmf", "digit": "1"}))
        assert json.loads(ws.receive_text())["type"] == "language"
        assert json.loads(ws.receive_text())["token"] == "நான் அழை, ஒரு AI அசிஸ்டன்ட். வாட்டர் கேன், டாக்டர் அப்பாயின்ட்மென்ட், இதுக்கெல்லாம் நான் ஹெல்ப் பண்ணுவேன். உங்களுக்கு என்ன வேணும்?"
        ws.send_text(json.dumps({"type": "prompt", "voicePrompt": "2 தண்ணீர் கேன் வேணும்", "last": True}))
        assert json.loads(ws.receive_text())["token"] == "சரி, 2 கேன். ஆர்டர் எந்த பெயரில்?"
    pack_call = app.state.llm.calls[0]
    assert "collect_slots" in pack_call["tools"] and "find_free_slots" not in pack_call["tools"]
    assert "Call language: Tamil" in pack_call["messages"][0]["content"]
    assert pack_call["messages"][-1] == {"role": "user", "content": "2 தண்ணீர் கேன் வேணும்"}


def test_unknown_menu_language_fails_at_startup(monkeypatch):
    monkeypatch.setenv("AZHAI_PACK", "water_can,doctor")
    monkeypatch.setenv("AZHAI_STORAGE", "memory")
    monkeypatch.setenv("AZHAI_MENU_LANGUAGES", "ta-IN,fr-FR")
    with pytest.raises(RuntimeError, match="unsupported menu language"):
        core_app.create_app()


def test_pick_still_reads_spoken_numbers_for_the_language_step():
    assert pick("rendu", [["tamil"], ["english"]]) == 1 and pick("rendu", [["tamil"], ["english"]], numbers=False) is None


def test_every_opening_thanks_the_caller_and_says_it_is_an_ai():
    new = CallMenu(PACKS, ["en-IN"]).opening().messages[0]["token"]
    assert new.startswith("Thanks for calling! I'm Azhai, an AI assistant.")
    back = CallMenu(PACKS, ["ta-IN", "en-IN"], returning_locale="en-IN").opening().messages[-1]["token"]
    assert back.startswith("Welcome back! I'm Azhai, an AI assistant.")
    menu = CallMenu(PACKS, ["ta-IN", "en-IN"])
    first = [m["token"] for m in menu.opening().messages]
    assert first[0].startswith("வணக்கம்! கால் பண்ணதுக்கு நன்றி.") and first[1].startswith("Thanks for calling!")
    after = menu.on_digit("1").messages[-1]["token"]
    assert after.startswith("நான் அழை, ஒரு AI அசிஸ்டன்ட்.")          # thanked already: just the introduction
    assert after.endswith("உங்களுக்கு என்ன வேணும்?")          # ends on the question


def test_assistant_name_can_be_changed():
    menu = CallMenu(PACKS, ["en-IN"], name="Lakshmi Helpline")
    assert menu.opening().messages[0]["token"].startswith("Thanks for calling! I'm Lakshmi Helpline, an AI assistant.")


def test_stt_can_be_switched_per_language_for_testing():
    from core.languages import stt_overrides, twiml_language_elements
    o = stt_overrides("en-IN=Deepgram, ta-IN=Google:long, xx-XX=Deepgram, hi-IN=Whisper")
    assert o == {"en-IN": {"stt": "Deepgram", "model": ""}, "ta-IN": {"stt": "Google", "model": "long"}}
    xml = twiml_language_elements(["ta-IN", "en-IN"], o)
    assert ('<Language code="en-IN" ttsProvider="Google" voice="en-IN-Chirp3-HD-Aoede" '
            'transcriptionProvider="Deepgram" />') in xml
    assert 'transcriptionProvider="Google" speechModel="long"' in xml
    assert 'speechModel="telephony"' in twiml_language_elements(["en-IN"])        # default without override


def test_debug_transcripts_are_off_unless_asked(monkeypatch):
    from core.config import Settings
    monkeypatch.delenv("AZHAI_DEBUG_TRANSCRIPTS", raising=False)
    assert Settings().debug_transcripts is False


def test_tamil_lines_are_everyday_spoken_tamil():
    from core.menu import TEXT
    from core.silence import TEXT as SILENCE
    spoken = " ".join(TEXT["ta"].values()) + " ".join(SILENCE["ta"].values())
    for formal in ("அழைத்ததற்கு", "ஆகியவற்றில்", "வேண்டும்", "மன்னிக்கவும்", "இருக்கிறீர்களா", "உதவியாளர்"):
        assert formal not in spoken, formal
    assert load_pack("water_can").menu.name["ta-IN"] == "வாட்டர் கேன்"


def test_the_ai_is_told_tanglish_is_normal_speech():
    from core.turn_loop import Session
    prompt = Session("CA", "ta-IN", load_pack("water_can")).history[0]["content"]
    assert "never ask them to speak \"proper\" Tamil or" in prompt and "வாட்டர் கேன்" in prompt


def test_voice_per_language_can_be_changed_or_left_to_the_provider():
    from core.languages import twiml_language_elements, voice_overrides
    v = voice_overrides("ta-IN=ta-IN-Chirp3-HD-Charon, en-IN=, xx=y")
    assert v == {"ta-IN": "ta-IN-Chirp3-HD-Charon", "en-IN": ""}
    xml = twiml_language_elements(["ta-IN", "en-IN"], None, v)
    assert 'voice="ta-IN-Chirp3-HD-Charon"' in xml and 'code="en-IN" ttsProvider="Google" transcriptionProvider' in xml


def test_the_ai_is_told_to_sound_human():
    from core.turn_loop import Session
    prompt = Session("CA", "ta-IN", load_pack("doctor")).history[0]["content"]
    assert "Sound like a friendly person at the shop" in prompt and "சாயங்காலம் அஞ்சு மணி" in prompt


def test_core_rules_name_no_service_words():
    """Adding a service must never need an edit in core: its words live in its own prompt.md."""
    from core.turn_loop import ENGINE_RULES
    for word in ("scooty", "scooter", "puncture", "பஞ்சர்", "specialist", "ஸ்கின்", "water can", "வாட்டர் கேன்",
                 "appointment", "அப்பாயின்ட்மென்ட்"):
        assert word not in ENGINE_RULES, word


def test_a_single_service_line_uses_its_own_language_not_multi(monkeypatch):
    monkeypatch.setenv("AZHAI_PACK", "water_can")
    monkeypatch.setenv("AZHAI_STORAGE", "memory")
    monkeypatch.setenv("AZHAI_DEFAULT_LOCALE", "ta-IN")
    monkeypatch.setenv("AZHAI_STT", "ta-IN=Deepgram")
    from fastapi.testclient import TestClient
    from core.app import create_app
    with TestClient(create_app()) as client:
        xml = client.post("/voice", data={"From": "+919800000001"}).text
    assert 'language="multi"' not in xml and 'language="ta-IN"' in xml
    assert '<Language code="ta-IN" ttsProvider="Google" voice="ta-IN-Chirp3-HD-Aoede" transcriptionProvider="Deepgram" />' in xml


def test_hindi_is_heard_by_deepgram_nova_3():
    from core.languages import twiml_language_elements
    xml = twiml_language_elements(["hi-IN"], {}, {})
    assert ('<Language code="hi-IN" ttsProvider="Google" voice="hi-IN-Chirp3-HD-Aoede" '
            'transcriptionProvider="Deepgram" speechModel="nova-3-general" />') in xml


def test_english_first_for_the_judges_line(monkeypatch):
    # The judging server lists English first: an English-speaking judge hears English before any Tamil.
    monkeypatch.setenv("AZHAI_PACK", "water_can,doctor")
    monkeypatch.setenv("AZHAI_STORAGE", "memory")
    monkeypatch.setenv("AZHAI_MENU_LANGUAGES", "en-IN,ta-IN,hi-IN")
    llm = ScriptedLLM(["சரி, 2 கேன். ஆர்டர் எந்த பெயரில்?"])
    monkeypatch.setattr(core_app, "make_llm", lambda settings: llm)
    app = core_app.create_app()
    xml = TestClient(app).post("/voice").text
    assert 'language="en-IN" dtmfDetection="true"' in xml
    with TestClient(app) as client, client.websocket_connect("/ws") as ws:
        ws.send_text(json.dumps({"type": "setup", "callSid": "CA9", "from": "+919800000009"}))
        first = [json.loads(ws.receive_text()) for _ in range(3)]
        assert [m["lang"] for m in first] == ["en-IN", "ta-IN", "hi-IN"]
        assert "press 1" in first[0]["token"] and "2" in first[1]["token"] and "3" in first[2]["token"]
        ws.send_text(json.dumps({"type": "prompt", "voicePrompt": "தமிழ்", "last": True}))   # a Tamil caller
        switch = json.loads(ws.receive_text())
        assert switch == {"type": "language", "ttsLanguage": "ta-IN", "transcriptionLanguage": "ta-IN"}
