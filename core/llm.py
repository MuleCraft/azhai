"""BYO LLM client behind one tiny interface.

Any OpenAI-compatible endpoint works (OpenAI, Anthropic's OpenAI-compatible endpoint,
Ollama, vLLM, gateways). With no endpoint configured, EchoLLM keeps the whole call path
runnable offline.

stream_chat yields text tokens (str) as they arrive, then any ToolCall the model made
(US-3: the task is captured through function calls, never free-form text).
History uses the OpenAI chat format, including assistant `tool_calls` and `tool` messages.
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Dict, List, Optional, Protocol, Union

import httpx

from .config import Settings

Message = Dict[str, Any]


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: Dict[str, Any] = field(default_factory=dict)


Event = Union[str, ToolCall]


class LLMClient(Protocol):
    def stream_chat(self, messages: List[Message], tools: Optional[List[Dict[str, Any]]] = None) -> AsyncIterator[Event]: ...


class EchoLLM:
    """Offline stand-in. Echoes the caller so the voice path can be tested end to end."""

    async def stream_chat(self, messages: List[Message], tools: Optional[List[Dict[str, Any]]] = None) -> AsyncIterator[Event]:
        last = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
        for word in f"You said: {last}".split(" "):
            yield word + " "


class OpenAICompatLLM:
    def __init__(self, base_url: str, api_key: str, model: str, transport: Optional[httpx.AsyncBaseTransport] = None):
        self.url = base_url.rstrip("/") + "/chat/completions"
        self.headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self.model = model
        self.transport = transport  # tests inject a mock transport

    async def stream_chat(self, messages: List[Message], tools: Optional[List[Dict[str, Any]]] = None) -> AsyncIterator[Event]:
        body: Dict[str, Any] = {"model": self.model, "messages": messages, "stream": True}
        if tools:
            body["tools"] = [{"type": "function", "function": t} for t in tools]
        calls: Dict[int, Dict[str, str]] = {}
        async with httpx.AsyncClient(timeout=30, transport=self.transport) as client:
            async with client.stream("POST", self.url, json=body, headers=self.headers) as resp:
                resp.raise_for_status()
                async for line in resp.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        delta = json.loads(data)["choices"][0]["delta"]
                    except (KeyError, IndexError, json.JSONDecodeError):
                        continue
                    if delta.get("content"):
                        yield delta["content"]
                    for tc in delta.get("tool_calls") or []:
                        slot = calls.setdefault(tc.get("index", 0), {"id": "", "name": "", "args": ""})
                        fn = tc.get("function") or {}
                        slot["id"] = tc.get("id") or slot["id"]
                        slot["name"] += fn.get("name") or ""
                        slot["args"] += fn.get("arguments") or ""
        for i in sorted(calls):
            c = calls[i]
            try:
                args = json.loads(c["args"] or "{}")
            except json.JSONDecodeError:
                args = {}
            yield ToolCall(c["id"] or f"call_{i}", c["name"], args)


def make_llm(settings: Settings) -> LLMClient:
    if settings.llm_base_url and settings.llm_model:
        return OpenAICompatLLM(settings.llm_base_url, settings.llm_api_key, settings.llm_model)
    return EchoLLM()
