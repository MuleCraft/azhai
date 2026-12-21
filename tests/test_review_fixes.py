"""Fixes from the PR #2 review: each test names the review item it covers."""
import asyncio
import json
import logging
import os
import threading
import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

os.environ["AZHAI_SKIP_SIGNATURE"] = "1"


from adapters.fulfillment.base import FulfillmentResult  # noqa: E402
from adapters.storage.memory import MemoryStorage  # noqa: E402
from adapters.storage.sheets import SheetsStorage  # noqa: E402
from core.outbox import FulfillmentWorker, Outbox, mask_numbers  # noqa: E402
from core.packs import load_pack  # noqa: E402
from core.tools import ToolRuntime  # noqa: E402
from core.turn_loop import Session, add_line, repair_history  # noqa: E402
from tests.fakes import FakeSpreadsheet  # noqa: E402

CALLER = "+919800000001"


# ---- 1. the same order can never be saved twice

class FlakyOutbox(Outbox):
    """Saves the request, then fails once: a half-finished save, like a dropped connection."""
    def __init__(self):
        super().__init__()
        self.fail = True

    async def enqueue(self, req):
        if self.fail:
            self.fail = False
            raise ConnectionError("network blip after the row was written")
        await super().enqueue(req)


async def test_1_a_retry_after_a_half_finished_save_is_the_same_order():
    store, outbox = MemoryStorage(), FlakyOutbox()
    rt = ToolRuntime(load_pack("water_can"), store, outbox, "t1")
    s = Session("CA1", "en-IN", rt.pack, caller=CALLER)
    await rt.run("collect_slots", {"customer_name": "Lakshmi", "quantity": 2, "address": "5 Gandhi St"}, s)
    first = await rt.run("create_request", {"caller_confirmed": True}, s)
    assert not first["ok"]                                   # the caller hears an apology and says yes again
    again = await rt.run("create_request", {"caller_confirmed": True}, s)
    assert again["ok"]
    assert len(store.rows) == 1                              # one Sheet row, not two
    assert next(iter(store.rows.values()))["ref"] == again["reference"]
    assert len(outbox.items) == 1 and outbox.items[0]["req"]["ref"] == again["reference"]


async def test_1_changed_details_are_a_new_request_and_the_outbox_ignores_repeats():
    store, outbox = MemoryStorage(), Outbox()
    rt = ToolRuntime(load_pack("water_can"), store, outbox, "t1")
    s = Session("CA1", "en-IN", rt.pack, caller=CALLER)
    await rt.run("collect_slots", {"customer_name": "Lakshmi", "quantity": 2, "address": "5 Gandhi St"}, s)
    first = await rt.run("create_request", {"caller_confirmed": True}, s)
    assert s.pending == {} and first["ok"]
    await outbox.enqueue(outbox.items[0]["req"])             # a repeat of the same request_id
    assert len(outbox.items) == 1


async def test_1_the_pending_request_survives_a_session_save():
    rt = ToolRuntime(load_pack("water_can"), MemoryStorage(), FlakyOutbox(), "t1")
    s = Session("CA1", "en-IN", rt.pack, caller=CALLER)
    await rt.run("collect_slots", {"customer_name": "Lakshmi", "quantity": 2, "address": "5 Gandhi St"}, s)
    await rt.run("create_request", {"caller_confirmed": True}, s)
    back = Session.from_state(json.loads(json.dumps(s.to_state())), rt.pack)
    assert back.pending["request_id"] == s.pending["request_id"] and back.pending["ref"] == s.pending["ref"]


# ---- 2. a cut-off turn can never break the rest of the call

def _call(cid):
    return {"id": cid, "type": "function", "function": {"name": "collect_slots", "arguments": "{}"}}


def test_2_a_tool_call_without_its_result_is_repaired():
    s = Session("CA1", "en-IN", load_pack("water_can"))
    s.history += [{"role": "user", "content": "two cans"},
                  {"role": "assistant", "content": None, "tool_calls": [_call("a"), _call("b")]},
                  {"role": "tool", "tool_call_id": "a", "content": "{}"},
                  {"role": "assistant", "content": "Are you still there?"}]       # landed in the middle
    repair_history(s)
    roles = [(m["role"], m.get("tool_call_id")) for m in s.history[-4:]]
    assert roles == [("assistant", None), ("tool", "a"), ("tool", "b"), ("assistant", None)]
    assert json.loads(s.history[-2]["content"])["ok"] is False


