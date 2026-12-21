"""US-4: every confirmed order lands in the shop's Google Sheet; request_id dedupes (no network)."""
import asyncio
import os

os.environ["AZHAI_SKIP_SIGNATURE"] = "1"
os.environ["PUBLIC_BASE_URL"] = "https://azhai.example.com"

import pytest  # noqa: E402

from adapters.storage.sheets import SheetsStorage  # noqa: E402
from core.app import make_storage  # noqa: E402
from core.config import Settings  # noqa: E402
from core.packs import load_pack  # noqa: E402
from tests.fakes import FakeSpreadsheet  # noqa: E402


def record(request_id="r-1", ref="WC1234", caller="+919800000001", quantity=2):
    return {"request_id": request_id, "ref": ref, "tenant_id": "t1", "service_type": "water_can", "status": "captured",
            "caller": caller, "locale": "ta-IN", "created_at": "2026-12-10T08:00:00+00:00", "updated_at": None,
            "payload": {"customer_name": "லட்சுமி", "quantity": quantity, "address": "5 Gandhi St"}}


@pytest.fixture
async def sheets():
    ss = FakeSpreadsheet()
    store = SheetsStorage("sheet-id", "{}", opener=lambda sid, cred: ss)
    await store.start()
    return store, ss


async def test_order_row_is_appended_with_the_lld_columns(sheets):
    store, ss = sheets
    await store.create(record())
    rows = ss.sheets["water_can"].rows
    header, row = rows[0], dict(zip(rows[0], rows[1]))
    assert header[:3] == ["request_id", "ref", "created_at"]
    assert {"status", "caller", "customer_name", "quantity", "address", "raw_json"} <= set(header)
    assert row["status"] == "captured" and row["caller"] == "+919800000001" and row["customer_name"] == "லட்சுமி"
    assert row["quantity"] == "2" and row["ref"] == "WC1234"


async def test_a_retry_never_creates_a_duplicate_row(sheets):
    store, ss = sheets
    await store.create(record())
    await store.create(record())
    assert len(ss.sheets["water_can"].rows) == 2          # header + one order


async def test_writes_are_serialized_and_all_land(sheets):
    store, ss = sheets
    await asyncio.gather(*[store.create(record(f"r-{i}", f"WC{1000 + i}")) for i in range(20)])
    assert len(ss.sheets["water_can"].rows) == 21


async def test_status_update_get_and_query(sheets):
    store, _ = sheets
    await store.create(record())
    await store.create(record("r-2", "WC2222", caller="+919999999999"))
    await store.update_status("r-1", "fulfilled", "SM123")
    got = await store.get("r-1")
    assert got["status"] == "fulfilled" and got["external_ref"] == "SM123" and got["payload"]["quantity"] == 2
    mine = await store.query({"service_type": "water_can", "caller": "+919800000001"})
    assert [r["ref"] for r in mine] == ["WC1234"]
    assert (await store.query({"service_type": "water_can", "ref": "wc2222"}))[0]["request_id"] == "r-2"


def test_storage_binding_and_fail_fast():
    pack = load_pack("water_can")
    assert make_storage(Settings(storage_override="memory"), pack).name == "memory"
    assert make_storage(Settings(storage_override=""), pack).name == "sheets"     # the pack's binding
    slot_pack = pack.model_copy(update={"shape": "slot"})
    with pytest.raises(RuntimeError, match="needs atomic reserve"):
        make_storage(Settings(storage_override=""), slot_pack)


async def test_missing_google_settings_fail_at_startup_with_a_clear_message():
    store = SheetsStorage("", "")
    with pytest.raises(RuntimeError, match="GOOGLE_SHEET_ID"):
        await store.start()


async def test_status_column_gets_a_dropdown_for_the_shop(sheets):
    store, ss = sheets
    await store.configure_choices("water_can", "status", ["In progress", "Completed"])
    rule = ss.batch_requests[0]["requests"][0]["setDataValidation"]
    assert rule["range"]["startColumnIndex"] == 4 and rule["range"]["startRowIndex"] == 1    # column E, below header
    assert [v["userEnteredValue"] for v in rule["rule"]["condition"]["values"]] == ["In progress", "Completed"]
    assert rule["rule"]["strict"] and ss.sheets["water_can"].rows[0][4] == "status"


async def test_new_orders_are_in_progress_and_status_none_keeps_it(sheets):
    store, ss = sheets
    await store.create(record() | {"status": "In progress"})
    await store.update_status("r-1", None, "SM5")
    row = dict(zip(ss.sheets["water_can"].rows[0], ss.sheets["water_can"].rows[1]))
    assert row["status"] == "In progress" and row["external_ref"] == "SM5"


def test_each_pack_declares_its_statuses():
    from core.packs import load_pack
    assert load_pack("water_can").statuses == ["In progress", "Completed"]
    assert load_pack("doctor").statuses[0] == "Booked"


async def test_staff_corrections_in_the_sheet_win_over_raw_json(sheets):
    store, ss = sheets
    rec = record()
    rec["payload"]["address"] = "5 Gandhi St"
    await store.create(rec)
    rows = ss.sheets["water_can"].rows
    rows[1][rows[0].index("address")] = "12 Nehru Road, near the temple"      # staff fixed it by hand
    rows[1][rows[0].index("customer_name")] = ""                              # a cleared cell keeps the saved value
    [got] = await store.query({"service_type": "water_can", "caller": "+919800000001"})
    assert got["payload"]["address"] == "12 Nehru Road, near the temple"
    assert got["payload"]["customer_name"] == "லட்சுமி" and got["payload"]["quantity"] == 2


def test_service_account_key_can_be_given_as_one_base64_line(monkeypatch):
    import base64
    import sys
    import types
    from adapters.storage import sheets as mod
    seen = {}
    fake = types.SimpleNamespace(service_account_from_dict=lambda d: types.SimpleNamespace(
        open_by_key=lambda key: seen.update(d=d, key=key)))
    monkeypatch.setitem(sys.modules, "gspread", fake)
    secret = "base64:" + base64.b64encode(b'{"client_email": "bot@x.iam.gserviceaccount.com"}').decode()
    mod.open_spreadsheet("sheet-1", secret)
    assert seen == {"d": {"client_email": "bot@x.iam.gserviceaccount.com"}, "key": "sheet-1"}
