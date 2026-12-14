"""Per-call turn loop: caller utterance in, streamed spoken tokens out (US-2), tool calls (US-3)."""
from __future__ import annotations

import asyncio
from datetime import datetime
import json
import logging
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, List, Optional

from .llm import LLMClient, ToolCall
from .packs import Pack

log = logging.getLogger("azhai.turn")
Send = Callable[[dict], Awaitable[None]]
MAX_TOOL_ROUNDS = 4

# Engine rules for every pack: how to use the tools on a phone call. Use-case wording lives in prompt.md.
ENGINE_RULES = """
How to take the request (tools):
- Whenever the caller gives details, call collect_slots with them. Say your next question in the SAME reply;
  if the tool reports a problem you will get another turn to fix it.
- Ask for one missing detail at a time. Use what the caller already said.
- If what you heard is unclear or seems misheard, ask the caller to repeat it. Never guess a name, a number,
  a date or an address.
- Never ask the caller to spell anything letter by letter: phone speech recognition cannot hear single
  letters. Take a name as you heard it, say it back once ("Kavitha, is that right?"), and if they correct
  it, use the corrected words they say.
- Never get stuck on a name: ask for it at most twice. If it is still unclear, save the closest version you
  heard and move on; the shop checks names later. Phone recognition often mishears Indian names.
- If the caller asks about something unrelated to this service, say in one short sentence that you can only
  help with this service here, then go back to your last question.
- Save details in the form the tool asks for (English letters for names and addresses), but always speak to
  the caller in their language, including when you read saved details back.
- When nothing required is missing, read all the details back in one or two sentences and ask to confirm.
  Only after a clear yes, call create_request with caller_confirmed true.
- After it succeeds, say the reference one character at a time and that an SMS confirmation is coming.
- Only when the caller says they are finished, say a short goodbye and call end_call in the same reply.
  Never end the call while you are still taking a request.
Details to collect:
"""

# Extra rules for slot packs (appointments): offer real free times, never invent them.
SLOT_RULES = """
Appointments:
- Work out the date the caller means from today's date below. Before offering times, call find_free_slots
  for that date and offer two or three of the free times, said the normal way ("quarter past ten").
- Tools take dates as YYYY-MM-DD and times as HH:MM (24-hour).
- If create_request says the time was just taken, apologise and offer the nearest free times it gives.
"""

# Extra rules for shop packs with a price list: the bill is worked out by price_order, never in your head.
CART_RULES = """
Items and the bill:
- Save the item list only with price_order (not collect_slots). Send the whole list each time it changes.
- Match what the caller says (Tamil or English) to the price list names and pack sizes; for "2 kg" of an item
  sold in 1 kg packs, send size 2 kg and the tool works out the packs. Ask for the pack size when it is unclear.
- Never add up prices yourself. Right after price_order, read the items back and say its say_total sentence
  clearly (the total bill amount in rupees). Say the total bill amount again in the final read-back before
  asking to confirm, and once more with the reference after the order is placed.
- If price_order reports below_minimum, say so and ask whether they want to add something.
"""

# Returning caller (same phone number): offer back what they told us last time instead of asking again.
RETURNING_RULES = """
Returning caller: this phone number has used the service before. From their last request ({ref}, {when}):
{known}
Greet them by name in your first reply. Do not ask for these details again: save them with collect_slots
right away, ask only for what is new this time (like the quantity or the date), and include the saved
details in your single read-back before placing the request. If the caller changes something, use the new value.
"""

# The caller chose the call language in the menu: stay in it (the speech voice is set for that language).
LANGUAGE_RULE = """
Call language: {name}. Always reply in {name}, even when the caller says a name, an address or a single
word from another language. Call switch_language ONLY when the caller clearly asks to speak another language
("can you speak Tamil?", "English please"). A Tamil, Hindi or English name, place or word is never such a
request. If you still cannot understand the caller after asking them to repeat twice,
call switch_language with en-IN and continue in English.
"""

APOLOGY = {"ta": "மன்னிக்கவும், ஒரு சிறிய பிரச்சனை. மீண்டும் சொல்ல முடியுமா?",
           "hi": "माफ़ कीजिए, कुछ गड़बड़ हो गई। क्या आप दोबारा बोल सकते हैं?",
           "en": "Sorry, I had a problem. Could you say that again?"}