async def test_2_engine_lines_wait_for_the_turn_and_keep_history_valid():
    s = Session("CA1", "en-IN", load_pack("water_can"))
    order = []

    async def turn():
        async with s.lock:
            s.history.append({"role": "assistant", "content": None, "tool_calls": [_call("x")]})
            await asyncio.sleep(0.05)                          # a tool round in progress
            s.history.append({"role": "tool", "tool_call_id": "x", "content": "{}"})
            order.append("turn")

    t = asyncio.create_task(turn())
    await asyncio.sleep(0.01)
    await add_line(s, "Are you still there?")
    order.append("line")
    await t
    assert order == ["turn", "line"]
    assert [m["role"] for m in s.history[-3:]] == ["assistant", "tool", "assistant"]


# ---- 3. cancelled bookings and abandoned holds free their slot

async def test_3_memory_holds_follow_the_booking():
    store = MemoryStorage()
    assert await store.reserve("k", "r1")
    assert await store.reserve("k", "r1")                     # the same request again (a retry)
    assert not await store.reserve("k", "r2")                 # someone else: taken
    store.rows["r1"] = {"request_id": "r1", "status": "Booked"}
    assert not await store.reserve("k", "r2")
    store.rows["r1"]["status"] = "Cancelled"                  # staff cancelled it
    assert await store.reserve("k", "r2")


async def test_3_an_abandoned_hold_expires_and_a_hang_up_releases_it():
    store = MemoryStorage()
    assert await store.reserve("k", "r1", hold_seconds=0.01)
    await asyncio.sleep(0.02)
    assert await store.reserve("k", "r2")                     # r1 never saved and its hold ran out
    await store.release("k", "r2")
    assert "k" not in store.reserved
    assert await store.reserve("k", "r3")
    store.rows["r3"] = {"request_id": "r3", "status": "Booked"}
    await store.release("k", "r3")                            # a saved booking is never released
    assert "k" in store.reserved


NOW = datetime(2026, 12, 14, 9, 0, tzinfo=ZoneInfo("Asia/Kolkata"))


def _next(weekday):
    d = NOW.date() + timedelta(days=1)
    while d.weekday() != weekday:
        d += timedelta(days=1)
    return d


async def _book(rt, s, day, time_, name="Lakshmi"):
    await rt.run("collect_slots", {"patient_name": name, "specialty": "general physician",
                                   "appointment_date": day.isoformat(), "appointment_time": time_}, s)
    return await rt.run("create_request", {"caller_confirmed": True}, s)


async def test_3_hanging_up_before_saving_gives_the_slot_back():
    store = MemoryStorage()
    rt = ToolRuntime(load_pack("doctor"), store, Outbox(), "t1", clock=lambda: NOW)

    class Broken(Outbox):
        async def enqueue(self, req):
            raise ConnectionError("down")

    rt_broken = ToolRuntime(load_pack("doctor"), store, Broken(), "t1", clock=lambda: NOW)
    s = Session("CA1", "en-IN", rt.pack, caller=CALLER)
    day = _next(0)
    res = await _book(rt_broken, s, day, "10:00")
    assert not res["ok"] and s.reserved                       # the place is held, the save failed
    store.rows.clear()                                        # nothing of it was kept (Postgres: one transaction)
    await rt.release_holds(s)                                 # the caller hangs up
    assert not s.reserved
    other = Session("CA2", "en-IN", rt.pack, caller="+919800000002")
    assert (await _book(rt, other, day, "10:00", "Meena"))["ok"]


# ---- 4. a withheld number never hears anyone's order

async def test_4_a_hidden_number_cannot_look_up_requests():
    store = MemoryStorage()
    store.rows["x"] = {"request_id": "x", "ref": "WC1", "tenant_id": "t1", "service_type": "water_can",
                       "status": "In progress", "caller": None, "payload": {"customer_name": "Someone"}}
    rt = ToolRuntime(load_pack("water_can"), store, Outbox(), "t1")
    res = await rt.run("check_request_status", {}, Session("CA1", "en-IN", rt.pack, caller=None))
    assert not res["ok"] and "Someone" not in json.dumps(res) and "hidden" in res["message"]


# ---- 5. the outbox stays inside its tenant

async def test_5_a_worker_never_delivers_another_tenants_request():
    outbox = Outbox()
    await outbox.enqueue({"request_id": "a", "tenant_id": "clinic-b", "ref": "DR1", "fulfillment": ["notify"]})
    sent = []

    class Sms:
        async def deliver(self, req):
            sent.append(req["ref"])
            return FulfillmentResult(ok=True)

    worker = FulfillmentWorker(outbox, {"notify": Sms()}, MemoryStorage(), tenant_id="clinic-a")
    assert await worker.run_once() == 0 and sent == []
    assert len(outbox.items) == 1                             # left for clinic B's own worker
    assert await FulfillmentWorker(outbox, {"notify": Sms()}, MemoryStorage(), tenant_id="clinic-b").run_once() == 1


async def test_5_status_updates_are_scoped_to_the_tenant():
    store = MemoryStorage()
    store.rows["r"] = {"request_id": "r", "tenant_id": "clinic-b", "status": "Booked"}
    await store.update_status("r", "Cancelled", tenant_id="clinic-a")
    assert store.rows["r"]["status"] == "Booked"


