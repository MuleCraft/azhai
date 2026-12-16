"""Service pack loader. A pack is config (manifest + prompts), never engine code."""
from __future__ import annotations

import random
import re
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import BaseModel


PACKS_DIR = Path(__file__).resolve().parent.parent / "packs"

SLOT_TYPES = {"string", "integer", "enum", "date", "time"}
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
DEFAULT_TIMEZONE = "Asia/Kolkata"
_TIME = re.compile(r"^\s*(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm|a\.m\.|p\.m\.)?\s*$", re.I)
_WINDOW = re.compile(r"^(\d{2}):(\d{2})-(\d{2}):(\d{2})$")


def parse_time(raw: Any) -> Optional[str]:
    """'10:15', '10.15', '5 pm', '5:30 p.m.' -> 'HH:MM' (24-hour), else None."""
    m = _TIME.match(str(raw))
    if not m:
        return None
    h, mi, ap = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").lower().replace(".", "")
    if ap:
        if not 1 <= h <= 12:
            return None
        h = h % 12 + (12 if ap == "pm" else 0)
    return f"{h:02d}:{mi:02d}" if h <= 23 and mi <= 59 else None


def parse_date(raw: Any) -> Optional[date]:
    try:
        return date.fromisoformat(str(raw).strip())
    except ValueError:
        return None


class Slot(BaseModel):
    name: str
    prompt: str                      # what the agent asks for; also the tool-field description
    required: bool = True
    type: str = "string"             # string | integer | enum | date (YYYY-MM-DD) | time (HH:MM)
    min: Optional[int] = None        # integer
    max: Optional[int] = None
    values: Optional[List[str]] = None   # enum
    # enum: the everyday words for each value, in any language, and common mishearings on a phone line
    # ({scooter: [scooty, activa, ஸ்கூட்டி]}). The caller's word is saved as the value it stands for.
    aliases: Dict[str, List[str]] = {}
    max_days_ahead: Optional[int] = None  # date: from today up to this many days ahead (shop time zone)
    remember: bool = False           # offer it back to a returning caller (name, address), never quantities or times

    def json_schema(self) -> Dict[str, Any]:
        if self.type == "integer":
            return {"type": "integer", "description": self.prompt}
        if self.type == "date":
            return {"type": "string", "description": self.prompt + " Format YYYY-MM-DD."}
        if self.type == "time":
            return {"type": "string", "description": self.prompt + " Format HH:MM, 24-hour."}
        s: Dict[str, Any] = {"type": "string", "description": self.prompt + self.alias_hint()}
        if self.type == "enum" and self.values:
            s["enum"] = self.values
        return s

    def alias_hint(self) -> str:
        """' Callers also say: scooter = scooty, activa, ஸ்கூட்டி.' (for the model; empty without aliases)"""
        if self.type != "enum" or not self.aliases:
            return ""
        return " Callers also say: " + "; ".join(f"{v} = {', '.join(a)}" for v, a in self.aliases.items()) + "."

    def canonical(self, raw: str) -> Optional[str]:
        """The allowed value the caller's word stands for: the value itself or one of its aliases."""
        word = " ".join(str(raw).strip().lower().replace("_", " ").split())
        for v in self.values or []:
            names = [v] + list(self.aliases.get(v, []))
            if any(word == " ".join(n.lower().replace("_", " ").split()) for n in names):
                return v.lower()
        return None

    def validate_value(self, raw: Any) -> Tuple[Any, Optional[str]]:
        """Return (clean value, problem). The problem is a short sentence the model can act on."""
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            return None, f"{self.name} is empty"
        if self.type == "integer":
            try:
                v = int(str(raw).strip())
            except ValueError:
                return None, f"{self.name} must be a whole number"
            if self.min is not None and v < self.min:
                return None, f"{self.name} must be at least {self.min}"
            if self.max is not None and v > self.max:
                return None, f"{self.name} must be at most {self.max}"
            return v, None
        if self.type == "date":
            d = parse_date(raw)
            if d is None:
                return None, f"{self.name} must be a date like 2026-12-31"
            if self.max_days_ahead is not None:
                today = datetime.now(ZoneInfo(DEFAULT_TIMEZONE)).date()
                if not today <= d <= today + timedelta(days=self.max_days_ahead):
                    return None, (f"{self.name} must be from today ({today.isoformat()}) up to "
                                  f"{self.max_days_ahead} days ahead")
            return d.isoformat(), None
        if self.type == "time":
            t = parse_time(raw)
            return (t, None) if t else (None, f"{self.name} must be a time like 10:15 or 17:30")
        if self.type == "enum":
            v = self.canonical(raw)
            return (v, None) if v else (None, f"{self.name} must be one of: {', '.join(self.values or [])}"
                                                 + "; map what the caller said to the closest one, or ask")
        v = str(raw).strip()
        return (v, None) if len(v) <= 300 else (None, f"{self.name} is too long")


