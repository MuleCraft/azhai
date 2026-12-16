"""Doctor pack: slot booking. Free times come from opening hours minus bookings, and two
callers can never both get the same appointment (atomic reserve)."""
import asyncio
import json
import os
from datetime import datetime
from zoneinfo import ZoneInfo

os.environ["AZHAI_SKIP_SIGNATURE"] = "1"
os.environ["PUBLIC_BASE_URL"] = "https://azhai.example.com"

import pytest  # noqa: E402

from adapters.storage.memory import MemoryStorage  # noqa: E402
from core.app import make_storage  # noqa: E402
from core.config import Settings  # noqa: E402
from core.outbox import Outbox  # noqa: E402
from core.packs import PackError, load_pack  # noqa: E402
from core.tools import ToolRuntime  # noqa: E402
from core.turn_loop import Session  # noqa: E402

# Thursday 10 Dec 2026, 09:00 in Chennai
NOW = datetime(2026, 12, 10, 9, 0, tzinfo=ZoneInfo("Asia/Kolkata"))
PACK = load_pack("doctor")


def runtime(storage=None):
    return ToolRuntime(PACK, storage or MemoryStorage(), Outbox(), "clinic1", clock=lambda: NOW)


def caller(n=1):
    return Session(f"CA{n}", "en-IN", PACK, caller=f"+91980000000{n}")


async def book(rt, s, day, time, name="Ravi"):
    await rt.run("collect_slots", {"patient_name": name, "specialty": "general physician", "appointment_date": day, "appointment_time": time}, s)
    return await rt.run("create_request", {"caller_confirmed": True}, s)


def test_pack_is_valid_and_refuses_sheets():
    assert PACK.shape == "slot" and PACK.storage == "postgres" and "find_free_slots" in [
        t["name"] for t in runtime().definitions()]
    with pytest.raises(RuntimeError, match="needs atomic reserve"):
        make_storage(Settings(storage_override="sheets"), PACK)


def test_a_slot_pack_without_opening_hours_is_rejected(tmp_path, monkeypatch):
    import core.packs as packs
    (tmp_path / "bad").mkdir()
    (tmp_path / "bad" / "manifest.yaml").write_text(
        "id: bad\ntitle: Bad\nservice_type: bad\nlocales: [en-IN]\ngreeting: {en-IN: hi}\nshape: slot\n"
        "slots: [{name: appointment_date, prompt: d, type: date}]\n", encoding="utf-8")
    monkeypatch.setattr(packs, "PACKS_DIR", tmp_path)
    with pytest.raises(PackError, match="needs a schedule"):
        packs.load_pack("bad")


def test_system_prompt_tells_the_model_today_and_the_hours():
    system = caller().history[0]["content"]
    assert "Today is" in system and "find_free_slots" in system
    assert "cardiology (Dr. Arjun Menon, heart specialist): Monday 17:00-20:00" in system


async def test_free_times_follow_opening_hours_and_bookings():
    rt, s = runtime(), caller()
    r = await rt.run("find_free_slots", {"specialty": "general physician", "date": "2026-12-12"}, s)           # Saturday: mornings only
    assert r["ok"] and r["free_times"][0] == "10:00" and r["free_times"][-1] == "12:45" and len(r["free_times"]) == 12
    assert (await book(rt, s, "2026-12-12", "10:15"))["ok"]
    r = await rt.run("find_free_slots", {"specialty": "general physician", "date": "2026-12-12"}, caller(2))
    assert "10:15" not in r["free_times"] and len(r["free_times"]) == 11


async def test_today_only_offers_times_at_least_30_minutes_ahead():
    r = await runtime().run("find_free_slots", {"specialty": "general physician", "date": "2026-12-10"}, caller())
    assert r["free_times"][0] == "10:00"
    late = ToolRuntime(PACK, MemoryStorage(), Outbox(), "c", clock=lambda: NOW.replace(hour=12, minute=20))
    r = await late.run("find_free_slots", {"specialty": "general physician", "date": "2026-12-10"}, caller())
    assert r["free_times"][:2] == ["17:00", "17:15"]


