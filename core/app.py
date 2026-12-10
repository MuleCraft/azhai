"""Azhai voice core: Twilio webhook + ConversationRelay WebSocket (US-1 … US-5)."""
from __future__ import annotations

import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager
from typing import Any, Dict, Optional
from xml.sax.saxutils import quoteattr

from fastapi import FastAPI, Request, Response, WebSocket, WebSocketDisconnect

from adapters.fulfillment.notify import NotifyAdapter
from adapters.storage.memory import MemoryStorage
from adapters.storage.postgres import PostgresStorage
from adapters.storage.sheets import SheetsStorage

from .config import Settings, get_settings
from .llm import make_llm
from .outbox import FulfillmentWorker, Outbox
from .packs import Pack, load_pack
from .tools import ToolRuntime
from .turn_loop import Session, run_turn
from .twilio_auth import is_valid

log = logging.getLogger("azhai")

# Twilio language code used for STT/TTS. Deepgram "multi" handles mixed-language STT;
# test Tamil/Hindi on real calls early (see CLAUDE.md known quirks).
LANG_FOR_TWIML = "multi"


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


def make_fulfillment(settings: Settings, pack: Pack) -> Dict[str, Any]:
    available = {
        "notify": lambda: NotifyAdapter(settings.twilio_account_sid, settings.twilio_auth_token,
                                        settings.twilio_phone_number, settings.sms_enabled),
    }
    unknown = [n for n in pack.fulfillment if n not in available]
    if unknown:
        raise RuntimeError(f"pack {pack.id} binds fulfillment {unknown}, which is not available yet")
    return {name: available[name]() for name in pack.fulfillment}


def create_app() -> FastAPI:
    settings = get_settings()
    # Our own INFO lines (call started, order captured, SMS) next to uvicorn's. No PII in them.
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO").upper(),
                        format="%(levelname)s:     %(name)s  %(message)s")
    pack = load_pack(settings.pack)
    llm = make_llm(settings)
    storage = make_storage(settings, pack)
    outbox = Outbox()
    runtime = ToolRuntime(pack, storage, outbox, settings.tenant_id)
    worker = FulfillmentWorker(outbox, make_fulfillment(settings, pack), storage)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        start = getattr(storage, "start", None)
        if start:
            await start()
        worker.start()
        log.info("azhai ready: pack=%s storage=%s fulfillment=%s", pack.id, storage.name, pack.fulfillment)
        yield
        await worker.stop()
        stop = getattr(storage, "stop", None)
        if stop:
            await stop()

    app = FastAPI(title="Azhai", version="0.1.0", lifespan=lifespan)
    app.state.storage, app.state.outbox, app.state.worker = storage, outbox, worker

    @app.get("/healthz")
    async def healthz() -> dict:
        return {"ok": True, "pack": pack.id}

    @app.post("/voice")
    async def voice(request: Request) -> Response:
        form = await request.form()
        params = {k: str(v) for k, v in form.items()}
        url = settings.public_base_url.rstrip("/") + "/voice"
        if not is_valid(settings, url, params, request.headers.get("X-Twilio-Signature")):
            return Response(status_code=403)
        ws_url = settings.public_base_url.rstrip("/").replace("http", "ws", 1) + "/ws"
        greeting = pack.greeting_for(settings.default_locale)
        twiml = (
            "<?xml version=\"1.0\" encoding=\"UTF-8\"?><Response><Connect>"
            f"<ConversationRelay url={quoteattr(ws_url)} welcomeGreeting={quoteattr(greeting)} "
            f"language={quoteattr(LANG_FOR_TWIML)} "
            f"transcriptionProvider={quoteattr(settings.stt_provider)} "
            f"ttsProvider={quoteattr(settings.tts_provider)} />"
            "</Connect></Response>"
        )
        return Response(content=twiml, media_type="text/xml")

    @app.websocket("/ws")
    async def ws(websocket: WebSocket) -> None:
        url = settings.public_base_url.rstrip("/").replace("http", "ws", 1) + "/ws"
        if not is_valid(settings, url, {}, websocket.headers.get("x-twilio-signature")):
            await websocket.close(code=1008)
            return
        await websocket.accept()
        session: Optional[Session] = None
        turn: Optional[asyncio.Task] = None

        async def send(msg: dict) -> None:
            await websocket.send_text(json.dumps(msg, ensure_ascii=False))

        try:
            while True:
                msg: Dict = json.loads(await websocket.receive_text())
                kind = msg.get("type")
                if kind == "setup":
                    session = Session(msg.get("callSid", ""), settings.default_locale, pack, caller=msg.get("from"))
                    # The welcome greeting is spoken by Twilio; let the model know it already happened.
                    session.history.append({"role": "assistant", "content": pack.greeting_for(settings.default_locale)})
                    log.info("call started sid=%s", session.call_sid)
                elif kind == "prompt" and session:
                    if turn and not turn.done():
                        turn.cancel()
                    turn = asyncio.create_task(run_turn(session, msg.get("voicePrompt", ""), llm, send, runtime))
                elif kind == "interrupt" and session:
                    if turn and not turn.done():
                        turn.cancel()
                    session.interrupted, session.heard = True, msg.get("utteranceUntilInterrupt")
                elif kind == "error":
                    log.warning("relay error: %s", msg.get("description"))
        except WebSocketDisconnect:
            pass
        finally:
            if turn and not turn.done():
                turn.cancel()

    return app


app = create_app()
