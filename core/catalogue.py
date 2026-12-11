"""Price list for shop packs (e.g. grocery): the bill is computed here, never by the LLM.

The list can live in the shop's Google Sheet (a tab the owner edits: prices, in stock Yes/No);
CatalogueSync re-reads it every minute. catalogue.yaml is the starting data and the fallback.

A pack with a catalogue.yaml gets the price_order tool. The model passes the caller's items
(catalogue name, pack size, quantity); this module matches them to the list, prices each line,
adds the delivery charge and returns the total. Items not on the list are kept with
"price to confirm", so an order is never refused for a missing item.
"""
from __future__ import annotations

import asyncio
import difflib
import logging
import re
from typing import Any, Dict, List, Optional, Tuple

from pydantic import BaseModel

log = logging.getLogger("azhai.catalogue")

_AMOUNT = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([a-zA-Z]*)\s*$")
# unit -> (base unit, factor)
_UNITS = {"kg": ("g", 1000), "kgs": ("g", 1000), "kilo": ("g", 1000), "g": ("g", 1), "gm": ("g", 1), "gms": ("g", 1),
          "gram": ("g", 1), "grams": ("g", 1), "l": ("ml", 1000), "litre": ("ml", 1000), "liter": ("ml", 1000),
          "ltr": ("ml", 1000), "ml": ("ml", 1), "pc": ("pc", 1), "pcs": ("pc", 1), "piece": ("pc", 1),
          "pieces": ("pc", 1), "pack": ("pack", 1), "packs": ("pack", 1), "packet": ("pack", 1),
          "packets": ("pack", 1), "bunch": ("bunch", 1), "dozen": ("pc", 12), "": ("pack", 1)}

MAX_QTY = 50


def amount(size: str) -> Optional[Tuple[str, float]]:
    """'500 g' -> ('g', 500); '1 L' -> ('ml', 1000); '6 pcs' -> ('pc', 6); unknown -> None."""
    text = str(size or "").lower().strip()
    for word, num in (("half", "0.5"), ("1/2", "0.5"), ("quarter", "0.25"), ("1/4", "0.25"), ("one", "1"), ("two", "2")):
        if text.startswith(word):
            text = num + text[len(word):]
    m = _AMOUNT.match(text)
    if not m:
        return None
    unit = _UNITS.get(m.group(2).lower())
    return (unit[0], float(m.group(1)) * unit[1]) if unit else None


def norm(text: str) -> str:
    return re.sub(r"[^a-z0-9஀-௿ऀ-ॿ]+", " ", str(text or "").lower()).strip()


class Item(BaseModel):
    name: str                              # English, as stored and printed on the bill
    ta: str = ""                           # Tamil name (matching and prompt only)
    aliases: List[str] = []
    prices: Dict[str, int]                 # pack size -> rupees, e.g. {"1 kg": 62, "5 kg": 300}
    unavailable: List[str] = []            # pack sizes out of stock today (in_stock = No in the Sheet)

    def available(self) -> List[str]:
        return [s for s in self.prices if s not in self.unavailable]


class Section(BaseModel):
    name: str
    ta: str = ""
    items: List[Item]


class Delivery(BaseModel):
    minimum_order: int = 0                 # rupees; checked when every price is known
    free_above: Optional[int] = None       # item total at or above this: no charge
    charge: int = 0


