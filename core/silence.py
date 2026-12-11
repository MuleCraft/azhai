"""US-7 unhappy paths that need no model: silence and empty speech.

Silence: after the agent has finished speaking (estimated with speak_seconds) the caller has
AZHAI_SILENCE_SECONDS to answer. If they don't, the agent asks "Are you still there?" and
repeats its last question. After AZHAI_SILENCE_REPROMPTS reprompts it says a polite goodbye
and ends the call, so a dropped or forgotten call never stays open.

Empty speech (Twilio sends a prompt with no words): ask the caller to say it again, without
calling the model.
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

TEXT = {
    "en": {"still": "Are you still there?",
           "repeat": "Sorry, I didn't catch that. Could you say it again?",
           "bye": "I can't hear you, so I'll end the call now. Please call again any time. Goodbye!"},
    "ta": {"still": "நீங்கள் இன்னும் லைனில் இருக்கிறீர்களா?",
           "repeat": "மன்னிக்கவும், சரியாகக் கேட்கவில்லை. மீண்டும் சொல்ல முடியுமா?",
           "bye": "உங்கள் குரல் கேட்கவில்லை, அதனால் அழைப்பை முடிக்கிறேன். எப்போது வேண்டுமானாலும் மீண்டும் அழைக்கவும். நன்றி!"},
    "hi": {"still": "क्या आप अभी भी लाइन पर हैं?",
           "repeat": "माफ़ कीजिए, ठीक से सुनाई नहीं दिया। क्या आप फिर से बोल सकते हैं?",
           "bye": "आपकी आवाज़ नहीं आ रही, इसलिए मैं कॉल समाप्त कर रही हूँ। कभी भी फिर से कॉल करें। धन्यवाद!"},
}


def text(locale: str, key: str) -> str:
    return TEXT.get((locale or "en").split("-")[0], TEXT["en"])[key]


def last_question(reply: Optional[str]) -> str:
    """The last question in the agent's reply ("…placed. What name should it be under?" -> the question)."""
    if not reply:
        return ""
    sentences = [s.strip() for s in re.split(r"(?<=[.?!।])\s+", reply.strip()) if s.strip()]
    questions = [s for s in sentences if s.endswith("?")]
    return questions[-1] if questions else ""


def last_assistant_text(history: List[Dict[str, Any]]) -> str:
    for m in reversed(history):
        if m.get("role") == "assistant" and isinstance(m.get("content"), str) and m["content"].strip():
            return m["content"]
    return ""


def reprompt(locale: str, reply: Optional[str]) -> str:
    q = last_question(reply)
    return f"{text(locale, 'still')} {q}".strip()
