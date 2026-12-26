"""Call menu (US-6 + routing): one phone number, the caller picks a language, then says what they need.

  1. Language: each option is spoken in its own language ("தமிழுக்கு 1…", "For English, 2…").
     The caller presses a key or says the language; the session then switches language.
  2. Service: a greeting and an open question that names what we offer ("How can I help you today?
     We provide water can delivery and a doctor appointment."). The caller answers in their own words;
     the ServiceRouter (core/router.py) picks the service.
     - a service we offer -> the call goes to it, and what the caller said is its first turn
     - something we don't offer, or unclear -> we list our services by name and ask again
     No keypad numbers for services, so the menu is not limited to 9 services.
  3. The chosen pack's normal turn loop takes over.

After MAX_MISSES unclear answers the call ends politely. A returning caller (same number)
is not asked the language again; they can ask for another language by voice.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional

from .languages import LANGUAGES, switch_message
from .packs import Pack

MAX_MISSES = 3
FALLBACK_AFTER = 2          # US-6: after this many misunderstandings, continue in English
FALLBACK_LOCALE = "en-IN"

NUMBER_WORDS = {
    1: ["one", "onnu", "onru", "ஒன்று", "ஒண்ணு", "ஒன்னு", "एक"],
    2: ["two", "rendu", "irandu", "இரண்டு", "ரெண்டு", "दो"],
    3: ["three", "moonu", "moondru", "மூன்று", "மூணு", "तीन"],
}

# Opening: thank the caller, say plainly that this is an AI assistant, then say what we can help with
# and end on the question, so the caller knows exactly what to answer.
TEXT = {
    "en": {"hello": "Thanks for calling! I'm {name}, an AI assistant.",
           "intro": "I'm {name}, an AI assistant.",
           "back": "Welcome back! I'm {name}, an AI assistant.",
           "ask": "I can help you with {list}. What do you need today?", "and": " and ",
           "none": "Sorry, we don't offer that.", "unclear": "Sorry, I didn't catch that.",
           "offer": "We can help with {list}. Which one would you like?", "or": " or ",
           "bye": "Sorry, I could not understand. Please call again. Goodbye!"},
    # Everyday spoken Tamil with the English words people really use (வாட்டர் கேன், சர்வீஸ்), not written Tamil.
    "ta": {"hello": "கால் பண்ணதுக்கு நன்றி! நான் {name}, ஒரு AI அசிஸ்டன்ட்.",
           "intro": "நான் {name}, ஒரு AI அசிஸ்டன்ட்.",
           "back": "மறுபடியும் வணக்கம்! நான் {name}, ஒரு AI அசிஸ்டன்ட்.",
           "ask": "{list}, இதுக்கெல்லாம் நான் ஹெல்ப் பண்ணுவேன். உங்களுக்கு என்ன வேணும்?", "and": ", ",
           "none": "சாரி, அந்த சர்வீஸ் எங்ககிட்ட இல்ல.", "unclear": "சாரி, சரியா கேக்கல.",
           "offer": "எங்ககிட்ட {list} இருக்கு. உங்களுக்கு எது வேணும்?", "or": ", இல்லனா ",
           "bye": "சாரி, புரியல. அப்புறம் மறுபடியும் கால் பண்ணுங்க. நன்றி!"},
    "hi": {"hello": "कॉल करने के लिए शुक्रिया! मैं {name} हूँ, एक AI असिस्टेंट।",
           "intro": "मैं {name} हूँ, एक AI असिस्टेंट।",
           "back": "फिर से स्वागत है जी! मैं {name} हूँ, एक AI असिस्टेंट।",
           "ask": "{list}, इनमें मैं आपकी मदद कर सकती हूँ। बताइए, क्या चाहिए?", "and": " और ",
           "none": "सॉरी जी, ये सर्विस हमारे पास नहीं है।", "unclear": "सॉरी, ठीक से समझ नहीं आया।",
           "offer": "हमारे पास {list} है। आपको कौन सी चाहिए?", "or": " या ",
           "bye": "सॉरी जी, समझ नहीं आया। बाद में फिर से कॉल कर लीजिए। शुक्रिया!"},
}
# The assistant's name as each language's voice should say it (AZHAI_ASSISTANT_NAME overrides it everywhere).
NAMES = {"en": "Azhai", "ta": "அழை", "hi": "Azhai"}

Route = Callable[[str], Awaitable[str]]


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


def pick(utterance: str, options: List[List[str]], numbers: bool = True) -> Optional[int]:
    """Index of the option the caller named (else, with numbers, the number they said); None if unclear.

    Names win over numbers. A number only counts in a short answer ("rendu", "option two"),
    so "ஒன்றும் புரியவில்லை" (I understood nothing) is not "1".
    """
    u = utterance.lower().strip(" .!?,")
    scores = [sum(_has(u, w) for w in words) for words in options]
    best = max(scores, default=0)
    if best:
        return scores.index(best) if scores.count(best) == 1 else None
    words = u.split()
    if numbers and len(words) <= 3:
        for n in range(1, len(options) + 1):
            if str(n) in words or any(_has(u, w) if w.isascii() else w in words for w in NUMBER_WORDS.get(n, [])):
                return n - 1
    return None


@dataclass
class Step:
    messages: List[Dict[str, Any]] = field(default_factory=list)
    pack: Optional[Pack] = None       # set when the caller has chosen a service
    utterance: Optional[str] = None   # what they said when choosing it: the service's first turn
    end: bool = False                 # hang up after the messages


class CallMenu:
    def __init__(self, packs: List[Pack], languages: List[str], returning_locale: Optional[str] = None,
                 name: Optional[str] = None) -> None:
        self.packs, self.languages, self.assistant = packs, languages, name
        self.locale = languages[0]
        self.phase = "language" if len(languages) > 1 else "service"
        self.misses = 0
        self.returning = returning_locale in languages and len(languages) > 1
        if self.returning:
            self.locale, self.phase = returning_locale, "service"

    # -- saved with the call session (US-1)

    def to_state(self) -> Dict[str, Any]:
        return {"locale": self.locale, "phase": self.phase, "misses": self.misses, "returning": self.returning}

    @classmethod
    def from_state(cls, state: Dict[str, Any], packs: List[Pack], languages: List[str]) -> "CallMenu":
        m = cls(packs, languages)
        m.locale, m.phase = state["locale"], state["phase"]
        m.misses, m.returning = state.get("misses", 0), state.get("returning", False)
        return m

    # -- what to say

    def opening(self) -> Step:
        if self.phase == "language":
            return Step([say(LANGUAGES[c]["choose"].format(key=i), lang=c) for i, c in enumerate(self.languages, 1)])
        if self.returning:
            return self._ask([switch_message(self.locale)], "back")
        return self._ask([], "hello")       # no language step happened, so greet here

    def _ask(self, before: List[Dict[str, Any]], greeting: Optional[str] = None) -> Step:
        if len(self.packs) == 1:              # nothing to choose: go straight to the service
            return Step(before, pack=self.packs[0])
        return Step(before + [say(self.question(greeting))])

    def question(self, greeting: Optional[str] = None) -> str:
        """'Welcome back! I'm Azhai, an AI assistant. I can help you with water can delivery and a doctor
        appointment. What do you need today?'"""
        t = _text(self.locale)
        line = t["ask"].format(list=self._listed(t["and"]))
        if not greeting:
            return line
        name = self.assistant or NAMES.get(self.locale.split("-")[0], NAMES["en"])
        return f"{t[greeting].format(name=name)} {line}"

    def offer(self) -> str:
        """'We can help with water can delivery or a doctor appointment. Which one…?'"""
        t = _text(self.locale)
        return t["offer"].format(list=self._listed(t["or"]))

    def _listed(self, joiner: str) -> str:
        names = [self.name(p) for p in self.packs]
        return names[0] if len(names) == 1 else ", ".join(names[:-1]) + joiner + names[-1]

    def name(self, p: Pack) -> str:
        names = p.menu.name if p.menu else {}
        return p._for_locale(names, self.locale) if names else p.title

    # -- what the caller did

    def on_digit(self, digit: str) -> Step:
        if self.phase != "language":          # services are chosen by voice, not by number
            return self._miss("unclear")
        n = int(digit) if digit.isdigit() else 0
        return self._language(n - 1 if 1 <= n <= len(self.languages) else None)

    async def on_speech(self, utterance: str, route: Route) -> Step:
        if self.phase == "done":
            return Step()
        if not utterance.strip():             # Twilio heard noise but no words
            return self._miss("unclear")
        if self.phase == "language":
            return self._language(pick(utterance, [LANGUAGES[c]["words"] for c in self.languages]))
        label = await route(utterance)
        if label.startswith("language:") and label.split(":", 1)[1] in self.languages:
            self.locale, self.misses = label.split(":", 1)[1], 0
            return Step([switch_message(self.locale), say(self.question())])
        pack = next((p for p in self.packs if p.id == label), None)
        if pack is None:
            return self._miss("none" if label == "none" else "unclear")
        self.phase = "done"
        return Step(pack=pack, utterance=utterance)

    def _language(self, index: Optional[int]) -> Step:
        if index is None:
            return self._miss("unclear")
        self.locale, self.phase, self.misses = self.languages[index], "service", 0
        step = self._ask([switch_message(self.locale)], "intro")   # the language prompt already thanked them
        if step.pack:
            self.phase = "done"
        return step

    def _miss(self, why: str) -> Step:
        self.misses += 1
        t = _text(self.locale)
        if (self.phase == "service" and self.misses == FALLBACK_AFTER and self.locale != FALLBACK_LOCALE
                and FALLBACK_LOCALE in self.languages):
            self.locale = FALLBACK_LOCALE          # recognition may be the problem: English is the reliable fallback
            return Step([switch_message(self.locale),
                         say(f"Sorry, I'm having trouble understanding. Let's continue in English. {self.offer()}")])
        if self.misses >= MAX_MISSES:
            self.phase = "done"
            return Step([say(t["bye"])], end=True)
        if self.phase == "language":       # still bilingual: repeat the language choice
            return Step([say(t["unclear"], lang=self.locale)] + self.opening().messages)
        return Step([say(f"{t[why]} {self.offer()}")])
