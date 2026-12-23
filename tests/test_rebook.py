"""Optional follow-up when the shop cancels a booking (pack `rebook:`): an SMS, then an AI call that offers the
nearest free times and books the one the customer picks. Off unless the shop turns it on."""
import json
import os
import urllib.parse
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

os.environ["AZHAI_SKIP_SIGNATURE"] = "1"
os.environ["PUBLIC_BASE_URL"] = "https://azhai.example.com"

import httpx  # noqa: E402
import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import core.app as core_app  # noqa: E402
from adapters.fulfillment.callback import CallbackAdapter  # noqa: E402
from adapters.fulfillment.notify import NotifyAdapter  # noqa: E402
from adapters.storage.memory import MemoryStorage  # noqa: E402
from adapters.storage.sheets import SheetsStorage  # noqa: E402
from core.outbox import FulfillmentWorker, Outbox  # noqa: E402
from core.packs import PackError, load_pack  # noqa: E402
from core.rebook import RebookWatcher, booking_details, call_context, followup_id  # noqa: E402
from core.tools import ToolRuntime  # noqa: E402
from core.turn_loop import Session  # noqa: E402
from tests.fakes import FakeSpreadsheet, ScriptedLLM  # noqa: E402

# Thursday 10 Dec 2026, 09:30 in Chennai
NOW = datetime(2026, 12, 10, 9, 30, tzinfo=ZoneInfo("Asia/Kolkata"))
CUSTOMER = "+919800000001"


def enabled(pack_id):
    pack = load_pack(pack_id)
    if pack.rebook is None:
        return pack
    return pack.model_copy(update={"rebook": pack.rebook.model_copy(update={"enabled": True})})


DOCTOR = enabled("doctor")


def booking(rid="11111111-1111-1111-1111-111111111111", status="Cancelled", day="2026-12-12", time="10:15",
            caller=CUSTOMER, tenant="default", locale="en-IN"):
    return {"request_id": rid, "ref": "DR1234", "tenant_id": tenant, "service_type": "doctor", "status": status,
            "caller": caller, "locale": locale, "created_at": "2026-12-09T10:00:00+00:00", "updated_at": None,
            "slot_key": f"{day}T{time}|general physician",
            "payload": {"patient_name": "Ravi", "specialty": "general physician", "appointment_date": day,
                        "appointment_time": time}}


def watcher(storage, outbox=None, view=None, now=NOW, pack=DOCTOR):
    return RebookWatcher(pack, storage, outbox or Outbox(), "default", view=view, clock=lambda: now)


# ---- the setting

def test_off_by_default_in_the_shipped_packs():
    for pid in ("doctor", "car_service"):
        pack = load_pack(pid)
        assert pack.rebook is not None and not pack.rebook_on and pack.rebook.on_status == "Cancelled"
        assert enabled(pid).rebook_on


def _pack_dir(tmp_path, monkeypatch, rebook_yaml, base="doctor"):
    import shutil
    import core.packs as packs
    shutil.copytree(packs.PACKS_DIR / base, tmp_path / base)
    m = tmp_path / base / "manifest.yaml"
    text = m.read_text(encoding="utf-8").split("\n# Optional (off by default)")[0]
    m.write_text(text + "\n" + rebook_yaml, encoding="utf-8")
    monkeypatch.setattr(packs, "PACKS_DIR", tmp_path)
    return packs


def test_a_call_needs_a_greeting_and_the_status_must_exist(tmp_path, monkeypatch):
    packs = _pack_dir(tmp_path, monkeypatch, "rebook: {enabled: true, on_status: Gone, call: true}\n")
    with pytest.raises(PackError, match="needs a greeting") as e:
        packs.load_pack("doctor")
    assert "on_status Gone must be one of the statuses" in str(e.value)


def test_only_appointment_packs_can_rebook(tmp_path, monkeypatch):
    packs = _pack_dir(tmp_path, monkeypatch, "rebook: {enabled: true, call: false, sms: {en-IN: hi}}\n", base="water_can")
    with pytest.raises(PackError, match="only slot packs"):
        packs.load_pack("water_can")


def test_a_pack_that_leaves_it_off_is_not_checked(tmp_path, monkeypatch):
    packs = _pack_dir(tmp_path, monkeypatch, "rebook: {enabled: false, call: true}\n")
    assert not packs.load_pack("doctor").rebook_on


