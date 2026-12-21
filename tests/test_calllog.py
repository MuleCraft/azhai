"""Call log: one row per call in a "calls" tab, so the owner sees every call (not only orders)."""
import json
import os

os.environ["AZHAI_SKIP_SIGNATURE"] = "1"
os.environ["PUBLIC_BASE_URL"] = "https://azhai.example.com"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import core.app as core_app  # noqa: E402
from adapters.storage.memory import MemoryStorage  # noqa: E402
from adapters.storage.sheets import SheetsStorage  # noqa: E402
from core.calllog import HUNG_UP, NO_REQUEST, NOT_UNDERSTOOD, PLACED, SILENCE, CallLog, CallRecord  # noqa: E402
from tests.fakes import FakeSpreadsheet, ScriptedLLM  # noqa: E402

SETUP = {"type": "setup", "callSid": "CA1", "from": "+919800000001", "direction": "inbound"}


def test_how_a_call_ended():
    r = CallRecord("CA1", "+919800000001")
    assert r.row(refs=["WC1234"])["status"] == PLACED and r.row(refs=["WC1234"])["ref"] == "WC1234"
    assert r.row(caller_finished=True)["status"] == NO_REQUEST
    assert r.row()["status"] == HUNG_UP
    r.outcome = SILENCE
    assert r.row()["status"] == SILENCE
    assert r.row(refs=["WC1"])["status"] == PLACED          # a request placed wins over everything


def test_a_row_has_no_conversation_in_it():
    r = CallRecord("CA1", "+919800000001", "outbound-api")
    r.service, r.locale, r.returning = "doctor", "ta-IN", True
    row = r.row(refs=["DR1"])
    assert row["service_type"] == "calls" and row["caller"] == "+919800000001" and row["locale"] == "ta-IN"
    assert row["payload"] == {"service": "doctor", "duration_s": 0, "direction": "outgoing", "returning_caller": "yes"}


async def test_rows_go_to_a_calls_tab_in_the_sheet():
    ss = FakeSpreadsheet()
    store = SheetsStorage("id", "{}", opener=lambda *_: ss)
    await store.start()
    log = CallLog(store)
    r = CallRecord("CA9", "+919800000001")
    r.service = "water_can"
    log.finish(r, refs=["WC1"])
    await log.drain()
    ws = ss.sheets["calls"]
    header, row = ws.rows[0], ws.rows[1]
    assert dict(zip(header, row))["status"] == PLACED and dict(zip(header, row))["service"] == "water_can"
    assert "raw_json" in header and "transcript" not in " ".join(header)


async def test_a_reconnect_keeps_one_row_with_the_last_ending():
    store = MemoryStorage()
    log = CallLog(store)
    log.finish(CallRecord("CA1", "+91"), refs=None)                 # network blip: looked like a hang-up
    await log.drain()
    log.finish(CallRecord("CA1", "+91"), refs=["WC1"])              # the resumed call placed the order
    await log.drain()
    assert len(store.rows) == 1 and store.rows["CA1"]["status"] == PLACED


async def test_a_failing_store_never_breaks_anything(caplog):
    class Broken:
        async def create(self, rec):
            raise ConnectionError("google is down")

    log = CallLog(Broken())
    log.finish(CallRecord("CA1", "+91"))
    await log.drain()
    assert "could not write the call log row" in caplog.text


# ---- over a real (test) call

@pytest.fixture
def make(monkeypatch):
    def _make(packs="water_can", *replies):
        monkeypatch.setenv("AZHAI_PACK", packs)
        monkeypatch.setenv("AZHAI_STORAGE", "memory")
        monkeypatch.setenv("AZHAI_SILENCE_SECONDS", "0.1")
        monkeypatch.setenv("AZHAI_SILENCE_REPROMPTS", "1")
        monkeypatch.setattr(core_app, "speak_seconds", lambda text: 0)
        monkeypatch.setattr("core.turn_loop.speak_seconds", lambda text: 0)
        monkeypatch.setattr(core_app, "make_llm", lambda settings: ScriptedLLM(*replies))
        return core_app.create_app()
    return _make


def test_a_silent_call_is_logged(make):
    app = make("water_can")
    with TestClient(app) as client:
        with client.websocket_connect("/ws") as ws:
            ws.send_text(json.dumps(SETUP))
            while json.loads(ws.receive_text()).get("type") != "end":
                pass
        row = app.state.call_log.store.rows["CA1"]
    assert row["status"] == SILENCE and row["payload"]["service"] == "water_can" and row["locale"]


def test_a_caller_who_hangs_up_is_logged(make):
    app = make("water_can")
    with TestClient(app) as client:
        with client.websocket_connect("/ws") as ws:
            ws.send_text(json.dumps(SETUP))
        # the app shuts down here: the pending row is written first
    assert app.state.call_log.store.rows["CA1"]["status"] == HUNG_UP


def test_menu_not_understood_is_logged(make):
    app = make("water_can,doctor")
    with TestClient(app) as client:
        with client.websocket_connect("/ws") as ws:
            ws.send_text(json.dumps(SETUP))
            for _ in range(3):
                ws.send_text(json.dumps({"type": "dtmf", "digit": "7"}))
            while json.loads(ws.receive_text()).get("type") != "end":
                pass
    row = app.state.call_log.store.rows["CA1"]
    assert row["status"] == NOT_UNDERSTOOD and row["payload"]["service"] == "-"