class Resource(BaseModel):
    """One calendar inside a slot pack (a specialist, a bay, a stylist): its own hours and capacity."""
    label: str = ""                                   # e.g. "Cardiology, Dr. Arjun Menon"
    hours: Dict[str, List[str]] = {}
    slot_minutes: Optional[int] = None                # default: the schedule's
    capacity: Optional[int] = None                    # default: the schedule's


class Schedule(BaseModel):
    """Opening hours of a slot pack (doctor, car service). Engine mechanics; the times are config."""
    timezone: str = "Asia/Kolkata"
    slot_minutes: int = 15
    days_ahead: int = 14                  # how far ahead callers may book
    min_notice_minutes: int = 30          # no booking that starts sooner than this
    capacity: int = 1                     # bookings per time slot (doctor 1; a garage session may take 6 cars)
    hours: Dict[str, List[str]] = {}      # mon..sun -> ["10:00-13:00", "17:00-20:00"]; missing day = closed
    date_slot: str = "appointment_date"
    time_slot: str = "appointment_time"
    # Several calendars in one pack: an enum slot (e.g. specialty) picks the resource.
    resource_slot: Optional[str] = None
    resources: Dict[str, Resource] = {}

    def for_resource(self, name: Optional[str]) -> "Schedule":
        """The schedule of one resource (hours, slot length, capacity); itself when there are none."""
        if not self.resource_slot:
            return self
        r = self.resources[name]
        return self.model_copy(update={"hours": r.hours or self.hours, "slot_minutes": r.slot_minutes or self.slot_minutes,
                                       "capacity": r.capacity or self.capacity, "resource_slot": None, "resources": {}})

    def default_resource(self) -> Optional[str]:
        return next(iter(self.resources), None)

    def describe_all(self) -> str:
        if not self.resource_slot:
            return self.describe()
        return "\n".join(f"- {key} ({r.label}): {self.for_resource(key).describe(open_only=True)}"
                         for key, r in self.resources.items())

    def now(self) -> datetime:
        return datetime.now(ZoneInfo(self.timezone))

    def times_on(self, d: date) -> List[str]:
        out = []
        for window in self.hours.get(DAYS[d.weekday()], []):
            h1, m1, h2, m2 = (int(x) for x in _WINDOW.match(window).groups())
            t, end = h1 * 60 + m1, h2 * 60 + m2
            while t + self.slot_minutes <= end:
                out.append(f"{t // 60:02d}:{t % 60:02d}")
                t += self.slot_minutes
        return out

    def _starts(self, d: date, t: str) -> datetime:
        return datetime.combine(d, datetime.strptime(t, "%H:%M").time(), ZoneInfo(self.timezone))

    def bookable(self, d: date, t: str, now: datetime) -> bool:
        return self._starts(d, t) >= now + timedelta(minutes=self.min_notice_minutes)

    def check(self, d: date, t: Optional[str], now: datetime) -> Optional[str]:
        """None if the date (and time) can be booked, else a short sentence the model can act on."""
        today = now.date()
        if d < today:
            return f"{d.isoformat()} has already passed; today is {today.isoformat()}"
        if d > today + timedelta(days=self.days_ahead):
            return f"bookings open only {self.days_ahead} days ahead"
        times = self.times_on(d)
        if not times:
            return f"closed on {d.strftime('%A')}s; {self.describe()}"
        if t is None:
            return None
        if t not in times:
            return f"no appointment starts at {t} on {d.strftime('%A')}; hours that day: " \
                   f"{', '.join(self.hours[DAYS[d.weekday()]])}, every {self.slot_minutes} minutes"
        if not self.bookable(d, t, now):
            return f"{t} is too soon or has passed; book at least {self.min_notice_minutes} minutes ahead"
        return None

    def free_times(self, d: date, taken: Iterable[str], now: datetime) -> List[str]:
        """Times with room left: fewer bookings than capacity, and far enough ahead."""
        count = Counter(taken)
        return [t for t in self.times_on(d) if count[t] < self.capacity and self.bookable(d, t, now)]

    def is_full(self, t: str, taken: Iterable[str]) -> bool:
        return Counter(taken)[t] >= self.capacity

    def describe(self, open_only: bool = False) -> str:
        names = dict(zip(DAYS, ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]))
        if open_only:
            return "; ".join(f"{names[d]} {' and '.join(self.hours[d])}" for d in DAYS if self.hours.get(d))
        return "; ".join(f"{names[d]} {' and '.join(self.hours[d])}" if self.hours.get(d) else f"{names[d]} closed"
                         for d in DAYS)