async def test_closed_day_suggests_the_next_open_days():
    r = await runtime().run("find_free_slots", {"specialty": "general physician", "date": "2026-12-13"}, caller())     # Sunday
    assert not r["ok"] and "closed on Sundays" in r["problem"]
    assert [d["weekday"] for d in r["next_days_with_free_times"]] == ["Monday", "Tuesday", "Wednesday"]


@pytest.mark.parametrize("day,time,problem", [
    ("2026-12-09", "10:00", "already passed"),
    ("2027-01-30", "10:00", "14 days ahead"),
    ("2026-12-13", "10:00", "closed on Sundays"),
    ("2026-12-11", "14:00", "no appointment starts at 14:00"),
    ("2026-12-11", "10:20", "no appointment starts at 10:20"),
])
async def test_bad_dates_and_times_are_explained(day, time, problem):
    rt, s = runtime(), caller()
    r = await rt.run("collect_slots", {"specialty": "general physician", "appointment_date": day, "appointment_time": time}, s)
    assert not r["ok"] and problem in r["problems"][0]
    assert "appointment_time" not in s.slots


async def test_spoken_times_are_understood():
    rt, s = runtime(), caller()
    r = await rt.run("collect_slots", {"specialty": "general physician", "appointment_date": "2026-12-11", "appointment_time": "5:30 pm"}, s)
    assert r["ok"] and s.slots["appointment_time"] == "17:30"


async def test_a_taken_time_is_refused_with_the_nearest_free_ones():
    rt = runtime()
    assert (await book(rt, caller(1), "2026-12-11", "10:15"))["ok"]
    s2 = caller(2)
    r = await rt.run("collect_slots", {"specialty": "general physician", "appointment_date": "2026-12-11", "appointment_time": "10:15"}, s2)
    assert not r["ok"] and "already booked" in r["problems"][0]
    assert r["nearest_free_times"] == ["10:00", "10:30", "10:45"]


async def test_booking_saves_the_slot_and_queues_the_sms():
    rt, s = runtime(), caller()
    r = await book(rt, s, "2026-12-11", "17:30", name="Meena")
    assert r["ok"] and r["reference"].startswith("DR")
    [row] = rt.storage.rows.values()
    assert row["slot_key"] == "2026-12-11T17:30|general physician" and row["payload"]["patient_name"] == "Meena"
    assert "2026-12-11" in rt.outbox.items[0]["req"]["sms_text"] and "17:30" in rt.outbox.items[0]["req"]["sms_text"]


async def test_same_caller_can_book_two_different_times_but_not_the_same_twice():
    rt, s = runtime(), caller()
    assert (await book(rt, s, "2026-12-11", "10:00", "A"))["ok"]
    assert (await book(rt, s, "2026-12-11", "10:15", "B"))["ok"]
    assert not (await book(rt, s, "2026-12-11", "10:00", "C"))["ok"]
    assert len(rt.storage.rows) == 2


async def race(rt, n=10):
    """All callers pick 11:00 while it is still free, then all say yes at the same moment."""
    sessions = [caller(i) for i in range(n)]
    for i, s in enumerate(sessions):
        r = await rt.run("collect_slots", {"patient_name": f"P{i}", "specialty": "general physician", "appointment_date": "2026-12-11",
                                           "appointment_time": "11:00"}, s)
        assert r["ok"]
    return await asyncio.gather(*[rt.run("create_request", {"caller_confirmed": True}, s) for s in sessions])


async def test_ten_callers_race_for_one_slot_exactly_one_wins():
    results = await race(runtime())
    assert sum(r["ok"] for r in results) == 1
    losers = [r for r in results if not r["ok"]]
    # Each loser is stopped either by the re-check or by the atomic reserve, and always gets alternatives.
    assert all(("just booked by another caller" in r["error"] or "already booked" in r["error"])
               and r["nearest_free_times"] == ["10:45", "11:15", "10:30"] for r in losers)


# ---- the same rules on real Postgres (skipped unless AZHAI_TEST_DATABASE_URL is set)

PG_URL = os.getenv("AZHAI_TEST_DATABASE_URL")
needs_pg = pytest.mark.skipif(not PG_URL, reason="set AZHAI_TEST_DATABASE_URL to run Postgres tests")


