"""Demo-video helper: the two take configs, and a reset to run before every take.

    python scripts/demo.py make-env                 # writes .env.take-a/-d (real calls) and .env.sim-a/-d from your .env
    python scripts/demo.py reset --env .env.take-d  # shows what it would change (nothing is changed)
    python scripts/demo.py reset --env .env.take-d --yes
    python scripts/demo.py clean --env .env.take-d --yes    # after recording: every demo row gone

Take A: Tamil water can order (water_can only, Tamil greeting, no menu).
Take D: English doctor booking (water_can + doctor, English first in the language menu).

Both takes use their own tenant, AZHAI_TENANT=demo, so a reset only ever touches demo rows: your
own test bookings (tenant "default") stay where they are, and the demo caller is always a new caller
(no "welcome back"). The reset:
  1. deletes the demo tenant's rows: Postgres requests, slot holds and outbox jobs, and their Sheet rows
  2. adds 3 made-up sample rows per service, so the Sheet does not look empty on screen
  3. pre-books tomorrow 10:00 with the general physician, so Take D hears "10 is taken" and gets 10:15

The .env.sim-a / .env.sim-d files are the same takes for free practice with scripts/simulate.py: signature
checks off (the simulator cannot sign), and no SMS and no calls, so a typed booking never texts anyone.
Use them only with ngrok stopped: with signature checks off, anyone who finds the URL could talk to it.

Sample rows are written straight to the stores, never through the outbox: no SMS, no owner alert.
Names, addresses and phone numbers are made up (+91 00000 0000x cannot be a real number).
The take files hold your secrets like .env does; .gitignore keeps .env.* out of git.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

DEMO_TENANT = "demo"
WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]

TAKES: Dict[str, Dict[str, str]] = {
    ".env.take-a": {                           # Tamil water can order
        "AZHAI_PACK": "water_can",
        "AZHAI_DEFAULT_LOCALE": "ta-IN",
        "AZHAI_MENU_LANGUAGES": "ta-IN,en-IN,hi-IN",
        "AZHAI_TENANT": DEMO_TENANT,
    },
    ".env.take-d": {                           # English doctor booking, through the menu
        "AZHAI_PACK": "water_can,doctor",
        "AZHAI_DEFAULT_LOCALE": "en-IN",
        "AZHAI_MENU_LANGUAGES": "en-IN,ta-IN,hi-IN",
        "AZHAI_TENANT": DEMO_TENANT,
    },
}
SIM_SAFE = {"AZHAI_SKIP_SIGNATURE": "1", "SMS_ENABLED": "0", "CALLS_ENABLED": "0"}   # local practice only
TAKES[".env.sim-a"] = {**TAKES[".env.take-a"], **SIM_SAFE}
TAKES[".env.sim-d"] = {**TAKES[".env.take-d"], **SIM_SAFE}

# Made-up sample rows shown in the Sheet (the rules: fictional names, no real phone numbers).
SAMPLES: Dict[str, List[Dict[str, Any]]] = {
    "water_can": [
        {"status": "Completed", "caller": "+910000000001",
         "payload": {"customer_name": "Lakshmi", "quantity": 2, "address": "4 Nehru Street, Velachery, near the bus stop"}},
        {"status": "Completed", "caller": "+910000000002",
         "payload": {"customer_name": "Arun", "quantity": 1, "address": "18 Market Road, Chromepet, opposite the temple"}},
        {"status": "In progress", "caller": "+910000000003",
         "payload": {"customer_name": "Fatima", "quantity": 3, "address": "7 Lake View Road, Medavakkam, behind the school",
                     "time_window": "evening"}},
    ],
    "doctor": [
        {"status": "Booked", "caller": "+910000000004", "time": "10:00",           # the slot Take D asks for
         "payload": {"patient_name": "Ravi Kumar", "specialty": "general physician"}},
        {"status": "Booked", "caller": "+910000000005", "time": "11:30",
         "payload": {"patient_name": "Meena", "specialty": "general physician"}},
        {"status": "Booked", "caller": "+910000000006", "time": "10:20",
         "payload": {"patient_name": "Suresh", "specialty": "orthopaedics"}},
    ],
}


def read_env(path: Path) -> Dict[str, str]:
    env: Dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            env[key.strip()] = value.strip().strip('"').strip("'")
    return env


def make_env(base: Path, root: Path) -> List[Path]:
    """Copy .env line by line and replace (or add) only the take's keys, so secrets are never retyped."""
    lines = base.read_text(encoding="utf-8").splitlines()
    written = []
    for name, overrides in TAKES.items():
        out, seen = [], set()
        for line in lines:
            key = line.split("=", 1)[0].strip() if "=" in line and not line.lstrip().startswith("#") else None
            if key in overrides:
                out.append(f"{key}={overrides[key]}")
                seen.add(key)
            else:
                out.append(line)
        missing = [k for k in overrides if k not in seen]
        if missing:
            out += ["", f"# {name}: demo take settings (scripts/demo.py make-env)"]
            out += [f"{k}={overrides[k]}" for k in missing]
        path = root / name
        path.write_text("\n".join(out) + "\n", encoding="utf-8")
        written.append(path)
    return written


