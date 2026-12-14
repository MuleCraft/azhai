"""Tool runtime (US-3): the functions the LLM may call, generated from the pack's slots.

Engine mechanics only — nothing here is specific to a use case:
  collect_slots         save + validate details the caller gave (types/limits from the manifest)
  create_request        save the request, only after an explicit caller confirmation
  check_request_status  look up the caller's own earlier requests
  end_call              hang up after the goodbye
  find_free_slots       slot packs only: free times on a date (opening hours minus bookings)
  price_order           shop packs only: price the item list from the catalogue (the bill is code, not the LLM)

Slot packs reserve the time atomically (storage.reserve) before the request is saved,
so two callers can never both get the same appointment.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional

from .packs import Pack, parse_date

# Indian scripts (Devanagari … Sinhala, incl. Tamil U+0B80–U+0BFF): not stored when store_english is on.
NATIVE_SCRIPT = re.compile(r"[\u0900-\u0DFF]")
ENGLISH_ONLY = ("save {key} in English letters, not the caller's script: transliterate names and place names "
                "(கவிதா -> Kavitha, அண்ணா நகர் -> Anna Nagar) and translate other words "
                "(பார்க் எதிரில் -> opposite the park). Keep talking to the caller in their own language.")

if TYPE_CHECKING:
    from .turn_loop import Session

log = logging.getLogger("azhai.tools")


def _obj(props: Dict[str, Any], required: List[str]) -> Dict[str, Any]:
    return {"type": "object", "properties": props, "required": required}


class ToolRuntime:
    def __init__(self, pack: Pack, storage: Any, outbox: Any, tenant_id: str,
                 clock: Optional[Callable[[], datetime]] = None, store_english: bool = True,
                 languages: Optional[List[str]] = None) -> None:
        self.pack, self.storage, self.outbox, self.tenant_id = pack, storage, outbox, tenant_id
        self.store_english = store_english
        self.languages = list(languages or [])        # call languages it may switch between (menu mode)
        self.sched = pack.schedule if pack.shape == "slot" else None
        self.clock = clock or (self.sched.now if self.sched else (lambda: datetime.now(timezone.utc)))

    def definitions(self) -> List[Dict[str, Any]]:
        p = self.pack
        language_tools = [] if len(self.languages) < 2 else [
            {"name": "switch_language",
             "description": "Switch the call (voice and speech recognition) to another language: only when the "
                            "caller clearly asks to speak that language (a name or word in it is not a request), "
                            "or to en-IN when you still cannot understand them after two repeats.",
             "parameters": _obj({"locale": {"type": "string", "enum": self.languages}}, ["locale"])}]
        slot_tools = language_tools + ([] if not self.sched else [
            {"name": "find_free_slots",
             "description": "List the free appointment times on a date. Call it before offering times.",
             "parameters": _obj({"date": {"type": "string", "description": "YYYY-MM-DD"},
                                 **({self.sched.resource_slot: {"type": "string", "enum": list(self.sched.resources)}}
                                    if self.sched.resource_slot else {})}, ["date"])}])
        if p.catalogue:
            slot_tools.append(
                {"name": "price_order",
                 "description": "Price the caller's item list from the price list and save it as the order's items. "
                                "Send the WHOLE list every time it changes (it replaces the earlier one). Use the exact "
                                "item names and pack sizes from the price list; an item that is not listed keeps the "
                                "caller's words in English and is priced by the shop later.",
                 "parameters": _obj({"items": {"type": "array", "items": _obj({
                     "item": {"type": "string", "description": "item name from the price list"},
                     "size": {"type": "string", "description": "pack size, e.g. 1 kg, 500 g, 1 L, 6 pcs"},
                     "quantity": {"type": "integer", "description": "number of packs of that size"}},
                     ["item", "quantity"])}}, ["items"])})
        details = [sl for sl in p.slots if not (p.catalogue and sl.name == p.cart_slot)]
        return slot_tools + [
            {"name": "collect_slots",
             "description": f"Save the details the caller just gave for the {p.title.lower()}. Include only details "
                            "you heard." + (" Write every value in English letters: transliterate names and places, "
                                            "translate other words." if self.store_english else ""),
             "parameters": _obj({s.name: s.json_schema() for s in details}, [])},
            {"name": "create_request",
             "description": f"Place the {p.title.lower()} once every required detail is saved AND the caller clearly said yes to your read-back.",
             "parameters": _obj({"caller_confirmed": {"type": "boolean", "description": "true only after a clear yes"}}, ["caller_confirmed"])},
            {"name": "check_request_status",
             "description": "Look up an earlier request made from this phone, by reference number (leave empty for the latest).",
             "parameters": _obj({"reference": {"type": "string"}}, [])},
            {"name": "end_call",
             "description": "Hang up, only when the caller has said they are finished (or wants to stop). "
                            "Say a short goodbye in the same reply first.",
             "parameters": _obj({"reason": {"type": "string", "enum": ["completed", "caller_done", "off_topic", "other"]}}, ["reason"])},
        ]

    async def recall(self, caller: Optional[str], timeout: float = 2.0) -> Dict[str, Any]:
        """What this caller told us last time (remembered slots only, same tenant + service).

        Never blocks or breaks a call: no number, a hidden number, a slow or failing store -> {}.
        """
        if not caller or not re.fullmatch(r"\+\d{8,15}", caller):
            return {}
        try:
            rows = await asyncio.wait_for(self.storage.query(
                {"tenant_id": self.tenant_id, "service_type": self.pack.service_type, "caller": caller, "limit": 5}),
                timeout)
        except Exception:
            log.warning("recall failed for %s; continuing as a new caller", self.pack.service_type, exc_info=True)
            return {}
        rows = [r for r in rows if r.get("caller") == caller and str(r.get("status") or "").lower() != "cancelled"]
        if not rows:
            return {}
        last = rows[0]
        payload = last.get("payload") or {}
        known = {sl.name: payload[sl.name] for sl in self.pack.slots if sl.remember and payload.get(sl.name)}
        return {"known": known, "locale": last.get("locale"), "ref": last.get("ref"),
                "created_at": last.get("created_at"), "requests": len(rows)}

    async def run(self, name: str, args: Dict[str, Any], session: "Session") -> Dict[str, Any]:
        fn = getattr(self, f"_t_{name}", None)
        if fn is None:
            return {"ok": False, "error": f"unknown tool {name}"}
        try:
            return await fn(args or {}, session)
        except Exception:        # a failing tool must never crash the call
            log.exception("tool %s failed", name)
            return {"ok": False, "error": "internal error; apologise and offer to take a message"}

    async def _t_collect_slots(self, args: Dict[str, Any], s: "Session") -> Dict[str, Any]:
        saved, problems = {}, []
        for key, raw in args.items():
            slot = self.pack.slot(key)
            if slot is None:
                problems.append(f"{key} is not a detail of this service")
                continue
            if self.pack.catalogue and key == self.pack.cart_slot:
                problems.append(f"save {key} with price_order, which also works out the bill")
                continue
            if not slot.required and (raw is None or str(raw).strip() == ""):
                continue
            value, problem = slot.validate_value(raw)
            if not problem and self.store_english and isinstance(value, str) and NATIVE_SCRIPT.search(value):
                problem = ENGLISH_ONLY.format(key=key)
            if problem:
                problems.append(problem)
                s.slots.pop(key, None)
            else:
                s.slots[key] = saved[key] = value
        extra: Dict[str, Any] = {}
        if self.sched and self.sched.date_slot in s.slots:
            extra = await self._check_slot(s, problems)
            for k in (self.sched.date_slot, self.sched.time_slot):
                if k not in s.slots:
                    saved.pop(k, None)
        return {"ok": not problems, "saved": saved, "problems": problems, "missing": self.pack.missing(s.slots), **extra}

    # ---- shop packs: the bill

    BILL_KEYS = ("item_total", "delivery_charge", "bill_total", "bill")

    async def _t_price_order(self, args: Dict[str, Any], s: "Session") -> Dict[str, Any]:
        cat, cart = self.pack.catalogue, self.pack.cart_slot
        if cat is None:
            return {"ok": False, "error": "this service has no price list"}
        wanted = args.get("items")
        if not isinstance(wanted, list):
            return {"ok": False, "error": "items must be a list of {item, size, quantity}"}
        bill = cat.price(wanted)
        problems = list(bill["problems"])
        if self.store_english:
            for ln in bill["lines"]:
                if NATIVE_SCRIPT.search(ln["item"]):
                    problems.append(f"{ln['item']}: " + ENGLISH_ONLY.format(key="the item name"))
            if any(NATIVE_SCRIPT.search(ln["item"]) for ln in bill["lines"]):
                bill["lines"] = []
        for k in (cart, *self.BILL_KEYS):
            s.slots.pop(k, None)
        s.say_total = ""
        if not bill["lines"]:
            return {"ok": False, "problems": problems or ["no items yet"], "missing": self.pack.missing(s.slots)}
        s.slots[cart] = cat.items_text(bill)
        s.slots.update(item_total=bill["item_total"], delivery_charge=bill["delivery_charge"],
                       bill_total=bill["total"], bill=cat.bill_text(bill))
        s.say_total = cat.spoken_total(bill)
        out = {"ok": not problems, "lines": bill["lines"], "item_total": bill["item_total"],
               "delivery_charge": bill["delivery_charge"], "total": bill["total"],
               "priced_by_shop_later": bill["to_confirm"], "problems": problems,
               "missing": self.pack.missing(s.slots),
               "say_total": cat.spoken_total(bill),
               "read_back": "Read the items back once and then say say_total (in the caller's language)."}
        if bill["below_minimum"]:
            out["below_minimum"] = (f"the minimum order is {cat.delivery.minimum_order} rupees; "
                                    "ask if they want to add something")
        return out

    def _bill_problem(self, s: "Session") -> Optional[str]:
        cat = self.pack.catalogue
        if not cat:
            return None
        if "bill_total" not in s.slots:
            return "price the item list with price_order first"
        if (s.slots["item_total"] < cat.delivery.minimum_order
                and "price to confirm" not in str(s.slots.get(self.pack.cart_slot))):
            return f"the minimum order is {cat.delivery.minimum_order} rupees; ask the caller to add items"
        return None

    # ---- slot packs

    def _slot(self, s: "Session") -> tuple:
        return parse_date(s.slots[self.sched.date_slot]), s.slots.get(self.sched.time_slot)

    def _resource(self, s: "Session") -> Optional[str]:
        """The calendar this booking is for (e.g. the specialty); None when the pack has one calendar."""
        return s.slots.get(self.sched.resource_slot) if self.sched.resource_slot else None

    def _sch(self, resource: Optional[str]):
        return self.sched.for_resource(resource)

    def _slot_key(self, d: date, t: str, resource: Optional[str]) -> str:
        return f"{d.isoformat()}T{t}" + (f"|{resource}" if self.sched.resource_slot else "")

    async def _taken(self, d: date, resource: Optional[str] = None) -> List[str]:
        """Booked start times that day (one entry per booking), for one resource's calendar."""
        rows = await self.storage.query({"tenant_id": self.tenant_id, "service_type": self.pack.service_type,
                                         "slot_key_prefix": d.isoformat() + "T", "limit": 1000})
        out = []
        for r in rows:
            key = r.get("slot_key")
            if not key or str(r.get("status") or "").lower() == "cancelled":
                continue
            if self.sched.resource_slot:
                # keys from before resources existed belong to the first (default) calendar
                owner = key.split("|", 1)[1] if "|" in key else self.sched.default_resource()
                if owner != resource:
                    continue
            out.append(key[11:16])
        return out

    async def _nearest_free(self, d: date, t: str, resource: Optional[str] = None, n: int = 3) -> List[str]:
        free = self._sch(resource).free_times(d, await self._taken(d, resource), self.clock())
        mins = lambda x: int(x[:2]) * 60 + int(x[3:])          # noqa: E731
        return sorted(free, key=lambda x: (abs(mins(x) - mins(t)), x))[:n]

    async def _check_slot(self, s: "Session", problems: List[str]) -> Dict[str, Any]:
        """Check the date (and time, if given) against the calendar's hours and existing bookings."""
        res = self._resource(s)
        if self.sched.resource_slot and res is None:
            return {"note": f"ask for the {self.sched.resource_slot} first; the date and time are checked against it"}
        sch = self._sch(res)
        d, t = self._slot(s)
        problem = sch.check(d, None, self.clock())
        if problem:
            s.slots.pop(self.sched.date_slot, None)
            s.slots.pop(self.sched.time_slot, None)
            problems.append(problem)
            return {}
        if t is None:
            return {}
        problem = sch.check(d, t, self.clock())
        if problem is None and sch.is_full(t, await self._taken(d, res)):
            problem = f"{t} on {d.isoformat()} is already booked"
        if problem:
            s.slots.pop(self.sched.time_slot, None)
            problems.append(problem)
            return {"nearest_free_times": await self._nearest_free(d, t, res)}
        return {}

    async def _reserve(self, slot_key: str, capacity: int) -> bool:
        """Take one of the slot's places atomically. Capacity 1 keeps the plain key (doctor);
        capacity N tries places #1..#N, so the store's primary key still forbids overbooking."""
        base = f"{self.tenant_id}:{self.pack.service_type}:{slot_key}"
        if capacity == 1:
            return await self.storage.reserve(base)
        for place in range(1, capacity + 1):
            if await self.storage.reserve(f"{base}#{place}"):
                return True
        return False

    async def _t_find_free_slots(self, args: Dict[str, Any], s: "Session") -> Dict[str, Any]:
        d = parse_date(args.get("date"))
        if d is None:
            return {"ok": False, "error": "date must look like 2026-12-31"}
        res = None
        if self.sched.resource_slot:
            raw = args.get(self.sched.resource_slot) or s.slots.get(self.sched.resource_slot)
            res, problem = self.pack.slot(self.sched.resource_slot).validate_value(raw) if raw else (None, None)
            if res is None:
                return {"ok": False, "error": problem or f"ask which {self.sched.resource_slot} first",
                        "options": list(self.sched.resources)}
        sch = self._sch(res)
        now = self.clock()
        problem = sch.check(d, None, now)
        free = [] if problem else sch.free_times(d, await self._taken(d, res), now)
        if free:
            return {"ok": True, "date": d.isoformat(), "weekday": d.strftime("%A"), "free_times": free,
                    **({self.sched.resource_slot: res} if res else {})}
        later: List[Dict[str, Any]] = []
        nd, last = max(d + timedelta(days=1), now.date()), now.date() + timedelta(days=sch.days_ahead)
        while len(later) < 3 and nd <= last:
            day, nd = nd, nd + timedelta(days=1)
            if sch.check(day, None, now):
                continue
            nfree = sch.free_times(day, await self._taken(day, res), now)
            if nfree:
                later.append({"date": day.isoformat(), "weekday": day.strftime("%A"), "first_free": nfree[:3]})
        return {"ok": False, "date": d.isoformat(), "problem": problem or "fully booked that day",
                "next_days_with_free_times": later}

    async def _t_create_request(self, args: Dict[str, Any], s: "Session") -> Dict[str, Any]:
        if args.get("caller_confirmed") is not True:
            return {"ok": False, "error": "nothing was saved: read the details back and get a clear yes first"}
        missing = self.pack.missing(s.slots)
        if missing:
            return {"ok": False, "error": "nothing was saved: details missing", "missing": missing}
        problem = self._bill_problem(s)
        if problem:
            return {"ok": False, "error": "nothing was saved: " + problem}
        slot_key = None
        if self.sched:
            problems: List[str] = []
            extra = await self._check_slot(s, problems)
            if problems:
                return {"ok": False, "error": "nothing was saved: " + problems[0],
                        "missing": self.pack.missing(s.slots), **extra}
            d, t = self._slot(s)
            res = self._resource(s)
            slot_key = self._slot_key(d, t, res)
            if slot_key not in s.reserved:        # a retry on this call must not lose its own reservation
                if not await self._reserve(slot_key, self._sch(res).capacity):
                    s.slots.pop(self.sched.time_slot, None)
                    return {"ok": False, "error": "nothing was saved: that time was just booked by another caller",
                            "nearest_free_times": await self._nearest_free(d, t, res)}
                s.reserved.add(slot_key)
        ref = self.pack.new_ref()
        for _ in range(5):   # keep the spoken reference unique within this tenant + service
            if not await self.storage.query({"tenant_id": self.tenant_id, "service_type": self.pack.service_type, "ref": ref, "limit": 1}):
                break
            ref = self.pack.new_ref()
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        rec = {"request_id": str(uuid.uuid4()), "ref": ref, "tenant_id": self.tenant_id,
               "service_type": self.pack.service_type, "status": self.pack.statuses[0], "caller": s.caller,
               "payload": dict(s.slots), "locale": s.locale, "created_at": now, "updated_at": None}
        if slot_key:
            rec["slot_key"] = slot_key
        sms = self.pack.sms_for(s.locale, {**s.slots, "ref": ref})
        owner = self.pack.owner_text({**s.slots, "ref": ref, "caller": s.caller or "unknown"})
        job = {**rec, "idempotency_key": rec["request_id"], "sms_text": sms, "owner_text": owner,
               "fulfillment": list(self.pack.fulfillment)}
        if getattr(self.outbox, "storage", None) is self.storage and hasattr(self.storage, "create_with_outbox"):
            await self.storage.create_with_outbox(rec, job, self.outbox)     # one transaction (LLD §11)
        else:
            await self.storage.create(rec)        # e.g. the Sheet row, then the outbox row right after
            await self.outbox.enqueue(job)
        s.reserved.discard(slot_key)
        s.refs.append(ref)
        s.slots = {}
        log.info("captured %s (%s)", ref, self.pack.service_type)
        done = {"ok": True, "reference": ref, "reference_spoken": " ".join(ref),
                "sms": "an SMS confirmation will follow" if sms and self.pack.fulfillment else "no SMS for this service"}
        if "bill_total" in rec["payload"]:
            done["bill"] = rec["payload"]["bill"]
            done["say_total"] = s.say_total
            s.say_total = ""
        return done

    async def _t_check_request_status(self, args: Dict[str, Any], s: "Session") -> Dict[str, Any]:
        ref = (args.get("reference") or "").replace(" ", "").replace("-", "").upper() or None
        rows = await self.storage.query({"tenant_id": self.tenant_id, "service_type": self.pack.service_type,
                                         "caller": s.caller, "ref": ref, "limit": 3})
        rows = [r for r in rows if r.get("caller") == s.caller]          # only the caller's own requests
        if not rows:
            return {"ok": False, "message": "no matching request from this phone number"}
        return {"ok": True, "requests": [{"reference": r.get("ref"), "status": r.get("status"),
                                          "details": r.get("payload")} for r in rows]}

    async def _t_switch_language(self, args: Dict[str, Any], s: "Session") -> Dict[str, Any]:
        from .languages import LANGUAGES, switch_message
        locale = args.get("locale")
        if locale not in self.languages:
            return {"ok": False, "error": f"this line speaks only {', '.join(self.languages)}"}
        if locale != s.locale:
            s.control.append(switch_message(locale))
            s.set_language(locale)
            log.info("call switched to %s", locale)
        return {"ok": True, "now_speaking": LANGUAGES[locale]["name"],
                "note": "continue the conversation in this language from your next sentence"}

    async def _t_end_call(self, args: Dict[str, Any], s: "Session") -> Dict[str, Any]:
        reason = args.get("reason") or "completed"
        # Guards against a model hanging up by mistake: the caller would hear silence, then a dead line.
        if not (s.reply_text or "").strip():
            return {"ok": False, "error": "not ended: say a short goodbye in the same reply first, "
                                          "and only end when the caller is finished"}
        if s.slots and reason != "caller_done":
            return {"ok": False, "error": "not ended: a request is in progress and not placed yet. Continue "
                                          "with the next question; end only if the caller says they want to stop "
                                          "(reason caller_done)", "missing": self.pack.missing(s.slots)}
        s.ending, s.end_reason = True, reason
        return {"ok": True}


def result_text(result: Dict[str, Any]) -> str:
    return json.dumps(result, ensure_ascii=False)
