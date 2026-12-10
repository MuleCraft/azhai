"""US-3: the OpenAI-compatible client streams text, then the tool calls, from a real-shaped SSE stream."""
import json

import httpx

from core.llm import OpenAICompatLLM, ToolCall


def chunk(delta, finish=None):
    return {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}


async def test_streams_text_then_tool_call():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        chunks = [
            chunk({"role": "assistant", "content": "Sure, "}),
            chunk({"content": "one moment."}),
            chunk({"tool_calls": [{"index": 0, "id": "call_1", "type": "function",
                                   "function": {"name": "collect_slots", "arguments": "{\"quantity\":"}}]}),
            chunk({"tool_calls": [{"index": 0, "function": {"arguments": " 2}"}}]}),
            chunk({}, "tool_calls"),
        ]
        body = "".join(f"data: {json.dumps(c)}\n\n" for c in chunks) + "data: [DONE]\n\n"
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body.encode())

    llm = OpenAICompatLLM("https://api.example.com/v1", "key", "m", transport=httpx.MockTransport(handler))
    tools = [{"name": "collect_slots", "description": "d", "parameters": {"type": "object", "properties": {}}}]
    events = [e async for e in llm.stream_chat([{"role": "user", "content": "2 cans"}], tools)]
    assert events[:2] == ["Sure, ", "one moment."]
    assert events[2] == ToolCall("call_1", "collect_slots", {"quantity": 2})
    assert seen[0]["tools"] == [{"type": "function", "function": tools[0]}] and seen[0]["stream"] is True
