"""FAQ knowledge base: each service has a faq.yaml the agent answers questions from (and never invents)."""
import pathlib
import shutil

import pytest

from core.packs import FaqItem, faq_prompt, load_pack
from core.turn_loop import Session

PACKS = ["water_can", "puncture", "doctor", "car_service"]


@pytest.mark.parametrize("pid", PACKS)
def test_every_service_has_a_knowledge_base_in_its_prompt(pid):
    pack = load_pack(pid)
    assert len(pack.faq) >= 5
    prompt = Session("CA", "en-IN", pack).history[0]["content"]
    assert "KNOWLEDGE BASE" in prompt and "Never guess or invent an answer" in prompt
    assert f"Q: {pack.faq[0].q}\nA: {pack.faq[0].a}" in prompt


def test_answers_match_the_shop_details():
    water = {i.q: i.a for i in load_pack("water_can").faq}
    assert "40 rupees" in water["How much is one can?"]
    doctor = " ".join(i.a for i in load_pack("doctor").faq)
    assert "Closed on Sunday" in doctor and "medicine" not in doctor.lower()


def test_no_faq_means_no_knowledge_base_section():
    assert faq_prompt([]) == ""
    assert "Q: Open?\nA: Yes." in faq_prompt([FaqItem(q="Open?", a="Yes.")])


def _pack_copy(tmp_path, faq_text):
    src = pathlib.Path(__file__).resolve().parent.parent / "packs" / "water_can"
    dst = tmp_path / "packs" / "water_can"
    shutil.copytree(src, dst)
    (dst / "faq.yaml").write_text(faq_text, encoding="utf-8")
    return dst


def test_a_broken_faq_is_reported_at_start(tmp_path, monkeypatch):
    import core.packs as packs
    _pack_copy(tmp_path, "- q: Open on Sunday?\n  a: Yes.\n- q: open on sunday?\n  a: Yes.\n- q: Price?\n  a: ''\n")
    monkeypatch.setattr(packs, "PACKS_DIR", tmp_path / "packs", raising=False)
    with pytest.raises(Exception) as e:
        packs.load_pack("water_can")
    assert "listed twice" in str(e.value) and "needs both q and a" in str(e.value)
