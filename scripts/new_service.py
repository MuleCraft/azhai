"""Start a new service from the template:  python scripts/new_service.py <id> "<Title>"

Copies packs/_template to packs/<id>, sets its id, title, Sheet tab and a free reference prefix, and
checks that it loads. Then edit the three files in packs/<id> (see docs/MAKE_YOUR_OWN_HELPLINE.md).
"""
from __future__ import annotations

import re
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACKS = ROOT / "packs"


def used_prefixes() -> set:
    out = set()
    for manifest in PACKS.glob("*/manifest.yaml"):
        m = re.search(r"(?m)^ref_prefix:\s*([A-Z]+)", manifest.read_text(encoding="utf-8"))
        if m and manifest.parent.name != "_template":
            out.add(m.group(1))
    return out


def pick_prefix(title: str, taken: set) -> str:
    letters = [w[0].upper() for w in re.findall(r"[A-Za-z]+", title)] + list("XYZQ")
    for a in letters:
        for b in letters[1:] + list("ABCDEFGHJKLMNPRSTUVW"):
            if a + b not in taken:
                return a + b
    raise SystemExit("could not find a free reference prefix")


def main(argv: list) -> Path:
    if len(argv) != 2 or not re.fullmatch(r"[a-z][a-z0-9_]{1,30}", argv[0]):
        raise SystemExit('usage: python scripts/new_service.py <id> "<Title>"   (id: lower case, digits, _)')
    sid, title = argv[0], argv[1].strip()
    dst = PACKS / sid
    if dst.exists():
        raise SystemExit(f"packs/{sid} already exists")
    shutil.copytree(PACKS / "_template", dst)
    prefix = pick_prefix(title, used_prefixes())
    m = dst / "manifest.yaml"
    text = m.read_text(encoding="utf-8")
    text = re.sub(r"(?m)^id: _template\b.*$", f"id: {sid}", text)
    text = re.sub(r"(?m)^service_type: _template\b.*$", f"service_type: {sid}", text)
    text = re.sub(r"(?m)^title: .*$", f"title: {title}", text)
    text = re.sub(r"(?m)^ref_prefix: \w+(.*)$", f"ref_prefix: {prefix}                # references look like {prefix}4821", text)
    text = re.sub(r"(?s)^# -{10,}.*?# -{10,}\n", f"# {title}: made from the template. See docs/MAKE_YOUR_OWN_HELPLINE.md\n", text)
    m.write_text(text, encoding="utf-8")

    sys.path.insert(0, str(ROOT))
    from core.packs import load_pack
    load_pack(sid)                                     # fails loudly if anything is wrong
    print(f"Created packs/{sid} (references look like {prefix}1234). It still has the panchayat example text.")
    print("Next:")
    print(f"  1. Edit packs/{sid}/prompt.md   who the agent is, the rules, your details")
    print(f"  2. Edit packs/{sid}/faq.yaml    questions callers ask, with your answers")
    print(f"  3. Edit packs/{sid}/manifest.yaml  what to ask (slots), the menu name, the SMS texts")
    print(f"  4. Add {sid} to AZHAI_PACK in .env, run the checks, restart the server and call")
    return dst


if __name__ == "__main__":
    main(sys.argv[1:])