@dataclass
class Session:
    call_sid: str
    locale: str
    pack: Pack
    history: List[Dict[str, Any]] = field(default_factory=list)
    caller: Optional[str] = None
    slots: Dict[str, Any] = field(default_factory=dict)       # collected + validated details
    refs: List[str] = field(default_factory=list)              # references created on this call
    ending: bool = False
    reply_text: str = ""                                       # what the current reply has said (end_call guard)
    end_reason: Optional[str] = None
    interrupted: bool = False                                  # set on interrupt; applied at the next turn
    heard: Optional[str] = None                                # what the caller heard before interrupting
    reserved: set = field(default_factory=set)                 # slot packs: reserved, not yet saved
    recalled: Dict[str, Any] = field(default_factory=dict)     # ToolRuntime.recall() for a returning caller
    fixed_language: bool = False                               # chosen in the menu: reply only in it
    control: List[Dict[str, Any]] = field(default_factory=list)  # messages for Twilio from tools (language switch)
    misunderstood: int = 0                                     # US-6: unclear turns in a row (English fallback)
    say_total: str = ""                                        # shop packs: the bill total as price_order worded it
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    # ---- saved to the session store after every step (US-1: the core keeps nothing in memory only)
    SAVED = ("call_sid", "locale", "history", "caller", "slots", "refs", "ending", "end_reason",
             "interrupted", "heard", "recalled", "fixed_language", "misunderstood", "say_total")

    def set_language(self, locale: str) -> None:
        """Switch the call language: the system prompt's language rule follows (US-6)."""
        from .languages import LANGUAGES
        old = LANGUAGE_RULE.format(name=LANGUAGES.get(self.locale, {}).get("name", self.locale))
        new = LANGUAGE_RULE.format(name=LANGUAGES.get(locale, {}).get("name", locale))
        system = self.history[0]["content"]
        self.history[0]["content"] = system.replace(old, new) if old in system else system + new
        self.locale, self.fixed_language = locale, True

    def to_state(self) -> Dict[str, Any]:
        state = {k: getattr(self, k) for k in self.SAVED}
        state["pack"] = self.pack.id
        state["reserved"] = sorted(self.reserved)
        return state

    @classmethod
    def from_state(cls, state: Dict[str, Any], pack: Pack) -> "Session":
        s = cls(state["call_sid"], state["locale"], pack)
        for k in cls.SAVED:
            if k in state:
                setattr(s, k, state[k])
        s.reserved = set(state.get("reserved") or [])
        return s

    def __post_init__(self) -> None:
        slot_lines = "\n".join(f"- {s.name}{'' if s.required else ' (optional)'}: {s.prompt}"
                               + (" [save with price_order]" if self.pack.catalogue and s.name == self.pack.cart_slot
                                  else "")
                               + (f" [one of: {', '.join(s.values)}]" if s.values else "") for s in self.pack.slots)
        prompt = self.pack.system_prompt + "\n" + ENGINE_RULES + slot_lines
        if self.pack.catalogue:      # the price list as it is now (the Sheet tab may have changed it)
            prompt += self.pack.catalogue.prompt_text() + "\n" + CART_RULES
        sc = self.pack.schedule if self.pack.shape == "slot" else None
        if not sc and any(sl.type == "date" for sl in self.pack.slots):    # e.g. a grocery delivery date
            from zoneinfo import ZoneInfo
            from .packs import DEFAULT_TIMEZONE
            now = datetime.now(ZoneInfo(DEFAULT_TIMEZONE))
            prompt += (f"Today is {now:%A, %d %B %Y}; the time now is {now:%H:%M}. "
                       "Tools take dates as YYYY-MM-DD.\n")
        if sc:
            now = sc.now()
            if sc.resource_slot:            # several calendars, e.g. one per specialist
                hours = (f"Each {sc.resource_slot} has its own hours; ask for it before the date and pass it to "
                         f"find_free_slots:\n{sc.describe_all()}\n")
            else:
                hours = f"Opening hours: {sc.describe()}. Appointments every {sc.slot_minutes} minutes.\n"
            prompt += SLOT_RULES + f"Today is {now:%A, %d %B %Y}; the time now is {now:%H:%M}.\n" + hours
        if self.fixed_language:
            from .languages import LANGUAGES
            prompt += LANGUAGE_RULE.format(name=LANGUAGES.get(self.locale, {}).get("name", self.locale))
        known = self.recalled.get("known") or {}
        if known:
            prompt += RETURNING_RULES.format(ref=self.recalled.get("ref") or "earlier",
                                             when=str(self.recalled.get("created_at") or "")[:10] or "earlier",
                                             known="\n".join(f"- {k}: {v}" for k, v in known.items()))
        self.history.append({"role": "system", "content": prompt})

    def trim_last(self, heard: Optional[str]) -> None:
        """The caller talked over the last reply: keep only what they heard (text replies only)."""
        last = self.history[-1] if self.history else None
        if not last or last["role"] != "assistant" or last.get("tool_calls"):
            return
        h = (heard or "").strip()
        last["content"] = f"{h} … (caller interrupted here)" if h else "(caller interrupted before hearing this)"


