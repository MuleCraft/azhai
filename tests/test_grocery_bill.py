"""Grocery bill: worked out in code from the price list, read back, saved and sent in the SMS."""
import os

os.environ["AZHAI_SKIP_SIGNATURE"] = "1"

from datetime import datetime, timedelta  # noqa: E402
from zoneinfo import ZoneInfo  # noqa: E402

import pytest  # noqa: E402

from adapters.storage.memory import MemoryStorage  # noqa: E402
from core.catalogue import Catalogue, amount  # noqa: E402
from core.outbox import Outbox  # noqa: E402
from core.packs import load_pack  # noqa: E402
from core.tools import ToolRuntime  # noqa: E402
from core.turn_loop import Session  # noqa: E402


@pytest.fixture
def cat() -> Catalogue:
    return load_pack("grocery").catalogue


def item(name, size=None, qty=1):
    return {"item": name, "size": size, "quantity": qty}


def test_price_list_is_valid_and_in_the_prompt():
    pack = load_pack("grocery")
    assert pack.catalogue.problems() == [] and len(pack.catalogue.items()) > 100
    prompt = Session("CA", "en-IN", pack).history[0]["content"]
    assert "- Ponni raw rice (பொன்னி அரிசி): 1 kg 62 · 5 kg 300 · 25 kg 1450" in prompt
    assert "Pickles, papad and dry fruits".upper() in prompt


def test_pack_sizes():
    assert amount("1 kg") == ("g", 1000) and amount("half kg") == ("g", 500) and amount("1 L") == ("ml", 1000)
    assert amount("500ml") == ("ml", 500) and amount("1 dozen") == ("pc", 12) and amount("big") is None


def test_bill_lines_and_total(cat):
    b = cat.price([item("Ponni raw rice", "5 kg"), item("toor dal", "1 kg", 2), item("Milk", "500 ml", 2)])
    assert [(ln["item"], ln["size"], ln["qty"], ln["amount"]) for ln in b["lines"]] == [
        ("Ponni raw rice", "5 kg", 1, 300), ("Toor dal", "1 kg", 2, 320), ("Milk", "500 ml", 2, 54)]
    assert (b["item_total"], b["delivery_charge"], b["total"]) == (674, 0, 674)       # free from 500


def test_delivery_charge_below_500_and_minimum_order(cat):
    b = cat.price([item("Sugar", "1 kg", 5)])          # 230
    assert (b["item_total"], b["delivery_charge"], b["total"], b["below_minimum"]) == (230, 30, 260, False)
    assert cat.price([item("Salt", "1 kg")])["below_minimum"] is True


def test_matching_tamil_names_aliases_and_amounts(cat):
    b = cat.price([item("பொன்னி அரிசி", "10 kg"), item("thakkali", "half kg"), item("pottukadalai", None),
                   item("Ladies finger", "1kg")])
    assert [(ln["item"], ln["size"], ln["qty"]) for ln in b["lines"]] == [
        ("Ponni raw rice", "5 kg", 2), ("Tomato", "500 g", 1), ("Roasted gram", "500 g", 1),
        ("Lady's finger", "1 kg", 1)]


def test_same_item_twice_is_one_line(cat):
    b = cat.price([item("Milk", "500 ml", 2), item("milk", "500ml", 1)])
    assert len(b["lines"]) == 1 and b["lines"][0]["qty"] == 3 and b["item_total"] == 81


def test_unclear_size_and_bad_quantity_are_problems(cat):
    b = cat.price([item("Eggs"), item("Onion", "3 pcs"), item("Rice flour", "1 kg", 0)])
    assert b["lines"] == [] and len(b["problems"]) == 3
    assert "6 pcs, 30 pcs" in b["problems"][0]


def test_item_not_on_the_list_is_priced_later(cat):
    b = cat.price([item("Toor dal", "1 kg", 2), item("Rose milk syrup")])
    assert b["to_confirm"] == ["Rose milk syrup"] and (b["item_total"], b["total"]) == (320, 350)
    assert cat.items_text(b) == "Toor dal 1 kg x2 Rs320, Rose milk syrup x1 (price to confirm)"
    assert cat.bill_text(b) == "Items Rs320 + delivery Rs30 = Total Rs350 + 1 item priced on confirmation"


def test_catalogue_problems_are_reported():
    bad = Catalogue(sections=[{"name": "X", "items": [{"name": "A", "prices": {"big": 5}},
                                                      {"name": "a", "prices": {"1 kg": 0}}]}])
    assert len(bad.problems()) == 3


# ---- the call: price_order -> read-back -> create_request -> Sheet row + SMS

