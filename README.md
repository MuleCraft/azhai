# Azhai

**An open-source multilingual voice helpline anyone can self-host on Twilio. Call in Tamil, Hindi, or English; no app, no internet.**

Azhai (அழை, "to call") lets a local grocery, clinic or service shop run its own phone assistant. The engine is a product; each use case (water can order, doctor appointment, car service) is a config pack.

## Status

US-1 skeleton: the number answers, greets in the caller's language, and streams replies. Orders, Sheets and SMS come next (see `CLAUDE.md` and LLD §16).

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

With no LLM configured, an echo LLM answers so you can hear the call path work. Set `LLM_BASE_URL`, `LLM_API_KEY` and `LLM_MODEL` to use any OpenAI-compatible model.

## Layout

| Path | Purpose |
|---|---|
| `core/` | Frozen engine: webhook, WebSocket, turn loop, LLM client. Never edited to add a use case. |
| `packs/` | One folder per use case: `manifest.yaml` + `prompt.md`. |
| `adapters/storage`, `adapters/fulfillment` | Swappable destinations (Sheets, Postgres, webhook, SMS). |
| `deploy/` | Deployment recipes. |

## License

MIT