# ---- the watcher

async def test_a_cancelled_booking_gets_one_sms_and_call_job():
    store, outbox = MemoryStorage(), Outbox()
    await store.create(booking())
    w = watcher(store, outbox)
    assert await w.run_once() == 1 and await w.run_once() == 0
    job = outbox.items[0]["req"]
    assert job["request_id"] == followup_id(booking()["request_id"]) and job["rebook_of"] == booking()["request_id"]
    assert job["fulfillment"] == ["notify", "callback"] and job["caller"] == CUSTOMER
    assert job["sms_text"] == ("Arogya Clinic: sorry, your general physician appointment DR1234 on 2026-12-12 at "
                               "10:15 had to be cancelled. We will call you to book a new time.")
    # after a restart (a new watcher) or on a second server, the outbox still holds it only once, and the
    # new watcher says so instead of "queued"
    assert await watcher(store, outbox).run_once() == 0 and len(outbox.items) == 1


async def test_the_sms_is_in_the_bookings_language():
    store, outbox = MemoryStorage(), Outbox()
    await store.create(booking(locale="ta-IN"))
    await watcher(store, outbox).run_once()
    assert outbox.items[0]["req"]["sms_text"].startswith("ஆரோக்யா மருத்துவமனை: மன்னிக்கவும், 2026-12-12 10:15")


@pytest.mark.parametrize("rec", [
    booking(status="Booked"),                                   # not cancelled
    booking(day="2026-12-09"),                                  # the appointment has passed
    booking(day="2026-12-10", time="09:15"),                    # earlier today
    booking(caller=None),                                       # hidden number: nobody to tell
    booking(caller="anonymous"),
    booking(tenant="other-shop"),                               # another tenant's booking
])
async def test_nothing_to_follow_up(rec):
    store, outbox = MemoryStorage(), Outbox()
    await store.create(rec)
    assert await watcher(store, outbox).run_once() == 0 and not outbox.items


async def test_never_outside_call_hours_then_picked_up_in_the_morning():
    store, outbox = MemoryStorage(), Outbox()
    await store.create(booking())
    assert await watcher(store, outbox, now=NOW.replace(hour=21, minute=0)).run_once() == 0
    assert await watcher(store, outbox, now=NOW.replace(hour=8, minute=59)).run_once() == 0
    assert await watcher(store, outbox, now=NOW.replace(hour=9, minute=0)).run_once() == 1


async def test_sms_only_when_the_shop_turns_calls_off():
    pack = DOCTOR.model_copy(update={"rebook": DOCTOR.rebook.model_copy(update={"call": False})})
    store, outbox = MemoryStorage(), Outbox()
    await store.create(booking())
    await watcher(store, outbox, pack=pack).run_once()
    assert outbox.items[0]["req"]["fulfillment"] == ["notify"]


async def _view():
    ss = FakeSpreadsheet()
    view = SheetsStorage("id", "{}", opener=lambda a, b: ss)
    await view.start()
    return view


async def test_cancelled_in_the_sheet_updates_the_record_and_frees_the_slot():
    store, outbox, view = MemoryStorage(), Outbox(), await _view()
    rec = booking(status="Booked")
    await store.create(rec)
    key = "default:doctor:2026-12-12T10:15|general physician"
    assert await store.reserve(key, rec["request_id"])
    await view.create(rec)
    await view.update_status(rec["request_id"], "Cancelled")           # the clinic's staff, in the Sheet
    assert not await store.reserve(key, "22222222-2222-2222-2222-222222222222")
    assert await watcher(store, outbox, view=view).run_once() == 1
    assert (await store.get(rec["request_id"]))["status"] == "Cancelled"
    assert await store.reserve(key, "22222222-2222-2222-2222-222222222222")     # another caller can have it now
    await view.stop()


async def test_cancelled_in_the_database_shows_in_the_sheet():
    store, outbox, view = MemoryStorage(), Outbox(), await _view()
    rec = booking()
    await store.create(rec)
    await view.create({**rec, "status": "Booked"})
    await watcher(store, outbox, view=view).run_once()
    assert (await view.get(rec["request_id"]))["status"] == "Cancelled"
    await view.stop()


