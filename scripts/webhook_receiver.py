"""A tiny local webhook receiver, to see what Azhai sends (and to check the signature) while testing.

    python scripts/webhook_receiver.py              # listens on http://localhost:9000/azhai
    # .env: AZHAI_WEBHOOK_URLS=*=http://localhost:9000/azhai   (and AZHAI_WEBHOOK_SECRET if you set one)

It prints each request and answers {"id": "TEST-<ref>"}, like a real system returning its own reference.
The same Idempotency-Key twice is acknowledged but not processed again. Uses only the Python standard library.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

SECRET = os.getenv("AZHAI_WEBHOOK_SECRET", "")
SEEN: set = set()


class Handler(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if SECRET:
            expected = "sha256=" + hmac.new(SECRET.encode(), body, hashlib.sha256).hexdigest()
            if not hmac.compare_digest(expected, self.headers.get("X-Azhai-Signature", "")):
                print("REJECTED: bad or missing X-Azhai-Signature")
                self.send_response(401)
                self.end_headers()
                return
        data = json.loads(body)
        key = self.headers.get("Idempotency-Key")
        repeat = key in SEEN
        SEEN.add(key)
        print(("REPEAT (already processed) " if repeat else "RECEIVED ") +
              f"{data.get('service_type')} {data.get('ref')}: {json.dumps(data.get('payload'), ensure_ascii=False)}")
        out = json.dumps({"id": f"TEST-{data.get('ref')}"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *args) -> None:      # quiet: the line above is enough
        pass


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 9000
    print(f"Listening on http://localhost:{port}/azhai (signature check {'on' if SECRET else 'off'}). Ctrl+C to stop.")
    HTTPServer(("127.0.0.1", port), Handler).serve_forever()
