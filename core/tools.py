"""Tool runtime (US-3): the functions the LLM may call, generated from the pack's slots.

Engine mechanics only — nothing here is specific to a use case:
  collect_slots         save + validate details the caller gave (types/limits from the manifest)
  create_request        save the request, only after an explicit caller confirmation
  check_request_status  look up the caller's own earlier requests
  end_call              hang up after the goodbye
"""
from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Dict, List

from .packs import Pack

if TYPE_CHECKING:
    from .turn_loop import Session

log = logging.getLogger("azhai.tools")


def _obj(props: Dict[str, Any], required: List[str]) -> Dict[str, Any]:
    return {"type": "object", "properties": props, "required": required}


class ToolRuntime:
    def __init__(self, pack: Pack, storage: Any, outbox: Any, tenant_id: str) -> None:
        self.pack, self.storage, self.outbox, self.tenant_id = pack, storage, outbox, tenant_id

    def definitions(self) -> List[Dict[str, Any]]:
        p = self.pack
        return [
            {"name": "collect_slots",
             "description": f"Save the details the caller just gave for the {p.title.lower()}. Include only details you heard.",
             "parameters": _obj({s.name: s.json_schema() for s in p.slots}, [])},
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
            if not slot.required and (raw is None or str(raw).strip() == ""):
                continue
            value, problem = slot.validate_value(raw)
            if problem:
                problems.append(problem)
                s.slots.pop(key, None)
            else:
                s.slots[key] = saved[key] = value
        return {"ok": not problems, "saved": saved, "problems": problems, "missing": self.pack.missing(s.slots)}

    async def _t_create_request(self, args: Dict[str, Any], s: "Session") -> Dict[str, Any]:
        if args.get("caller_confirmed") is not True:
            return {"ok": False, "error": "nothing was saved: read the details back and get a clear yes first"}
        missing = self.pack.missing(s.slots)
        if missing:
            return {"ok": False, "error": "nothing was saved: details missing", "missing": missing}
        ref = self.pack.new_ref()
        for _ in range(5):   # keep the spoken reference unique within this tenant + service
            if not await self.storage.query({"tenant_id": self.tenant_id, "service_type": self.pack.service_type, "ref": ref, "limit": 1}):
                break
            ref = self.pack.new_ref()
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        rec = {"request_id": str(uuid.uuid4()), "ref": ref, "tenant_id": self.tenant_id,
               "service_type": self.pack.service_type, "status": "captured", "caller": s.caller,
               "payload": dict(s.slots), "locale": s.locale, "created_at": now, "updated_at": None}
        await self.storage.create(rec)
        sms = self.pack.sms_for(s.locale, {**s.slots, "ref": ref})
        await self.outbox.enqueue({**rec, "idempotency_key": rec["request_id"], "sms_text": sms,
                                   "fulfillment": list(self.pack.fulfillment)})
        s.refs.append(ref)
        s.slots = {}
        log.info("captured %s (%s)", ref, self.pack.service_type)
        return {"ok": True, "reference": ref, "reference_spoken": " ".join(ref),
                "sms": "an SMS confirmation will follow" if sms and self.pack.fulfillment else "no SMS for this service"}

    async def _t_check_request_status(self, args: Dict[str, Any], s: "Session") -> Dict[str, Any]:
        ref = (args.get("reference") or "").replace(" ", "").replace("-", "").upper() or None
        rows = await self.storage.query({"tenant_id": self.tenant_id, "service_type": self.pack.service_type,
                                         "caller": s.caller, "ref": ref, "limit": 3})
        rows = [r for r in rows if r.get("caller") == s.caller]          # only the caller's own requests
        if not rows:
            return {"ok": False, "message": "no matching request from this phone number"}
        return {"ok": True, "requests": [{"reference": r.get("ref"), "status": r.get("status"),
                                          "details": r.get("payload")} for r in rows]}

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
