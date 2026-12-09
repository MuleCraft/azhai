"""Azhai voice core: Twilio webhook + ConversationRelay WebSocket (US-1/US-2)."""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Dict, Optional
from xml.sax.saxutils import quoteattr

from fastapi import FastAPI, Request, Response, WebSocket, WebSocketDisconnect

from .config import get_settings
from .llm import make_llm
from .packs import load_pack
from .twilio_auth import is_valid
from .turn_loop import Session, run_turn

log = logging.getLogger("azhai")

# Twilio language code used for STT/TTS. Deepgram "multi" handles mixed-language STT;
# test Tamil/Hindi on real calls early (see CLAUDE.md known quirks).
LANG_FOR_TWIML = "multi"


def create_app() -> FastAPI:
    settings = get_settings()
    pack = load_pack(settings.pack)
    llm = make_llm(settings)
    app = FastAPI(title="Azhai", version="0.1.0")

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
            await websocket.send_text(json.dumps(msg))

        try:
            while True:
                msg: Dict = json.loads(await websocket.receive_text())
                kind = msg.get("type")
                if kind == "setup":
                    session = Session(msg.get("callSid", ""), settings.default_locale, pack)
                    log.info("call started sid=%s", session.call_sid)
                elif kind == "prompt" and session:
                    if turn and not turn.done():
                        turn.cancel()
                    turn = asyncio.create_task(run_turn(session, msg.get("voicePrompt", ""), llm, send))
                elif kind == "interrupt" and turn and not turn.done():
                    turn.cancel()
                elif kind == "error":
                    log.warning("relay error: %s", msg.get("description"))
        except WebSocketDisconnect:
            pass
        finally:
            if turn and not turn.done():
                turn.cancel()

    return app


app = create_app()
