"""scripts/demo.py: the take configs and the reset before each take (demo video)."""
from __future__ import annotations

import asyncio
import os
import sys
from datetime import date
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import demo  # noqa: E402

from core.packs import load_pack  # noqa: E402


def test_make_env_keeps_secrets_and_sets_each_take(tmp_path):
    base = tmp_path / ".env"
    base.write_text("# comment\nTWILIO_AUTH_TOKEN=secret123\nAZHAI_PACK=doctor\nAZHAI_MENU_LANGUAGES=ta-IN,en-IN\n",
                    encoding="utf-8")
    demo.make_env(base, tmp_path)
    a = demo.read_env(tmp_path / ".env.take-a")
    d = demo.read_env(tmp_path / ".env.take-d")
    assert a["TWILIO_AUTH_TOKEN"] == d["TWILIO_AUTH_TOKEN"] == "secret123"     # copied, never retyped
    assert a["AZHAI_PACK"] == "water_can" and a["AZHAI_DEFAULT_LOCALE"] == "ta-IN"
    assert d["AZHAI_PACK"] == "water_can,doctor" and d["AZHAI_MENU_LANGUAGES"].startswith("en-IN")
    assert a["AZHAI_TENANT"] == d["AZHAI_TENANT"] == "demo"
    assert (tmp_path / ".env.take-a").read_text(encoding="utf-8").count("AZHAI_PACK=") == 1
    assert a.get("AZHAI_SKIP_SIGNATURE", "0") == "0"                  # real calls keep signature checks
    for name in (".env.sim-a", ".env.sim-d"):                         # simulator practice never texts anyone
        sim = demo.read_env(tmp_path / name)
        assert sim["AZHAI_SKIP_SIGNATURE"] == "1" and sim["SMS_ENABLED"] == sim["CALLS_ENABLED"] == "0"
        assert sim["AZHAI_TENANT"] == "demo"


def test_take_files_are_ignored_by_git():
    ignore = (Path(__file__).resolve().parent.parent / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert ".env.*" in ignore and "!.env.example" in ignore


def test_saturday_refused_because_clinic_is_closed_on_sunday():
    doctor = load_pack("doctor")
    with pytest.raises(SystemExit, match="closed"):
        demo.booking_day(doctor, date(2026, 12, 26), None)          # a Saturday: tomorrow is Sunday
    assert demo.booking_day(doctor, date(2026, 12, 24), None) == date(2026, 12, 25)


def test_doctor_samples_take_tomorrow_ten_and_use_made_up_numbers():
    doctor = load_pack("doctor")
    recs = demo.sample_records(doctor, date(2027, 1, 5), "demo")     # a Tuesday
    ten = [r for r in recs if r["slot_key"] == "2027-01-05T10:00|general physician"]
    assert len(ten) == 1 and ten[0]["payload"]["patient_name"] == "Ravi Kumar"
    assert all(r["caller"].startswith("+9100000") for r in recs)
    assert len({r["ref"] for r in recs}) == len(recs)
    ortho = next(r for r in recs if r["payload"]["specialty"] == "orthopaedics")
    assert ortho["payload"]["appointment_date"] == "2027-01-05"        # orthopaedics works Tuesdays


def test_reset_refuses_the_default_tenant(tmp_path):
    env = tmp_path / ".env"
    env.write_text("AZHAI_PACK=doctor\n", encoding="utf-8")
    with pytest.raises(SystemExit, match="demo tenant"):
        asyncio.run(demo.reset(env, None, apply=True))


PG = os.getenv("AZHAI_TEST_DATABASE_URL")


@pytest.mark.skipif(not PG, reason="needs AZHAI_TEST_DATABASE_URL")
def test_reset_on_postgres_deletes_only_demo_rows_and_blocks_ten(tmp_path, monkeypatch):
    from adapters.storage.postgres import SCHEMA, PostgresStorage
    from core.tools import ToolRuntime  # noqa: F401  (import check only)

    env = tmp_path / ".env.take-d"
    env.write_text(f"AZHAI_PACK=doctor\nAZHAI_TENANT=demo\nDATABASE_URL={PG}\n", encoding="utf-8")
    calls = []
    monkeypatch.setattr(demo, "sheet_reset", lambda *a: calls.append(a))

    async def run():
        s = PostgresStorage(PG)
        await s.start()
        await s.pool.execute(SCHEMA)
        await s.pool.execute("DELETE FROM requests WHERE tenant_id IN ('demo', 'keepme')")
        keep = {"request_id": "11111111-1111-1111-1111-111111111111", "ref": "DR1111", "tenant_id": "keepme",
                "service_type": "doctor", "status": "Booked", "caller": "+911", "payload": {}}
        old = {**keep, "request_id": "22222222-2222-2222-2222-222222222222", "tenant_id": "demo"}
        await s.create(keep)
        await s.create(old)
        await demo.reset(env, date(2027, 1, 5), apply=False)                # dry run changes nothing
        assert await s.pool.fetchval("SELECT count(*) FROM requests WHERE tenant_id='demo'") == 1
        await demo.reset(env, date(2027, 1, 5), apply=True)
        await demo.reset(env, date(2027, 1, 5), apply=True)                 # twice: still 3, not 6
        rows = await s.query({"tenant_id": "demo", "service_type": "doctor"})
        assert len(rows) == 3 and old["request_id"] not in {r["request_id"] for r in rows}
        assert await s.get(keep["request_id"])                              # other tenants untouched
        # 10:00 is really taken: a caller's reserve of that slot fails
        assert not await s.reserve("demo:doctor:2027-01-05T10:00|general physician",
                                   "33333333-3333-3333-3333-333333333333")
        assert await s.reserve("demo:doctor:2027-01-05T10:15|general physician",
                               "33333333-3333-3333-3333-333333333333")
        await s.pool.execute("DELETE FROM requests WHERE tenant_id IN ('demo', 'keepme')")
        await s.pool.execute("DELETE FROM slot_reservations WHERE slot_key LIKE 'demo:%'")
        await s.stop()
    asyncio.run(run())
    assert calls == []          # no GOOGLE_SHEET_ID: the Sheet is not touched


@pytest.mark.skipif(not PG, reason="needs AZHAI_TEST_DATABASE_URL")
def test_clean_after_recording_removes_every_demo_row_even_on_saturday(tmp_path, monkeypatch):
    from adapters.storage.postgres import PostgresStorage

    env = tmp_path / ".env.take-d"
    env.write_text(f"AZHAI_PACK=doctor\nAZHAI_TENANT=demo\nDATABASE_URL={PG}\n", encoding="utf-8")
    monkeypatch.setattr(demo, "sheet_reset", lambda *a: None)
    monkeypatch.setattr(demo, "booking_day", lambda *a: (_ for _ in ()).throw(AssertionError("not used")))

    async def run():
        s = PostgresStorage(PG)
        await s.start()
        for rec in demo.sample_records(load_pack("doctor"), date(2027, 1, 5), "demo"):
            await s.create(rec)
        await demo.reset(env, None, apply=True, seed=False)
        assert await s.pool.fetchval("SELECT count(*) FROM requests WHERE tenant_id='demo'") == 0
        assert await s.reserve("demo:doctor:2027-01-05T10:00|general physician",
                               "44444444-4444-4444-4444-444444444444")      # 10:00 is free again
        await s.pool.execute("DELETE FROM slot_reservations WHERE slot_key LIKE 'demo:%'")
        await s.stop()
    asyncio.run(run())