async def test_the_worker_sends_the_job_and_never_touches_a_record():
    store, outbox = MemoryStorage(), Outbox()
    await store.create(booking())
    await watcher(store, outbox).run_once()
    sent = []

    class Spy:
        def __init__(self, name):
            self.name = name

        async def deliver(self, req):
            from adapters.fulfillment.base import FulfillmentResult
            sent.append((self.name, req["caller"]))
            return FulfillmentResult(ok=True, external_ref="x")

    updates = []
    store.update_status = lambda *a, **k: updates.append(a)                  # must not be called
    worker = FulfillmentWorker(outbox, {"notify": Spy("notify"), "callback": Spy("callback")}, store,
                               service_type="doctor", tenant_id="default")
    assert await worker.run_once(now=1e12) == 1
    assert sent == [("notify", CUSTOMER), ("callback", CUSTOMER)] and updates == [] and not outbox.items


# ---- placing the call

async def test_the_call_asks_twilio_to_fetch_the_follow_up_conversation():
    seen = {}

    def handler(request):
        seen["url"], seen["form"] = str(request.url), dict(urllib.parse.parse_qsl(request.content.decode()))
        return httpx.Response(201, json={"sid": "CA9"})
    cb = CallbackAdapter("AC1", "tok", "+15596489267", "https://azhai.example.com", "doctor", True,
                         transport=httpx.MockTransport(handler))
    res = await cb.deliver({"caller": CUSTOMER, "rebook_of": "abc", "ref": "DR1234"})
    assert res.ok and res.external_ref == "CA9" and seen["url"].endswith("/Accounts/AC1/Calls.json")
    assert seen["form"] == {"To": CUSTOMER, "From": "+15596489267", "Method": "POST",
                            "Url": "https://azhai.example.com/voice?rebook=abc&pack=doctor",
                            "MachineDetection": "Enable", "MachineDetectionTimeout": "8"}


async def test_without_calls_enabled_it_is_only_logged(caplog):
    cb = CallbackAdapter("AC1", "tok", "+1", "https://azhai.example.com", "doctor", False,
                         transport=httpx.MockTransport(lambda r: pytest.fail("no call when disabled")))
    res = await cb.deliver({"caller": CUSTOMER, "rebook_of": "abc", "ref": "DR1234"})
    assert res.ok and res.external_ref == "dry-run" and CUSTOMER not in caplog.text


async def test_a_bad_number_is_not_retried():
    cb = CallbackAdapter("AC1", "tok", "+1", "https://azhai.example.com", "doctor", True)
    res = await cb.deliver({"caller": "12345", "rebook_of": "abc"})
    assert not res.ok and not res.retryable


async def test_the_sms_goes_out_through_the_normal_sms_adapter(caplog):
    sms = NotifyAdapter("AC1", "tok", "+1", False)
    res = await sms.deliver({"caller": CUSTOMER, "sms_text": "hi", "ref": "DR1234"})
    assert res.ok and res.external_ref == "dry-run"


# ---- nearest free times and the call's context

async def test_nearest_times_skip_the_cancelled_time_and_taken_ones():
    store = MemoryStorage()
    rt = ToolRuntime(DOCTOR, store, Outbox(), "default", clock=lambda: NOW)
    other = Session("CA2", "en-IN", DOCTOR, caller="+919800000002")
    await rt.run("collect_slots", {"patient_name": "Uma", "specialty": "general physician",
                                   "appointment_date": "2026-12-12", "appointment_time": "10:30"}, other)
    assert (await rt.run("create_request", {"caller_confirmed": True}, other))["ok"]
    times = await rt.suggest_times(booking())                     # Saturday 10:15 was cancelled
    assert [t["time"] for t in times] == ["10:00", "10:45", "11:00"]
    assert all(t["date"] == "2026-12-12" and t["weekday"] == "Saturday" for t in times)


async def test_a_full_day_moves_on_to_the_next_open_day():
    rt = ToolRuntime(DOCTOR, MemoryStorage(), Outbox(), "default", clock=lambda: NOW)
    rt._taken = lambda d, res=None: _all_day(rt, d, res)
    times = await rt.suggest_times(booking())
    assert times[0]["date"] == "2026-12-14" and times[0]["weekday"] == "Monday"    # Sunday is closed


