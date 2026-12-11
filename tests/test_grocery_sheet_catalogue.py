"""The grocery price list as a Sheet tab the shop edits: prices and in stock Yes/No, re-read every minute."""
import os

os.environ["AZHAI_SKIP_SIGNATURE"] = "1"

from adapters.storage.memory import MemoryStorage  # noqa: E402
from adapters.storage.sheets import SheetsStorage  # noqa: E402
from core.catalogue import SHEET_HEADER, CatalogueSync, from_rows, to_rows  # noqa: E402
from core.outbox import Outbox  # noqa: E402
from core.packs import load_pack  # noqa: E402
from core.tools import ToolRuntime  # noqa: E402
from core.turn_loop import Session  # noqa: E402
from tests.fakes import FakeSpreadsheet  # noqa: E402

TAB = "grocery_catalogue"


async def sheets():
    ss = FakeSpreadsheet()
    store = SheetsStorage("sheet-id", "{}", opener=lambda *_: ss)
    await store.start()
    return ss, store


def set_cell(ss, item, size, column, value):
    ws = ss.sheets[TAB]
    header = ws.rows[0]
    for row in ws.rows[1:]:
        if row[header.index("item")] == item and row[header.index("size")] == size:
            row[header.index(column)] = value
            return
    raise AssertionError(f"no row {item} {size}")


def test_manifest_names_the_tab():
    assert load_pack("grocery").catalogue_sheet == TAB


async def test_first_start_creates_the_tab_from_the_yaml_with_a_stock_dropdown():
    ss, store = await sheets()
    pack = load_pack("grocery")
    sync = CatalogueSync(pack, store, TAB)
    await sync.refresh()
    ws = ss.sheets[TAB]
    assert ws.rows[0] == SHEET_HEADER
    assert ws.rows[1] == ["Rice and flour", "Ponni raw rice", "பொன்னி அரிசி", "ponni rice, ponni", "1 kg", "62", "Yes"]
    assert len(ws.rows) - 1 == len(to_rows(pack.catalogue))
    rule = ss.batch_requests[-1]["requests"][0]["setDataValidation"]
    assert [v["userEnteredValue"] for v in rule["rule"]["condition"]["values"]] == ["Yes", "No"]
    assert rule["range"]["startColumnIndex"] == SHEET_HEADER.index("in_stock")
    assert sync.source == f"sheet:{TAB}"


async def test_owner_edits_reach_the_next_bill():
    ss, store = await sheets()
    pack = load_pack("grocery")
    sync = CatalogueSync(pack, store, TAB)
    await sync.refresh()                                    # creates the tab
    set_cell(ss, "Toor dal", "1 kg", "price", "170")        # the owner changes a price
    set_cell(ss, "Ponni raw rice", "5 kg", "in_stock", "No")  # and marks a size out of stock
    await sync.refresh()                                    # the next read (every minute)
    rt = ToolRuntime(pack, MemoryStorage(), Outbox(), "t1")
    s = Session("CA", "en-IN", pack, caller="+919800000001")
    r = await rt.run("price_order", {"items": [{"item": "Toor dal", "size": "1 kg", "quantity": 2},
                                               {"item": "Ponni raw rice", "size": "5 kg", "quantity": 1}]}, s)
    assert r["item_total"] == 340
    assert r["problems"] == ["Ponni raw rice 5 kg is out of stock today; available: 1 kg, 25 kg"]
    prompt = Session("CA", "en-IN", pack).history[0]["content"]
    assert "- Ponni raw rice (பொன்னி அரிசி): 1 kg 62 · 25 kg 1450" in prompt and "Toor dal" in prompt


async def test_an_item_fully_out_of_stock():
    ss, store = await sheets()
    pack = load_pack("grocery")
    sync = CatalogueSync(pack, store, TAB)
    await sync.refresh()
    set_cell(ss, "Paneer", "200 g", "in_stock", "No")
    await sync.refresh()
    b = pack.catalogue.price([{"item": "paneer", "quantity": 1}])
    assert b["lines"] == [] and b["problems"] == ["Paneer is out of stock today; tell the caller"]
    assert "- Paneer: OUT OF STOCK today" in pack.catalogue.prompt_text()


async def test_new_item_added_by_the_owner():
    ss, store = await sheets()
    pack = load_pack("grocery")
    sync = CatalogueSync(pack, store, TAB)
    await sync.refresh()
    ss.sheets[TAB].rows.append(["Drinks", "Rose milk syrup", "", "rose milk", "750 ml", "Rs 140", "Yes"])
    await sync.refresh()
    b = pack.catalogue.price([{"item": "rose milk", "size": "750 ml", "quantity": 1}])
    assert b["lines"][0]["amount"] == 140 and b["to_confirm"] == []


def test_bad_rows_are_skipped_not_fatal():
    base = load_pack("grocery").catalogue
    rows = [dict(zip(SHEET_HEADER, r)) for r in [
        ["Rice", "Ponni raw rice", "", "", "1 kg", "62", "Yes"],
        ["Rice", "Basmati", "", "", "big bag", "140", "Yes"],      # bad size
        ["Rice", "Idli rice", "", "", "1 kg", "", "Yes"],           # no price
        ["", "", "", "", "", "", ""],                              # empty row
        ["Oil", "Ghee", "", "", "500 ml", "₹330", "no"]]]
    cat, skipped = from_rows(rows, base)
    assert skipped == ["row 3", "row 4"]
    assert [i.name for i in cat.items()] == ["Ponni raw rice", "Ghee"]
    assert cat.find("Ghee").unavailable == ["500 ml"] and cat.delivery == base.delivery


async def test_google_down_keeps_the_last_list():
    class Down:
        async def read_table(self, name):
            raise ConnectionError("google is down")

    pack = load_pack("grocery")
    before = pack.catalogue
    sync = CatalogueSync(pack, Down(), TAB, interval=3600)
    await sync.start()                       # logs a warning, does not raise
    assert pack.catalogue is before and sync.source == "catalogue.yaml"
    await sync.stop()


async def test_an_emptied_tab_keeps_the_last_list():
    ss, store = await sheets()
    pack = load_pack("grocery")
    sync = CatalogueSync(pack, store, TAB)
    await sync.refresh()
    good = pack.catalogue
    ss.sheets[TAB].rows = [SHEET_HEADER]
    await sync.refresh()
    assert pack.catalogue is good


def test_memory_mode_uses_the_yaml_only(monkeypatch):
    monkeypatch.setenv("AZHAI_STORAGE", "memory")
    monkeypatch.setenv("AZHAI_PACK", "grocery")
    monkeypatch.setenv("GOOGLE_SHEET_ID", "x")
    from core.app import create_app
    app = create_app()
    assert app.state.runtimes["grocery"].catalogue_sync is None


def test_with_a_sheet_the_app_syncs_the_tab(monkeypatch):
    monkeypatch.setenv("AZHAI_STORAGE", "")
    monkeypatch.setenv("AZHAI_PACK", "grocery")
    monkeypatch.setenv("GOOGLE_SHEET_ID", "x")
    monkeypatch.setenv("AZHAI_CATALOGUE_REFRESH", "30")
    from core.app import create_app
    sync = create_app().state.runtimes["grocery"].catalogue_sync
    assert sync is not None and sync.tab == TAB and sync.interval == 30
