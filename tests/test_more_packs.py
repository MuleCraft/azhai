"""Mobile puncture and car service/wash: more services as config on the same engine."""
import asyncio
import os
from datetime import datetime
from zoneinfo import ZoneInfo

os.environ["AZHAI_SKIP_SIGNATURE"] = "1"

import pytest  # noqa: E402

from adapters.storage.memory import MemoryStorage  # noqa: E402
from core.menu import CallMenu  # noqa: E402
from core.outbox import Outbox  # noqa: E402
from core.packs import load_pack  # noqa: E402
from core.router import keyword_label  # noqa: E402
from core.tools import ToolRuntime  # noqa: E402
from core.turn_loop import Session  # noqa: E402

ALL = ["water_can", "puncture", "doctor", "car_service"]
PACKS = [load_pack(p) for p in ALL]
NOW = datetime(2026, 12, 10, 8, 0, tzinfo=ZoneInfo("Asia/Kolkata"))      # Thursday morning


def test_all_services_load_with_menu_names_in_every_language():
    for p in PACKS:
        assert p.menu and all(p.menu.name.get(loc) for loc in ("en-IN", "ta-IN", "hi-IN")), p.id
        assert p.greeting_returning and p.statuses


@pytest.mark.parametrize("said,service", [
    ("I need 2 water cans", "water_can"),
    ("my bike has a flat tyre", "puncture"), ("எனக்கு பஞ்சர் ஆயிடுச்சு", "puncture"),
    ("water wash for my car", "car_service"), ("கார் சர்வீஸ் பண்ணனும்", "car_service"),
    ("I want to see a doctor", "doctor"),
])
def test_keyword_routing_across_the_services(said, service):
    assert keyword_label(said, PACKS, ["ta-IN", "en-IN"]) == service


def test_service_list_names_all_four():
    q = CallMenu(PACKS, ["en-IN"]).question()
    assert q == ("I can help you with water can delivery, puncture repair, "
                 "a doctor appointment and car service. What do you need today?")


# ---- puncture

async def test_puncture_request_and_the_road_safety_rule():
    rt = ToolRuntime(load_pack("puncture"), MemoryStorage(), Outbox(), "t1")
    s = Session("CA", "ta-IN", rt.pack, caller="+919800000002")
    r = await rt.run("collect_slots", {"customer_name": "Ravi", "vehicle_type": "Scooter",
                                       "location": "Near Thendral Nagar bus stop", "when": "now"}, s)
    assert r["ok"] and r["missing"] == []
    assert (await rt.run("create_request", {"caller_confirmed": True}, s))["reference"].startswith("PS")
    assert "call 112" in rt.pack.system_prompt
    assert [sl.name for sl in rt.pack.slots if sl.remember] == ["customer_name"]       # location changes each time


# ---- car service: sessions with room for 6 cars

def car_runtime(storage=None):
    return ToolRuntime(load_pack("car_service"), storage or MemoryStorage(), Outbox(), "garage", clock=lambda: NOW)


async def book_car(rt, n, time="09:00", day="2026-12-11"):
    s = Session(f"CA{n}", "en-IN", rt.pack, caller=f"+91980000{n:04d}")
    r = await rt.run("collect_slots", {"customer_name": f"C{n}", "car_model": "Maruti Swift", "service_kind": "water_wash",
                                       "appointment_date": day, "appointment_time": time}, s)
    if not r["ok"]:
        return r
    return await rt.run("create_request", {"caller_confirmed": True}, s)


async def test_a_session_takes_six_cars_then_offers_the_other_session():
    rt = car_runtime()
    for n in range(6):
        assert (await book_car(rt, n))["ok"]
    seventh = await book_car(rt, 6)
    assert not seventh["ok"] and "already booked" in seventh["problems"][0]
    assert seventh["nearest_free_times"] == ["14:00"]
    free = await rt.run("find_free_slots", {"date": "2026-12-11"}, Session("CA", "en-IN", rt.pack))
    assert free["free_times"] == ["14:00"]


async def test_ten_cars_racing_for_six_places_never_overbook():
    rt = car_runtime()
    sessions = []
    for n in range(10):
        s = Session(f"CA{n}", "en-IN", rt.pack, caller=f"+91980000{n:04d}")
        assert (await rt.run("collect_slots", {"customer_name": f"C{n}", "car_model": "Swift", "service_kind": "both",
                                               "appointment_date": "2026-12-11", "appointment_time": "14:00"}, s))["ok"]
        sessions.append(s)
    results = await asyncio.gather(*[rt.run("create_request", {"caller_confirmed": True}, s) for s in sessions])
    assert sum(r["ok"] for r in results) == 6 and len(rt.storage.rows) == 6


