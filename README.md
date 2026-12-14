# Azhai

**An open-source multilingual voice helpline anyone can self-host on Twilio. Call in Tamil, Hindi, or English; no app, no internet.**

Azhai (அழை, "to call") lets a local grocery, clinic or service shop run its own phone assistant. The engine is a product; each use case (water can order, doctor appointment, car service) is a config pack.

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
- **Five services** as config on one engine: water cans, grocery (Sheets), mobile puncture repair (Sheets),
  doctor (Postgres; the caller picks the general physician or a specialist, and each specialist has their own
  calendar: `schedule.resource_slot` + `schedule.resources`) and car service/water wash (Postgres, sessions with room for 6 cars:
  `schedule.capacity`). Date details can have a booking window (`max_days_ahead`, e.g. grocery up to 3 days).
  All shop details are fictional demo data.

Deploying (Fly.io, Singapore, always on) and one-command self-hosting: see [DEPLOY.md](DEPLOY.md).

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

**Grocery bill.** `packs/grocery/catalogue.yaml` is the shop's price list (item, Tamil name, pack sizes, prices, delivery rules). The agent saves the caller's items with the `price_order` tool, which works out each line, the delivery charge and the total in code (the AI never adds prices). The bill is read back on the call, saved in the Sheet (`items`, `item_total`, `delivery_charge`, `bill_total`) and sent in the customer's SMS and the owner alert. Items not on the list are kept with "price to confirm". Any shop pack can use this by adding a `catalogue.yaml`.

**The price list in the Sheet.** With Google Sheets set up, the price list lives in a `grocery_catalogue` tab (section, item, tamil_name, aliases, size, price, in_stock). On the first start it is created from `catalogue.yaml`; after that the shop owner edits prices, adds items or sets `in_stock` to No (a dropdown), and the app re-reads the tab every minute (`AZHAI_CATALOGUE_REFRESH`). Out-of-stock items are never promised. Bad rows are skipped with a warning, and if Google is down the last good list stays in use. Without a Sheet (`AZHAI_STORAGE=memory`), `catalogue.yaml` is used.

**Test call without ISD.** If you cannot call the US number from your phone, let Twilio call you: `python scripts/call_me.py +91XXXXXXXXXX` (server and ngrok running; India on in Twilio's Voice Geographic Permissions). On such a call the app takes the customer's number from `To`, so returning callers and SMS work the same.

**Owner alert.** Each new order or booking also sends the shop or clinic a short English SMS (`owner_sms` in the pack) with the details and the caller's number. Set the numbers in `AZHAI_OWNER_PHONES`, e.g. `water_can=+91XXXXXXXXXX,*=+91XXXXXXXXXX` (`*` = every other pack). A pack with no number skips the alert with a warning; the order itself is never held up.

## Layout

| Path | Purpose |
|---|---|
| `core/` | Frozen engine: webhook, WebSocket, turn loop, LLM client. Never edited to add a use case. |
| `packs/` | One folder per use case: `manifest.yaml` + `prompt.md`. |
| `adapters/storage`, `adapters/fulfillment` | Swappable destinations (Sheets, Postgres, webhook, SMS). |
| `deploy/` | Deployment recipes. |

## License

MIT
