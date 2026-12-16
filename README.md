# Azhai

**An open-source multilingual voice helpline anyone can self-host on Twilio. Call in Tamil, Hindi, or English; no app, no internet.**

Azhai (அழை, "to call") lets a local shop, clinic or service run its own phone assistant. The engine is a product; each use case (water can order, doctor appointment, car service) is a config pack.

## Status

- **US-1/US-2:** the number answers, greets, streams replies, and stops talking when the caller interrupts (history keeps only what they heard).
- **US-3:** the water can pack takes an order through tool calls: `collect_slots` validates each detail (quantity 1 to 10), the agent reads the order back, and `create_request` saves it only after a clear yes.
- **US-4:** the order is appended to the shop's Google Sheet (one tab per service, one serialized writer, `request_id` as the dedupe key).
- **US-5:** an SMS confirmation in the caller's language goes out from the outbox, off the call path, with retries and a dead-letter list.
- **Doctor pack (slot booking):** the agent offers real free times (opening hours minus bookings), and Postgres
  reserves each time atomically, so two callers can never get the same appointment. No symptoms are collected.
- **US-6 + menu:** with several packs (`AZHAI_PACK=water_can,doctor`), one number asks for the language (each
  option spoken in its own language; keypad or voice), then asks openly "What service do you need?". The caller
  answers in their own words and the router (`core/router.py`, the LLM with a keyword fallback) picks the service;
  what they said becomes that service's first turn. For something we don't offer, the agent lists our services
  by name. Services are never numbered, so there is no limit of 9.
- **Returning callers:** a caller from the same number is greeted by name, and details marked `remember: true`
  (name, address, patient) are offered back for a quick yes instead of being asked again. Quantities, dates and
  times are always asked fresh. With the menu, they skip the language question (and can ask for another language by voice).
- **US-7 unhappy paths:** silence → "Are you still there?" with the last question repeated, and after two
  reprompts a polite goodbye (`AZHAI_SILENCE_SECONDS`, `AZHAI_SILENCE_REPROMPTS`); empty speech → "could you say
  it again?" without a model call; unclear or misheard → the agent asks to repeat and never guesses; off-topic →
  one polite sentence, back to the question. Interruption and double-save prevention are covered too.
- **US-1 sessions in Redis:** each call's state (caller, tenant, service, language, conversation, details so far) is
  saved under `azhai:call:<CallSid>` after every step, so any worker can continue a call (`REDIS_URL`; empty = memory).
- **US-6 language:** callers can switch language mid-call (`switch_language` tool: Twilio voice and recognition
  follow), and after two misunderstandings in Tamil or Hindi the call falls back to English.
- **Transactional outbox (LLD §11):** with `DATABASE_URL` set, fulfillment goes through the `outbox` table: a doctor or
  car booking and its outbox row are written in one transaction; workers claim rows with a lease (no double sends),
  retry with backoff and dead-letter permanent failures (logged as `ALERT`). Without a database: in memory.
- **The Sheet as a view (LLD §10):** doctor and car bookings stay in Postgres and are also copied into their own tab of
  the shop's Google Sheet by the `sheets` fulfillment adapter. Every Sheet tab has a `tenant_id` column and lookups
  only return that tenant's rows (LLD §13).
- **Four services** as config on one engine: water cans (Sheets), mobile puncture repair (Sheets),
  doctor (Postgres; the caller picks the general physician or a specialist, and each specialist has their own
  calendar: `schedule.resource_slot` + `schedule.resources`) and car service/water wash (Postgres, sessions with room for 6 cars:
  `schedule.capacity`). Date details can have a booking window (`max_days_ahead`).
  All shop details are fictional demo data.

Deploying: on a Linux server (e.g. DigitalOcean) with `docker-compose.server.yml` (Azhai + Redis + Caddy for HTTPS), or on Fly.io; step by step in [DEPLOY.md](DEPLOY.md).

## Run it locally

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
pytest                                   # tests run offline

cp .env.example .env                      # set PUBLIC_BASE_URL and TWILIO_AUTH_TOKEN
uvicorn core.app:app --port 8000 --env-file .env
ngrok http 8000                           # put the https URL in PUBLIC_BASE_URL
```

In the Twilio console, point your number's voice webhook (HTTP POST) at `https://<your-host>/voice`. ConversationRelay needs a non-trial Twilio account.

With no LLM configured, an echo LLM answers so you can hear the call path work. Set `LLM_BASE_URL`, `LLM_API_KEY` and `LLM_MODEL` to use any OpenAI-compatible model (Claude: `https://api.anthropic.com/v1`).

### Without a phone or Google (local development)

```bash
# .env: AZHAI_SKIP_SIGNATURE=1, AZHAI_STORAGE=memory, plus the LLM settings
uvicorn core.app:app --port 8000 --env-file .env
python scripts/simulate.py          # type as the caller; orders are kept in memory, SMS is logged
```

On Windows, activate the virtual environment with `.venv\Scripts\activate`.

### Google Sheet (US-4)

1. In Google Cloud, create a service account, enable the Google Sheets API, and download its JSON key.
2. Create a Sheet and share it with the service account's `client_email` (Editor).
3. Set `GOOGLE_SHEET_ID` (from the Sheet URL) and `GOOGLE_SERVICE_ACCOUNT_JSON` (path to the key). Leave `AZHAI_STORAGE` empty.

