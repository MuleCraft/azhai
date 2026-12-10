"""Service pack loader. A pack is config (manifest + prompts), never engine code."""
from __future__ import annotations

import random
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import yaml
from pydantic import BaseModel

PACKS_DIR = Path(__file__).resolve().parent.parent / "packs"

SLOT_TYPES = {"string", "integer", "enum"}


class Slot(BaseModel):
    name: str
    prompt: str                      # what the agent asks for; also the tool-field description
    required: bool = True
    type: str = "string"             # string | integer | enum
    min: Optional[int] = None        # integer
    max: Optional[int] = None
    values: Optional[List[str]] = None   # enum

    def json_schema(self) -> Dict[str, Any]:
        if self.type == "integer":
            return {"type": "integer", "description": self.prompt}
        s: Dict[str, Any] = {"type": "string", "description": self.prompt}
        if self.type == "enum" and self.values:
            s["enum"] = self.values
        return s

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
        if self.type == "enum":
            v = str(raw).strip().lower()
            allowed = [x.lower() for x in (self.values or [])]
            return (v, None) if v in allowed else (None, f"{self.name} must be one of: {', '.join(self.values or [])}")
        v = str(raw).strip()
        return (v, None) if len(v) <= 300 else (None, f"{self.name} is too long")


class Pack(BaseModel):
    id: str
    title: str
    service_type: str
    locales: List[str]
    greeting: Dict[str, str]
    slots: List[Slot] = []
    shape: str = "order"               # order (append-only) | slot (needs atomic reserve)
    ref_prefix: str = "RQ"             # short reference read out to the caller, e.g. WC4821
    confirmation_sms: Dict[str, str] = {}   # per locale; {{slot}} and {{ref}} placeholders
    storage: str = "sheets"            # adapter binding
    fulfillment: List[str] = []        # adapter fan-out (runs off the call path, via the outbox)
    system_prompt: str = ""

    def greeting_for(self, locale: str) -> str:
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
    pack = Pack(**manifest)
    problems = [f"slot {s.name}: type must be one of {sorted(SLOT_TYPES)}" for s in pack.slots if s.type not in SLOT_TYPES]
    problems += [f"slot {s.name}: enum needs values" for s in pack.slots if s.type == "enum" and not s.values]
    if pack.shape not in ("order", "slot"):
        problems.append("shape must be 'order' or 'slot'")
    if problems:
        raise PackError(f"pack {pack_id}: " + "; ".join(problems))
    return pack