def booking_day(pack: Any, today: date, wanted: Optional[date]) -> date:
    """Tomorrow (or --date), refused when the general physician does not work that day."""
    day = wanted or today + timedelta(days=1)
    hours = pack.schedule.for_resource("general physician").hours
    if not hours.get(WEEKDAYS[day.weekday()]):
        raise SystemExit(f"The clinic is closed on {day:%A %d %b}, so 'tomorrow 10:00' cannot be pre-booked. "
                         "Record the doctor take on another day (not Saturday), or pass --date YYYY-MM-DD.")
    return day


def sample_records(pack: Any, day: date, tenant: str) -> List[Dict[str, Any]]:
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    sched = pack.schedule
    out, refs = [], set()
    for s in SAMPLES.get(pack.service_type, []):
        ref = pack.new_ref()
        while ref in refs:
            ref = pack.new_ref()
        refs.add(ref)
        rec = {"request_id": str(uuid.uuid4()), "ref": ref, "tenant_id": tenant, "service_type": pack.service_type,
               "status": s["status"], "caller": s["caller"], "locale": "en-IN", "payload": dict(s["payload"]),
               "created_at": now, "updated_at": None}
        if sched and "time" in s:
            d = day
            res = s["payload"].get(sched.resource_slot) if sched.resource_slot else None
            if res:                            # a specialist works fewer days: their next working day
                hours = sched.for_resource(res).hours
                while not hours.get(WEEKDAYS[d.weekday()]):
                    d += timedelta(days=1)
            rec["payload"][sched.date_slot] = d.isoformat()
            rec["payload"][sched.time_slot] = s["time"]
            rec["slot_key"] = f"{d.isoformat()}T{s['time']}" + (f"|{res}" if sched.resource_slot else "")
        out.append(rec)
    return out


async def postgres_reset(dsn: str, tenant: str, services: List[str], seeds: List[Dict[str, Any]], apply: bool) -> None:
    from adapters.storage.postgres import SCHEMA, PostgresStorage

    store = PostgresStorage(dsn)
    await store.start()
    try:
        pool = store.pool
        await pool.execute(SCHEMA)
        n_req = await pool.fetchval("SELECT count(*) FROM requests WHERE tenant_id = $1 AND service_type = ANY($2)",
                                    tenant, services)
        print(f"  Postgres: {n_req} demo request(s) to delete in {', '.join(services)}")
        if not apply:
            return
        has_outbox = await pool.fetchval("SELECT to_regclass('outbox') IS NOT NULL")
        async with pool.acquire() as con:
            async with con.transaction():
                if has_outbox:
                    await con.execute("DELETE FROM outbox WHERE tenant_id = $1 AND service_type = ANY($2)", tenant, services)
                for svc in services:
                    await con.execute("DELETE FROM slot_reservations WHERE slot_key LIKE $1",
                                      f"{tenant}:{svc}:%")
                await con.execute("DELETE FROM requests WHERE tenant_id = $1 AND service_type = ANY($2)", tenant, services)
        for rec in seeds:
            await store.create(rec)
            if rec.get("slot_key"):
                key = f"{tenant}:{rec['service_type']}:{rec['slot_key']}"
                await store.reserve(key, rec["request_id"])
    finally:
        await store.stop()


