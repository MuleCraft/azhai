"""Azhai voice core: Twilio webhook + ConversationRelay WebSocket (US-1 … US-5)."""
from __future__ import annotations

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from typing import Any, Awaitable, Callable, Dict, List, Optional
from xml.sax.saxutils import quoteattr

from fastapi import FastAPI, Request, Response, WebSocket, WebSocketDisconnect

from adapters.fulfillment.callback import CallbackAdapter
from adapters.fulfillment.notify import NotifyAdapter, OwnerNotifyAdapter, parse_owner_phones
from adapters.storage.memory import MemoryStorage
from adapters.storage.postgres import PostgresStorage
from adapters.storage.sheets import SheetsStorage

from .calllog import NOT_UNDERSTOOD, SILENCE, CallLog, CallRecord
from .config import Settings, get_settings
from .languages import LANGUAGES, stt_overrides, supported, twiml_language_elements, voice_overrides
from .llm import make_llm
from .languages import switch_message
from .menu import FALLBACK_AFTER, FALLBACK_LOCALE, CallMenu, Step
from .router import ServiceRouter
from .sessions import make_session_store
from . import silence
from .outbox import FulfillmentWorker, Outbox, PostgresOutbox
from adapters.fulfillment.sheets_view import SheetsViewAdapter, SkippedViewAdapter
from adapters.fulfillment.webhook import WebhookAdapter, parse_webhook_urls
from .packs import Pack, load_pack
from .rebook import RebookWatcher, booking_details, call_context, is_status, watches
from .tools import ToolRuntime
from .turn_loop import Session, add_line, run_turn, speak_seconds
from .twilio_auth import is_valid

log = logging.getLogger("azhai")

def make_storage(settings: Settings, pack: Pack) -> Any:
    kind = settings.storage_override or pack.storage
    if kind == "memory":
        storage = MemoryStorage()
    elif kind == "sheets":
        storage = SheetsStorage(settings.google_sheet_id, settings.google_service_account)
    elif kind == "postgres":
        storage = PostgresStorage(settings.database_url)
    else:
        raise RuntimeError(f"unknown storage adapter '{kind}' (pack {pack.id})")
    if pack.shape == "slot" and not storage.supports_atomic_reserve:   # fail fast at boot, never double-book
        raise RuntimeError(f"pack {pack.id} needs atomic reserve; '{storage.name}' storage cannot provide it")
    return storage


