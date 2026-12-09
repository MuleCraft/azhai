"""Per-call turn loop: caller utterance in, streamed spoken tokens out."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Awaitable, Callable, Dict, List

from .llm import LLMClient
from .packs import Pack

Send = Callable[[dict], Awaitable[None]]


@dataclass
class Session:
    call_sid: str
    locale: str
    pack: Pack
    history: List[Dict[str, str]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.history.append({"role": "system", "content": self.pack.system_prompt})


async def run_turn(session: Session, utterance: str, llm: LLMClient, send: Send) -> None:
    """Stream one assistant reply. Safe to cancel on caller interrupt."""
    session.history.append({"role": "user", "content": utterance})
    reply: List[str] = []
    try:
        async for token in llm.stream_chat(session.history):
            reply.append(token)
            await send({"type": "text", "token": token, "last": False})
    finally:
        # Keep whatever was actually spoken so the model sees a coherent history after an interrupt.
        if reply:
            session.history.append({"role": "assistant", "content": "".join(reply).strip()})
    await send({"type": "text", "token": "", "last": True})