@pytest.fixture
async def pg():
    from adapters.storage.postgres import PostgresStorage
    store = PostgresStorage(PG_URL)
    await store.start()
    await store.pool.execute("TRUNCATE requests, slot_reservations")
    yield store
    await store.stop()


@needs_pg
async def test_postgres_race_exactly_one_booking(pg):
    rt = runtime(pg)
    results = await race(rt)
    assert sum(r["ok"] for r in results) == 1
    assert any("just booked by another caller" in r.get("error", "") for r in results)   # the reserve did the work
    assert len(await pg.query({"tenant_id": "clinic1", "service_type": "doctor"})) == 1


@needs_pg
async def test_postgres_record_round_trip(pg):
    rt, s = runtime(pg), caller()
    ref = (await book(rt, s, "2026-12-12", "10:30", name="Lakshmi"))["reference"]
    [row] = await pg.query({"tenant_id": "clinic1", "service_type": "doctor", "ref": ref.lower()})
    assert row["payload"] == {"patient_name": "Lakshmi", "specialty": "general physician",
                              "appointment_date": "2026-12-12", "appointment_time": "10:30"}
    assert row["slot_key"] == "2026-12-12T10:30|general physician" and row["status"] == "Booked"
    await pg.create(row | {"payload": row["payload"]})                         # same request_id: no duplicate
    await pg.update_status(row["request_id"], None, "SM1")                   # SMS sent: status untouched
    got = await pg.get(row["request_id"])
    assert got["status"] == "Booked" and got["external_ref"] == "SM1" and got["updated_at"]
    await pg.update_status(row["request_id"], "Completed")
    assert (await pg.get(row["request_id"]))["status"] == "Completed"
    free = await rt.run("find_free_slots", {"specialty": "general physician", "date": "2026-12-12"}, caller(2))
    assert "10:30" not in free["free_times"]
    status = await rt.run("check_request_status", {"reference": ref}, s)
    assert status["ok"] and json.dumps(status, ensure_ascii=False).count("Lakshmi") == 1


@needs_pg
async def test_postgres_a_cancelled_booking_frees_its_slot(pg):
    rt = runtime(pg)
    ref = (await book(rt, caller(), "2026-12-12", "10:30", name="Lakshmi"))["reference"]
    assert not (await book(rt, caller(2), "2026-12-12", "10:30", name="Meena"))["ok"]       # taken
    [row] = await pg.query({"tenant_id": "clinic1", "service_type": "doctor", "ref": ref})
    await pg.update_status(row["request_id"], "Cancelled")                                    # staff cancel it
    assert (await book(rt, caller(3), "2026-12-12", "10:30", name="Meena"))["ok"]            # bookable again


@needs_pg
async def test_postgres_get_is_scoped_by_tenant(pg):
    rt = runtime(pg)
    ref = (await book(rt, caller(), "2026-12-12", "10:30", name="Lakshmi"))["reference"]
    [row] = await pg.query({"tenant_id": "clinic1", "service_type": "doctor", "ref": ref})
    assert (await pg.get(row["request_id"], tenant_id="clinic1"))["ref"] == ref
    assert await pg.get(row["request_id"], tenant_id="another-clinic") is None
    assert await pg.get(row["request_id"]) is not None                     # no tenant given: as before


@needs_pg
async def test_postgres_holds_retry_expiry_release_and_old_rows(pg):
    import uuid
    r1, r2, r3 = (str(uuid.uuid4()) for _ in range(3))
    assert await pg.reserve("k", r1)
    assert await pg.reserve("k", r1)                     # the same request again
    assert not await pg.reserve("k", r2)
    await pg.pool.execute("UPDATE slot_reservations SET held_until = now() - interval '1 second'")
    assert await pg.reserve("k", r2)                     # r1 never saved and its hold ran out
    await pg.release("k", r2)                            # r2 hung up
    assert await pg.reserve("k", r3)
    # a row from before holders existed: freed once no active booking uses that slot
    await pg.pool.execute("INSERT INTO slot_reservations (slot_key) VALUES ('clinic1:doctor:2026-12-12T09:00')")
    assert await pg.reserve("clinic1:doctor:2026-12-12T09:00", r1)


