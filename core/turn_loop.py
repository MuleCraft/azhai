"""Per-call turn loop: caller utterance in, streamed spoken tokens out (US-2), tool calls (US-3)."""
from __future__ import annotations

import asyncio
from datetime import datetime
import json
import logging
import time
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
- Speed matters on a phone line: always START your reply with the words for the caller (a short
  acknowledgement and your next question), and put any tool call after those words, in the same reply.
  Never send a tool call with nothing to say.
- Whenever the caller gives details, call collect_slots with them. Say your next question in the SAME reply;
  if the tool reports a problem you will get another turn to fix it.
- Ask for one missing detail at a time. Use what the caller already said.
- If what you heard is unclear or seems misheard, ask the caller to repeat it. Never guess a name, a number,
  a date or an address.
- For a choice, map what the caller says to the closest allowed value, including the everyday words listed for
  it ("Callers also say") and words the phone line slightly misheard. If you are not sure, name the value you
  think they meant in a short question instead of repeating the whole question.
- Never ask the caller to spell anything letter by letter: phone speech recognition cannot hear single
  letters. Take a name as you heard it, say it back once ("Kavitha, is that right?"), and if they correct
  it, use the corrected words they say.
- Never get stuck on a name: ask for it at most twice. If it is still unclear, save the closest version you
  heard and move on; the shop checks names later. Phone recognition often mishears Indian names.
- If the caller asks about something unrelated to this service, say in one short sentence that you can only
  help with this service here, then go back to your last question.
- Save details in the form the tool asks for (English letters for names and addresses), but always speak to
  the caller in their language, including when you read saved details back.
- Callers mix Tamil or Hindi with English words all the time ("booking pannanum", "address sollren",
  "time check pannunga"). That is normal speech: understand it, and never ask them to speak "proper" Tamil or
  Hindi.
- The caller's words reach you through speech recognition for the call language. In Tamil or Hindi it writes
  English words as they SOUND, in Tamil or Hindi letters, and often slightly wrong. Read every word by its sound
  before deciding you did not understand. Common ones:
  days: மண்டே/திங்கள் = Monday, ட்யூஸ்டே/செவ்வாய் = Tuesday, வெட்னஸ்டே/வெண்ணஸ்டே/புதன் = Wednesday,
  தர்ஸ்டே/வியாழன் = Thursday, ஃப்ரைடே/வெள்ளி = Friday, சாட்டர்டே/சனி = Saturday, சண்டே/ஞாயிறு = Sunday,
  டுமாரோ/நாளைக்கு = tomorrow, டுடே/இன்னைக்கு = today; मंडे/सोमवार, वेडनेसडे/बुधवार, संडे/रविवार, कल = tomorrow.
  times: மார்னிங்/காலை = morning, ஆஃப்டர்நூன்/மதியம் = afternoon, ஈவினிங்/சாயங்காலம் = evening,
  நைட்/ராத்திரி = night, "பத்து மணி"/"டென் ஓ கிளாக்" = 10:00, "நாலரை"/"ஃபோர் தர்ட்டி" = 4:30,
  "ஈவினிங் ஃபைவ்"/"சாயங்காலம் அஞ்சு" = 17:00 (a time said with evening or night is after 12 noon);
  सुबह = morning, शाम = evening, "चार बजे" = 4 o'clock.
  words: அட்ரஸ் = address, புக்கிங் = booking, டைம் = time, ஓகே = okay, கரெக்ட் = correct; this service's
  own words are in its details above.
  If you are fairly sure what they meant, confirm it in one short question ("புதன்கிழமை, சரியா?" /
  "Wednesday, right?") instead of asking them to say it all again.
- Sound like a friendly person at the shop, not a machine: short sentences, warm and respectful. In Tamil
  use the polite spoken forms (சொல்லுங்க, சரிங்க, ஓகேங்க, இருக்குங்க). Vary your acknowledgements
  (சரிங்க / ஓகே / நல்லதுங்க; जी / अच्छा / ठीक है जी / हाँ जी), and use the caller's name now and then.
