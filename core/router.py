"""Service router: which service does the caller want, from what they said in their own words?

The menu asks an open question ("What service do you need?"), so the answer can be anything:
"my bike tyre is flat", "எனக்கு டாக்டர் பாக்கணும்", "2 cans please". The LLM picks one label
from a closed list; anything else falls back to keyword matching, so a slow or missing model
never strands a caller. Not limited to 9 services the way a keypad menu is.

Labels: a service id, "language:<code>" (the caller asks for another language),
"none" (not a service we offer) or "unclear".
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, List, Optional

from .languages import LANGUAGES
from .packs import Pack

log = logging.getLogger("azhai.router")

PROMPT = """You route callers of a local services phone line to the right service.

Services we offer:
{services}

Languages the call can switch to: {languages}

Read the caller's words and answer with exactly one label and nothing else:
- the service id, if they want one of the services above (even if they also give details like a quantity)
- language:<code>, if they only ask to speak another language from the list
- none, if they want something we do not offer
- unclear, if you cannot tell (a greeting, noise, a question about something else)"""


def describe(p: Pack) -> str:
    menu = p.menu
    names = sorted(set((menu.name or {}).values())) if menu else []
    parts = [p.title] + names + ([menu.description] if menu and menu.description else [])
    words = f" (callers may say: {', '.join(menu.keywords)})" if menu and menu.keywords else ""
    return f"- {p.id}: {'; '.join(parts)}{words}"


def keyword_label(utterance: str, packs: List[Pack], languages: List[str]) -> str:
    """Fallback without a model: service keywords, then language names."""
    from .menu import pick
    i = pick(utterance, [p.menu.keywords if p.menu else [p.title.lower()] for p in packs], numbers=False)
    if i is not None:
        return packs[i].id
    j = pick(utterance, [LANGUAGES[c]["words"] for c in languages], numbers=False)
    return f"language:{languages[j]}" if j is not None else "unclear"


def parse(answer: str, packs: List[Pack], languages: List[str]) -> Optional[str]:
    a = answer.strip().strip(".`'\"").lower()
    ids = {p.id.lower(): p.id for p in packs}
    if a in ids:
        return ids[a]
    if a in ("none", "unclear"):
        return a
    if a.startswith("language:") and a.split(":", 1)[1] in [c.lower() for c in languages]:
        return "language:" + next(c for c in languages if c.lower() == a.split(":", 1)[1])
    return None


class ServiceRouter:
    def __init__(self, llm: Any, packs: List[Pack], languages: List[str], timeout: float = 5.0) -> None:
        self.llm, self.packs, self.languages, self.timeout = llm, packs, languages, timeout
        self.system = PROMPT.format(services="\n".join(describe(p) for p in packs),
                                    languages=", ".join(languages) or "none")

    async def route(self, utterance: str) -> str:
        # Clear words ("water can", "doctor", "Tamil") are routed at once by keyword: no model round trip,
        # so the caller is not kept waiting. The model is asked only when the keywords cannot tell.
        quick = keyword_label(utterance, self.packs, self.languages)
        if quick != "unclear":
            log.info("routed -> %s (keywords)", quick)
            return quick

        async def ask() -> str:
            parts = []
            msgs = [{"role": "system", "content": self.system}, {"role": "user", "content": utterance}]
            async for ev in self.llm.stream_chat(msgs, None):
                if isinstance(ev, str):
                    parts.append(ev)
            return "".join(parts)
        try:
            label = parse(await asyncio.wait_for(ask(), self.timeout), self.packs, self.languages)
        except Exception:
            log.warning("router model failed; using keywords", exc_info=True)
            label = None
        if label in (None, "unclear"):           # the keywords may still recognise it
            label = keyword_label(utterance, self.packs, self.languages)
        log.info("routed -> %s", label)
        return label