async def test_missing_database_url_fails_at_startup():
    from adapters.storage.postgres import PostgresStorage
    with pytest.raises(RuntimeError, match="DATABASE_URL"):
        await PostgresStorage("").start()


# ---- specialties: one calendar per specialist

async def test_specialty_is_asked_before_the_date_is_checked():
    rt, s = runtime(), caller()
    r = await rt.run("collect_slots", {"patient_name": "Ravi", "appointment_date": "2026-12-15"}, s)   # a Tuesday
    assert r["ok"] and "ask for the specialty first" in r["note"] and "specialty" in r["missing"]
    r = await rt.run("collect_slots", {"specialty": "cardiology"}, s)            # cardiology: Mon/Wed/Fri only
    assert not r["ok"] and "closed on Tuesdays" in r["problems"][0] and "appointment_date" not in s.slots


async def test_each_specialist_has_their_own_days_and_slot_length():
    rt, s = runtime(), caller()
    r = await rt.run("find_free_slots", {"date": "2026-12-14"}, s)              # no specialty yet
    assert not r["ok"] and "general physician" in r["options"]
    r = await rt.run("find_free_slots", {"specialty": "cardiology", "date": "2026-12-14"}, s)   # Monday evening
    assert r["free_times"][:3] == ["17:00", "17:20", "17:40"]
    r = await rt.run("collect_slots", {"specialty": "cardiology", "appointment_date": "2026-12-14",
                                       "appointment_time": "17:10"}, s)
    assert not r["ok"] and "every 20 minutes" in r["problems"][0]


async def test_two_specialists_can_both_see_patients_at_ten():
    rt = runtime()
    for n, spec in enumerate(["orthopaedics", "general physician", "paediatrics"], 1):
        s = caller(n)
        await rt.run("collect_slots", {"patient_name": f"P{n}", "specialty": spec, "appointment_date": "2026-12-15",
                                       "appointment_time": "10:00"}, s)
        assert (await rt.run("create_request", {"caller_confirmed": True}, s))["ok"], spec
    s = caller(9)
    r = await rt.run("collect_slots", {"patient_name": "Q", "specialty": "orthopaedics",
                                       "appointment_date": "2026-12-15", "appointment_time": "10:00"}, s)
    assert not r["ok"] and "already booked" in r["problems"][0] and r["nearest_free_times"][0] == "10:20"


async def test_bookings_from_before_specialties_count_for_the_general_physician():
    store = MemoryStorage()
    await store.create({"request_id": "old", "ref": "DR0001", "tenant_id": "clinic1", "service_type": "doctor",
                        "status": "Booked", "payload": {}, "slot_key": "2026-12-11T17:45"})
    rt = runtime(store)
    gp = await rt.run("find_free_slots", {"specialty": "general physician", "date": "2026-12-11"}, caller())
    cardio = await rt.run("find_free_slots", {"specialty": "cardiology", "date": "2026-12-11"}, caller())
    assert "17:45" not in gp["free_times"] and "17:40" in cardio["free_times"]


def test_the_receptionist_maps_body_parts_and_never_picks_from_symptoms():
    p = PACK.system_prompt
    assert "heart -> cardiology" in p and "do not choose a specialist for them" in p
    assert "Dr. Arjun Menon" in p


def test_resource_values_must_match_the_specialty_list(tmp_path, monkeypatch):
    import core.packs as packs
    src = (packs.PACKS_DIR / "doctor" / "manifest.yaml").read_text(encoding="utf-8")
    (tmp_path / "doc2").mkdir()
    (tmp_path / "doc2" / "manifest.yaml").write_text(src.replace("dermatology]", "dermatology, dentistry]"), encoding="utf-8")
    (tmp_path / "doc2" / "prompt.md").write_text("x", encoding="utf-8")
    monkeypatch.setattr(packs, "PACKS_DIR", tmp_path)
    with pytest.raises(PackError, match="must match the resources exactly"):
        packs.load_pack("doc2")
