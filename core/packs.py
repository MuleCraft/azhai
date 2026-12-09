"""Service pack loader. A pack is config (manifest + prompts), never engine code."""
from __future__ import annotations

from pathlib import Path
from typing import Dict, List

import yaml
from pydantic import BaseModel

PACKS_DIR = Path(__file__).resolve().parent.parent / "packs"


class Slot(BaseModel):
    name: str
    prompt: str
    required: bool = True


class Pack(BaseModel):
    id: str
    title: str
    service_type: str
    locales: List[str]
    greeting: Dict[str, str]
    slots: List[Slot] = []
    storage: str = "sheets"            # adapter binding (used from US-4)
    fulfillment: List[str] = []        # adapter fan-out (used from US-4/US-5)
    system_prompt: str = ""

    def greeting_for(self, locale: str) -> str:
        if locale in self.greeting:
            return self.greeting[locale]
        lang = locale.split("-")[0]
        for key, text in self.greeting.items():
            if key.split("-")[0] == lang:
                return text
        return self.greeting[self.locales[0]]


def load_pack(pack_id: str) -> Pack:
    pdir = PACKS_DIR / pack_id
    manifest = yaml.safe_load((pdir / "manifest.yaml").read_text(encoding="utf-8"))
    prompt_file = pdir / "prompt.md"
    manifest["system_prompt"] = prompt_file.read_text(encoding="utf-8") if prompt_file.exists() else ""
    return Pack(**manifest)