# ---- 6. Sheet calls really are one at a time

async def test_6_a_caller_that_stops_waiting_does_not_let_writes_overlap():
    running, overlaps = [], []
    lock = threading.Lock()

    class SlowSheet(FakeSpreadsheet):
        pass

    ss = SlowSheet()
    store = SheetsStorage("id", "{}", opener=lambda *_: ss)
    await store.start()

    def slow(tag):
        with lock:
            if running:
                overlaps.append(tag)
            running.append(tag)
        time.sleep(0.05)
        with lock:
            running.remove(tag)
        return tag

    first = asyncio.create_task(store._run(slow, "recall"))
    await asyncio.sleep(0.01)
    first.cancel()                                            # e.g. recall's 2-second timeout
    second = await store._run(slow, "write")
    assert second == "write" and overlaps == []
    await store.stop()


# ---- 7. Sheet state is read from the Sheet, not one process's memory

async def test_7_another_instance_can_update_a_request_and_keeps_new_columns():
    ss = FakeSpreadsheet()
    a = SheetsStorage("id", "{}", opener=lambda *_: ss)
    await a.start()
    await a.create({"request_id": "r1", "ref": "WC1", "tenant_id": "t", "service_type": "water_can",
                    "status": "In progress", "caller": CALLER, "payload": {"quantity": 2}})
    b = SheetsStorage("id", "{}", opener=lambda *_: ss)       # a second instance, or after a restart
    await b.start()
    await b.update_status("r1", None, "SM7")                  # used to be skipped silently
    assert (await b.get("r1"))["external_ref"] == "SM7"
    await b.create({"request_id": "r2", "ref": "WC2", "tenant_id": "t", "service_type": "water_can",
                    "status": "In progress", "caller": CALLER, "payload": {"quantity": 1, "landmark": "temple"}})
    await a.create({"request_id": "r3", "ref": "WC3", "tenant_id": "t", "service_type": "water_can",
                    "status": "In progress", "caller": CALLER, "payload": {"quantity": 3}})
    header = ss.sheets["water_can"].rows[0]
    assert "landmark" in header                               # a's stale header did not erase b's column
    await a.stop()
    await b.stop()


# ---- 9. one permanent failure does not stop the other deliveries

async def test_9_a_bad_sms_number_does_not_stop_the_owner_alert_retries():
    outbox = Outbox()
    await outbox.enqueue({"request_id": "r", "tenant_id": "t", "ref": "WC1", "fulfillment": ["notify", "owner"]})
    calls = {"notify": 0, "owner": 0}

    class Sms:
        async def deliver(self, req):
            calls["notify"] += 1
            return FulfillmentResult(ok=False, error="Twilio 400: The 'To' number +919800000001 is not valid",
                                     retryable=False)

    class Owner:
        def __init__(self):
            self.outcomes = [FulfillmentResult(ok=False, error="503"), FulfillmentResult(ok=True)]

        async def deliver(self, req):
            calls["owner"] += 1
            return self.outcomes.pop(0)

    worker = FulfillmentWorker(outbox, {"notify": Sms(), "owner": Owner()}, MemoryStorage(), tenant_id="t")
    await worker.run_once()
    assert outbox.dead == [] and len(outbox.items) == 1       # still being retried for the owner
    await worker.run_once(now=1e12)
    assert calls == {"notify": 1, "owner": 2}                 # the SMS was not tried again
    assert len(outbox.dead) == 1 and "notify" in outbox.dead[0]["error"]


# ---- 10. phone numbers never reach the logs

def test_10_numbers_in_error_text_are_masked():
    assert mask_numbers("Twilio 400: The 'To' number +919800000001 is not valid") == \
        "Twilio 400: The 'To' number ***0001 is not valid"
    assert mask_numbers("call 98000 00001 now") == "call ***0001 now"
    assert mask_numbers("HTTP 503 after 12s") == "HTTP 503 after 12s"


async def test_10_a_dead_letter_logs_no_number(caplog):
    caplog.set_level(logging.INFO)
    outbox = Outbox()
    await outbox.enqueue({"request_id": "r", "tenant_id": "t", "ref": "WC1", "fulfillment": ["notify"]})

    class Sms:
        async def deliver(self, req):
            return FulfillmentResult(ok=False, error="The 'To' number +919800000001 is not valid", retryable=False)

    await FulfillmentWorker(outbox, {"notify": Sms()}, MemoryStorage(), tenant_id="t").run_once(now=1e12)
    assert "+919800000001" not in caplog.text and "***0001" in caplog.text
    assert "+919800000001" not in outbox.dead[0]["error"]


# keep the unused-import checker quiet for date
_ = date