Each confirmed order becomes a row in the `water_can` tab. The app refuses to start if these settings are missing.
New orders are **In progress**; the `status` column is a dropdown (In progress / Completed) for the shop's
staff, and the app never changes it after the order is saved. The SMS result goes to `external_ref`.
Each pack lists its statuses in its manifest (`statuses`, the first is for new requests).

### One number, several services

```bash
# .env: AZHAI_PACK=water_can,doctor  AZHAI_MENU_LANGUAGES=ta-IN,en-IN
python scripts/simulate.py           # /press 1 for Tamil, then say what you need: "2 தண்ணீர் கேன் வேணும்"
```

Each pack's menu name, a one-line description for the router and the words callers may say
are in its manifest under `menu`. Packs keep
their own storage binding (water_can on Sheets, doctor on Postgres).

### Returning callers

Matching is by the caller's phone number, within the same tenant and service; hidden numbers are
treated as new. Caller ID can be spoofed, so remembered details are only offered back for
confirmation (the agent reads back the address it has) — never used to act without a yes.

### Doctor appointments (Postgres)

```bash
docker compose up -d postgres
# .env: AZHAI_PACK=doctor, DATABASE_URL=postgresql://azhai:azhai@localhost:5432/azhai
uvicorn core.app:app --port 8000 --env-file .env
```

Tables are created at startup. Opening hours, slot length and booking window are in
`packs/doctor/manifest.yaml` under `schedule`. A slot pack on Sheets refuses to start.
Postgres tests run when `AZHAI_TEST_DATABASE_URL` points at an empty test database.

### SMS (US-5)

Set `TWILIO_ACCOUNT_SID` and `TWILIO_PHONE_NUMBER`, then `SMS_ENABLED=1`. With `SMS_ENABLED=0`, the SMS text is only logged.

**Make your own helpline.** Each service is one folder with three text files (`prompt.md`, `faq.yaml`, `manifest.yaml`) and no code. `python scripts/new_service.py <id> "<Title>"` copies the template (`packs/_template`, a fictional panchayat line for reporting street problems) into a new service; [docs/MAKE_YOUR_OWN_HELPLINE.md](docs/MAKE_YOUR_OWN_HELPLINE.md) walks through the five steps from copying it to taking a call.

**Webhook (n8n, Make, MuleSoft, any API).** Set `AZHAI_WEBHOOK_URLS=*=https://your-system/endpoint` (or per service: `doctor=https://...`) and every new request is also POSTed there as JSON from the outbox: `{"event": "request.created", "request_id", "ref", "tenant_id", "service_type", "status", "caller", "locale", "created_at", "payload"}`. Headers: `Idempotency-Key: <request_id>` (the same on every retry), `Authorization: Bearer <AZHAI_WEBHOOK_TOKEN>` if set, and `X-Azhai-Signature: sha256=<HMAC of the body with AZHAI_WEBHOOK_SECRET>` if set. 2xx is delivered; 408, 429, 5xx and network errors are retried with backoff; other 4xx are dead-lettered. Without a URL the step is skipped. Try it locally with `python scripts/webhook_receiver.py`.

**Call log.** Every call adds one row to a `calls` tab in the Sheet (in memory without a Sheet): start time, service, language, new or returning caller, incoming or outgoing, how it ended (`request placed`, `no request`, `caller hung up`, `no answer (silence)`, `not understood`), the reference and the duration. It never stores what was said. The caller's number is kept, like in the request tabs, so the shop can call back someone who hung up. A failed write only logs a warning; it never affects a call.

**FAQ knowledge base.** Each service has a `faq.yaml` next to its `manifest.yaml`: plain question-and-answer pairs in English (timings, delivery area, fees, payment). The agent answers callers from it in their own language, in one or two sentences, and says honestly when the answer is not there instead of guessing. Edit the file and restart to change an answer.

**Checks before you commit.** `.\scripts\check.ps1` (Windows) or `scripts/check.sh` runs the same lint and tests as CI (`.github/workflows/ci.yml`). Add `-Full` / `--full` to also run the Postgres and Redis tests in throwaway Docker containers. Never point the tests at Supabase: they create and drop tables.

**Test call without ISD.** If you cannot call the US number from your phone, let Twilio call you: `python scripts/call_me.py +91XXXXXXXXXX` (server and ngrok running; India on in Twilio's Voice Geographic Permissions). On such a call the app takes the customer's number from `To`, so returning callers and SMS work the same.

**Owner alert.** Each new order or booking also sends the shop or clinic a short English SMS (`owner_sms` in the pack) with the details and the caller's number. Set the numbers in `AZHAI_OWNER_PHONES`, e.g. `water_can=+91XXXXXXXXXX,*=+91XXXXXXXXXX` (`*` = every other pack). A pack with no number skips the alert with a warning; the order itself is never held up.

**Follow-up when the shop cancels (optional).** An appointment pack can turn on `rebook:` in its manifest (off by default). When staff mark a booking **Cancelled** in the Sheet or the database, Azhai texts the customer and calls them back to offer the nearest free times, then books the one they choose. Real calls need `CALLS_ENABLED=1`; see [docs/MAKE_YOUR_OWN_HELPLINE.md](docs/MAKE_YOUR_OWN_HELPLINE.md).

## Layout

| Path | Purpose |
|---|---|
| `core/` | Frozen engine: webhook, WebSocket, turn loop, LLM client. Never edited to add a use case. |
| `packs/` | One folder per use case: `manifest.yaml` + `prompt.md`. |
| `adapters/storage`, `adapters/fulfillment` | Swappable destinations (Sheets, Postgres, webhook, SMS). |
| `deploy/` | Deployment recipes. |

## License

MIT
