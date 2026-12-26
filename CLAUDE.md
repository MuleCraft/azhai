# Azhai — CLAUDE.md

Guidance for AI-assisted development of **Azhai**, an open-source, self-hostable
**multilingual voice helpline**. Read this before writing any code. (Project name
is provisional — if it changes, update this heading only; nothing else depends on it.)

---

## What this project is

Azhai is an AI phone line that anyone can self-host for their community. A caller
dials a number and talks — in **Tamil, Hindi, English, or a mix** — to an AI that
answers FAQs, takes **one real task** (an order or a booking), confirms by SMS, and
records it. It works on any phone: the caller needs no app and no internet.

Built on **Twilio ConversationRelay** (Twilio handles speech-to-text, text-to-speech
and turn-taking; we bring the LLM and the logic). Target: the Twilio Voice AI
Hackathon (Track 1), then life as a real open-source project.

Full design is in the LLD (link at the bottom). This file is the short version plus
the rules that keep the codebase clean.

---

## The one rule that governs everything

**The engine is a product; the use cases are config.**

- A new use case (water can, doctor, car service…) is a **pack** in `/packs` — never an
  edit to `/core`.
- A new destination (a CRM, a webhook) is an **adapter** in `/adapters` — never an
  edit to `/core`.
- If a change you're about to make to support a feature touches `/core`, **stop** and
  reconsider. It almost always belongs in a pack or an adapter. `/core` only changes
  for genuine engine mechanics (the WebSocket loop, the LLM interface, routing).

This is what lets us add a use case a month without breaking the ones already live.

---

## Architecture

```
/core          # frozen engine — DO NOT edit to add a use case
               #   ws handler (validates X-Twilio-Signature), turn loop,
               #   intent router, tool runtime, LLM client. Stateless.
/packs         # one folder per use case: manifest, slots, prompts, tools, kb
/adapters
  /storage     # sheets (default), postgres
  /fulfillment # sheets, webhook, notify
/config        # per-tenant config: languages, greeting, adapter bindings
/deploy        # Dockerfile, docker-compose, env.example
LICENSE        # MIT
```

- Twilio connects each call to `/core` over one **WebSocket** and exchanges JSON
  messages (`setup`, `prompt`, `interrupt`, TTS tokens, `end`).
- Session state lives in **Redis**, so the core is stateless and scales horizontally.
- On task completion, the core writes through the **storage adapter** and hands off
  through the **fulfillment adapter** (async, via a transactional outbox).

---

## Tech stack

- **Python 3.11+ / FastAPI** for the WebSocket server. (Node/Fastify is an acceptable
  alternative — pick one and stay consistent. This repo assumes FastAPI.)
- **Twilio ConversationRelay** — needs an **upgraded** Twilio account; it is **not**
  available on trial accounts. Request the $25 Conversation Relay promo code early.
- **LLM via an OpenAI-compatible interface** (bring your own: OpenAI, Anthropic, or a
  local model via Ollama/vLLM). Always **stream** responses and use **function-calling**
  for the task — never free-form text for data capture.
- **Google Sheets** (default store) via a service account. **Postgres/Supabase +
  pgvector** for slot-based packs and the FAQ knowledge base.
- **Redis** for session state. **Docker + docker-compose** for one-command deploy.

---

## Build order — MVP first

Build the **`water_can` order pack first.** It's append-only, so it needs only the
Sheets store — no Postgres, no atomic slot booking — while still exercising the whole
engine (answer → converse → collect → save → confirm).

Work through the user stories in **LLD §16, US-1 … US-8, in order.**

**Definition of done:** from a real phone, in Tamil or English, a caller orders a water
can → a row appears in the shop's Google Sheet → the caller gets an SMS confirmation.
That slice is also the hackathon demo and the callable judge number.

**Do NOT start with a slot pack** (doctor / car service). Those add Postgres and atomic
`reserve()` — that's the *second* build, once the voice loop is proven.

---

## Conventions

- Adapters implement the `StorageAdapter` / `FulfillmentAdapter` interfaces **exactly**
  (LLD §10–11). Declare capability flags (`supports_atomic_reserve`); a slot pack on a
  Sheets-only store must **fail fast at boot**, not silently double-book.
- One canonical record: the `requests` table with a **JSONB `payload`** (LLD §12).
  **Never add columns per use case** — put use-case fields in `payload`.
- **Idempotency:** `request_id` is the dedupe key end-to-end (Sheets row, webhook
  `Idempotency-Key` header, SMS).
- **Keep the voice path fast.** No blocking work in the turn loop. Everything heavy
  (SMS, CRM sync) is async via the outbox — the caller never waits on a downstream.
- **Security:** validate `X-Twilio-Signature` on every Twilio webhook and the WS
  handshake; reject unsigned. Secrets in env / secret store, never committed. Scope every
  query by `tenant_id`. Keep PII out of logs and out of `handoffData`. Not HIPAA/PCI —
  no payment or health data in the demo.

---

## Known quirks (seeded — add to this list as you hit things)