async def _all_day(rt, d, res):
    return rt._sch(res).times_on(d) if d == date(2026, 12, 12) else []


def test_the_model_is_told_what_was_cancelled_and_what_is_free():
    ctx = call_context(DOCTOR, booking(), [{"date": "2026-12-12", "weekday": "Saturday", "time": "10:00"}])
    s = Session("CA1", "en-IN", DOCTOR, caller=CUSTOMER, fixed_language=True, rebook=ctx)
    system = s.history[0]["content"]
    assert "This is a call WE placed" in system and "DR1234" in system
    assert "was: general physician, 2026-12-12 at 10:15" in system and "Saturday 2026-12-12 10:00" in system
    assert booking_details(DOCTOR, booking()) == {"patient_name": "Ravi", "specialty": "general physician"}
    assert Session.from_state(s.to_state(), DOCTOR).rebook == ctx                # survives a reconnect


# ---- end to end: Twilio fetches /voice?rebook=…, the customer picks a new time

@pytest.fixture
def app(monkeypatch):
    monkeypatch.setenv("AZHAI_PACK", "water_can,doctor")
    monkeypatch.setenv("AZHAI_STORAGE", "memory")
    monkeypatch.setattr(core_app, "load_pack", enabled)
    llm = ScriptedLLM()
    monkeypatch.setattr(core_app, "make_llm", lambda settings: llm)
    a = core_app.create_app()
    a.state.llm = llm
    return a


def _next_saturday() -> date:
    d = datetime.now(ZoneInfo("Asia/Kolkata")).date() + timedelta(days=2)
    while d.weekday() != 5:
        d += timedelta(days=1)
    return d


async def _seed(app, **kw):
    rec = booking(day=_next_saturday().isoformat(), **kw)
    await app.state.runtimes["doctor"].storage.create(rec)
    return rec


def _voice(client, rid, to=CUSTOMER):
    return client.post(f"/voice?rebook={rid}&pack=doctor",
                       data={"To": to, "From": "+15596489267", "Direction": "outbound-api"}).text


async def test_twiml_greets_by_name_in_the_bookings_language(app):
    rec = await _seed(app, locale="ta-IN")
    xml = _voice(TestClient(app), rec["request_id"])
    assert 'welcomeGreeting="வணக்கம் Ravi, நான் ஆரோக்யா' in xml and 'language="ta-IN"' in xml
    assert f'<Parameter name="rebook" value="{rec["request_id"]}" />' in xml and '<Parameter name="pack" value="doctor" />' in xml


@pytest.mark.parametrize("kw,to", [({"status": "Booked"}, CUSTOMER), ({}, "+919811111111")])
async def test_never_for_a_live_booking_or_another_number(app, kw, to):
    rec = await _seed(app, **kw)
    assert "<Hangup/>" in _voice(TestClient(app), rec["request_id"], to=to)


async def test_the_customer_books_the_nearest_time_on_the_call(app):
    rec = await _seed(app)
    day = rec["payload"]["appointment_date"]
    llm = app.state.llm
    llm.replies = [
        ["Ten o'clock that Saturday is free. Shall I book it?",
         ("collect_slots", {"appointment_date": day, "appointment_time": "10:00"})],
        ["Done.", ("create_request", {"caller_confirmed": True})],
        ["Your new reference is on its way by SMS. Anything else?"]]
    with TestClient(app) as client:
        with client.websocket_connect("/ws") as ws:
            ws.send_text(json.dumps({"type": "setup", "callSid": "CA7", "from": "+15596489267", "to": CUSTOMER,
                                     "direction": "outbound-api",
                                     "customParameters": {"rebook": rec["request_id"], "pack": "doctor"}}))
            ws.send_text(json.dumps({"type": "prompt", "voicePrompt": "yes please, the nearest one", "last": True}))
            assert "Ten o'clock" in _tokens(ws)
            ws.send_text(json.dumps({"type": "prompt", "voicePrompt": "yes", "last": True}))
            assert "reference" in _tokens(ws)
    system = llm.calls[0]["messages"][0]["content"]
    assert "This is a call WE placed" in system and "Call language: English" in system
    assert llm.calls[0]["messages"][1]["content"].startswith("Hello Ravi, this is the AI assistant of Arogya")
    rows = await app.state.runtimes["doctor"].storage.query({"service_type": "doctor", "status": "Booked"})
    assert len(rows) == 1 and rows[0]["caller"] == CUSTOMER
    assert rows[0]["payload"] == {"patient_name": "Ravi", "specialty": "general physician",
                                  "appointment_date": day, "appointment_time": "10:00"}


