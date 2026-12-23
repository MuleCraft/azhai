"""Ask Twilio to call a phone and connect it to Azhai (an outbound test call).

Use it when calling the Twilio number from your own phone is not possible (for example, ISD calls
are off on an Indian SIM). Twilio rings your mobile from TWILIO_PHONE_NUMBER; when you answer, the
call is the same conversation as an incoming one. It costs Twilio credit, nothing on your SIM.

    python scripts/call_me.py +91XXXXXXXXXX
    python scripts/call_me.py +91XXXXXXXXXX --no-voicemail-check   (for recording the demo video)

Voicemail is detected (Twilio answering-machine detection) and hung up on, so an unanswered test call
costs a few seconds, not a minute. Detection adds 2-3 s of silence after you answer; turn it off with
--no-voicemail-check when the start of the call must sound natural, e.g. for the video.

Needs the server and ngrok running, PUBLIC_BASE_URL set, and the destination country turned on in
Twilio's Voice Geographic Permissions (India for +91). Reads .env; never prints the auth token.
"""
from __future__ import annotations

import base64
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path


def read_env(path: Path) -> dict:
    env = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if "=" in line and not line.startswith("#"):
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip()
    return env


def main() -> None:
    args = [a for a in sys.argv[1:] if a != "--no-voicemail-check"]
    detect = "--no-voicemail-check" not in sys.argv[1:]
    if len(args) != 1 or not re.fullmatch(r"\+\d{8,15}", args[0]):
        sys.exit("usage: python scripts/call_me.py +91XXXXXXXXXX [--no-voicemail-check]   "
                 "(your mobile, with the country code)")
    to = args[0]
    env = read_env(Path(__file__).resolve().parent.parent / ".env")
    sid, tok = env.get("TWILIO_ACCOUNT_SID", ""), env.get("TWILIO_AUTH_TOKEN", "")
    from_number, base = env.get("TWILIO_PHONE_NUMBER", ""), env.get("PUBLIC_BASE_URL", "").rstrip("/")
    if not (sid and tok and from_number and base.startswith("https://")):
        sys.exit("Set TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN, TWILIO_PHONE_NUMBER and an https PUBLIC_BASE_URL in .env")
    fields = {"To": to, "From": from_number, "Url": f"{base}/voice", "Method": "POST"}
    if detect:
        fields.update({"MachineDetection": "Enable", "MachineDetectionTimeout": "8"})
    data = urllib.parse.urlencode(fields).encode()
    req = urllib.request.Request(f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Calls.json", data=data,
                                 headers={"Authorization": "Basic " + base64.b64encode(f"{sid}:{tok}".encode()).decode()})
    try:
        call = json.load(urllib.request.urlopen(req, timeout=20))
    except urllib.error.HTTPError as e:
        detail = json.loads(e.read() or b"{}")
        hint = (" Turn on this country in Twilio: Voice > Settings > Geographic permissions."
                if detail.get("code") in (21215, 13227, 21216) else "")
        sys.exit(f"Twilio refused the call: {detail.get('code')} {detail.get('message')}.{hint}")
    print(f"Calling {to[:3]}*****{to[-4:]} from {from_number} (call {call['sid']}, status {call['status']}). "
          "Answer your phone.")


if __name__ == "__main__":
    main()