def make_fulfillment(settings: Settings, pack: Pack, storages: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    storages = storages if storages is not None else {}

    def sheet_view() -> Any:
        """LLD §10: slot packs keep Postgres as the record and the Sheet as a view."""
        if settings.storage_override == "memory":
            return SkippedViewAdapter()
        if not settings.google_sheet_id:        # no Sheet at all (e.g. Postgres-only self-hosting): view off
            log.warning("pack %s: GOOGLE_SHEET_ID not set, so bookings are not copied to a Sheet", pack.id)
            return SkippedViewAdapter()
        if "sheets" not in storages:            # share the one serialized Sheets writer
            storages["sheets"] = SheetsStorage(settings.google_sheet_id, settings.google_service_account)
        return SheetsViewAdapter(storages["sheets"])

    def sms() -> NotifyAdapter:
        return NotifyAdapter(settings.twilio_account_sid, settings.twilio_auth_token,
                             settings.twilio_phone_number, settings.sms_enabled)

    def owner() -> OwnerNotifyAdapter:
        phones = parse_owner_phones(settings.owner_phones)
        phone = phones.get(pack.id) or phones.get("*")
        if not phone:
            log.warning("pack %s: no AZHAI_OWNER_PHONES entry, so the owner is not alerted", pack.id)
        return OwnerNotifyAdapter(sms(), phone)

    def webhook() -> WebhookAdapter:
        urls = parse_webhook_urls(settings.webhook_urls)
        url = urls.get(pack.id) or urls.get("*")
        if url:
            log.info("pack %s: requests are also POSTed to a webhook", pack.id)
        return WebhookAdapter(url, settings.webhook_token, settings.webhook_secret)

    def callback() -> CallbackAdapter:
        return CallbackAdapter(settings.twilio_account_sid, settings.twilio_auth_token, settings.twilio_phone_number,
                               settings.public_base_url, pack.id, settings.calls_enabled)

    available = {"notify": sms, "owner": owner, "sheets": sheet_view, "webhook": webhook}
    unknown = [n for n in pack.fulfillment if n not in available]
    if unknown:
        raise RuntimeError(f"pack {pack.id} binds fulfillment {unknown}, which is not available yet")
    adapters = {name: available[name]() for name in pack.fulfillment}
    if pack.rebook_on:                    # the follow-up after the shop cancels a booking (SMS, then a call)
        if pack.rebook.sms and "notify" not in adapters:
            adapters["notify"] = sms()
        if pack.rebook.call:
            adapters["callback"] = callback()
            if not settings.calls_enabled:
                log.warning("pack %s: rebook calls are only logged (set CALLS_ENABLED=1 to place them)", pack.id)
    return adapters


def _text_ask(menu: CallMenu) -> str:
    """The menu question the caller just answered, for the chosen service's history."""
    return menu.question("back" if menu.returning else None)


def pack_ids(settings: Settings) -> List[str]:
    return [p.strip() for p in settings.pack.split(",") if p.strip()]


class PackRuntime:
    """Everything one pack needs at call time: its storage, outbox, tools and fulfillment worker."""

    def __init__(self, settings: Settings, pack: Pack, storages: Dict[str, Any],
                 languages: Optional[List[str]] = None, outbox: Any = None) -> None:
        kind = settings.storage_override or pack.storage
        if kind not in storages:                         # packs bound to the same store share one instance
            storages[kind] = make_storage(settings, pack)
        self.pack, self.storage = pack, storages[kind]
        if pack.shape == "slot" and not self.storage.supports_atomic_reserve:
            raise RuntimeError(f"pack {pack.id} needs atomic reserve; '{self.storage.name}' storage cannot provide it")
        self.outbox = outbox if outbox is not None else Outbox()      # shared Postgres outbox, or one in memory
        self.tools = ToolRuntime(pack, self.storage, self.outbox, settings.tenant_id,
                                 store_english=settings.store_english, languages=languages)
        self.adapters = make_fulfillment(settings, pack, storages)
        self.view = storages.get("sheets") if "sheets" in pack.fulfillment and self.storage.name != "sheets" else None
        self.worker = FulfillmentWorker(self.outbox, self.adapters, self.storage, service_type=pack.service_type,
                                        tenant_id=settings.tenant_id)
        # Cancelled bookings: Sheet <-> record status sync for every appointment pack with a Sheet view (so a
        # booking cancelled in the Sheet frees its slot), plus the SMS/call follow-up when rebook is enabled.
        self.watcher = (RebookWatcher(pack, self.storage, self.outbox, settings.tenant_id, view=self.view)
                        if watches(pack, self.view is not None) else None)


HANGUP = "<?xml version=\"1.0\" encoding=\"UTF-8\"?><Response><Hangup/></Response>"

# Twilio's answering-machine detection (MachineDetection on calls we place): a voicemail or fax gets no
# conversation. "unknown" goes ahead: hanging up on a real person is worse than talking to a recording.
NOT_A_PERSON = ("machine_start", "machine_end_beep", "machine_end_silence", "machine_end_other", "fax")

# Said when a call is reconnected after speech recognition failed (the caller heard a short break).
RECONNECTED = {"ta": "சாரி, லைன் கொஞ்சம் கட் ஆயிடுச்சு. சொல்லுங்க.",
               "hi": "सॉरी जी, लाइन थोड़ी कट गई थी। बोलिए।",
               "en": "Sorry, the line broke up for a moment. Please go on."}


def speech_failure(text: str) -> bool:
    """A session that ended because speech recognition failed (e.g. "Deepgram connection attempt timed out")."""
    t = (text or "").lower()
    return any(w in t for w in ("deepgram", "transcription", "speech", "stt"))


def google_speech(codes: List[str]) -> Dict[str, Dict[str, str]]:
    """Speech recognition on Google for every language: the fallback when Deepgram fails on a call."""
    return {c: {"stt": "Google", "model": "telephony" if c.startswith("en") else ""} for c in codes}


def customer_number(fields: Dict[str, Any]) -> Optional[str]:
    """The customer's phone: From on an incoming call; To on a call we placed (scripts/call_me.py,
    an outbound trigger), where From is our own Twilio number. Works for the /voice form
    (From/To/Direction) and the ConversationRelay setup message (from/to/direction)."""
    direction = str(fields.get("direction") or fields.get("Direction") or "inbound")
    if direction.startswith("outbound"):
        return fields.get("to") or fields.get("To")
    return fields.get("from") or fields.get("From")


def create_app() -> FastAPI:
    settings = get_settings()
    # Our own INFO lines (call started, order captured, SMS) next to uvicorn's. No PII in them.
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO").upper(),
                        format="%(asctime)s %(levelname)s %(name)s  %(message)s", datefmt="%H:%M:%S")
    packs = [load_pack(p) for p in pack_ids(settings)]
    if not packs:
        raise RuntimeError("AZHAI_PACK names no pack")
    menu_mode = len(packs) > 1
    languages = supported([c.strip() for c in settings.menu_languages.split(",") if c.strip()]) if menu_mode else []
    llm = make_llm(settings)
    storages: Dict[str, Any] = {}
    # LLD §11: a durable outbox in Postgres whenever there is one (DATABASE_URL); memory only for local dev.
    outbox = (PostgresOutbox(settings.database_url)
              if settings.database_url and settings.storage_override != "memory" else None)
    runtimes = {p.id: PackRuntime(settings, p, storages, languages, outbox) for p in packs}
    if outbox is not None:
        outbox.storage = storages.get("postgres")    # same database: booking + outbox row in one transaction
    sessions = make_session_store(settings.redis_url, settings.session_ttl_seconds)
    # The call log (a "calls" tab next to the request tabs); in memory without a Sheet.
    if settings.google_sheet_id and settings.storage_override != "memory":
        if "sheets" not in storages:
            storages["sheets"] = SheetsStorage(settings.google_sheet_id, settings.google_service_account)
        call_log = CallLog(storages["sheets"], settings.tenant_id)
    else:
        call_log = CallLog(MemoryStorage(), settings.tenant_id)
    first = runtimes[packs[0].id]
    router = ServiceRouter(llm, packs, languages) if menu_mode else None

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        start_sessions = getattr(sessions, "start", None)
        if start_sessions:
            await start_sessions()             # fail fast if REDIS_URL is set but unreachable
        for storage in storages.values():
            start = getattr(storage, "start", None)
            if start:
                await start()
        if outbox is not None:
            await outbox.start()               # after the Postgres store: it shares its pool
        for rt in runtimes.values():
            for target in (rt.storage, rt.view):
                choose = getattr(target, "configure_choices", None)
                if choose:          # e.g. the status dropdown in the shop's Sheet (orders, and the bookings view)
                    try:
                        await choose(rt.pack.service_type, "status", rt.pack.statuses)
                    except Exception:
                        log.warning("could not set the status dropdown for %s", rt.pack.id, exc_info=True)
            rt.worker.start()
            if rt.watcher:
                rt.watcher.start()
        if settings.debug_transcripts:
            log.warning("AZHAI_DEBUG_TRANSCRIPTS=1: what callers say is written to the log. Local testing only.")
        log.info("azhai ready: packs=%s menu=%s storage=%s outbox=%s sessions=%s", [p.id for p in packs],
                 languages or "off", {p.id: runtimes[p.id].storage.name for p in packs},
                 outbox.name if outbox else "memory", sessions.name)

        yield
        await call_log.drain()                 # the last calls' rows, before the stores close
        for rt in runtimes.values():
            if rt.watcher:
                await rt.watcher.stop()
            await rt.worker.stop()

        if outbox is not None:
            await outbox.stop()
        for storage in storages.values():
            stop = getattr(storage, "stop", None)
            if stop:
                await stop()
        stop_sessions = getattr(sessions, "stop", None)
        if stop_sessions:
            await stop_sessions()

    app = FastAPI(title="Azhai", version="0.1.0", lifespan=lifespan)
    app.state.storage, app.state.outbox, app.state.worker = first.storage, first.outbox, first.worker
    app.state.runtimes = runtimes
    app.state.sessions = sessions
    app.state.call_log = call_log

    async def last_locale(caller: Optional[str]) -> Optional[str]:
        """Language of this caller's most recent request in any service (returning callers skip that question)."""
        found = await asyncio.gather(*[rt.tools.recall(caller) for rt in runtimes.values()])
        found = [f for f in found if f.get("locale")]
        return max(found, key=lambda f: str(f.get("created_at") or ""))["locale"] if found else None

    @app.get("/healthz")
    async def healthz(deep: bool = False) -> Response:
        """Liveness for the host's checks (cheap). ?deep=1 also checks Redis and Postgres right now."""
        body: Dict[str, Any] = {"ok": True, "pack": ",".join(p.id for p in packs)}
        if deep:
            checks: Dict[str, str] = {}

            async def probe(name: str, fn) -> None:
                try:
                    await asyncio.wait_for(fn(), 3)
                    checks[name] = "ok"
                except Exception as e:
                    checks[name] = f"failed: {type(e).__name__}"
            if getattr(sessions, "client", None) is not None:
                await probe("redis", sessions.client.ping)
            pools = {id(s.pool): s.pool for s in [*storages.values(), outbox] if getattr(s, "pool", None) is not None}
            for pool in pools.values():
                await probe("postgres", lambda pool=pool: pool.fetchval("SELECT 1"))
            if "sheets" in storages:
                checks["google_sheet"] = "connected" if storages["sheets"].table is not None else "not connected"
            body["checks"] = checks
            body["ok"] = all(v in ("ok", "connected") for v in checks.values())
        return Response(json.dumps(body), media_type="application/json", status_code=200 if body["ok"] else 503)

    async def rebook_booking(pack_id: Optional[str], request_id: Optional[str],
                             customer: Optional[str]) -> Optional[Dict[str, Any]]:
        """The cancelled booking a follow-up call is about, only if it really is this customer's and still
        cancelled (a URL alone never reads out anyone's booking)."""
        rt = runtimes.get(pack_id or "")
        if rt is None or not rt.pack.rebook_on or not request_id:
            return None
        try:
            booking = await rt.storage.get(request_id, tenant_id=settings.tenant_id)
        except Exception:
            log.warning("could not load the booking for a follow-up call", exc_info=True)
            return None
        if (not booking or not customer or booking.get("caller") != customer
                or (booking.get("tenant_id") or "default") != settings.tenant_id
                or not is_status(booking.get("status"), rt.pack.rebook.on_status)):
            return None
        return booking

    def rebook_locale(booking: Dict[str, Any]) -> str:
        loc = booking.get("locale") or settings.default_locale
        if languages:
            return loc if loc in languages else languages[0]
        return loc if loc in LANGUAGES else settings.default_locale

    def rebook_greeting(pack: Pack, booking: Dict[str, Any], loc: str) -> str:
        return pack.fill(pack._for_locale(pack.rebook.greeting, loc),
                         {**(booking.get("payload") or {}), "ref": booking.get("ref")}) or ""

    @app.post("/voice")
    async def voice(request: Request) -> Response:
        form = await request.form()
        params = {k: str(v) for k, v in form.items()}
        # Twilio signs the full URL; a follow-up call's has ?rebook=…&pack=…
        url = settings.public_base_url.rstrip("/") + "/voice" + (f"?{request.url.query}" if request.url.query else "")
        if not is_valid(settings, url, params, request.headers.get("X-Twilio-Signature")):
            return Response(status_code=403)
        ws_url = settings.public_base_url.rstrip("/").replace("http", "ws", 1) + "/ws"
        if params.get("AnsweredBy") in NOT_A_PERSON:
            log.info("call sid=%s answered by %s: hung up (voicemail)", params.get("CallSid"), params["AnsweredBy"])
            return Response(content=HANGUP, media_type="text/xml")
        rebook_id, rebook_pack = request.query_params.get("rebook"), request.query_params.get("pack")
        if rebook_id:
            booking = await rebook_booking(rebook_pack, rebook_id, customer_number(params))
            if booking is None:
                log.warning("follow-up call refused: booking not found, not cancelled or another number")
                return Response(content=HANGUP, media_type="text/xml")
            pack, loc = runtimes[rebook_pack].pack, rebook_locale(booking)
            codes = languages or [loc]
            relay = (f"<ConversationRelay url={quoteattr(ws_url)} welcomeGreeting={quoteattr(rebook_greeting(pack, booking, loc))} "
                     f"language={quoteattr(loc)} partialPrompts=\"true\">"
                     f"{twiml_language_elements(codes, stt_overrides(settings.stt_override), voice_overrides(settings.voice_override))}"
                     f"<Parameter name=\"rebook\" value={quoteattr(rebook_id)} />"
                     f"<Parameter name=\"pack\" value={quoteattr(rebook_pack)} />"
                     "</ConversationRelay>")
        elif menu_mode:
            # No welcomeGreeting: the bilingual menu is spoken over the WebSocket, each line in its own language.
            relay = (f"<ConversationRelay url={quoteattr(ws_url)} language={quoteattr(languages[0])} "
                     f"dtmfDetection=\"true\" partialPrompts=\"true\">"
                     f"{twiml_language_elements(languages, stt_overrides(settings.stt_override), voice_overrides(settings.voice_override))}"
                     "</ConversationRelay>")
        else:
            recalled = await first.tools.recall(customer_number(params))
            greeting = packs[0].greeting_for(settings.default_locale, recalled.get("known"))
            # The line's own language, set up like the menu's (provider, model, voice). Not Deepgram "multi":
            # it does not cover Tamil.
            line = supported([settings.default_locale])
            relay = (f"<ConversationRelay url={quoteattr(ws_url)} welcomeGreeting={quoteattr(greeting)} "
                     f"language={quoteattr(line[0])} partialPrompts=\"true\">"
                     f"{twiml_language_elements(line, stt_overrides(settings.stt_override), voice_overrides(settings.voice_override))}"
                     "</ConversationRelay>")
        twiml = (f"<?xml version=\"1.0\" encoding=\"UTF-8\"?><Response><Connect action={quoteattr(relay_ended_url)}>"
                 f"{relay}</Connect></Response>")
        return Response(content=twiml, media_type="text/xml")

    relay_ended_url = settings.public_base_url.rstrip("/") + "/relay-ended"
    relay_errors: Dict[str, str] = {}            # call sid -> the last relay error this worker saw (bounded)

    @app.post("/relay-ended")
    async def relay_ended(request: Request) -> Response:
        """Twilio asks this when a call's ConversationRelay session ends. If it ended because speech
        recognition failed (a Deepgram timeout), reconnect the same call once with Google recognition: the
        saved session continues where it was, after a short "the line broke up" line. Otherwise hang up."""
        form = await request.form()
        params = {k: str(v) for k, v in form.items()}
        url = relay_ended_url + (f"?{request.url.query}" if request.url.query else "")
        if not is_valid(settings, url, params, request.headers.get("X-Twilio-Signature")):
            return Response(status_code=403)
        sid = params.get("CallSid", "")
        why = f"{params.get('ErrorCode', '')} {params.get('ErrorMessage', '')} {relay_errors.pop(sid, '')}"
        if (params.get("SessionStatus") != "failed" or request.query_params.get("retry") == "1"
                or not speech_failure(why)):
            return Response(content=HANGUP, media_type="text/xml")
        state = (await sessions.load(sid)) if sid else None
        saved = (state or {}).get("session") or {}
        loc = saved.get("locale") or ((state or {}).get("menu") or {}).get("locale") or \
            (languages[0] if languages else settings.default_locale)
        codes = languages or supported([loc])
        if loc not in codes:
            loc = codes[0]
        ws_url = settings.public_base_url.rstrip("/").replace("http", "ws", 1) + "/ws"
        # Mid-conversation: say sorry and carry on. Still in the menu (nothing saved): the menu greets again.
        resumes = bool(saved or (state or {}).get("menu"))
        greeting = f" welcomeGreeting={quoteattr(RECONNECTED.get(loc.split('-')[0], RECONNECTED['en']))}" if resumes else ""
        keypad = " dtmfDetection=\"true\"" if menu_mode else ""
        relay = (f"<ConversationRelay url={quoteattr(ws_url)}{greeting} language={quoteattr(loc)}{keypad} "
                 f"partialPrompts=\"true\">"
                 f"{twiml_language_elements(codes, google_speech(codes), voice_overrides(settings.voice_override))}"
                 "</ConversationRelay>")
        log.warning("call sid=%s speech recognition failed (%s): reconnecting with Google", sid, why.strip()[:120])
        return Response(content=(f"<?xml version=\"1.0\" encoding=\"UTF-8\"?><Response>"
                                 f"<Connect action={quoteattr(relay_ended_url + '?retry=1')}>{relay}</Connect>"
                                 "</Response>"), media_type="text/xml")

    @app.websocket("/ws")
    async def ws(websocket: WebSocket) -> None:
        url = settings.public_base_url.rstrip("/").replace("http", "ws", 1) + "/ws"
        if not is_valid(settings, url, {}, websocket.headers.get("x-twilio-signature")):
            await websocket.close(code=1008)
            return
        await websocket.accept()
        session: Optional[Session] = None
        runtime: Optional[PackRuntime] = None
        menu: Optional[CallMenu] = None
        call: Dict[str, Any] = {}
        record: Optional[CallRecord] = None                          # one row in the call log
        turn: Optional[asyncio.Task] = None
        quiet: Dict[str, Any] = {"task": None, "misses": 0, "over": False}     # US-7 silence timer

        async def send(msg: dict) -> None:
            await websocket.send_text(json.dumps(msg, ensure_ascii=False))

        async def save() -> None:
            """US-1: the call's state lives in the session store after every step, not only in this worker."""
            if not call.get("sid"):
                return
            state = {"tenant_id": settings.tenant_id, "caller": call.get("from"),
                     "menu": menu.to_state() if menu else None,
                     "session": session.to_state() if session else None}
            try:
                await sessions.save(call["sid"], state)
            except Exception:
                log.warning("could not save the call session", exc_info=True)

        async def resume(state: Dict[str, Any]) -> bool:
            """Continue a call another worker (or this one before a restart) was handling."""
            nonlocal session, runtime, menu
            saved = state.get("session")
            if saved and saved.get("pack") in runtimes:
                runtime = runtimes[saved["pack"]]
                session = Session.from_state(saved, runtime.pack)
            if state.get("menu") and menu_mode:
                menu = CallMenu.from_state(state["menu"], packs, languages)
            if session or menu:
                log.info("call sid=%s resumed from the session store", call["sid"])
                return True
            return False

        def locale() -> str:
            return session.locale if session else (menu.locale if menu else settings.default_locale)

        def disarm(caller_spoke: bool = False) -> None:
            if quiet["task"] and not quiet["task"].done() and quiet["task"] is not asyncio.current_task():
                quiet["task"].cancel()
            quiet["task"] = None
            if caller_spoke:
                quiet["misses"] = 0

        def arm(spoken: str) -> None:
            """Start waiting for the caller once the agent's words have been said."""
            disarm()
            if settings.silence_seconds > 0 and not quiet["over"] and not (session and session.ending):
                quiet["task"] = asyncio.create_task(on_silence(speak_seconds(spoken) + settings.silence_seconds))

        async def on_silence(delay: float) -> None:
            await asyncio.sleep(delay)
            quiet["misses"] += 1
            log.info("call sid=%s silence %d", call.get("sid"), quiet["misses"])
            if quiet["misses"] > settings.silence_reprompts:
                bye = silence.text(locale(), "bye")
                quiet["over"] = True
                if session:
                    await add_line(session, bye)
                await send({"type": "text", "token": bye, "last": True})
                log.info("call sid=%s ended after silence", call.get("sid"))
                if record:
                    record.outcome = SILENCE
                await asyncio.sleep(speak_seconds(bye))
                await send({"type": "end", "handoffData": json.dumps({"reason": "silence"})})
                return
            if session:
                line = silence.reprompt(session.locale, silence.last_assistant_text(session.history))
                await add_line(session, line)
                messages = [{"type": "text", "token": line, "last": True}]
            elif menu and menu.phase == "language":
                messages = menu.opening().messages            # repeat the language choice, in each language
            elif menu:
                messages = [{"type": "text", "token": f"{silence.text(menu.locale, 'still')} {menu.question()}",
                             "last": True}]
            else:
                return
            for m in messages:
                await send(m)
            arm(" ".join(m.get("token", "") for m in messages))

        async def turn_then_listen(utterance: str) -> None:
            await run_turn(session, utterance, llm, send, runtime.tools)
            await save()
            arm(silence.last_assistant_text(session.history))

        async def settle_turn() -> None:
            """Cancel the running turn and wait until it has really stopped: a tool round in it (saving the order)
            always finishes first, so nothing else ever writes between a tool call and its result."""
            if turn and not turn.done():
                turn.cancel()
                await asyncio.gather(turn, return_exceptions=True)

        turn_gate = asyncio.Lock()

        async def start_turn(utterance: str) -> None:
            """One turn at a time: the main loop and a menu step in the background may both get here at once;
            the gate makes the second wait, then replace the first like an interruption (never two replies)."""
            async with turn_gate:
                await _start_turn(utterance)

        async def _start_turn(utterance: str) -> None:
            nonlocal turn
            await settle_turn()
            if not utterance.strip():            # Twilio heard noise but no words: ask again, no model call
                session.misunderstood += 1
                if (session.misunderstood >= FALLBACK_AFTER and session.fixed_language
                        and session.locale != FALLBACK_LOCALE and FALLBACK_LOCALE in languages):
                    # US-6: recognition keeps failing in this language -> English, the reliable fallback
                    session.set_language(FALLBACK_LOCALE)
                    await send(switch_message(FALLBACK_LOCALE))
                    line = "Sorry, I'm having trouble understanding. Let's continue in English. Could you say that again?"
                    session.misunderstood = 0
                    log.info("call sid=%s fell back to English", call.get("sid"))
                else:
                    line = silence.text(session.locale, "repeat")
                await add_line(session, line)
                await send({"type": "text", "token": line, "last": True})
                await save()
                arm(line)
                return
            session.misunderstood = 0
            turn = asyncio.create_task(turn_then_listen(utterance))

        async def apply(step: Step) -> None:
            """Speak the menu step; on a chosen service, hand the call to that pack."""
            nonlocal session, runtime
            for m in step.messages:
                await send(m)
            if step.pack:
                runtime = runtimes[step.pack.id]
                recalled = await runtime.tools.recall(call["from"])
                session = Session(call["sid"], menu.locale, step.pack, caller=call["from"], recalled=recalled,
                                  fixed_language=True)
                log.info("call sid=%s routed to %s (%s)", call["sid"], step.pack.id, menu.locale)
                if step.utterance:       # what the caller said to choose the service is its first turn
                    session.history.append({"role": "assistant", "content": _text_ask(menu)})
                    await start_turn(step.utterance)
                else:
                    greeting = step.pack.greeting_for(menu.locale, recalled.get("known"))
                    session.history.append({"role": "assistant", "content": greeting})
                    await send({"type": "text", "token": greeting, "last": True})
                    arm(greeting)
            elif step.messages and not step.end:
                arm(" ".join(m.get("token", "") for m in step.messages))
            await save()
            if step.end:
                quiet["over"] = True
                await asyncio.sleep(speak_seconds(" ".join(m.get("token", "") for m in step.messages)))
                if record:
                    record.outcome = NOT_UNDERSTOOD
                await send({"type": "end", "handoffData": json.dumps({"reason": "menu_not_understood"})})

        menu_job: Optional[asyncio.Task] = None

        def in_background(step: Callable[[], Awaitable[None]]) -> None:
            """Menu steps call the router model, read the returning caller and may pause before hanging up:
            run them off the WebSocket loop (in order), so interrupts and keys are still read meanwhile."""
            nonlocal menu_job
            before = menu_job

            async def run() -> None:
                if before:
                    await asyncio.gather(before, return_exceptions=True)
                try:
                    await step()
                except Exception:
                    log.exception("menu step failed")
            menu_job = asyncio.create_task(run())

        try:
            while True:
                msg: Dict = json.loads(await websocket.receive_text())
                kind = msg.get("type")
                if kind == "setup":
                    call = {"sid": msg.get("callSid", ""), "from": customer_number(msg)}
                    record = CallRecord(call["sid"], call["from"], str(msg.get("direction") or "inbound"))
                    log.info("call started sid=%s", call["sid"])
                    saved = await sessions.load(call["sid"]) if call["sid"] else None
                    custom = msg.get("customParameters") or {}
                    if saved and await resume(saved):
                        await save()
                        arm(silence.last_assistant_text(session.history) if session else "")
                    elif custom.get("rebook"):
                        # A follow-up call we placed after the shop cancelled a booking (core/rebook.py).
                        booking = await rebook_booking(custom.get("pack"), custom.get("rebook"), call["from"])
                        if booking is None:
                            await send({"type": "end", "handoffData": json.dumps({"reason": "rebook_not_found"})})
                            continue
                        runtime = runtimes[custom["pack"]]
                        loc = rebook_locale(booking)
                        times = await runtime.tools.suggest_times(booking)
                        session = Session(call["sid"], loc, runtime.pack, caller=call["from"], fixed_language=True,
                                          rebook=call_context(runtime.pack, booking, times))
                        session.slots = booking_details(runtime.pack, booking)
                        greeting = rebook_greeting(runtime.pack, booking, loc)
                        session.history.append({"role": "assistant", "content": greeting})
                        log.info("call sid=%s follow-up for cancelled %s", call["sid"], booking.get("ref"))
                        await save()
                        arm(greeting)
                    elif menu_mode:
                        menu = CallMenu(packs, languages, returning_locale=await last_locale(call["from"]),
                                        name=settings.assistant_name or None)
                        await apply(menu.opening())
                    else:
                        runtime = first
                        recalled = await first.tools.recall(call["from"])
                        session = Session(call["sid"], settings.default_locale, packs[0], caller=call["from"],
                                          recalled=recalled)
                        # The welcome greeting is spoken by Twilio; let the model know it already happened.
                        session.history.append({"role": "assistant", "content": packs[0].greeting_for(
                            settings.default_locale, recalled.get("known"))})
                        await save()
                        arm(session.history[-1]["content"])
                elif kind == "dtmf" and menu and session is None:
                    disarm(caller_spoke=True)
                    digit = str(msg.get("digit", ""))
                    in_background(lambda: apply(menu.on_digit(digit)))
                elif kind == "prompt" and msg.get("last") is False:
                    # partialPrompts: the caller is speaking right now. Only the silence timer cares:
                    # restart the wait from now; the words are handled when the final prompt arrives.
                    disarm(caller_spoke=True)
                    arm("")
                elif kind == "prompt" and menu and session is None:
                    disarm(caller_spoke=True)
                    if settings.debug_transcripts:
                        log.info("DEBUG heard (menu): %r", msg.get("voicePrompt", ""))
                    said = msg.get("voicePrompt", "")

                    async def menu_speech(said: str = said) -> None:
                        if session is None:              # an earlier step may already have chosen the service
                            await apply(await menu.on_speech(said, router.route))
                        else:
                            await start_turn(said)
                    in_background(menu_speech)
                elif kind == "prompt" and session:
                    disarm(caller_spoke=True)
                    log.info("call sid=%s caller spoke (%d words)", call.get("sid"),
                             len(str(msg.get("voicePrompt", "")).split()))
                    if settings.debug_transcripts:
                        log.info("DEBUG heard: %r", msg.get("voicePrompt", ""))
                    await start_turn(msg.get("voicePrompt", ""))
                elif kind == "interrupt" and session:
                    disarm(caller_spoke=True)
                    if turn and not turn.done():
                        turn.cancel()
                    session.interrupted, session.heard = True, msg.get("utteranceUntilInterrupt")
                elif kind == "error":
                    log.warning("relay error: %s", msg.get("description"))
                    if call["sid"]:
                        if len(relay_errors) > 1000:
                            relay_errors.clear()
                        relay_errors[call["sid"]] = str(msg.get("description") or "")
        except WebSocketDisconnect:
            pass
        finally:
            disarm()
            if menu_job and not menu_job.done():
                menu_job.cancel()
            try:
                await asyncio.wait_for(settle_turn(), timeout=10)     # let a save in progress finish
            except Exception:
                pass
            if session is not None and runtime is not None and session.reserved:
                await runtime.tools.release_holds(session)       # places held for an order never confirmed
                try:
                    await save()
                except Exception:
                    log.warning("could not save the session after releasing holds", exc_info=True)
            if record is not None:
                record.locale = locale()
                record.service = runtime.pack.id if runtime else None
                record.returning = bool(menu and menu.returning) or bool(session and session.recalled.get("known"))
                call_log.finish(record, refs=session.refs if session else None,
                                caller_finished=bool(session and session.ending))

    return app


app = create_app()
