"""Cancelled bookings: keep the Sheet and the record in step, and (optionally) follow up with the customer.

Runs for every appointment pack (shape: slot) with a Sheet view, and for any pack with `rebook.enabled`.
Every `check_every_seconds`:
  1. find bookings whose status is the pack's `on_status` (e.g. Cancelled). The shop's staff set it in the
     Sheet's dropdown or in the database; a status changed in the Sheet view is copied to the Postgres record,
     so the slot is freed for other callers too (and the other way round);
     This part always runs, so a booking cancelled in the Sheet never keeps blocking its slot;
  2. only with `rebook.enabled`: for each one still ahead (appointment not passed), with a real phone number, inside `call_hours`, put ONE
     follow-up job in the outbox: an SMS (`notify`) and/or an AI call (`callback`).

The job's request_id is derived from the booking's, so however often the watcher runs, on however many servers,
each cancelled booking is followed up once (the outbox ignores a request_id it already has). The call itself is
an ordinary Azhai conversation: /voice?rebook=<booking>&pack=<pack> (see app.py), which offers the nearest free
times and books the one the customer picks.
"""
from __future__ import annotations

import asyncio
import logging
import re
import uuid
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

from .packs import Pack, Rebook, parse_date

log = logging.getLogger("azhai.rebook")

# Status sync alone reads each appointment tab this often. The Sheet has one writer queue (orders wait behind a
# read), so it is read rarely; a pack with the follow-up on uses its own check_every_seconds (default 60).
SYNC_ONLY_SECONDS = 180