async def test_garage_is_closed_on_sunday_and_sessions_only():
    rt = car_runtime()
    s = Session("CA", "en-IN", rt.pack)
    r = await rt.run("collect_slots", {"appointment_date": "2026-12-13"}, s)
    assert not r["ok"] and "closed on Sundays" in r["problems"][0]
    r = await rt.run("collect_slots", {"appointment_date": "2026-12-11", "appointment_time": "10:30"}, s)
    assert not r["ok"] and "no appointment starts at 10:30" in r["problems"][0]


PG_URL = os.getenv("AZHAI_TEST_DATABASE_URL")


@pytest.mark.skipif(not PG_URL, reason="set AZHAI_TEST_DATABASE_URL to run Postgres tests")
async def test_postgres_capacity_race():
    from adapters.storage.postgres import PostgresStorage
    store = PostgresStorage(PG_URL)
    await store.start()
    await store.pool.execute("TRUNCATE requests, slot_reservations")
    try:
        rt = car_runtime(store)
        results = await asyncio.gather(*[book_car(rt, n, "14:00") for n in range(10)])
        assert sum(r["ok"] for r in results) == 6
        assert await store.pool.fetchval("SELECT count(*) FROM slot_reservations") == 6
    finally:
        await store.stop()


async def test_clear_words_are_routed_without_asking_the_model():
    from core.router import ServiceRouter

    class NoModel:
        async def stream_chat(self, messages, tools=None):
            raise AssertionError("the model should not be asked")
            yield

    router = ServiceRouter(NoModel(), PACKS, ["ta-IN", "en-IN"])
    assert await router.route("வாட்டர் கேன் புக் பண்ணணும்") == "water_can"
    assert await router.route("I want to see a doctor") == "doctor"
    assert await router.route("Tamil") == "language:ta-IN"


@pytest.mark.parametrize("said,saved", [
    ("Scooty", "scooter"), ("கூட்டி", "scooter"), ("ஸ்கூட்டி", "scooter"), ("activa", "scooter"),
    ("two wheeler", "bike"), ("பைக்", "bike"), ("ஆட்டோ", "auto"), ("Car", "car"),
])
def test_everyday_words_for_a_choice_are_saved_as_the_value(said, saved):
    assert load_pack("puncture").slot("vehicle_type").validate_value(said) == (saved, None)


def test_an_unknown_word_asks_the_model_to_map_it():
    v, problem = load_pack("puncture").slot("vehicle_type").validate_value("lorry")
    assert v is None and "map what the caller said to the closest one" in problem


def test_aliases_are_in_the_prompt_and_the_tool():
    pack = load_pack("puncture")
    prompt = Session("CA", "ta-IN", pack).history[0]["content"]
    assert "scooter = scooty" in prompt and "ஸ்கூட்டி/கூட்டி = scooty" in prompt
    schema = pack.slot("vehicle_type").json_schema()
    assert schema["enum"] == ["bike", "scooter", "auto", "car"] and "scooty" in schema["description"]
    assert load_pack("doctor").slot("specialty").validate_value("heart doctor") == ("cardiology", None)
    assert load_pack("car_service").slot("service_kind").validate_value("வாஷ்") == ("water_wash", None)


def test_an_alias_for_an_unknown_value_is_refused(tmp_path, monkeypatch):
    import shutil
    import core.packs as packs
    src = packs.PACKS_DIR / "puncture"
    shutil.copytree(src, tmp_path / "puncture")
    m = tmp_path / "puncture" / "manifest.yaml"
    m.write_text(m.read_text(encoding="utf-8").replace("car: [four wheeler", "lorry: [four wheeler"), encoding="utf-8")
    monkeypatch.setattr(packs, "PACKS_DIR", tmp_path)
    with pytest.raises(Exception, match="alias for unknown value lorry"):
        packs.load_pack("puncture")


def test_puncture_says_where_the_mechanic_comes():
    pack = load_pack("puncture")
    prompt = Session("CA", "ta-IN", pack).history[0]["content"]
    assert "Service area: from the Old Bus Stand to the Railway Station" in prompt
    assert "first say in one short sentence where the mechanic comes" in prompt
    assert any("Which areas does the mechanic come to?" == f.q for f in pack.faq)
