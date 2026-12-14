"""Owner notification: the shop/clinic gets an SMS about each new request, from the outbox."""
import logging
import os

os.environ["AZHAI_SKIP_SIGNATURE"] = "1"

import httpx  # noqa: E402
import pytest  # noqa: E402

from adapters.fulfillment.notify import NotifyAdapter, OwnerNotifyAdapter, parse_owner_phones  # noqa: E402
from adapters.storage.memory import MemoryStorage  # noqa: E402
from core.app import make_fulfillment  # noqa: E402
from core.config import Settings  # noqa: E402
from core.outbox import FulfillmentWorker, Outbox  # noqa: E402
from core.packs import load_pack  # noqa: E402

PACKS = ["water_can", "puncture", "doctor", "car_service"]


def test_every_pack_alerts_the_owner_in_english():
    for pid in PACKS:
        pack = load_pack(pid)
        assert "owner" in pack.fulfillment and pack.owner_sms, pid
        text = pack.owner_text({"ref": "X1234", "caller": "+919800000001"})
        assert "X1234" in text and "+919800000001" in text and text.isascii(), pid


def test_owner_text_has_the_order_details():
    text = load_pack("water_can").owner_text({"ref": "WC1234", "caller": "+919800000001", "quantity": 2,
                                              "customer_name": "Lakshmi", "address": "5 Gandhi St"})
    assert text == "New water can order WC1234: 2 can(s) for Lakshmi, 5 Gandhi St. When: -. Caller +919800000001."


def test_parse_owner_phones():
    assert parse_owner_phones(" water_can=+911 , *=+912,bad,doctor= ") == {"water_can": "+911", "*": "+912"}
    assert parse_owner_phones("") == {}


def _settings(phones):
    import dataclasses
    return dataclasses.replace(Settings(), owner_phones=phones, sms_enabled=False, storage_override="memory")


def test_pack_number_wins_over_star():
    adapters = make_fulfillment(_settings("water_can=+911,*=+912"), load_pack("water_can"))
    assert adapters["owner"].phone == "+911"
    assert make_fulfillment(_settings("water_can=+911,*=+912"), load_pack("puncture"))["owner"].phone == "+912"
    assert make_fulfillment(_settings(""), load_pack("puncture"))["owner"].phone is None


async def test_sends_to_the_owner_not_the_caller():
    seen = []

    def handler(request):
        seen.append(dict(x.split("=", 1) for x in request.content.decode().split("&")))
        return httpx.Response(201, json={"sid": "SM7"})

    sms = NotifyAdapter("AC1", "tok", "+16292844046", True, transport=httpx.MockTransport(handler))
    res = await OwnerNotifyAdapter(sms, "+919700000009").deliver(
        {"ref": "WC1", "caller": "+919800000001", "owner_text": "New water can order WC1"})
    assert res.ok and res.external_ref == "SM7"
    assert seen[0]["To"] == "%2B919700000009"


async def test_no_number_skips_without_dead_letter(caplog):
    caplog.set_level(logging.WARNING)
    res = await OwnerNotifyAdapter(NotifyAdapter("", "", "", False), None).deliver(
        {"ref": "WC1", "owner_text": "x", "service_type": "water_can"})
    assert res.ok and res.external_ref == "no-owner-number"
    assert "skipped" in caplog.text


async def test_dry_run_log_has_no_order_text_or_full_number(caplog):
    caplog.set_level(logging.INFO)
    res = await OwnerNotifyAdapter(NotifyAdapter("", "", "", False), "+919700000009").deliver(
        {"ref": "WC1", "owner_text": "New order for Lakshmi, 5 Gandhi St"})
    assert res.external_ref == "dry-run"
    assert "***0009" in caplog.text and "Lakshmi" not in caplog.text and "+919700000009" not in caplog.text


@pytest.mark.parametrize("fail_owner", [False, True])
async def test_worker_sends_both_and_retries_only_the_failed_one(fail_owner):
    from adapters.fulfillment.base import FulfillmentResult

    class Rec:
        def __init__(self, name, outcomes):
            self.name, self.outcomes, self.calls = name, outcomes, 0

        async def deliver(self, r):
            self.calls += 1
            return self.outcomes.pop(0) if self.outcomes else FulfillmentResult(ok=True)

    store = MemoryStorage()
    await store.create({"request_id": "r-1", "ref": "WC1", "status": "In progress", "payload": {}})
    owner = Rec("owner", [FulfillmentResult(ok=False, error="boom")] if fail_owner else [])
    notify = Rec("notify", [])
    outbox = Outbox()
    await outbox.enqueue({"request_id": "r-1", "ref": "WC1", "fulfillment": ["owner", "notify"]})
    worker = FulfillmentWorker(outbox, {"owner": owner, "notify": notify}, store)
    for _ in range(3):
        await worker.run_once(now=1e12)     # far in the future: every retry is due
    assert notify.calls == 1 and owner.calls == (2 if fail_owner else 1)


async def test_a_new_order_carries_the_owner_alert_to_the_outbox():
    from core.tools import ToolRuntime
    from core.turn_loop import Session

    runtime = ToolRuntime(load_pack("water_can"), MemoryStorage(), Outbox(), "t1")
    s = Session("CA1", "en-IN", load_pack("water_can"), caller="+919800000001")
    await runtime.run("collect_slots", {"customer_name": "Ravi", "quantity": 3, "address": "Main Road"}, s)
    r = await runtime.run("create_request", {"caller_confirmed": True}, s)
    job = runtime.outbox.items[0]["req"]
    assert job["fulfillment"] == ["owner", "notify", "webhook"]
    assert job["owner_text"].startswith(f"New water can order {r['reference']}: 3 can(s) for Ravi, Main Road.")
    assert job["owner_text"].endswith("Caller +919800000001.")
