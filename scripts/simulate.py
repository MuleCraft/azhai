#!/usr/bin/env python3
"""Pretend to be Twilio ConversationRelay: type what the caller says, read what the agent says.

  python scripts/simulate.py                      # ws://localhost:8000/ws, caller +919876543210
  python scripts/simulate.py ws://localhost:8000/ws +14155550100

Commands:  /press 2   keypad digit   ·   /interrupt   talk over the agent   ·   /lang en-IN   ·   /quit
Run the server with AZHAI_SKIP_SIGNATURE=1 and AZHAI_STORAGE=memory for this (the simulator cannot sign requests).
"""
import asyncio
import json
import sys

import websockets


async def main() -> None:
    url = sys.argv[1] if len(sys.argv) > 1 else "ws://localhost:8000/ws"
    caller = sys.argv[2] if len(sys.argv) > 2 else "+919876543210"
    lang = {"v": "ta-IN"}
    speaking = {"v": ""}
    async with websockets.connect(url) as ws:
        await ws.send(json.dumps({"type": "setup", "callSid": "CAsim", "from": caller, "to": "+10000000000"}))
        print(f"connected to {url} as {caller}. (With a single service, Twilio itself plays the greeting, so it is not shown.)")

        async def reader() -> None:
            async for raw in ws:
                m = json.loads(raw)
                if m["type"] == "text":
                    if not speaking["v"]:
                        print(f"\nagent{' [' + m['lang'] + ']' if m.get('lang') else ''}> ", end="")
                    print(m["token"], end="", flush=True)
                    speaking["v"] += m["token"]
                    if m["last"]:
                        print()
                        speaking["v"] = ""
                elif m["type"] == "language":
                    lang["v"] = m.get("transcriptionLanguage", lang["v"])
                    print(f"\n[relay] language -> {lang['v']}")
                elif m["type"] == "end":
                    print(f"\n[relay] agent ended the call: {m.get('handoffData')}")
                    return

        task = asyncio.create_task(reader())
        loop = asyncio.get_running_loop()
        while not task.done():
            line = (await loop.run_in_executor(None, sys.stdin.readline)).strip()
            if not line:
                continue
            if line == "/quit":
                break
            if line.startswith("/press "):
                await ws.send(json.dumps({"type": "dtmf", "digit": line.split()[1]}))
            elif line.startswith("/lang "):
                lang["v"] = line.split()[1]
            elif line == "/interrupt":
                await ws.send(json.dumps({"type": "interrupt", "utteranceUntilInterrupt": speaking["v"][:30],
                                          "durationUntilInterruptMs": 900}))
                speaking["v"] = ""
            else:
                await ws.send(json.dumps({"type": "prompt", "voicePrompt": line, "lang": lang["v"], "last": True}))
        task.cancel()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