class PackMenu(BaseModel):
    """How the call menu names this service (one phone number, several packs)."""
    name: Dict[str, str] = {}          # per locale, e.g. {"ta-IN": "தண்ணீர் கேன்"}
    keywords: List[str] = []           # words a caller may say to pick it, in any language
    description: str = ""              # one line for the service router ("what callers come for")


class FaqItem(BaseModel):
    """One question callers ask and the shop's answer (English; the agent answers in the caller's language)."""
    q: str
    a: str


def faq_prompt(items: List["FaqItem"]) -> str:
    if not items:
        return ""
    lines = "\n".join(f"Q: {i.q.strip()}\nA: {i.a.strip()}" for i in items)
    return ("\nKNOWLEDGE BASE (questions callers ask, with the shop's answers):\n" + lines + "\n" + FAQ_RULES)


FAQ_RULES = """Answering questions:
- Answer a caller's question only from the KNOWLEDGE BASE and the details above, in one or two short
  sentences in the caller's language. Do not read out the whole list.
- If the answer is not there, say honestly that you do not have that information and that the shop can tell
  them, then go back to helping them. Never guess or invent an answer.
- After answering, if a request is in progress, continue with your last question.
"""


class Rebook(BaseModel):
    """Optional follow-up when the shop cancels a booking (slot packs only, off unless enabled): an SMS, then an
    AI call that offers the nearest free times and books the one the customer picks."""
    enabled: bool = False
    on_status: str = "Cancelled"            # the status the shop's staff set (Sheet dropdown or database)
    sms: Dict[str, str] = {}                # per locale; {{ref}}, {{date}}, {{time}} and slot placeholders
    call: bool = True                       # also call the customer (needs CALLS_ENABLED=1 for real calls)
    greeting: Dict[str, str] = {}           # what the call says first, per locale; slot placeholders
    call_hours: str = "09:00-20:00"         # never call (or text) outside these hours, shop time zone
    check_every_seconds: int = 60           # how often cancellations are looked for


