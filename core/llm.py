"""BYO LLM client behind one tiny interface.

Any OpenAI-compatible endpoint works (OpenAI, Ollama, vLLM, gateways). With no
endpoint configured, EchoLLM keeps the whole call path runnable offline.
Tool calling arrives with US-3.
"""
from __future__ import annotations

import json
from typing import AsyncIterator, Dict, List, Protocol

import httpx

from .config import Settings

Message = Dict[str, str]


class LLMClient(Protocol):
    def stream_chat(self, messages: List[Message]) -> AsyncIterator[str]: ...


class EchoLLM:
    """Offline stand-in. Echoes the caller so the voice path can be tested end to end."""

    async def stream_chat(self, messages: List[Message]) -> AsyncIterator[str]:
        last = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
        for word in f"You said: {last}".split(" "):
            yield word + " "


class OpenAICompatLLM:
    def __init__(self, base_url: str, api_key: str, model: str):
        self.url = base_url.rstrip("/") + "/chat/completions"
        self.headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self.model = model

    async def stream_chat(self, messages: List[Message]) -> AsyncIterator[str]:
        body = {"model": self.model, "messages": messages, "stream": True}
        async with httpx.AsyncClient(timeout=30) as client:
            async with client.stream("POST", self.url, json=body, headers=self.headers) as resp:
                resp.raise_for_status()
                async for line in resp.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        return
                    try:
                        delta = json.loads(data)["choices"][0]["delta"].get("content")
                    except (KeyError, IndexError, json.JSONDecodeError):
                        continue
                    if delta:
                        yield delta


def make_llm(settings: Settings) -> LLMClient:
    if settings.llm_base_url and settings.llm_model:
        return OpenAICompatLLM(settings.llm_base_url, settings.llm_api_key, settings.llm_model)
    return EchoLLM()