def followup_id(request_id: str) -> str:
    """The follow-up job's request_id: the same for the same booking, everywhere and always."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"azhai-rebook:{request_id}"))


def is_status(value: Any, status: str) -> bool:
    return str(value or "").strip().lower() == status.strip().lower()


def watches(pack: Pack, has_view: bool) -> bool:
    """Whether a pack gets a watcher: an appointment pack with a Sheet view (status sync), or rebook enabled."""
    rb = pack.rebook or Rebook()
    if pack.shape != "slot" or rb.on_status.lower() not in [s.lower() for s in pack.statuses]:
        return False
    return has_view or pack.rebook_on


class RebookWatcher:
    def __init__(self, pack: Pack, storage: Any, outbox: Any, tenant_id: str, view: Any = None,
                 clock: Optional[Callable[[], datetime]] = None) -> None:
        self.pack, self.storage, self.outbox, self.view, self.tenant_id = pack, storage, outbox, view, tenant_id
        self.rb, self.sched = pack.rebook or Rebook(), pack.schedule
        self.follow_up = pack.rebook_on          # off: only the status sync runs
        self.clock = clock or self.sched.now
        self.queued: set = set()              # booking request_ids already handed to the outbox by this process
        self.synced: set = set()              # cancels already copied to the Sheet (tried once)
        self.checked: Dict[str, str] = {}     # older bookings already looked up, with the Sheet status seen
        self.cancelled_in_sheet: set = set()  # bookings once seen Cancelled in the Sheet
        self._task: Optional[asyncio.Task] = None

    # ---- lifecycle

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop())
        if self.follow_up:
            log.info("pack %s: following up bookings marked %s (sms=%s, call=%s)", self.pack.id,
                     self.rb.on_status, bool(self.rb.sms), self.rb.call)
        else:
            log.info("pack %s: bookings marked %s in the Sheet free their slot", self.pack.id, self.rb.on_status)

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _loop(self) -> None:
        while True:
            try:
                await self.run_once()
            except Exception:
                log.exception("rebook watcher error (%s)", self.pack.id)
            await asyncio.sleep(self.interval)

    @property
    def interval(self) -> int:
        return self.rb.check_every_seconds if self.follow_up else max(self.rb.check_every_seconds, SYNC_ONLY_SECONDS)

    # ---- one round

    def in_call_hours(self, now: datetime) -> bool:
        start, end = self.rb.call_hours.split("-")
        return start <= now.strftime("%H:%M") < end

    async def cancelled(self) -> List[Dict[str, Any]]:
        """Bring the record and the Sheet view in line, then return the bookings with the cancel status.

        Sheet -> record: any status the pack knows (staff work in the Sheet: Completed, No-show, Cancelled...),
        so a call that asks for the status hears what the shop set, and a cancel frees the slot.
        Record -> Sheet: only a cancel (e.g. set in the database), so the Sheet never shows a freed slot as booked.
        A cancel is final: putting a cancelled booking back to Booked in the Sheet is not copied (its slot may
        already be someone else's); it is logged once instead.
        """
        base = {"tenant_id": self.tenant_id, "service_type": self.pack.service_type, "limit": 500}
        on = self.rb.on_status
        if self.view is not None:
            try:
                in_view = await self.view.query(base)            # one read of the tab per round
            except Exception:
                log.warning("could not read the %s view in the Sheet", self.pack.id, exc_info=True)
                in_view = []
            records = {r["request_id"]: r for r in await self.storage.query(base)}
            known = {s.lower(): s for s in self.pack.statuses}
            for v in in_view:
                rid, said = v.get("request_id"), str(v.get("status") or "").strip()
                if not rid:
                    continue
                rec = records.get(rid)
                if rec is None:                                  # older than the newest 500: look it up once
                    if self.checked.get(rid) == said:
                        continue
                    self.checked[rid] = said
                    rec = await self.storage.get(rid, tenant_id=self.tenant_id)
                    if rec is None:
                        continue
                    records[rid] = rec
                if is_status(said, on):
                    self.cancelled_in_sheet.add(rid)
                if is_status(rec.get("status"), on) and not is_status(said, on):
                    if rid not in self.synced:                   # the record is cancelled: the Sheet says so too
                        self.synced.add(rid)
                        if rid in self.cancelled_in_sheet:
                            log.warning("%s was put back to %s in the Sheet after being cancelled: not copied "
                                        "(a cancel is final; book a new appointment)", rec.get("ref"), said)
                        try:
                            await self.view.update_status(rid, on)
                        except Exception:
                            log.warning("could not mark %s cancelled in the Sheet", rec.get("ref"), exc_info=True)
                    continue
                new = known.get(said.lower())
                if new is None or is_status(rec.get("status"), new):
                    continue                                     # same status, or a word the pack does not know
                await self.storage.update_status(rid, new, tenant_id=self.tenant_id)
                rec["status"] = new
                log.info("%s set to %s in the Sheet: record updated", rec.get("ref"), new)
        rows = await self.storage.query({**base, "status": on})
        return rows

    def eligible(self, rec: Dict[str, Any], now: datetime) -> bool:
        if not is_status(rec.get("status"), self.rb.on_status):
            return False
        if (rec.get("tenant_id") or "default") != self.tenant_id:
            return False
        if not re.fullmatch(r"\+\d{8,15}", str(rec.get("caller") or "")):
            return False                          # a hidden number: nobody to tell
        payload = rec.get("payload") or {}
        d, t = parse_date(payload.get(self.sched.date_slot)), payload.get(self.sched.time_slot)
        if d is None or d < now.date():
            return False                          # the appointment has passed: nothing to rebook
        return not (d == now.date() and t and t <= now.strftime("%H:%M"))

    def job(self, rec: Dict[str, Any]) -> Dict[str, Any]:
        payload = rec.get("payload") or {}
        locale = rec.get("locale") or self.pack.locales[0]
        values = {**payload, "ref": rec.get("ref"), "date": payload.get(self.sched.date_slot),
                  "time": payload.get(self.sched.time_slot)}
        sms = self.pack.fill(self.pack._for_locale(self.rb.sms, locale), values) if self.rb.sms else None
        fid = followup_id(rec["request_id"])
        return {"request_id": fid, "idempotency_key": fid, "rebook_of": rec["request_id"], "ref": rec.get("ref"),
                "tenant_id": self.tenant_id, "service_type": self.pack.service_type, "caller": rec.get("caller"),
                "locale": locale, "sms_text": sms,
                "fulfillment": (["notify"] if sms else []) + (["callback"] if self.rb.call else [])}

    async def run_once(self) -> int:
        """Queue a follow-up for each newly cancelled booking; returns how many were queued."""
        rows = await self.cancelled()
        if not self.follow_up:
            return 0                              # status sync only: no SMS, no call
        now = self.clock()
        if not self.in_call_hours(now):
            return 0                              # they are picked up in the next round inside the hours
        n = 0
        for rec in rows:
            rid = rec.get("request_id")
            if not rid or rid in self.queued or not self.eligible(rec, now):
                continue
            added = await self.outbox.enqueue(self.job(rec))
            self.queued.add(rid)
            if added is False:                    # e.g. after a restart: it was followed up before
                log.info("cancelled %s was already followed up (%s)", rec.get("ref"), self.pack.service_type)
                continue
            n += 1
            log.info("follow-up queued for cancelled %s (%s)", rec.get("ref"), self.pack.service_type)
        return n


def call_context(pack: Pack, booking: Dict[str, Any], times: List[Dict[str, str]]) -> Dict[str, str]:
    """The facts REBOOK_RULES gives the model on the call."""
    sc = pack.schedule
    payload = booking.get("payload") or {}
    res = payload.get(sc.resource_slot) if sc.resource_slot else None
    when = f"{payload.get(sc.date_slot)} at {payload.get(sc.time_slot)}"
    offered = "; ".join(f"{x['weekday']} {x['date']} {x['time']}" for x in times)
    return {"ref": str(booking.get("ref") or ""), "was": f"{res}, {when}" if res else when,
            "what": sc.resource_slot or "calendar",
            "times": offered or f"none in the next {sc.days_ahead} days; apologise and suggest calling the shop"}


def booking_details(pack: Pack, booking: Dict[str, Any]) -> Dict[str, Any]:
    """The cancelled booking's details to carry over to the new one: everything but the date and time."""
    sc = pack.schedule
    payload = booking.get("payload") or {}
    return {k: v for k, v in payload.items()
            if k not in (sc.date_slot, sc.time_slot) and pack.slot(k) is not None and v not in (None, "")}
