"""Call languages (US-6): how each language is spoken and recognised, and how a caller names it.

Twilio's own defaults put Tamil recognition on Google; Deepgram's "multi" auto-detection does
not cover Tamil (CLAUDE.md known quirks). So the caller picks the language at the start of
the call (keypad or voice) and the engine switches the session with a `language` message.
No voice is pinned: each provider's default voice for the language is used.
Verify each language on a real call (CLAUDE.md: biggest quality risk).
"""
from __future__ import annotations

from typing import Dict, List, Optional

LANGUAGES: Dict[str, Dict] = {
    "ta-IN": {
        "name": "Tamil",
        # Deepgram (Twilio's default Deepgram model for Tamil): Google "long" went silent on real calls and
        # missed short answers; Deepgram heard everyday spoken Tamil with English words (tested Dec 2026).
        "tts": "Google", "stt": "Deepgram", "model": "",
        "voice": "ta-IN-Chirp3-HD-Aoede",           # Google's natural (generative) Tamil voice
        "words": ["tamil", "thamizh", "tamizh", "thamil", "தமிழ்"],
        "choose": "வணக்கம்! கால் பண்ணதுக்கு நன்றி. தமிழ்ல பேச {key} அழுத்துங்க, இல்லனா 'தமிழ்'னு சொல்லுங்க.",
    },
    "en-IN": {
        "name": "English",
        # "telephony": Google's model for phone audio (Twilio's default). "long" missed short answers
        # and spelled letters on a real call.
        "tts": "Google", "stt": "Google", "model": "telephony",
        "voice": "en-IN-Chirp3-HD-Aoede",
        "words": ["english", "inglish", "ingleesh", "இங்கிலீஷ்", "ஆங்கிலம்", "अंग्रेज़ी", "इंग्लिश"],
        "choose": "Thanks for calling! For English, press {key}, or say English.",
    },
    "hi-IN": {
        "name": "Hindi",
        # Deepgram Nova-3 (Hindi since Nov 2025, built for Hinglish: Hindi with English words). Google "long"
        # dropped whole answers on a real call ("are you there?" while the caller was talking).
        "tts": "Google", "stt": "Deepgram", "model": "nova-3-general",
        "voice": "hi-IN-Chirp3-HD-Aoede",
        "words": ["hindi", "हिंदी", "हिन्दी", "ஹிந்தி"],
        "choose": "नमस्ते! हिंदी के लिए {key} दबाएँ, या हिंदी बोलें।",
    },
}


def supported(codes: List[str]) -> List[str]:
    unknown = [c for c in codes if c not in LANGUAGES]
    if unknown:
        raise RuntimeError(f"unsupported menu language(s) {unknown}; known: {sorted(LANGUAGES)}")
    return codes


def stt_overrides(raw: str) -> Dict[str, Dict[str, str]]:
    """AZHAI_STT="en-IN=Deepgram,ta-IN=Google:long": speech recognition per language, to compare providers
    on real calls. "Provider" alone uses Twilio's default model for it (Deepgram: nova-3 or nova-2)."""
    out: Dict[str, Dict[str, str]] = {}
    for part in (raw or "").split(","):
        if "=" not in part:
            continue
        code, spec = (x.strip() for x in part.split("=", 1))
        provider, _, model = spec.partition(":")
        if code in LANGUAGES and provider.strip() in ("Google", "Deepgram"):
            out[code] = {"stt": provider.strip(), "model": model.strip()}
    return out


def stt_for(code: str, overrides: Optional[Dict[str, Dict[str, str]]] = None) -> Dict[str, str]:
    o = (overrides or {}).get(code)
    if o:
        return o
    return {"stt": LANGUAGES[code]["stt"], "model": LANGUAGES[code]["model"]}


def voice_overrides(raw: str) -> Dict[str, str]:
    """AZHAI_VOICES="ta-IN=ta-IN-Chirp3-HD-Charon,en-IN=": the voice per language. Empty = the provider's default."""
    out: Dict[str, str] = {}
    for part in (raw or "").split(","):
        if "=" in part:
            code, voice = (x.strip() for x in part.split("=", 1))
            if code in LANGUAGES:
                out[code] = voice
    return out


def twiml_language_elements(codes: List[str], overrides: Optional[Dict[str, Dict[str, str]]] = None,
                            voices: Optional[Dict[str, str]] = None) -> str:
    """<Language> children so the session can switch to (and speak) each menu language."""
    from xml.sax.saxutils import quoteattr
    out = []
    for c in codes:
        stt = stt_for(c, overrides)
        model = f" speechModel={quoteattr(stt['model'])}" if stt["model"] else ""
        v = (voices or {}).get(c, LANGUAGES[c].get("voice", ""))
        voice = f" voice={quoteattr(v)}" if v else ""
        out.append(f"<Language code={quoteattr(c)} ttsProvider={quoteattr(LANGUAGES[c]['tts'])}{voice} "
                   f"transcriptionProvider={quoteattr(stt['stt'])}{model} />")
    return "".join(out)


def switch_message(code: str) -> Dict[str, str]:
    return {"type": "language", "ttsLanguage": code, "transcriptionLanguage": code}
