"""Call menu (US-6 + routing): one phone number, the caller picks a language, then a service.

  1. Language: each option is spoken in its own language ("தமிழுக்கு 1…", "For English, 2…").
     The caller presses a key or says the language. The session then switches language.
  2. Service: the packs are listed in the chosen language, from each manifest's `menu`.
     The caller presses a key or says the service ("water can", "டாக்டர்").
  3. The call is handed to that pack's normal turn loop.

Deterministic (no LLM), so it is fast and testable. Unclear input is asked again;
after MAX_MISSES the call ends politely. A step with one option is skipped.

A returning caller (same number) is not asked the language again: they are welcomed back
in the language of their last request and can press CHANGE_LANGUAGE_KEY to pick another.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from .languages import LANGUAGES, switch_message
from .packs import Pack

MAX_MISSES = 3
CHANGE_LANGUAGE_KEY = "9"

NUMBER_WORDS = {
    1: ["one", "onnu", "onru", "ஒன்று", "ஒண்ணு", "ஒன்னு", "एक"],
    2: ["two", "rendu", "irandu", "இரண்டு", "ரெண்டு", "दो"],
    3: ["three", "moonu", "moondru", "மூன்று", "மூணு", "तीन"],
    4: ["four", "naalu", "நான்கு", "நாலு", "चार"],
    5: ["five", "anju", "ஐந்து", "அஞ்சு", "पाँच"],
    6: ["six", "aaru", "ஆறு", "छह"],
}

TEXT = {
    "en": {"back": "Hello again!", "change": "To change the language, press 9.",
           "intro": "Which service do you need?", "item": "For {name}, press {key}.",
           "outro": "You can also just say it.", "again": "Sorry, I didn't catch that.",
           "bye": "Sorry, I could not understand. Please call again. Goodbye!"},
    "ta": {"back": "மீண்டும் வணக்கம்!", "change": "மொழியை மாற்ற 9 அழுத்தவும்.",
           "intro": "உங்களுக்கு எந்த சேவை வேண்டும்?", "item": "{name} – {key} அழுத்தவும்.",
           "outro": "அல்லது சேவையின் பெயரைச் சொல்லவும்.", "again": "மன்னிக்கவும், சரியாகக் கேட்கவில்லை.",
           "bye": "மன்னிக்கவும், புரியவில்லை. தயவுசெய்து மீண்டும் அழைக்கவும். நன்றி!"},
    "hi": {"back": "फिर से नमस्ते!", "change": "भाषा बदलने के लिए 9 दबाएँ।",
           "intro": "आपको कौन सी सेवा चाहिए?", "item": "{name} के लिए {key} दबाएँ।",
           "outro": "या सेवा का नाम बोलें।", "again": "माफ़ कीजिए, मैं समझ नहीं पाई।",
           "bye": "माफ़ कीजिए, समझ नहीं आया। कृपया फिर से कॉल करें। धन्यवाद!"},
}


def _text(locale: str) -> Dict[str, str]:
    return TEXT.get(locale.split("-")[0], TEXT["en"])


def say(token: str, lang: Optional[str] = None) -> Dict[str, Any]:
    msg = {"type": "text", "token": token, "last": True}
    if lang:
        msg["lang"] = lang          # speak this reply in `lang` without switching the session
    return msg


def _has(utterance: str, word: str) -> bool:
    w = word.lower()
    if w.isascii():
        return re.search(rf"\b{re.escape(w)}\b", utterance) is not None
    return w in utterance           # Tamil/Hindi: no reliable word boundaries in \b


def pick(utterance: str, options: List[List[str]]) -> Optional[int]:
    """Index of the option the caller named, else of the number they said; None if unclear.

    Names win over numbers ("two cans" is water cans, not option 2). A number only counts in a
    short answer ("rendu", "option two"), so "ஒன்றும் புரியவில்லை" (I understood nothing) is not "1".
    """
    u = utterance.lower().strip(" .!?,")
    scores = [sum(_has(u, w) for w in words) for words in options]
    best = max(scores, default=0)
    if best:
        return scores.index(best) if scores.count(best) == 1 else None
    words = u.split()
    if len(words) <= 3:
        for n in range(1, len(options) + 1):
            # ASCII words by word boundary; Tamil/Hindi number words only as a whole word.
            if str(n) in words or any(_has(u, w) if w.isascii() else w in words for w in NUMBER_WORDS.get(n, [])):
                return n - 1
    return None


@dataclass
class Step:
    messages: List[Dict[str, Any]] = field(default_factory=list)
    pack: Optional[Pack] = None       # set when the caller has chosen a service
    end: bool = False                 # hang up after the messages


class CallMenu:
    def __init__(self, packs: List[Pack], languages: List[str], returning_locale: Optional[str] = None) -> None:
        if len(packs) >= int(CHANGE_LANGUAGE_KEY):
            raise ValueError(f"the menu supports at most {int(CHANGE_LANGUAGE_KEY) - 1} services")
        self.packs, self.languages = packs, languages
        self.locale = languages[0]
        self.phase = "language" if len(languages) > 1 else "service"
        self.misses = 0
        self.returning = returning_locale in languages and len(languages) > 1
        if self.returning:
            self.locale, self.phase = returning_locale, "service"

    # -- what to say

    def opening(self) -> Step:
        if self.phase == "language":
            return Step([say(LANGUAGES[c]["choose"].format(key=i), lang=c) for i, c in enumerate(self.languages, 1)])
        if self.returning:
            return self._service_menu([switch_message(self.locale)], welcome_back=True)
        return self._service_menu([])

    def _service_menu(self, before: List[Dict[str, Any]], welcome_back: bool = False) -> Step:
        t = _text(self.locale)
        if len(self.packs) == 1:              # nothing to choose: go straight to the service
            return Step(before, pack=self.packs[0])
        items = " ".join(t["item"].format(name=self._name(p), key=i) for i, p in enumerate(self.packs, 1))
        line = f"{t['intro']} {items} {t['outro']}" if len(self.packs) > 1 else ""
        if welcome_back:
            line = f"{t['back']} {line} {t['change']}".replace("  ", " ")
        return Step(before + [say(line.strip())])

    def _name(self, p: Pack) -> str:
        names = p.menu.name if p.menu else {}
        return p._for_locale(names, self.locale) if names else p.title

    # -- what the caller did

    def on_digit(self, digit: str) -> Step:
        if digit == CHANGE_LANGUAGE_KEY and self.phase == "service" and len(self.languages) > 1:
            self.phase, self.returning, self.misses = "language", False, 0
            return self.opening()
        n = int(digit) if digit.isdigit() else 0
        return self._choose(n - 1 if 1 <= n <= self._count() else None)

    def on_speech(self, utterance: str) -> Step:
        if self.phase == "language":
            return self._choose(pick(utterance, [LANGUAGES[c]["words"] for c in self.languages]))
        return self._choose(pick(utterance, [p.menu.keywords if p.menu else [p.title.lower()] for p in self.packs]))

    def _count(self) -> int:
        return len(self.languages) if self.phase == "language" else len(self.packs)

    def _choose(self, index: Optional[int]) -> Step:
        if self.phase == "done":
            return Step()
        if index is None:
            self.misses += 1
            t = _text(self.locale)
            if self.misses >= MAX_MISSES:
                self.phase = "done"
                return Step([say(t["bye"])], end=True)
            again = self.opening()
            if self.phase == "language":       # still bilingual: apologise in each language's own words
                return Step([say(_text(c)["again"], lang=c) for c in self.languages[:1]] + again.messages)
            return Step([say(t["again"])] + again.messages)
        self.misses = 0
        if self.phase == "language":
            self.locale = self.languages[index]
            self.phase = "service"
            step = self._service_menu([switch_message(self.locale)])
        else:
            step = Step(pack=self.packs[index])
        if step.pack:
            self.phase = "done"
        return step