class Catalogue(BaseModel):
    currency: str = "Rs"
    delivery: Delivery = Delivery()
    sections: List[Section]

    def items(self) -> List[Item]:
        return [i for s in self.sections for i in s.items]

    def problems(self) -> List[str]:
        out, seen = [], set()
        for it in self.items():
            if norm(it.name) in seen:
                out.append(f"catalogue: {it.name} is listed twice")
            seen.add(norm(it.name))
            if not it.prices:
                out.append(f"catalogue: {it.name} has no price")
            for size, price in it.prices.items():
                if amount(size) is None:
                    out.append(f"catalogue: {it.name}: pack size '{size}' must look like 500 g, 1 kg, 1 L, 6 pcs")
                if not isinstance(price, int) or price <= 0:
                    out.append(f"catalogue: {it.name} {size}: price must be a positive whole number")
        return out

    # ---- matching

    def find(self, name: str) -> Optional[Item]:
        key = norm(name)
        if not key:
            return None
        index: Dict[str, Item] = {}
        for it in self.items():
            for n in [it.name, it.ta, *it.aliases]:
                if n:
                    index.setdefault(norm(n), it)
        if key in index:
            return index[key]
        close = difflib.get_close_matches(key, list(index), n=1, cutoff=0.82)
        return index[close[0]] if close else None

    @staticmethod
    def pack_for(it: Item, size: Optional[str], qty: int) -> Tuple[Optional[str], int, Optional[str]]:
        """(catalogue pack size, number of packs, problem). '2 kg' of a 1 kg item -> ('1 kg', 2 * qty)."""
        sizes = it.available()
        if not sizes:
            return None, 0, f"{it.name} is out of stock today; tell the caller"
        if size and any(norm(u) == norm(size) or (amount(u) and amount(u) == amount(size)) for u in it.unavailable):
            return None, 0, f"{it.name} {size} is out of stock today; available: {', '.join(sizes)}"
        if not size:
            if len(sizes) == 1:
                return sizes[0], qty, None
            return None, 0, f"ask which pack size of {it.name}: {', '.join(sizes)}"
        want = amount(size)
        for s in sizes:
            if norm(s) == norm(size) or (want and amount(s) == want):
                return s, qty, None
        if want:   # a multiple of a pack size: the largest pack that divides it exactly
            fits = [(s, a[1]) for s in sizes if (a := amount(s)) and a[0] == want[0] and a[1] > 0
                    and abs(want[1] / a[1] - round(want[1] / a[1])) < 1e-9 and round(want[1] / a[1]) >= 1]
            if fits:
                s, base = max(fits, key=lambda f: f[1])
                return s, int(round(want[1] / base)) * qty, None
        return None, 0, f"{it.name} comes in {', '.join(sizes)}; ask which"

    # ---- the bill

    def price(self, wanted: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Price the whole list. Returns lines, totals and problems for the model to sort out."""
        lines: List[Dict[str, Any]] = []
        problems: List[str] = []
        for w in wanted or []:
            raw_name = str((w or {}).get("item") or "").strip()
            if not raw_name:
                continue
            try:
                q = (w or {}).get("quantity")
                qty = 1 if q is None or str(q).strip() == "" else int(float(str(q)))
            except ValueError:
                problems.append(f"{raw_name}: quantity must be a number"); continue
            if not 1 <= qty <= MAX_QTY:
                problems.append(f"{raw_name}: quantity must be 1 to {MAX_QTY}"); continue
            size = str(w.get("size") or "").strip() or None
            it = self.find(raw_name)
            if it is None:
                lines.append({"item": raw_name, "size": size or "", "qty": qty, "price": None, "amount": None})
                continue
            pack, packs, problem = self.pack_for(it, size, qty)
            if problem:
                problems.append(problem); continue
            unit = it.prices[pack]
            lines.append({"item": it.name, "size": pack, "qty": packs, "price": unit, "amount": unit * packs})
        lines = _merge(lines)
        item_total = sum(ln["amount"] for ln in lines if ln["amount"] is not None)
        to_confirm = [ln["item"] for ln in lines if ln["amount"] is None]
        d = self.delivery
        free = d.free_above is not None and item_total >= d.free_above
        charge = 0 if (free or not lines) else d.charge
        return {"lines": lines, "item_total": item_total, "delivery_charge": charge,
                "total": item_total + charge, "to_confirm": to_confirm, "problems": problems,
                "below_minimum": bool(lines) and not to_confirm and item_total < d.minimum_order}

    def items_text(self, bill: Dict[str, Any]) -> str:
        """One line for the Sheet and the SMS: 'Ponni raw rice 5 kg x2 Rs600, Salt 1 kg x1 Rs25'."""
        c = self.currency
        return ", ".join(f"{ln['item']} {ln['size']} x{ln['qty']} " +
                         (f"{c}{ln['amount']}" if ln["amount"] is not None else "(price to confirm)")
                         for ln in bill["lines"]).replace("  ", " ")

    def bill_text(self, bill: Dict[str, Any]) -> str:
        c = self.currency
        text = (f"Items {c}{bill['item_total']} + delivery {c}{bill['delivery_charge']} "
                f"= Total {c}{bill['total']}")
        n = len(bill["to_confirm"])
        if n:
            text += f" + {n} item{'s' if n > 1 else ''} priced on confirmation"
        return text

    def spoken_total(self, bill: Dict[str, Any]) -> str:
        """The total as the agent should say it (translated into the call language by the model)."""
        d = bill["delivery_charge"]
        text = (f"Your total bill is {bill['total']} rupees"
                + (f" ({bill['item_total']} for the items plus {d} delivery)" if d else ", with free delivery"))
        if bill["to_confirm"]:
            text += (f", plus the price of {', '.join(bill['to_confirm'])}, which the shop will confirm by phone")
        return text + "."

    def prompt_text(self) -> str:
        """The price list for the system prompt (names the model must pass to price_order)."""
        d = self.delivery
        out = ["", "PRICE LIST (fictional sample data; item name, Tamil name, pack size and price in rupees)."
               " Pass these exact item names and pack sizes to price_order. Never quote a price that is not here."]
        if d.minimum_order or d.free_above:
            out.append(f"Delivery: minimum order {d.minimum_order} rupees; free delivery from {d.free_above} rupees, "
                       f"otherwise {d.charge} rupees.")
        for s in self.sections:
            out.append(f"\n{s.name.upper()}" + (f" ({s.ta})" if s.ta else ""))
            for it in s.items:
                ta = f" ({it.ta})" if it.ta else ""
                prices = " · ".join(f"{k} {it.prices[k]}" for k in it.available()) or "OUT OF STOCK today"
                out.append(f"- {it.name}{ta}: {prices}")
        return "\n".join(out) + "\n"


# ---- the price list as a Sheet tab

SHEET_HEADER = ["section", "item", "tamil_name", "aliases", "size", "price", "in_stock"]
_NO = {"no", "n", "false", "0", "out", "out of stock", "illai", "இல்லை"}


def to_rows(cat: Catalogue) -> List[List[Any]]:
    """One row per item and pack size, to fill a new Sheet tab from catalogue.yaml."""
    return [[sec.name, it.name, it.ta, ", ".join(it.aliases), size, price,
             "No" if size in it.unavailable else "Yes"]
            for sec in cat.sections for it in sec.items for size, price in it.prices.items()]


def from_rows(rows: List[Dict[str, Any]], base: Catalogue) -> Tuple[Catalogue, List[str]]:
    """Build the price list from the Sheet tab. Bad rows are skipped and reported, never fatal.
    Delivery rules and currency come from catalogue.yaml (base)."""
    sections: Dict[str, Section] = {}
    items: Dict[str, Item] = {}
    skipped: List[str] = []
    for n, row in enumerate(rows, start=2):                       # row 1 is the header
        r = {str(k).strip().lower(): str(v).strip() for k, v in row.items()}
        name, size = r.get("item", ""), r.get("size", "")
        if not name and not size and not r.get("price"):
            continue                                              # an empty row
        price_text = re.sub(r"(?i)rs\.?|₹|,|\s", "", r.get("price", ""))
        if not name or amount(size) is None or not re.fullmatch(r"\d+", price_text) or int(price_text) <= 0:
            skipped.append(f"row {n}")
            continue
        sec_name = r.get("section") or "Other"
        sec = sections.setdefault(sec_name.lower(), Section(name=sec_name, items=[]))
        key = norm(name)
        it = items.get(key)
        if it is None:
            it = items[key] = Item(name=name, ta=r.get("tamil_name", ""), prices={},
                                   aliases=[a.strip() for a in r.get("aliases", "").split(",") if a.strip()])
            sec.items.append(it)
        it.prices[size] = int(price_text)
        if r.get("in_stock", "yes").lower() in _NO:
            it.unavailable.append(size)
    cat = Catalogue(currency=base.currency, delivery=base.delivery, sections=list(sections.values()))
    return cat, skipped


class CatalogueSync:
    """Keeps pack.catalogue in step with the shop's Sheet tab.

    First start: the tab does not exist yet -> it is created from catalogue.yaml (with an in_stock
    Yes/No dropdown). Then the tab is read every `interval` seconds. If Google is slow or down, or the
    tab is empty, the last good list stays in use: a call never breaks because of the Sheet.
    """

    def __init__(self, pack: Any, sheets: Any, tab: str, interval: float = 60.0) -> None:
        self.pack, self.sheets, self.tab, self.interval = pack, sheets, tab, interval
        self.base = pack.catalogue                                # catalogue.yaml
        self.task: Optional[asyncio.Task] = None
        self.source = "catalogue.yaml"

    async def refresh(self) -> None:
        rows = await self.sheets.read_table(self.tab)
        if rows is None:
            await self.sheets.create_table(self.tab, SHEET_HEADER, to_rows(self.base), {"in_stock": ["Yes", "No"]})
            log.info("created the %s tab from catalogue.yaml (%d rows)", self.tab, len(to_rows(self.base)))
            self.source = f"sheet:{self.tab}"
            return
        cat, skipped = from_rows(rows, self.base)
        if skipped:
            log.warning("%s: skipped %s (needs item, a size like 1 kg, and a price)", self.tab, ", ".join(skipped[:10]))
        if not cat.items():
            log.warning("%s tab has no usable rows; keeping the previous price list", self.tab)
            return
        self.pack.catalogue = cat
        self.source = f"sheet:{self.tab}"

    async def start(self) -> None:
        try:
            await self.refresh()
        except Exception:
            log.warning("could not read the %s tab; using catalogue.yaml for now", self.tab, exc_info=True)
        self.task = asyncio.create_task(self._loop())

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self.interval)
            try:
                await self.refresh()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("could not refresh the %s tab; keeping the last price list", self.tab, exc_info=True)

    async def stop(self) -> None:
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except (asyncio.CancelledError, Exception):
                pass


def _merge(lines: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The same item and pack size twice ('2 milk' then '1 more milk') becomes one line."""
    out: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for ln in lines:
        key = (ln["item"].lower(), ln["size"])
        if key in out and ln["price"] is not None:
            out[key]["qty"] += ln["qty"]
            out[key]["amount"] += ln["amount"]
        elif key in out:
            out[key]["qty"] += ln["qty"]
        else:
            out[key] = dict(ln)
    return list(out.values())
