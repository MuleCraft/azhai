"""LLD §11 transactional outbox, §10 the Sheet as a view of slot bookings, §13 tenant isolation in Sheets."""
import asyncio
import json
import os
from datetime import datetime
from zoneinfo import ZoneInfo

os.environ["AZHAI_SKIP_SIGNATURE"] = "1"

import pytest  # noqa: E402

from adapters.fulfillment.base import FulfillmentResult  # noqa: E402
from adapters.fulfillment.sheets_view import SheetsViewAdapter, SkippedViewAdapter  # noqa: E402
from adapters.storage.memory import MemoryStorage  # noqa: E402
from adapters.storage.sheets import SheetsStorage  # noqa: E402
from core.outbox import FulfillmentWorker, PostgresOutbox  # noqa: E402
from core.packs import load_pack  # noqa: E402
from core.tools import ToolRuntime  # noqa: E402
from core.turn_loop import Session  # noqa: E402
from tests.fakes import FakeSpreadsheet  # noqa: E402

PG_URL = os.getenv("AZHAI_TEST_DATABASE_URL")
needs_pg = pytest.mark.skipif(not PG_URL, reason="set AZHAI_TEST_DATABASE_URL to run Postgres tests")
NOW = datetime(2026, 12, 10, 8, 0, tzinfo=ZoneInfo("Asia/Kolkata"))


class Adapter:
    def __init__(self, name, outcomes):
        self.name, self.outcomes, self.calls = name, list(outcomes), 0

    async def deliver(self, req):
        self.calls += 1
        return self.outcomes.pop(0) if self.outcomes else FulfillmentResult(ok=True)


@pytest.fixture
async def pg():
    from adapters.storage.postgres import PostgresStorage
    store = PostgresStorage(PG_URL)
    await store.start()
    outbox = PostgresOutbox(PG_URL, storage=store)
    await outbox.start()
    await store.pool.execute("TRUNCATE requests, slot_reservations, outbox")
    yield store, outbox
    await outbox.stop()
    await store.stop()


async def book_doctor(store, outbox, n=1):
    rt = ToolRuntime(load_pack("doctor"), store, outbox, "clinic", clock=lambda: NOW)
    s = Session(f"CA{n}", "en-IN", rt.pack, caller=f"+9198000000{n:02d}")
    await rt.run("collect_slots", {"patient_name": "Meena", "specialty": "general physician", "appointment_date": "2026-12-11",
                                   "appointment_time": f"{10 + n // 4:02d}:{(n % 4) * 15:02d}"}, s)
    return await rt.run("create_request", {"caller_confirmed": True}, s)


# ---- §11 transactional outbox

@needs_pg
async def test_booking_and_outbox_row_are_written_together(pg):
    store, outbox = pg
    r = await book_doctor(store, outbox)
    assert r["ok"]
    row = await store.pool.fetchrow("SELECT o.status, o.payload FROM outbox o JOIN requests q USING (request_id)")
    assert row["status"] == "pending" and json.loads(row["payload"])["fulfillment"] == ["sheets", "owner", "notify", "webhook"]


@needs_pg
async def test_if_the_outbox_write_fails_the_booking_is_rolled_back(pg):
    store, outbox = pg

    class Broken(PostgresOutbox):
        async def enqueue(self, req, con=None):
            raise RuntimeError("disk full")
    broken = Broken(PG_URL, storage=store)
    broken.pool = store.pool
    r = await book_doctor(store, broken)
    assert not r["ok"]
    assert await store.pool.fetchval("SELECT count(*) FROM requests") == 0       # nothing half-saved


@needs_pg
async def test_two_workers_never_claim_the_same_row(pg):
    store, outbox = pg
    for n in range(6):
        assert (await book_doctor(store, outbox, n))["ok"]
    a, b = await asyncio.gather(outbox.claim("doctor", limit=20), outbox.claim("doctor", limit=20))
    ids_a, ids_b = {i["id"] for i in a}, {i["id"] for i in b}
    assert len(ids_a | ids_b) == 6 and not ids_a & ids_b
    # the worker's normal claim takes one row, so its lease always covers just one delivery
    await store.pool.execute("UPDATE outbox SET locked_until = NULL")
    assert len(await outbox.claim("doctor")) == 1


@needs_pg
async def test_a_worker_only_claims_its_own_tenants_rows(pg):
    store, outbox = pg
    assert (await book_doctor(store, outbox))["ok"]                          # tenant "clinic"
    await store.pool.execute("UPDATE outbox SET tenant_id = 'other'")
    assert await outbox.claim("doctor", tenant_id="clinic") == []
    assert len(await outbox.claim("doctor", tenant_id="other")) == 1


@needs_pg
async def test_retry_then_sent_remembers_what_already_went_out(pg):
    store, outbox = pg
    await book_doctor(store, outbox)
    view = Adapter("sheets", [FulfillmentResult(ok=True)])
    sms = Adapter("notify", [FulfillmentResult(ok=False, error="503"), FulfillmentResult(ok=True, external_ref="SM7")])
    worker = FulfillmentWorker(outbox, {"sheets": view, "owner": Adapter("owner", []), "notify": sms,
                                        "webhook": Adapter("webhook", [])}, store, service_type="doctor")
    assert await worker.run_once() == 1
    row = await store.pool.fetchrow("SELECT status, attempts, done, last_error FROM outbox")
    assert (row["status"], row["attempts"], json.loads(row["done"])) == ("pending", 1, ["sheets", "owner", "webhook"])
    await store.pool.execute("UPDATE outbox SET next_attempt_at = now()")          # skip the backoff wait
    await worker.run_once()
    row = await store.pool.fetchrow("SELECT status, done FROM outbox")
    assert row["status"] == "sent" and json.loads(row["done"]) == ["sheets", "owner", "webhook", "notify"]   # notify went out on the retry
    assert (view.calls, sms.calls) == (1, 2)                                      # the view was not written twice
    assert (await store.query({"service_type": "doctor"}))[0]["external_ref"] == "SM7"