def runtime():
    return ToolRuntime(load_pack("grocery"), MemoryStorage(), Outbox(), "t1")


async def details(rt, s):
    tomorrow = (datetime.now(ZoneInfo("Asia/Kolkata")) + timedelta(days=1)).date().isoformat()
    await rt.run("collect_slots", {"customer_name": "Kavitha", "address": "7 Anna Nagar",
                                   "delivery_date": tomorrow, "delivery_slot": "morning"}, s)


async def test_order_with_bill_end_to_end():
    rt = runtime()
    s = Session("CA", "ta-IN", rt.pack, caller="+919800000001")
    await details(rt, s)
    r = await rt.run("price_order", {"items": [item("Ponni raw rice", "5 kg"), item("Toor dal", "1 kg", 2),
                                               item("Groundnut oil", "1 L")]}, s)
    assert r["ok"] and r["total"] == 810 and r["missing"] == [] and "read_back" in r
    assert r["say_total"] == "Your total bill is 810 rupees, with free delivery."
    done = await rt.run("create_request", {"caller_confirmed": True}, s)
    assert done["ok"] and done["bill"] == "Items Rs810 + delivery Rs0 = Total Rs810"
    assert done["say_total"] == "Your total bill is 810 rupees, with free delivery." and s.say_total == ""
    row = next(iter(rt.storage.rows.values()))["payload"]
    assert row["items"] == "Ponni raw rice 5 kg x1 Rs300, Toor dal 1 kg x2 Rs320, Groundnut oil 1 L x1 Rs190"
    assert (row["item_total"], row["delivery_charge"], row["bill_total"]) == (810, 0, 810)
    job = rt.outbox.items[0]["req"]
    assert "Total Rs810" in job["sms_text"] and job["sms_text"].startswith("லட்சுமி ஸ்டோர்ஸ் ஆர்டர்")
    assert "Total Rs810" in job["owner_text"] and "Ponni raw rice 5 kg x1 Rs300" in job["owner_text"]


async def test_items_cannot_skip_the_bill():
    rt = runtime()
    s = Session("CA", "en-IN", rt.pack, caller="+919800000001")
    r = await rt.run("collect_slots", {"items": "5 kg rice"}, s)
    assert not r["ok"] and "price_order" in r["problems"][0]
    assert "items" not in rt.definitions()[-4]["parameters"]["properties"]      # collect_slots has no items field


async def test_a_new_list_replaces_the_old_one():
    rt = runtime()
    s = Session("CA", "en-IN", rt.pack, caller="+919800000001")
    await rt.run("price_order", {"items": [item("Sugar", "1 kg", 10)]}, s)
    r = await rt.run("price_order", {"items": [item("Sugar", "1 kg", 5)]}, s)
    assert r["total"] == 260 and s.slots["items"] == "Sugar 1 kg x5 Rs230"


async def test_below_minimum_is_not_placed():
    rt = runtime()
    s = Session("CA", "en-IN", rt.pack, caller="+919800000001")
    await details(rt, s)
    r = await rt.run("price_order", {"items": [item("Salt", "1 kg")]}, s)
    assert "below_minimum" in r
    done = await rt.run("create_request", {"caller_confirmed": True}, s)
    assert not done["ok"] and "minimum order is 200" in done["error"] and rt.storage.rows == {}


async def test_unknown_item_in_tamil_script_must_be_english():
    rt = runtime()
    s = Session("CA", "ta-IN", rt.pack, caller="+919800000001")
    r = await rt.run("price_order", {"items": [item("ரோஸ் மில்க்")]}, s)
    assert not r["ok"] and "English letters" in r["problems"][0] and "items" not in s.slots


def test_prompt_has_the_bill_rules():
    prompt = Session("CA", "en-IN", load_pack("grocery")).history[0]["content"]
    assert "Never add up prices yourself" in prompt and "[save with price_order]" in prompt
    assert "Never add up" not in Session("CA", "en-IN", load_pack("water_can")).history[0]["content"]


def test_spoken_total_with_delivery_and_items_to_confirm(cat):
    b = cat.price([item("Toor dal", "1 kg", 2), item("Rose milk syrup")])
    assert cat.spoken_total(b) == ("Your total bill is 350 rupees (320 for the items plus 30 delivery), plus the "
                                   "price of Rose milk syrup, which the shop will confirm by phone.")


async def test_spoken_total_survives_a_session_save():
    rt = runtime()
    s = Session("CA", "en-IN", rt.pack, caller="+919800000001")
    await rt.run("price_order", {"items": [item("Sugar", "1 kg", 5)]}, s)
    again = Session.from_state(s.to_state(), rt.pack)
    assert again.say_total.startswith("Your total bill is 260 rupees")
