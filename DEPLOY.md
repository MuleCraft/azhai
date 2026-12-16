# Deploying Azhai

The helpline must answer at any time (the hackathon judges can call until 16 Feb), keep each
call's WebSocket open for minutes, and run on its own for weeks. Two ways:

- **A. The MuleCraft server (DigitalOcean)** — the plan. Docker runs Azhai, Redis and Caddy (HTTPS);
  the data stays in Supabase. About one working day the first time.
- **B. Fly.io** — the alternative, further down.

# A. The MuleCraft server (DigitalOcean)

`docker-compose.server.yml` runs three containers: **azhai** (the app), **redis** (call sessions) and
**caddy** (HTTPS: Twilio only talks to `https://` and `wss://`; Caddy gets and renews the certificate
by itself). All three restart after a crash or a reboot, and their logs are capped in size.

## A0. What you need first (ask Yogesh)

1. **SSH access** to the server: its IP address and a user that can run `sudo`.
2. **A subdomain** pointed at the server, e.g. `azhai.mulecraft.in`: a DNS **A record** with the server's IP.
3. **Ports 22, 80 and 443 open** (80 is needed once, for the certificate).
4. From your PC: your `.env`, the Google key (`C:\Users\DhanusikaM\git\azhai-secrets\sheets-key.json`)
   and the Supabase `DATABASE_URL` (the **session pooler** address, which works over IPv4).

Server size: 1 vCPU with 1–2 GB of RAM is enough (Bangalore region, `BLR1`, is closest to callers).

## A1. Log in and install Docker

```bash
ssh <user>@<server-ip>
docker --version || (curl -fsSL https://get.docker.com | sudo sh)
sudo usermod -aG docker $USER      # then log out (exit) and ssh in again, so docker works without sudo
docker run --rm hello-world        # checks Docker works
```

If the server uses `ufw` as its firewall (skip if Yogesh manages a DigitalOcean cloud firewall):

```bash
sudo ufw allow OpenSSH && sudo ufw allow 80 && sudo ufw allow 443 && sudo ufw enable
```

## A2. Get the code

```bash
sudo mkdir -p /opt/azhai && sudo chown $USER /opt/azhai
git clone https://github.com/MuleCraft/azhai.git /opt/azhai
cd /opt/azhai
git checkout feature/azhai-voice-helpline      # until PR #2 is merged; then stay on main
```

While the repository is private, `git clone` asks for a GitHub user and a **personal access token**
(read-only, this repository only) as the password. Never put the token in a file in the repo.

## A3. The settings (`.env` on the server)

Start from your PC's `.env`: open it on the PC, copy everything, and paste it into the server's file:

```bash
nano /opt/azhai/.env          # paste, then change the lines below; Ctrl+O, Enter, Ctrl+X to save
chmod 600 /opt/azhai/.env     # only you can read it
```

Lines that must be different on the server:

| Setting | On the server |
|---|---|
| `AZHAI_DOMAIN` | your subdomain, e.g. `azhai.mulecraft.in` (new line) |
| `PUBLIC_BASE_URL` | `https://azhai.mulecraft.in` (exactly, no `/` at the end: Twilio's signature check uses it) |
| `AZHAI_SKIP_SIGNATURE` | `0` |
| `AZHAI_DEBUG_TRANSCRIPTS` | `0` (never log what real callers say) |
| `GOOGLE_SERVICE_ACCOUNT_JSON` | `base64:…` (below), not a Windows path |
| `DATABASE_URL` | the Supabase session pooler URL (same as on your PC) |
| `REDIS_URL` | leave empty: the compose file sets it |
| `SMS_ENABLED` / `CALLS_ENABLED` | `1` / `1` for real SMS and follow-up calls |
| `AZHAI_OWNER_PHONES` | the number that should get the owner alerts |

The Google key as one line: on your **PC**, in PowerShell, this copies it to the clipboard (it is
never shown on screen); then paste it after `GOOGLE_SERVICE_ACCOUNT_JSON=` in the server's `.env`:

```powershell
"base64:" + [Convert]::ToBase64String([IO.File]::ReadAllBytes("$HOME\git\azhai-secrets\sheets-key.json")) | Set-Clipboard
```

## A4. Start it

```bash
getent hosts azhai.mulecraft.in                       # must print the server's IP; if not, wait for DNS
docker compose -f docker-compose.server.yml up -d --build
docker compose -f docker-compose.server.yml ps        # azhai "healthy", redis "healthy", caddy "running"
docker compose -f docker-compose.server.yml logs azhai | grep "azhai ready"
curl https://azhai.mulecraft.in/healthz?deep=1        # {"ok": true, ... "redis": "ok", "postgres": "ok", "google_sheet": "connected"}
```

## A5. Point the Twilio number at it

Twilio console → Phone Numbers → +1 559 648 9267 → Voice configuration → "A call comes in":
Webhook `https://azhai.mulecraft.in/voice`, HTTP POST → Save. Call the number (or
`python scripts/call_me.py +91…` on your PC, after setting `PUBLIC_BASE_URL` there too). ngrok is no
longer needed.

## A6. Make sure it runs alone until 16 Feb

- [ ] **Reboot test:** `sudo reboot`, wait a minute, then `curl https://azhai.mulecraft.in/healthz?deep=1`
      answers `"ok": true` again without anyone starting anything.
- [ ] **Uptime monitor:** a free monitor (e.g. UptimeRobot) on `https://azhai.mulecraft.in/healthz?deep=1`
      every 5 minutes, emailing at least two people. It answers 503 when Redis, Supabase or the Sheet
      is unreachable.
- [ ] **Twilio balance** enough for the judges' calls and SMS until mid-February (check the per-minute
      price of ConversationRelay); turn on auto-recharge or a low-balance email if allowed.