@needs_pg
async def test_permanent_failure_is_dead_lettered(pg):
    store, outbox = pg
    await book_doctor(store, outbox)
    worker = FulfillmentWorker(outbox, {"sheets": Adapter("sheets", []), "owner": Adapter("owner", []),
                                        "notify": Adapter("notify", [FulfillmentResult(ok=False, error="bad number",
                                                                                       retryable=False)]),
                                        "webhook": Adapter("webhook", [])},
                               store, service_type="doctor")
    await worker.run_once()
    row = await store.pool.fetchrow("SELECT status, last_error FROM outbox")
    assert row["status"] == "dead" and "bad number" in row["last_error"]
    assert (await store.query({"service_type": "doctor"}))[0]["status"] == "Booked"   # staff-owned status untouched


@needs_pg
async def test_sheets_order_packs_use_the_same_durable_outbox(pg):
    store, outbox = pg
    rt = ToolRuntime(load_pack("water_can"), MemoryStorage(), outbox, "shop")
    s = Session("CA", "en-IN", rt.pack, caller="+919800000001")
    await rt.run("collect_slots", {"customer_name": "Ravi", "quantity": 2, "address": "Main Road"}, s)
    assert (await rt.run("create_request", {"caller_confirmed": True}, s))["ok"]
    assert await store.pool.fetchval("SELECT count(*) FROM outbox WHERE service_type = 'water_can'") == 1
    assert await outbox.claim("doctor") == []                                      # workers only take their own


# ---- §10 the Sheet as a view of slot bookings

async def test_sheet_view_appends_the_booking_once():
    ss = FakeSpreadsheet()
    sheets = SheetsStorage("id", "{}", opener=lambda a, b: ss)
    await sheets.start()
    view = SheetsViewAdapter(sheets)
    req = {"request_id": "r-1", "ref": "DR1234", "tenant_id": "clinic", "service_type": "doctor", "status": "Booked",
           "caller": "+919800000001", "locale": "ta-IN", "created_at": "2026-12-11T09:00:00+05:30",
           "payload": {"patient_name": "Meena", "appointment_date": "2026-12-11", "appointment_time": "10:00"},
           "sms_text": "…", "fulfillment": ["sheets", "notify"], "idempotency_key": "r-1"}
    assert (await view.deliver(req)).ok and (await view.deliver(req)).ok
    rows = ss.sheets["doctor"].rows
    assert len(rows) == 2 and dict(zip(rows[0], rows[1]))["patient_name"] == "Meena"
    assert "sms_text" not in rows[0]


def test_slot_packs_bind_the_sheet_view_and_skip_it_in_memory_mode(monkeypatch):
    import core.app as core_app
    from core.config import Settings
    assert load_pack("doctor").fulfillment == ["sheets", "owner", "notify", "webhook"]
    assert load_pack("car_service").fulfillment == ["sheets", "owner", "notify", "webhook"]
    adapters = core_app.make_fulfillment(Settings(storage_override="memory"), load_pack("doctor"))
    assert isinstance(adapters["sheets"], SkippedViewAdapter)
    storages = {}
    adapters = core_app.make_fulfillment(Settings(storage_override="", google_sheet_id="sheet-1"), load_pack("doctor"),
                                         storages)
    assert isinstance(adapters["sheets"], SheetsViewAdapter) and adapters["sheets"].sheets is storages["sheets"]
    no_sheet = core_app.make_fulfillment(Settings(storage_override="", google_sheet_id=""), load_pack("doctor"), {})
    assert isinstance(no_sheet["sheets"], SkippedViewAdapter)          # Postgres-only hosting still starts


# ---- §13 tenant isolation in Sheets

async def test_sheets_queries_only_return_this_tenants_rows():
    ss = FakeSpreadsheet()
    store = SheetsStorage("id", "{}", opener=lambda a, b: ss)
    await store.start()
    base = {"service_type": "water_can", "status": "In progress", "caller": "+919800000001", "locale": "en-IN",
            "created_at": "2026-12-11T09:00:00+05:30", "payload": {"customer_name": "A"}}
    await store.create({**base, "request_id": "r-1", "ref": "WC1", "tenant_id": "shop-a"})
    await store.create({**base, "request_id": "r-2", "ref": "WC2", "tenant_id": "shop-b"})
    got = await store.query({"service_type": "water_can", "tenant_id": "shop-a", "caller": "+919800000001"})
    assert [r["ref"] for r in got] == ["WC1"]


async def test_an_old_tab_gets_the_tenant_column_and_old_rows_count_as_default():
    ss = FakeSpreadsheet()
    ws = ss.add_worksheet("water_can", 10, 10)
    old = ["request_id", "ref", "created_at", "updated_at", "status", "caller", "locale", "external_ref", "raw_json"]
    ws.rows = [old, ["r-0", "WC0", "2026-12-10", "", "In progress", "+91980", "ta-IN", "", "{}"]]
    store = SheetsStorage("id", "{}", opener=lambda a, b: ss)
    await store.start()
    assert (await store.query({"service_type": "water_can", "tenant_id": "default"}))[0]["ref"] == "WC0"
    assert ws.rows[0][-1] == "tenant_id"
    assert await store.query({"service_type": "water_can", "tenant_id": "shop-x"}) == []
