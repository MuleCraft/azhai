"""Call languages (US-6): how each language is spoken and recognised, and how a caller names it.

Twilio's own defaults put Tamil recognition on Google; Deepgram's "multi" auto-detection does
not cover Tamil (CLAUDE.md known quirks). So the caller picks the language at the start of
the call (keypad or voice) and the engine switches the session with a `language` message.
No voice is pinned: each provider's default voice for the language is used.
Verify each language on a real call (CLAUDE.md: biggest quality risk).
"""
from __future__ import annotations

from typing import Dict, List

LANGUAGES: Dict[str, Dict] = {
    "ta-IN": {
        "name": "Tamil",
        "tts": "Google", "stt": "Google", "model": "long",
        "words": ["tamil", "thamizh", "tamizh", "thamil", "தமிழ்"],
        "choose": "வணக்கம்! அழைத்ததற்கு நன்றி. தமிழில் பேச {key} அழுத்தவும், அல்லது 'தமிழ்' என்று சொல்லவும்.",
    },
    "en-IN": {
        "name": "English",
        # "telephony": Google's model for phone audio (Twilio's default). "long" missed short answers
        # and spelled letters on a real call. Tamil and Hindi stay on "long" until tested on real calls.
        "tts": "Google", "stt": "Google", "model": "telephony",
        "words": ["english", "inglish", "ingleesh", "இங்கிலீஷ்", "ஆங்கிலம்", "अंग्रेज़ी", "इंग्लिश"],
        "choose": "Thanks for calling! For English, press {key}, or say English.",
    },
    "hi-IN": {
        "name": "Hindi",
        "tts": "Google", "stt": "Google", "model": "long",
        "words": ["hindi", "हिंदी", "हिन्दी", "ஹிந்தி"],
        "choose": "नमस्ते! हिंदी के लिए {key} दबाएँ, या हिंदी बोलें।",
    },
}


def supported(codes: List[str]) -> List[str]:
    unknown = [c for c in codes if c not in LANGUAGES]
    if unknown:
        raise RuntimeError(f"unsupported menu language(s) {unknown}; known: {sorted(LANGUAGES)}")
    return codes


def twiml_language_elements(codes: List[str]) -> str:
    """<Language> children so the session can switch to (and speak) each menu language."""
    from xml.sax.saxutils import quoteattr
    return "".join(
        f"<Language code={quoteattr(c)} ttsProvider={quoteattr(LANGUAGES[c]['tts'])} "
        f"transcriptionProvider={quoteattr(LANGUAGES[c]['stt'])} speechModel={quoteattr(LANGUAGES[c]['model'])} />"
        for c in codes)


def switch_message(code: str) -> Dict[str, str]:
    return {"type": "language", "ttsLanguage": code, "transcriptionLanguage": code}