- Conversation Relay is unavailable on trial Twilio accounts → upgrade first.
- Promo codes aren't fulfilled Dec 23 – Jan 4 → request in week 1.
- Calls to Indian mobiles fail unless **India is enabled in Voice Geographic
  Permissions** in the Twilio console.
- Google Sheets API rate-limits and races on concurrent writes → route all Sheet writes
  through a **single serialized writer**.
- Supabase/Postgres: use the **connection pooler** (Supavisor/PgBouncer), not direct
  connections — a voice app opens many short-lived ones.
  With the transaction pooler, asyncpg needs `statement_cache_size=0` (set in the adapter).
- Tamil/Hindi speech quality varies by STT model and TTS voice → **test each language
  on real calls early**; keep English as the reliable fallback. This is the single
  biggest quality risk.
- Twilio's per-language defaults put **Tamil (ta-IN) speech recognition on Google
  (`long` model)**, while `language="multi"` auto-detection requires Deepgram. Expect
  `multi` not to cover Tamil. So the menu (core/menu.py) asks the caller to pick a language
  (keypad or voice) and switches with a ConversationRelay `language` message, and a single-service
  line uses its own `AZHAI_DEFAULT_LOCALE`, never `multi`. Providers, models and voices per language
  are in core/languages.py. Defaults from real calls: Deepgram for Tamil (Google `long` went silent),
  Deepgram `nova-3-general` for Hindi (Google `long` dropped whole answers; Nova-3 handles Hinglish),
  Google `telephony` for English. `AZHAI_STT` overrides them per language to compare.
- Tamil speech recognition writes English words as they sound, in Tamil letters ("வெண்ணஸ்டே" for
  Wednesday). The engine rules teach the model to read days and times by sound; each pack's
  prompt.md lists its own such words (core/ names no service words).
- Rebook follow-up calls (core/rebook.py): Twilio signs the FULL webhook URL, so /voice validates
  `?rebook=…&pack=…` as part of it; the booking is passed to the WebSocket as ConversationRelay
  `<Parameter>`s (`customParameters` in setup). The call only goes ahead if the booking is still
  cancelled and belongs to the number answering. Outbound calls are log-only unless `CALLS_ENABLED=1`.
- Every `<Connect>` has `action=/relay-ended`. A session that ends `failed` because speech recognition
  failed (Twilio says e.g. "Deepgram connection attempt timed out") is reconnected ONCE with Google
  recognition; the saved session carries on after a short "the line broke up" line. Anything else hangs up.
- Calls we place (call_me.py, the rebook callback) use Twilio answering-machine detection: /voice hangs up
  on `AnsweredBy` machine_*/fax ("unknown" goes ahead). `call_me.py --no-voicemail-check` for the video.
- Status sync (core/rebook.py, `watches()`): runs for EVERY slot pack with a Sheet view, rebook on or off.
  Sheet -> record copies any status the pack knows (staff work in the Sheet), so a cancel frees the slot and
  a status call hears what the shop set. Record -> Sheet copies only a cancel. A cancel is final: putting it
  back in the Sheet is undone once and logged, never copied. One Sheet read per round, every 180 s for sync
  alone (Sheets has one writer queue). Only the SMS/call follow-up depends on `rebook.enabled`.
- ConversationRelay `prompt` messages carry no recognition confidence, so "fall back to
  English on low confidence" (US-6) has to be inferred (e.g. repeated misunderstandings).
- On Windows, `zoneinfo` needs the `tzdata` package (no system time-zone database).
- No Redis on a Windows dev PC: leave `REDIS_URL` empty (sessions in memory). Hosting uses Redis
  (docker compose, or a managed Redis); the app refuses to start if `REDIS_URL` is set but unreachable.

---

## Testing

- Use **ngrok** for local dev (Twilio needs a public `wss://` URL).
- Test the happy path **and** the unhappy paths: silence (reprompt), unclear speech
  (ask to repeat), off-topic (polite redirect), interruption, and double-save
  prevention.
- Make a **real phone call in each language** before calling anything done.

---

## Demo conventions

- Use a **fictional shop/clinic** with **sample data** and named Indian locations.
- **GET-style / read-only** lookups in the demo; no live writes to anything proprietary.
- Keep a **fallback path** ready so a flaky network doesn't break the recorded demo.

---

## How to work with me (Claude Code)

- Before adding any capability, **state where it belongs** (core / pack / adapter) and
  why. Default to a pack or an adapter.
- Keep changes **small and testable — one user story at a time.**
- For Twilio API details, the LLM interface, or pricing, **check the current docs**;
  don't rely on memory for version numbers, message shapes, or rates.
- Match the existing structure. Don't introduce a new framework or dependency without a
  stated reason.

---

## Links

- Low-level design (LLD): _<paste the Azhai LLD doc link>_
- 2-week sprint plan: _<paste the plan doc link>_
- Twilio Conversation Relay docs: https://www.twilio.com/docs/voice/twiml/connect/conversationrelay
- Hackathon: https://twilio.devpost.com/

## License

MIT. Keep the `LICENSE` file, and make the open-source license visible in the repo's
**About** section — it's a hackathon submission requirement.
