# Azhai

**An open-source multilingual voice helpline anyone can self-host on Twilio. Call in Tamil, Hindi or English: no app, no internet, any phone.**

Azhai (அழை, "to call") lets a local water can supplier, clinic, mechanic or garage run its own phone assistant. A caller rings one number, picks a language, says what they need in their own words, and the AI agent takes the order or books the appointment, saves it, and confirms it by SMS. The engine is a product; each service is a config pack of three text files.

Built for the Twilio Voice AI Hackathon (Track 1: Voice AI Agent) with **Twilio ConversationRelay** and **Claude**.

## Why

Everyday services in Tamil Nadu still run on phone calls to busy shop owners, and apps leave out people who are elderly, not comfortable with English, or on a basic phone. Azhai answers every call at once, in the caller's language, speaks the way people really talk (Tamil mixed with English words: "ரெண்டு water can வேணும்"), and ends every call with a real, stored request.

## What a call sounds like

1. **Greeting:** "Thanks for calling! I'm Azhai, an AI assistant." Each language option is spoken in its own language; the caller presses a key or says "Tamil".
2. **Service:** "What do you need?" The caller answers in their own words ("my scooty has a puncture"); no numbered menu.
3. **Details:** the agent asks only for what is missing, one question at a time, and checks it (dates, quantities, free appointment times).
4. **Confirm:** it reads everything back and saves the request only after a clear yes.
5. **Done:** a reference number ("D R 4 8 2 1"), an SMS to the caller, an alert to the shop, and a row in the shop's Google Sheet.

## Features

| | |
|---|---|
| **Languages** | Tamil, English and Hindi, each with its own speech recognition and a natural Google Chirp3-HD voice. Callers can switch mid-call; after repeated misunderstandings the call falls back to English. Everyday mixed speech (Tanglish) and English words heard in Tamil letters ("வெட்னஸ்டே" = Wednesday) are understood. |
| **Four services on one number** | Water can delivery, mobile puncture repair, doctor appointments (general physician or a specialist, each with their own calendar) and car service / water wash (6 cars per session). All shop details are fictional demo data. |
| **Real appointment slots** | Free times come from opening hours minus bookings; Postgres reserves each slot atomically, so two callers can never get the same time. Abandoned holds expire, and cancelled bookings free their slot. |
| **Feels like a person** | Barge-in (the agent stops when interrupted), an instant "one moment" before slower steps, short polite spoken replies, dates and times said the way people say them, and polite handling of silence, unclear speech and off-topic questions. |
| **Returning callers** | Recognised by their number and greeted by name; remembered details (name, address) are offered back for a quick yes. |
| **FAQ knowledge base** | Each service answers questions (prices, timings, area covered) from its own `faq.yaml`, and says honestly when it does not know. |
| **After the call** | SMS confirmation to the caller, alert to the owner, a copy in the shop's Google Sheet, an optional JSON webhook (n8n, Make, MuleSoft, any API), and a `calls` tab logging every call, including people who hung up. All of it runs from a transactional outbox, with retries, so the caller never waits and nothing is sent twice. |
| **Optional cancellation follow-up** | When the shop marks a booking **Cancelled**, Azhai texts the customer and calls them back to offer the nearest free times (`rebook:` in a pack; off by default). |
| **Safe by default** | Twilio signatures checked on every request, secrets only in environment variables, no personal data in logs, tenant isolation on every lookup, no health details collected. |

## Architecture

```mermaid
flowchart LR
    Caller(["📞 Caller"]) <-->|voice| Twilio["Twilio<br/>ConversationRelay<br/>(speech ⇄ text)"]
    Twilio -->|POST /voice| Core
    Twilio <-->|WebSocket /ws<br/>text in, text out| Core["Azhai core<br/>(FastAPI)<br/>menu · router · turn loop · tools"]
    Core <-->|streaming + tool calls| LLM["Claude<br/>(any OpenAI-compatible model)"]
    Core --> Packs[["Service packs<br/>manifest.yaml · prompt.md · faq.yaml"]]
    Core <--> Redis[("Redis<br/>call sessions")]
    Core -->|orders| Sheets[("Google Sheet<br/>the shop's view")]
    Core -->|bookings + outbox,<br/>one transaction| PG[("Postgres / Supabase")]
    PG --> Worker["Outbox worker"]
    Worker -->|SMS| TwilioSMS["Twilio Messaging"]
    Worker --> Sheets
    Worker -->|JSON| Webhook["Webhook<br/>(n8n, MuleSoft…)"]
```

Twilio does the speech; Azhai only ever exchanges text over one WebSocket per call. Every caller turn is streamed to the model with the pack's tools (`collect_slots`, `find_free_slots`, `create_request`, `check_request_status`, `switch_language`, `end_call`), and spoken tokens go back to Twilio as they arrive. Each call's state is saved to Redis after every step, so any worker can continue a call.

## Tech stack

Python 3.11+, FastAPI, Twilio ConversationRelay (Google and Deepgram speech recognition, Google Chirp3-HD voices), Claude (`claude-haiku-5-5`, through the OpenAI-compatible API), Postgres / Supabase, Google Sheets, Redis, Docker + Caddy.