class Pack(BaseModel):
    id: str
    title: str
    service_type: str
    locales: List[str]
    greeting: Dict[str, str]
    greeting_returning: Dict[str, str] = {}   # per locale; {{slot}} placeholders from the caller's last request
    slots: List[Slot] = []
    shape: str = "order"               # order (append-only) | slot (needs atomic reserve)
    ref_prefix: str = "RQ"             # short reference read out to the caller, e.g. WC4821
    confirmation_sms: Dict[str, str] = {}   # per locale; {{slot}} and {{ref}} placeholders
    # Alert to the shop/clinic owner (English, like the stored data); also {{caller}}.
    owner_sms: str = ""
    storage: str = "sheets"            # adapter binding
    fulfillment: List[str] = []        # adapter fan-out (runs off the call path, via the outbox)
    # Status choices; the first is what a new request gets. The app never changes it after that:
    # the shop's staff do (a dropdown in the Sheet).
    statuses: List[str] = ["In progress", "Completed"]
    schedule: Optional[Schedule] = None    # slot packs only
    menu: Optional[PackMenu] = None        # name + keywords in the call menu
    system_prompt: str = ""
    faq: List[FaqItem] = []                 # faq.yaml: the knowledge base the agent answers questions from
    rebook: Optional[Rebook] = None         # optional: follow up a booking the shop cancels

    @property
    def rebook_on(self) -> bool:
        return bool(self.rebook and self.rebook.enabled)

    def fill(self, template: Optional[str], values: Dict[str, Any]) -> Optional[str]:
        """{{name}} placeholders from values; a missing one reads as an empty string."""
        if not template:
            return None
        return re.sub(r"\{\{(\w+)\}\}", lambda m: "" if values.get(m.group(1)) is None else str(values[m.group(1)]),
                      template)

    def greeting_for(self, locale: str, known: Optional[Dict[str, Any]] = None) -> str:
        """The welcome line; for a returning caller, the personal one if every placeholder is known."""
        template = self._for_locale(self.greeting_returning, locale) if known else None
        if template:
            names = re.findall(r"\{\{(\w+)\}\}", template)
            if all(known.get(n) for n in names):
                return re.sub(r"\{\{(\w+)\}\}", lambda m: str(known[m.group(1)]), template)
        return self._for_locale(self.greeting, locale) or self.greeting[self.locales[0]]

    def slot(self, name: str) -> Optional[Slot]:
        return next((s for s in self.slots if s.name == name), None)

    def missing(self, filled: Dict[str, Any]) -> List[str]:
        return [s.name for s in self.slots if s.required and s.name not in filled]

    def new_ref(self) -> str:
        return f"{self.ref_prefix}{random.randint(1000, 9999)}"

    def sms_for(self, locale: str, values: Dict[str, Any]) -> Optional[str]:
        template = self._for_locale(self.confirmation_sms, locale)
        if not template:
            return None
        return re.sub(r"\{\{(\w+)\}\}", lambda m: str(values.get(m.group(1), "")), template)

    def owner_text(self, values: Dict[str, Any]) -> Optional[str]:
        if not self.owner_sms:
            return None
        def value(m: "re.Match[str]") -> str:      # an optional detail the caller skipped reads "-"
            v = values.get(m.group(1))
            return "-" if v in (None, "") else str(v)
        return re.sub(r"\{\{(\w+)\}\}", value, self.owner_sms)

    def _for_locale(self, texts: Dict[str, str], locale: str) -> Optional[str]:
        if locale in texts:
            return texts[locale]
        lang = locale.split("-")[0]
        for key, text in texts.items():
            if key.split("-")[0] == lang:
                return text
        return texts.get("en-IN") or next(iter(texts.values()), None)


class PackError(ValueError):
    pass