def _tokens(ws) -> str:
    out = []
    while True:
        m = json.loads(ws.receive_text())
        if m.get("type") == "text":
            out.append(m.get("token", ""))
            if m.get("last"):
                return "".join(out)


def test_the_signature_covers_the_rebook_link(monkeypatch):
    from twilio.request_validator import RequestValidator
    monkeypatch.setenv("AZHAI_PACK", "water_can,doctor")
    monkeypatch.setenv("AZHAI_STORAGE", "memory")
    monkeypatch.setenv("AZHAI_SKIP_SIGNATURE", "0")
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "tok")
    monkeypatch.setattr(core_app, "load_pack", enabled)
    client = TestClient(core_app.create_app())
    form = {"To": CUSTOMER, "From": "+15596489267", "Direction": "outbound-api"}
    sign = RequestValidator("tok").compute_signature
    url = "https://azhai.example.com/voice?rebook=abc&pack=doctor"
    ok = client.post("/voice?rebook=abc&pack=doctor", data=form, headers={"X-Twilio-Signature": sign(url, form)})
    assert ok.status_code == 200 and "<Hangup/>" in ok.text          # signed: answered (no such booking here)
    forged = client.post("/voice?rebook=abc&pack=doctor", data=form,
                         headers={"X-Twilio-Signature": sign("https://azhai.example.com/voice", form)})
    assert forged.status_code == 403


# ---- review follow-ups: status sync without rebook, one turn at a time, get() scoped by tenant

def test_every_appointment_pack_with_a_sheet_view_syncs_cancellations():
    from core.rebook import watches
    doctor = load_pack("doctor")                                     # rebook off, as shipped
    assert watches(doctor, has_view=True) and not watches(doctor, has_view=False)
    assert watches(DOCTOR, has_view=False)                           # rebook on: always watched
    assert not watches(load_pack("water_can"), has_view=True)        # orders: no slot to free


async def test_with_rebook_off_a_sheet_cancel_still_frees_the_slot_but_nobody_is_called():
    store, outbox, view = MemoryStorage(), Outbox(), await _view()
    rec = booking(status="Booked")
    await store.create(rec)
    key = "default:doctor:2026-12-12T10:15|general physician"
    assert await store.reserve(key, rec["request_id"])
    await view.create(rec)
    await view.update_status(rec["request_id"], "Cancelled")
    w = watcher(store, outbox, view=view, pack=load_pack("doctor"))
    assert not w.follow_up and await w.run_once() == 0
    assert (await store.get(rec["request_id"]))["status"] == "Cancelled"
    assert await store.reserve(key, "22222222-2222-2222-2222-222222222222") and not outbox.items
    await view.stop()


async def test_get_only_returns_this_tenants_booking():
    store = MemoryStorage()
    await store.create(booking(tenant="shop-b"))
    rid = booking()["request_id"]
    assert await store.get(rid) is not None
    assert await store.get(rid, tenant_id="default") is None and (await store.get(rid, tenant_id="shop-b"))


# ---- every status set in the Sheet reaches the record; a cancel is final; the Sheet is read rarely

async def _booked_in_both(store, view, **kw):
    rec = booking(status="Booked", **kw)
    await store.create(rec)
    await view.create(rec)
    return rec


async def test_completed_in_the_sheet_reaches_the_record_so_a_status_call_hears_it():
    store, view = MemoryStorage(), await _view()
    rec = await _booked_in_both(store, view)
    await view.update_status(rec["request_id"], "Completed")
    await watcher(store, view=view, pack=load_pack("doctor")).run_once()
    assert (await store.get(rec["request_id"]))["status"] == "Completed"
    await view.stop()


async def test_a_word_the_pack_does_not_know_is_ignored():
    store, view = MemoryStorage(), await _view()
    rec = await _booked_in_both(store, view)
    await view.update_status(rec["request_id"], "maybe later??")
    await watcher(store, view=view, pack=load_pack("doctor")).run_once()
    assert (await store.get(rec["request_id"]))["status"] == "Booked"
    await view.stop()