def speak_seconds(text: str) -> float:
    """Rough time for TTS to say `text`: the silence timer starts after it, and the goodbye waits for it.
    No low cap: a long reply (free times, a grocery bill) can take 20 seconds or more to say."""
    return min(60.0, 0.8 + len(text or "") * 0.065)


async def _apply_tools(session: Session, text: str, calls: List[ToolCall], runtime: Any) -> None:
    """Append the assistant's tool calls and their results together, so history stays valid."""
    session.history.append({"role": "assistant", "content": text or None, "tool_calls": [
        {"id": c.id, "type": "function", "function": {"name": c.name, "arguments": json.dumps(c.arguments)}}
        for c in calls]})
    session.reply_text = text
    for c in calls:
        result = await runtime.run(c.name, c.arguments, session)
        log.info("tool %s -> %s", c.name, "ok" if result.get("ok") else result.get("error") or result.get("problems"))
        session.history.append({"role": "tool", "tool_call_id": c.id, "content": json.dumps(result, ensure_ascii=False)})


async def run_turn(session: Session, utterance: str, llm: LLMClient, send: Send,
                   runtime: Any = None, end_delay: Callable[[str], float] = speak_seconds) -> None:
    """Stream one assistant reply, running tools between rounds. Safe to cancel on caller interrupt:
    only the streaming phase is interrupted; a tool round (e.g. saving the order) always completes."""
    async with session.lock:
        if session.interrupted:      # cut the interrupted reply down to what the caller actually heard
            session.trim_last(session.heard)
            session.interrupted, session.heard = False, None
        session.history.append({"role": "user", "content": utterance})
        tools = runtime.definitions() if runtime else None
        spoken: List[str] = []
        try:
            for _ in range(MAX_TOOL_ROUNDS):
                reply: List[str] = []
                calls: List[ToolCall] = []
                try:
                    async for ev in llm.stream_chat(session.history, tools):
                        if isinstance(ev, ToolCall):
                            calls.append(ev)
                        else:
                            reply.append(ev)
                            await send({"type": "text", "token": ev, "last": False})
                except asyncio.CancelledError:
                    # Keep whatever was actually spoken so the model sees a coherent history after an interrupt.
                    if reply:
                        session.history.append({"role": "assistant", "content": "".join(reply).strip()})
                    raise
                text = "".join(reply)
                spoken.append(text)
                if not calls:
                    if text.strip():
                        session.history.append({"role": "assistant", "content": text.strip()})
                    break
                tool_round = asyncio.ensure_future(_apply_tools(session, text, calls, runtime))
                try:
                    await asyncio.shield(tool_round)
                except asyncio.CancelledError:
                    await tool_round      # finish the round (history stays valid) before giving up the lock
                    raise
                while session.control:                 # e.g. a language switch, before the next words
                    await send(session.control.pop(0))
                if session.ending:
                    break
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("turn failed")
            sorry = APOLOGY.get(session.locale.split("-")[0], APOLOGY["en"])
            await send({"type": "text", "token": sorry, "last": False})
            last = session.history[-1]
            if last["role"] == "assistant" and last.get("tool_calls"):
                session.history.pop()        # never leave a tool call without its result
            session.history.append({"role": "assistant", "content": sorry})
            spoken.append(sorry)
        await send({"type": "text", "token": "", "last": True})
    if session.ending:
        await asyncio.sleep(end_delay("".join(spoken)))       # let the goodbye finish playing
        await send({"type": "end", "handoffData": json.dumps({"reason": session.end_reason})})