def load_pack(pack_id: str) -> Pack:
    pdir = PACKS_DIR / pack_id
    manifest = yaml.safe_load((pdir / "manifest.yaml").read_text(encoding="utf-8"))
    prompt_file = pdir / "prompt.md"
    manifest["system_prompt"] = prompt_file.read_text(encoding="utf-8") if prompt_file.exists() else ""
    faq_file = pdir / "faq.yaml"
    if faq_file.exists():
        manifest["faq"] = yaml.safe_load(faq_file.read_text(encoding="utf-8")) or []
    pack = Pack(**manifest)
    problems = [f"slot {s.name}: type must be one of {sorted(SLOT_TYPES)}" for s in pack.slots if s.type not in SLOT_TYPES]
    problems += [f"slot {s.name}: enum needs values" for s in pack.slots if s.type == "enum" and not s.values]
    problems += [f"slot {s.name}: alias for unknown value {k}" for s in pack.slots
                 for k in s.aliases if k not in (s.values or [])]
    seen_q = set()
    for n, item in enumerate(pack.faq, 1):
        if not item.q.strip() or not item.a.strip():
            problems.append(f"faq.yaml entry {n}: needs both q and a")
        if item.q.strip().lower() in seen_q:
            problems.append(f"faq.yaml entry {n}: the question is listed twice")
        seen_q.add(item.q.strip().lower())
    if pack.shape not in ("order", "slot"):
        problems.append("shape must be 'order' or 'slot'")
    if pack.shape == "slot":
        problems += _schedule_problems(pack)
    if pack.rebook_on:
        problems += _rebook_problems(pack)
    if not pack.statuses or len(set(s.lower() for s in pack.statuses)) != len(pack.statuses):
        problems.append("statuses must be a non-empty list without repeats")
    if problems:
        raise PackError(f"pack {pack_id}: " + "; ".join(problems))
    return pack


def _rebook_problems(pack: Pack) -> List[str]:
    rb, problems = pack.rebook, []
    if pack.shape != "slot":
        problems.append("rebook: only slot packs (appointments) can offer a new time")
    if rb.on_status.lower() not in [s.lower() for s in pack.statuses]:
        problems.append(f"rebook: on_status {rb.on_status} must be one of the statuses")
    if not rb.sms and not rb.call:
        problems.append("rebook: needs sms texts, call: true, or both")
    if rb.call and not rb.greeting:
        problems.append("rebook: call: true needs a greeting per locale")
    if not _WINDOW.match(rb.call_hours or "") or rb.call_hours[:5] >= rb.call_hours[6:]:
        problems.append("rebook: call_hours must look like 09:00-20:00")
    if not 15 <= rb.check_every_seconds <= 3600:
        problems.append("rebook: check_every_seconds must be 15 to 3600")
    return problems


def _schedule_problems(pack: Pack) -> List[str]:
    sc = pack.schedule
    if sc is None:
        return ["a slot pack needs a schedule (opening hours)"]
    problems = []
    try:
        ZoneInfo(sc.timezone)
    except (ZoneInfoNotFoundError, ValueError):
        problems.append(f"schedule: unknown timezone {sc.timezone} (on Windows: pip install tzdata)")
    for name, kind in ((sc.date_slot, "date"), (sc.time_slot, "time")):
        slot = pack.slot(name)
        if slot is None or slot.type != kind or not slot.required:
            problems.append(f"schedule: needs a required {kind} slot named {name}")
    if not 5 <= sc.slot_minutes <= 480:
        problems.append("schedule: slot_minutes must be 5 to 480")
    if not 1 <= sc.capacity <= 100:
        problems.append("schedule: capacity must be 1 to 100")
    calendars = [("schedule", sc.hours)] + [(f"resource {k}", r.hours) for k, r in sc.resources.items()]
    for where, hours in calendars:
        for day, windows in hours.items():
            if day not in DAYS:
                problems.append(f"{where}: unknown day {day} (use {', '.join(DAYS)})")
            for w in windows or []:
                if not _WINDOW.match(w) or w[:5] >= w[6:]:
                    problems.append(f"{where}: {day} window {w} must look like 10:00-13:00")
    if sc.resource_slot:
        slot = pack.slot(sc.resource_slot)
        if slot is None or slot.type != "enum" or not slot.required:
            problems.append(f"schedule: resource_slot {sc.resource_slot} must be a required enum slot")
        elif set(slot.values or []) != set(sc.resources):
            problems.append(f"schedule: the values of {sc.resource_slot} must match the resources exactly")
    elif sc.resources:
        problems.append("schedule: resources need a resource_slot")
    return problems