async def test_a_cancel_is_final_putting_it_back_in_the_sheet_is_undone_once(caplog):
    store, view = MemoryStorage(), await _view()
    rec = await _booked_in_both(store, view)
    w = watcher(store, view=view, pack=load_pack("doctor"))
    await view.update_status(rec["request_id"], "Cancelled")
    await w.run_once()                                               # the slot is freed
    await view.update_status(rec["request_id"], "Booked")            # staff change their mind in the Sheet
    await w.run_once()
    assert (await store.get(rec["request_id"]))["status"] == "Cancelled"
    assert (await view.get(rec["request_id"]))["status"] == "Cancelled" and "a cancel is final" in caplog.text
    await view.update_status(rec["request_id"], "Booked")            # again: left alone, no tug of war
    await w.run_once()
    assert (await view.get(rec["request_id"]))["status"] == "Booked"
    assert (await store.get(rec["request_id"]))["status"] == "Cancelled"
    await view.stop()


async def test_one_sheet_read_per_round():
    store, view = MemoryStorage(), await _view()
    for i in range(3):
        await _booked_in_both(store, view, rid=f"1111111{i}-1111-1111-1111-111111111111")
    reads = []
    original = view.query
    view.query = lambda spec: reads.append(spec) or original(spec)
    await watcher(store, view=view, pack=load_pack("doctor")).run_once()
    assert len(reads) == 1
    await view.stop()


def test_status_sync_alone_reads_the_sheet_every_3_minutes():
    from core.rebook import SYNC_ONLY_SECONDS
    assert watcher(MemoryStorage(), pack=load_pack("doctor")).interval == SYNC_ONLY_SECONDS == 180
    assert watcher(MemoryStorage()).interval == 60                       # follow-up on: as the pack says


# ---- real-call fixes: after the new booking, "no" means "nothing else"; a yes already given is not asked again

async def test_after_rebooking_a_no_means_nothing_else_not_cancel():
    rt = ToolRuntime(DOCTOR, MemoryStorage(), Outbox(), "default", clock=lambda: NOW)
    s = Session("CA1", "ta-IN", DOCTOR, caller=CUSTOMER, fixed_language=True,
                rebook=call_context(DOCTOR, booking(), []))
    assert "Once create_request has succeeded, the new booking stands" in s.history[0]["content"]
    s.slots = booking_details(DOCTOR, booking())
    await rt.run("collect_slots", {"appointment_date": "2026-12-12", "appointment_time": "10:30"}, s)
    done = await rt.run("create_request", {"caller_confirmed": True}, s)
    assert done["ok"] and "a 'no' only means they need nothing more" in done["note"]
    assert s.rebook["rebooked"] == done["reference"]
    assert Session.from_state(s.to_state(), DOCTOR).rebook["rebooked"] == done["reference"]


async def test_an_ordinary_booking_gets_no_rebook_note():
    rt = ToolRuntime(DOCTOR, MemoryStorage(), Outbox(), "default", clock=lambda: NOW)
    s = Session("CA2", "en-IN", DOCTOR, caller=CUSTOMER)
    await rt.run("collect_slots", {"patient_name": "Uma", "specialty": "general physician",
                                   "appointment_date": "2026-12-12", "appointment_time": "10:30"}, s)
    assert "note" not in await rt.run("create_request", {"caller_confirmed": True}, s)


async def test_without_the_confirmation_flag_the_model_is_told_to_retry_if_yes_was_said():
    rt = ToolRuntime(DOCTOR, MemoryStorage(), Outbox(), "default", clock=lambda: NOW)
    res = await rt.run("create_request", {}, Session("CA3", "ta-IN", DOCTOR, caller=CUSTOMER))
    assert not res["ok"] and "ஓகே" in res["next"] and "caller_confirmed true" in res["next"]


# ---- after a restart the log says "already followed up"; voicemail is hung up on; Deepgram failure reconnects

