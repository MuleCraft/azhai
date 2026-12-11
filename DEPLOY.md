# Deploying Azhai (Fly.io, Singapore)

The helpline must answer at any time (the hackathon judges can call until 16 Feb), keep each
call's WebSocket open for minutes, and sit near the database. `fly.toml` runs one always-on
machine in Singapore (`sin`, the same region as the Supabase database) that never sleeps.

Prerequisites: a Fly.io account with billing set up, the Supabase `DATABASE_URL`, the Google
Sheet ID and its service-account key, the Twilio number and auth token, an LLM key.
Commands are for Windows PowerShell, run in the `azhai` folder.

## 1. Install flyctl and sign in

```powershell
pwsh -Command "iwr https://fly.io/install.ps1 -useb | iex"    # or `powershell` if pwsh is missing
fly auth login
```

## 2. Create the app

Pick a unique name and put it in `fly.toml` (`app = "…"`). It becomes `https://<name>.fly.dev`.

```powershell
fly apps create <name>
```

## 3. Secrets (never in the repo or fly.toml)

Copy the settings from `.env`, except the ones that are only for local development:

```powershell
Get-Content .env | Where-Object { $_ -match '^[A-Z_]+=.+' -and
  $_ -notmatch '^(AZHAI_SKIP_SIGNATURE|AZHAI_STORAGE|PUBLIC_BASE_URL|GOOGLE_SERVICE_ACCOUNT_JSON|AZHAI_PACK|AZHAI_MENU_LANGUAGES|AZHAI_DEFAULT_LOCALE)=' } |
  fly secrets import --stage
```

Then the values that differ in production:

```powershell
fly secrets set --stage PUBLIC_BASE_URL=https://<name>.fly.dev SMS_ENABLED=1
$k = [Convert]::ToBase64String([IO.File]::ReadAllBytes("C:\Users\DhanusikaM\git\azhai-secrets\sheets-key.json"))
fly secrets set --stage "GOOGLE_SERVICE_ACCOUNT_JSON=base64:$k"
fly secrets list
```

`AZHAI_SKIP_SIGNATURE` is not set, so every Twilio request is signature-checked (LLD §13).
`AZHAI_STORAGE` is not set, so water cans, grocery and puncture go to the Sheet and doctor and car
service to Postgres, as each pack's manifest says.

**Redis (LLD §4):** with one machine, sessions can stay in memory (leave `REDIS_URL` unset). To run
more than one machine, add a managed Redis (for example Upstash) and set `REDIS_URL`; the app
refuses to start if `REDIS_URL` is set but unreachable.

## 4. Deploy and check

```powershell
fly deploy
fly logs                                   # look for: azhai ready: … outbox=postgres
curl https://<name>.fly.dev/healthz?deep=1 # {"ok": true, … "postgres": "ok", "google_sheet": "connected"}
```

## 5. Point the Twilio number at it

Twilio console → Phone Numbers → your number → Voice configuration → "A call comes in":
Webhook `https://<name>.fly.dev/voice`, HTTP POST → Save. Call the number.

## Day to day

- New version: `fly deploy` (calls in progress get up to 100 s to finish: `kill_timeout`).
- Logs: `fly logs`. Status: `fly status`.
- Pause everything (stops billing for compute): `fly scale count 0`; resume with `fly scale count 1`.
- Costs: one shared-cpu-1x machine with 512 MB, always on; check the current rate for `sin` on
  https://fly.io/pricing before deploying.

## Without Fly.io: docker compose

`docker compose up --build` runs the core with its own Redis and Postgres (see the comments in
`docker-compose.yml`). Put it behind HTTPS (Twilio needs `https://` and `wss://`) and set
`PUBLIC_BASE_URL` to that address. Without `GOOGLE_SHEET_ID`, set `AZHAI_STORAGE=postgres` so
the order packs use Postgres too; bookings are then not copied to a Sheet.