def sheet_reset(sheet_id: str, credentials: str, tenant: str, services: List[str],
                seeds: List[Dict[str, Any]], apply: bool) -> None:
    from adapters.storage.sheets import SheetTable, open_spreadsheet

    table = SheetTable(open_spreadsheet(sheet_id, credentials))
    for svc in services:
        try:
            ws = table.ss.worksheet(svc)
        except Exception:
            print(f"  Sheet tab {svc}: not there yet (it is made on the first booking)")
            rows = []
        else:
            rows = ws.get_all_records(numericise_ignore=["all"])
        doomed = [i + 2 for i, r in enumerate(rows) if (r.get("tenant_id") or "default") == tenant]
        print(f"  Sheet tab {svc}: {len(doomed)} demo row(s) to delete, {len(rows) - len(doomed)} other row(s) kept")
        if apply and doomed:
            for row in sorted(doomed, reverse=True):           # bottom up, so row numbers stay right
                ws.delete_rows(row)
    if apply:
        for rec in seeds:
            table.append(rec["service_type"], rec)


async def reset(env_file: Path, wanted: Optional[date], apply: bool, seed: bool = True) -> None:
    """Delete the demo tenant's rows, then (seed=True) add the sample rows; seed=False is the clean-up."""
    env = read_env(env_file)
    tenant = env.get("AZHAI_TENANT", "default")
    if tenant == "default":
        raise SystemExit(f"{env_file} uses the default tenant; the reset only runs on a demo tenant "
                         "(run 'python scripts/demo.py make-env' and use .env.take-a or .env.take-d).")
    os.environ.update(env)
    from core.packs import load_pack

    packs = [load_pack(p.strip()) for p in env.get("AZHAI_PACK", "water_can").split(",") if p.strip()]
    today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
    action = "Resetting" if seed else "Cleaning up"
    print(f"{action if apply else 'Dry run (add --yes to change anything)'}: tenant '{tenant}', "
          f"packs {', '.join(p.id for p in packs)}")
    pg_services, pg_seeds, sheet_services, sheet_seeds = [], [], [], []
    for pack in packs:
        day = booking_day(pack, today, wanted) if pack.schedule and seed else today
        seeds = sample_records(pack, day, tenant) if seed else []
        kind = env.get("AZHAI_STORAGE") or pack.storage
        if kind == "memory":
            print(f"  {pack.id}: memory storage, nothing to reset (restart the server instead)")
            continue
        sheet_services.append(pack.service_type)       # Sheets is the store, or the slot pack's view
        sheet_seeds += seeds
        if kind == "postgres":
            pg_services.append(pack.service_type)
            pg_seeds += seeds
        if pack.schedule and seed:
            print(f"  {pack.id}: pre-books {day:%A %d %b} 10:00 with the general physician (Ravi Kumar)")
    if pg_services:
        if not env.get("DATABASE_URL"):
            raise SystemExit("DATABASE_URL is not set in " + str(env_file))
        await postgres_reset(env["DATABASE_URL"], tenant, pg_services, pg_seeds, apply)
    if sheet_services and env.get("GOOGLE_SHEET_ID"):
        await asyncio.to_thread(sheet_reset, env["GOOGLE_SHEET_ID"], env.get("GOOGLE_SERVICE_ACCOUNT_JSON", ""),
                                tenant, sheet_services, sheet_seeds, apply)
    if not apply:
        print("Nothing was changed. Run again with --yes.")
    elif seed:
        print("Done: the next call is a new caller, with tomorrow 10:00 taken.")
    else:
        print("Done: every demo row is gone. Start the server with --env-file .env for normal use.")


def main(argv: Optional[List[str]] = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    m = sub.add_parser("make-env", help="write the take files (.env.take-a/-d) and simulator files (.env.sim-a/-d)")
    m.add_argument("--from", dest="base", default=".env")
    r = sub.add_parser("reset", help="reset the demo tenant before a take")
    r.add_argument("--env", required=True, help=".env.take-a or .env.take-d")
    r.add_argument("--date", help="pre-book this day instead of tomorrow (YYYY-MM-DD)")
    r.add_argument("--yes", action="store_true", help="really change the data (without it: a dry run)")
    c = sub.add_parser("clean", help="after recording: delete every demo row (no sample rows)")
    c.add_argument("--env", required=True, help=".env.take-a or .env.take-d")
    c.add_argument("--yes", action="store_true", help="really delete (without it: a dry run)")
    args = ap.parse_args(argv)
    if args.cmd == "make-env":
        base = ROOT / args.base
        if not base.exists():
            raise SystemExit(f"{base} not found")
        for path in make_env(base, ROOT):
            print(f"wrote {path.name}")
    elif args.cmd == "clean":
        asyncio.run(reset(ROOT / args.env, None, args.yes, seed=False))
    else:
        wanted = date.fromisoformat(args.date) if args.date else None
        asyncio.run(reset(ROOT / args.env, wanted, args.yes))


if __name__ == "__main__":
    main()