async def test_a_restart_logs_already_followed_up_not_queued(caplog):
    import logging
    store, outbox = MemoryStorage(), Outbox()
    await store.create(booking())
    await watcher(store, outbox).run_once()
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="azhai.rebook"):
        assert await watcher(store, outbox).run_once() == 0
    assert "already followed up" in caplog.text and "follow-up queued" not in caplog.text


@pytest.mark.parametrize("who", ["machine_start", "machine_end_beep", "fax"])
async def test_voicemail_is_hung_up_on(app, who):
    rec = await _seed(app)
    xml = TestClient(app).post(f"/voice?rebook={rec['request_id']}&pack=doctor",
                               data={"To": CUSTOMER, "Direction": "outbound-api", "AnsweredBy": who}).text
    assert "<Hangup/>" in xml and "ConversationRelay" not in xml


@pytest.mark.parametrize("who", ["human", "unknown", ""])
async def test_a_person_or_unsure_gets_the_conversation(app, who):
    rec = await _seed(app)
    xml = TestClient(app).post(f"/voice?rebook={rec['request_id']}&pack=doctor",
                               data={"To": CUSTOMER, "Direction": "outbound-api", "AnsweredBy": who}).text
    assert "ConversationRelay" in xml


def test_every_relay_reports_back_when_it_ends(app):
    xml = TestClient(app).post("/voice", data={"From": CUSTOMER}).text
    assert '<Connect action="https://azhai.example.com/relay-ended">' in xml


def _ended(client, query="", **form):
    return client.post("/relay-ended" + query, data={"CallSid": "CA5", **form}).text


async def test_a_deepgram_failure_reconnects_once_with_google_and_says_sorry(app):
    await app.state.sessions.save("CA5", {"session": {"locale": "ta-IN"}, "menu": None})
    client = TestClient(app)
    xml = _ended(client, SessionStatus="failed", ErrorMessage="Deepgram connection attempt timed out after 2s")
    assert 'language="ta-IN"' in xml and 'welcomeGreeting="சாரி, லைன் கொஞ்சம் கட் ஆயிடுச்சு. சொல்லுங்க."' in xml
    assert 'transcriptionProvider="Deepgram"' not in xml and 'transcriptionProvider="Google"' in xml
    assert '<Connect action="https://azhai.example.com/relay-ended?retry=1">' in xml
    # if Google fails too, the call ends instead of looping
    assert "<Hangup/>" in _ended(client, "?retry=1", SessionStatus="failed", ErrorMessage="Deepgram timed out")


async def test_the_relay_error_seen_on_the_websocket_counts_too(app):
    client = TestClient(app)
    with client.websocket_connect("/ws") as ws:
        ws.send_text(json.dumps({"type": "setup", "callSid": "CA6", "from": CUSTOMER}))
        ws.receive_text()
        ws.send_text(json.dumps({"type": "error", "description": "Deepgram connection attempt timed out after 2s"}))
    xml = client.post("/relay-ended", data={"CallSid": "CA6", "SessionStatus": "failed", "ErrorCode": "64107"}).text
    assert "ConversationRelay" in xml and 'transcriptionProvider="Google"' in xml


@pytest.mark.parametrize("form", [{"SessionStatus": "completed"},                      # the caller hung up
                                  {"SessionStatus": "ended", "HandoffData": "{}"},    # we ended it
                                  {"SessionStatus": "failed", "ErrorCode": "39001",
                                   "ErrorMessage": "Network connection to WebSocket server failed."}])
def test_any_other_end_just_hangs_up(app, form):
    assert "<Hangup/>" in _ended(TestClient(app), **form)


def test_still_in_the_menu_reconnects_without_the_sorry_line(app):
    xml = _ended(TestClient(app), SessionStatus="failed", ErrorMessage="Deepgram connection attempt timed out")
    assert "ConversationRelay" in xml and "welcomeGreeting" not in xml and 'dtmfDetection="true"' in xml


def test_relay_ended_needs_twilios_signature(monkeypatch):
    monkeypatch.setenv("AZHAI_PACK", "water_can,doctor")
    monkeypatch.setenv("AZHAI_STORAGE", "memory")
    monkeypatch.setenv("AZHAI_SKIP_SIGNATURE", "0")
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "tok")
    client = TestClient(core_app.create_app())
    assert client.post("/relay-ended", data={"CallSid": "CA1", "SessionStatus": "failed"}).status_code == 403
