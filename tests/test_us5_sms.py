"""US-5: SMS confirmation in the caller's language, sent from the outbox, retried, never blocking the call."""
import os

os.environ["AZHAI_SKIP_SIGNATURE"] = "1"

import httpx  # noqa: E402

from adapters.fulfillment.base import FulfillmentResult  # noqa: E402
from adapters.fulfillment.notify import NotifyAdapter  # noqa: E402
from adapters.storage.memory import MemoryStorage  # noqa: E402
from core.outbox import FulfillmentWorker, Outbox  # noqa: E402
from core.packs import load_pack  # noqa: E402


def req(caller="+919800000001", text="Ref WC1234"):
    return {"request_id": "r-1", "ref": "WC1234", "caller": caller, "sms_text": text, "fulfillment": ["notify"]}


def test_sms_text_is_in_the_callers_language():
    pack = load_pack("water_can")
    values = {"customer_name": "Lakshmi", "quantity": 2, "address": "5 Gandhi St", "ref": "WC1234"}
    assert pack.sms_for("ta-IN", values).startswith("தண்ணீர் கேன் ஆர்டர்: Lakshmi")
    assert "WC1234" in pack.sms_for("en-IN", values) and pack.sms_for("hi-IN", values).startswith("पानी")


async def test_twilio_messages_api_call():
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201, json={"sid": "SM42"})

    sms = NotifyAdapter("AC1", "tok", "+16292844046", True, transport=httpx.MockTransport(handler))
    res = await sms.deliver(req())
    assert res.ok and res.external_ref == "SM42"
    body = dict(x.split("=") for x in seen[0].content.decode().split("&"))
    assert seen[0].url.path == "/2010-04-01/Accounts/AC1/Messages.json"
    assert body["From"] == "%2B16292844046" and body["To"] == "%2B919800000001"


async def test_dry_run_and_bad_numbers():
    assert (await NotifyAdapter("", "", "", False).deliver(req())).external_ref == "dry-run"
    bad = await NotifyAdapter("AC1", "t", "+1", True).deliver(req(caller="anonymous"))
    assert not bad.ok and bad.retryable is False


class Flaky:
    def __init__(self, name, outcomes):
        self.name, self.outcomes, self.calls = name, list(outcomes), 0

    async def deliver(self, r):
        self.calls += 1
        return self.outcomes.pop(0)


async def _store_with_order():
    store = MemoryStorage()
    await store.create({"request_id": "r-1", "ref": "WC1234", "status": "captured", "payload": {}})
    return store


async def test_failed_sms_is_retried_and_the_status_is_left_to_the_shop():
    store, outbox = await _store_with_order(), Outbox()
    sms = Flaky("notify", [FulfillmentResult(ok=False, error="503"), FulfillmentResult(ok=True, external_ref="SM9")])
    worker = FulfillmentWorker(outbox, {"notify": sms}, store)
    await outbox.enqueue(req())
    await worker.run_once()
    assert sms.calls == 1 and len(outbox.items) == 1 and outbox.items[0]["due"] > 0
    await worker.run_once(now=outbox.items[0]["due"] + 1)
    assert sms.calls == 2 and outbox.items == []
    assert store.rows["r-1"]["status"] == "captured" and store.rows["r-1"]["external_ref"] == "SM9"


async def test_a_retry_never_resends_an_sms_that_already_went_out():
    store, outbox = await _store_with_order(), Outbox()
    sms = Flaky("notify", [FulfillmentResult(ok=True)])
    hook = Flaky("webhook", [FulfillmentResult(ok=False, error="timeout"), FulfillmentResult(ok=True)])
    worker = FulfillmentWorker(outbox, {"notify": sms, "webhook": hook}, store)
    await outbox.enqueue({**req(), "fulfillment": ["notify", "webhook"]})
    await worker.run_once()
    await worker.run_once(now=outbox.items[0]["due"] + 1)
    assert (sms.calls, hook.calls) == (1, 2)


async def test_permanent_failure_goes_to_dead_letter():
    store, outbox = await _store_with_order(), Outbox()
    worker = FulfillmentWorker(outbox, {"notify": Flaky("notify", [FulfillmentResult(ok=False, error="400", retryable=False)])}, store)
    await outbox.enqueue(req())
    await worker.run_once()
    assert len(outbox.dead) == 1 and outbox.items == []
    assert store.rows["r-1"]["status"] == "captured" and store.rows["r-1"]["external_ref"].startswith("failed: notify")


async def test_the_sms_step_never_overwrites_a_status_set_by_staff():
    store, outbox = await _store_with_order(), Outbox()
    store.rows["r-1"]["status"] = "Completed"                  # staff marked it before the SMS went out
    worker = FulfillmentWorker(outbox, {"notify": Flaky("notify", [FulfillmentResult(ok=True, external_ref="SM1")])},
                               store)
    await outbox.enqueue(req())
    await worker.run_once()
    assert store.rows["r-1"]["status"] == "Completed" and store.rows["r-1"]["external_ref"] == "SM1"