- Hindi: speak everyday Hinglish, the way a shop assistant in a city talks on the phone, never textbook or
  news Hindi. Use आप and जी, short questions and English words people use: "जी, बताइए", "आपका नाम?",
  "कितने बजे आना है?", "एक मिनट, चेक करती हूँ", "ठीक है जी, बुक कर दिया". Say अपॉइंटमेंट, टाइम, बुक,
  एड्रेस, नंबर, स्पेशलिस्ट, कन्फ़र्म, फ़्री, शुक्रिया/थैंक यू, never the formal words समय (for a booking
  time), विशेषज्ञ, संख्या, उपलब्ध, पुष्टि, सेवा, धन्यवाद, कृपया. You are a woman: बोल रही हूँ, देखती हूँ.
- Say dates, times and numbers the way people say them, never in data form: "புதன்கிழமை, டிசம்பர் 16",
  "சாயங்காலம் அஞ்சு மணி", "மூணு" (not "2026-12-16", "17:00", "3"); in English "Wednesday the 16th",
  "five in the evening".
- Reply the way people talk on the phone: simple, everyday spoken Tamil or Hindi, using the English words people
  commonly use (address, booking, time, SMS, and this service's own words) instead of formal or literary words.
  In Tamil or Hindi replies, write those English words in that script (அட்ரஸ், புக்கிங்; एड्रेस, बुकिंग) so the
  voice says them naturally.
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

# Returning caller (same phone number): offer back what they told us last time instead of asking again.
RETURNING_RULES = """
Returning caller: this phone number has used the service before. From their last request ({ref}, {when}):
{known}
Greet them by name in your first reply. Do not ask for these details again: save them with collect_slots
right away, ask only for what is new this time (like the quantity or the date), and include the saved
details in your single read-back before placing the request. If the caller changes something, use the new value.
"""

# A call WE placed: the shop cancelled this customer's booking (packs with rebook enabled).
REBOOK_RULES = """
This is a call WE placed, not an incoming call. The shop had to cancel this customer's booking {ref}
(was: {was}). Your first words already told them and asked if they would like a new time.
Nearest free times (already checked, same {what}): {times}
- If they want a new time, offer two or three of these, said the normal way; for another day call
  find_free_slots. Never offer the cancelled time again.
- Their other details are already saved; only the new date and time are needed: save them with collect_slots,
  read the booking back and, after a clear yes, call create_request with caller_confirmed true.
- Only BEFORE a new booking is saved: if they do not want a new time, apologise once for the trouble, say
  goodbye and call end_call with reason caller_done.
- Once create_request has succeeded, the new booking stands and the cancellation is dealt with. A "no" after
  that (to "anything else?") only means they need nothing more: thank them, say goodbye and call end_call
  with reason caller_done. Never say the new booking is cancelled or not needed.
"""

# The caller chose the call language in the menu: stay in it (the speech voice is set for that language).
LANGUAGE_RULE = """
Call language: {name}. Always reply in {name}, even when the caller says a name, an address or a single
word from another language. Call switch_language ONLY when the caller clearly asks to speak another language
("can you speak Tamil?", "English please"). A Tamil, Hindi or English name, place or word is never such a
request. If you still cannot understand the caller after asking them to repeat twice,
call switch_language with en-IN and continue in English.
"""

APOLOGY = {"ta": "சாரி, ஒரு சின்ன பிரச்சனை. இன்னொரு தடவை சொல்லுங்க?",
           "hi": "सॉरी जी, थोड़ी गड़बड़ हो गई। एक बार फिर बोलेंगे?",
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
    # slot packs: places held for the request being taken, not yet saved: {slot_key: [storage_key, holder]}
    reserved: Dict[str, List[str]] = field(default_factory=dict)
    # the request being placed: {"fp": details fingerprint, "request_id", "ref"}. A retry of the same details
    # reuses them, so a half-finished save can never become a second order with a new reference.
    pending: Dict[str, Any] = field(default_factory=dict)
    recalled: Dict[str, Any] = field(default_factory=dict)     # ToolRuntime.recall() for a returning caller
    fixed_language: bool = False                               # chosen in the menu: reply only in it
    control: List[Dict[str, Any]] = field(default_factory=list)  # messages for Twilio from tools (language switch)
    misunderstood: int = 0                                     # US-6: unclear turns in a row (English fallback)
    rebook: Dict[str, Any] = field(default_factory=dict)       # a call we placed after the shop cancelled a booking
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)

    # ---- saved to the session store after every step (US-1: the core keeps nothing in memory only)
    SAVED = ("call_sid", "locale", "history", "caller", "slots", "refs", "ending", "end_reason",
             "interrupted", "heard", "recalled", "fixed_language", "misunderstood", "pending", "reserved", "rebook")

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
        return state

    @classmethod
    def from_state(cls, state: Dict[str, Any], pack: Pack) -> "Session":
        s = cls(state["call_sid"], state["locale"], pack)
        for k in cls.SAVED:
            if k in state:
                setattr(s, k, state[k])
        r = state.get("reserved") or {}
        s.reserved = r if isinstance(r, dict) else {k: [k, ""] for k in r}     # sessions saved before holders
        return s

    def __post_init__(self) -> None:
        slot_lines = "\n".join(f"- {s.name}{'' if s.required else ' (optional)'}: {s.prompt}"
                               + (f" [one of: {', '.join(s.values)}]" if s.values else "") + s.alias_hint()
                               for s in self.pack.slots)
        prompt = self.pack.system_prompt + "\n" + ENGINE_RULES + slot_lines
        from .packs import faq_prompt
        prompt += faq_prompt(self.pack.faq)
        sc = self.pack.schedule if self.pack.shape == "slot" else None
        if not sc and any(sl.type == "date" for sl in self.pack.slots):    # e.g. a delivery date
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
        if self.rebook:
            prompt += REBOOK_RULES.format(**self.rebook)
        known = self.recalled.get("known") or {}
        if known and not self.rebook:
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
    No low cap: a long reply (free times, a list of options) can take 20 seconds or more to say."""
    return min(60.0, 0.8 + len(text or "") * 0.065)


def repair_history(session: Session) -> None:
    """Every assistant tool call must be followed by one result per call id, or the model API rejects the
    whole history (HTTP 400) for the rest of the call. Fill in any result a cut-off turn did not write."""
    h, i = session.history, 0
    while i < len(h):
        m = h[i]
        if m.get("role") == "assistant" and m.get("tool_calls"):
            ids = [c["id"] for c in m["tool_calls"]]
            j = i + 1
            while j < len(h) and h[j].get("role") == "tool":
                j += 1
            have = {h[k].get("tool_call_id") for k in range(i + 1, j)}
            missing = [{"role": "tool", "tool_call_id": cid,
                        "content": json.dumps({"ok": False, "error": "interrupted before it finished"})}
                       for cid in ids if cid not in have]
            h[j:j] = missing
            i = j + len(missing)
        else:
            i += 1


async def add_line(session: Session, line: str) -> None:
    """Add something the engine said (a reprompt, a goodbye) to the history, under the session lock, so it can
    never land between a tool call and its result."""
    async with session.lock:
        repair_history(session)
        session.history.append({"role": "assistant", "content": line})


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


# Said at once when the model goes straight to an action without speaking, so the caller never sits in
# silence while the details are saved or the calendar is checked (a phone line feels dead after ~2 s).
ACK = {
    "en": {"default": "Okay.", "create_request": "Okay, one moment.", "find_free_slots": "Let me check."},
    "ta": {"default": "சரிங்க.", "create_request": "சரிங்க, ஒரு நிமிஷம்.", "find_free_slots": "ஒரு நிமிஷம், பாக்குறேன்."},
    "hi": {"default": "जी।", "create_request": "ठीक है जी, एक मिनट।", "find_free_slots": "एक मिनट, चेक करती हूँ।"},
}


NO_ACK = {"end_call", "switch_language"}    # a goodbye / the new language comes next instead


def ack_for(locale: str, calls: List[ToolCall]) -> str:
    texts = ACK.get((locale or "en").split("-")[0], ACK["en"])
    for name in ("create_request", "find_free_slots"):
        if any(c.name == name for c in calls):
            return texts[name]
    return texts["default"]


# Tools whose result the model does not need to talk about when all went well (it already said its next
# question in the same reply). Their success ends the turn without a second model round trip.
QUIET_TOOLS = {"collect_slots"}


def _quiet_success(session: Session, text: str, calls: List[ToolCall]) -> bool:
    """True when this round already asked the caller something and every tool succeeded quietly:
    then a second model round would only add a delay of one more round trip before the caller hears anything."""
    if not text.strip().endswith("?") or any(c.name not in QUIET_TOOLS for c in calls):
        return False
    results = [m for m in session.history[-len(calls):] if m.get("role") == "tool"]
    try:
        return len(results) == len(calls) and all(json.loads(m["content"]).get("ok") for m in results)
    except (ValueError, TypeError):
        return False


async def run_turn(session: Session, utterance: str, llm: LLMClient, send: Send,
                   runtime: Any = None, end_delay: Callable[[str], float] = speak_seconds) -> None:
    """Stream one assistant reply, running tools between rounds. Safe to cancel on caller interrupt:
    only the streaming phase is interrupted; a tool round (e.g. saving the order) always completes."""
    async with session.lock:
        repair_history(session)
        if session.interrupted:      # cut the interrupted reply down to what the caller actually heard
            session.trim_last(session.heard)
            session.interrupted, session.heard = False, None
        session.history.append({"role": "user", "content": utterance})
        tools = runtime.definitions() if runtime else None
        spoken: List[str] = []
        t0, first, rounds = time.monotonic(), None, 0
        try:
            for _ in range(MAX_TOOL_ROUNDS):
                rounds += 1
                reply: List[str] = []
                calls: List[ToolCall] = []
                try:
                    async for ev in llm.stream_chat(session.history, tools):
                        if isinstance(ev, ToolCall):
                            calls.append(ev)
                        else:
                            if first is None and ev.strip():
                                first = time.monotonic() - t0
                            reply.append(ev)
                            await send({"type": "text", "token": ev, "last": False})
                except asyncio.CancelledError:
                    # Keep whatever was actually spoken so the model sees a coherent history after an interrupt.
                    if reply:
                        session.history.append({"role": "assistant", "content": "".join(reply).strip()})
                    raise
                text = "".join(reply)
                if calls and not text.strip() and not any(c.name in NO_ACK for c in calls):
                    text = ack_for(session.locale, calls)          # speak now; the tools and next round follow
                    if first is None:
                        first = time.monotonic() - t0
                    await send({"type": "text", "token": text + " ", "last": False})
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
                if session.ending or _quiet_success(session, text, calls):
                    break
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("turn failed")
            sorry = APOLOGY.get(session.locale.split("-")[0], APOLOGY["en"])
            await send({"type": "text", "token": sorry, "last": False})
            repair_history(session)          # never leave a tool call without its result
            session.history.append({"role": "assistant", "content": sorry})
            spoken.append(sorry)
        await send({"type": "text", "token": "", "last": True})
        log.info("turn: first words after %s, done in %.1fs, %d AI round%s",
                 f"{first:.1f}s" if first is not None else "-", time.monotonic() - t0, rounds, "" if rounds == 1 else "s")
    if session.ending:
        await asyncio.sleep(end_delay("".join(spoken)))       # let the goodbye finish playing
        await send({"type": "end", "handoffData": json.dumps({"reason": session.end_reason})})