## Run it locally

```bash
python -m venv .venv && source .venv/bin/activate     # Windows: .venv\Scripts\activate
pip install -e ".[dev]"
pytest                                                 # tests run offline, no keys needed

cp .env.example .env          # fill in Twilio, the LLM, Google Sheet and DATABASE_URL (see below)
uvicorn core.app:app --port 8000 --env-file .env
ngrok http 8000               # put the https address in PUBLIC_BASE_URL
```

In the Twilio console, point your number's voice webhook (HTTP POST) at `https://<your-host>/voice`. ConversationRelay needs an upgraded (non-trial) Twilio account. If you cannot call a US number from your phone, let Twilio call you: `python scripts/call_me.py +91XXXXXXXXXX` (India must be on in Voice Geographic Permissions).

**No phone, no Google?** Set `AZHAI_SKIP_SIGNATURE=1` and `AZHAI_STORAGE=memory`, start the server, and run `python scripts/simulate.py` to type as the caller. Requests are kept in memory and SMS are only logged. With no LLM configured, an echo model answers so you can see the call path work.

### Main settings (`.env`)

| Setting | What it does |
|---|---|
| `PUBLIC_BASE_URL` | The https address Twilio reaches (ngrok locally, your domain on a server) |
| `TWILIO_ACCOUNT_SID`, `TWILIO_AUTH_TOKEN`, `TWILIO_PHONE_NUMBER` | Your Twilio account and number |
| `LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL` | Any OpenAI-compatible model; for Claude `https://api.anthropic.com/v1` and `claude-haiku-5-5` |
| `AZHAI_PACK` | One service, or several (`water_can,puncture,doctor,car_service`) for the language + service menu |
| `AZHAI_MENU_LANGUAGES` | `ta-IN,en-IN` (add `hi-IN` for Hindi) |
| `AZHAI_STT`, `AZHAI_VOICES` | Speech recognition and voice per language, to compare on real calls; defaults: Deepgram for Tamil and Hindi, Google for English |
| `GOOGLE_SHEET_ID`, `GOOGLE_SERVICE_ACCOUNT_JSON` | The shop's Sheet (share it with the service account's email as Editor) |
| `DATABASE_URL` | Postgres for appointments and the outbox (Supabase: the pooler address) |
| `REDIS_URL` | Call sessions (empty = in memory, one worker) |
| `SMS_ENABLED`, `CALLS_ENABLED` | `1` to send real SMS / place real follow-up calls; `0` only logs them |
| `AZHAI_OWNER_PHONES` | Who gets the new-request alert, e.g. `doctor=+91…,*=+91…` |
| `AZHAI_WEBHOOK_URLS` | Also POST each request as JSON, e.g. `*=https://your-system/endpoint` |

`.env.example` lists every setting with a comment. `AZHAI_DEBUG_TRANSCRIPTS=1` logs what callers say, for local testing only; never with real customers.

## Make your own helpline

Each service is one folder in `packs/` with three text files and no code:

- `prompt.md`: who the agent is and how it talks
- `faq.yaml`: questions callers ask, with the shop's answers
- `manifest.yaml`: what to collect (name, quantity, date…), the rules, the SMS texts, opening hours, where requests are saved

`python scripts/new_service.py <id> "<Title>"` copies the template (`packs/_template`) into a new service. [docs/MAKE_YOUR_OWN_HELPLINE.md](docs/MAKE_YOUR_OWN_HELPLINE.md) walks through it, from copying the template to taking a call. If a file has a mistake, the server refuses to start and says which file and entry to fix.

## Deploy

On any Linux server (the plan: DigitalOcean), `docker compose -f docker-compose.server.yml up -d --build` runs Azhai, Redis and Caddy (automatic HTTPS); every container restarts after a crash or reboot. Fly.io works too. Step by step, with a checklist for running unattended: [DEPLOY.md](DEPLOY.md).

## Tests

```bash
.\scripts\check.ps1        # Windows: lint + tests, the same as CI
scripts/check.sh           # macOS / Linux
```

Add `-Full` / `--full` to also run the Postgres and Redis tests in throwaway Docker containers. Never point the tests at a real database: they create and drop tables.

## Project layout

| Path | Purpose |
|---|---|
| `core/` | The engine: webhook, WebSocket, menu, router, turn loop, tools, outbox, follow-up. Never edited to add a service. |
| `packs/` | One folder per service: `manifest.yaml`, `prompt.md`, `faq.yaml`. |
| `adapters/storage`, `adapters/fulfillment` | Swappable destinations: Google Sheets, Postgres, memory; SMS, owner alert, Sheet view, webhook, callback. |
| `scripts/` | `simulate.py` (text calls), `call_me.py` (Twilio calls you), `new_service.py`, `check.ps1` / `check.sh`, `webhook_receiver.py`. |
| `deploy/`, `docker-compose.server.yml`, `Dockerfile` | Server setup (Caddy HTTPS). |
| `docs/` | The guide to making your own helpline. |
| `tests/` | 250+ tests that run offline. |

## License

[MIT](LICENSE)