- [ ] **Anthropic** credit enough, and the API key will not be rotated or deleted before 16 Feb.
- [ ] **Supabase** project not on a plan that pauses for inactivity during judging (check the dashboard).
- [ ] One test call in each language (Tamil, English, Hindi) and one booking that reaches the Sheet.
- [ ] Nobody runs the app from a PC with the same number at the same time.

## A7. Day to day

```bash
cd /opt/azhai
docker compose -f docker-compose.server.yml logs -f azhai          # live logs (Ctrl+C to stop watching)
git pull && docker compose -f docker-compose.server.yml up -d --build   # a new version
docker compose -f docker-compose.server.yml restart azhai          # after changing .env
docker compose -f docker-compose.server.yml down                   # stop everything
```

A restart lets calls in progress finish first (up to 100 seconds).

## A8. If something is wrong

| What you see | Usually means |
|---|---|
| `curl https://…` fails, caddy logs say "certificate" or "challenge" | the subdomain does not point at this server yet, or port 80 is closed |
| Twilio error 11200 / "application error" on calls | the app is down or the webhook URL is wrong: check `ps` and `healthz` |
| Twilio gets **403** from `/voice` | `PUBLIC_BASE_URL` is not exactly the address in Twilio (https, no trailing `/`) |
| `azhai` keeps restarting | a setting is missing: `docker compose -f docker-compose.server.yml logs azhai` says which |
| `"postgres": "failed"` in healthz | `DATABASE_URL` wrong, or the direct (IPv6) Supabase address instead of the pooler |

# B. Fly.io (alternative)

`fly.toml` runs one always-on machine in Singapore (`sin`, the same region as the Supabase database)
that never sleeps.

Prerequisites: a Fly.io account with billing set up, the Supabase `DATABASE_URL`, the Google
Sheet ID and its service-account key, the Twilio number and auth token, an LLM key.
Commands are for Windows PowerShell, run in the `azhai` folder.

## B1. Install flyctl and sign in

```powershell
pwsh -Command "iwr https://fly.io/install.ps1 -useb | iex"    # or `powershell` if pwsh is missing
fly auth login
```

## B2. Create the app

Pick a unique name and put it in `fly.toml` (`app = "…"`). It becomes `https://<name>.fly.dev`.

```powershell
fly apps create <name>
```

## B3. Secrets (never in the repo or fly.toml)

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
`AZHAI_STORAGE` is not set, so water cans and puncture go to the Sheet and doctor and car
service to Postgres, as each pack's manifest says.

**Redis (LLD §4):** with one machine, sessions can stay in memory (leave `REDIS_URL` unset). To run
more than one machine, add a managed Redis (for example Upstash) and set `REDIS_URL`; the app
refuses to start if `REDIS_URL` is set but unreachable.

## B4. Deploy and check

```powershell
fly deploy
fly logs                                   # look for: azhai ready: … outbox=postgres
curl https://<name>.fly.dev/healthz?deep=1 # {"ok": true, … "postgres": "ok", "google_sheet": "connected"}
```

## B5. Point the Twilio number at it

Twilio console → Phone Numbers → your number → Voice configuration → "A call comes in":
Webhook `https://<name>.fly.dev/voice`, HTTP POST → Save. Call the number.

## B6. Day to day

- New version: `fly deploy` (calls in progress get up to 100 s to finish: `kill_timeout`).
- Logs: `fly logs`. Status: `fly status`.
- Pause everything (stops billing for compute): `fly scale count 0`; resume with `fly scale count 1`.
- Costs: one shared-cpu-1x machine with 512 MB, always on; check the current rate for `sin` on
  https://fly.io/pricing before deploying.

## Without Supabase: docker compose with its own Postgres

`docker compose up --build` (the plain `docker-compose.yml`) runs the core with its own Redis and
Postgres. For a server, prefer `docker-compose.server.yml` (section A), which adds HTTPS. Without
`GOOGLE_SHEET_ID`, set `AZHAI_STORAGE=postgres` so the order packs use Postgres too; bookings are
then not copied to a Sheet.
