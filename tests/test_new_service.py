"""The "helpline in a box" path: the template is a valid, working service, and new_service.py makes one."""
import importlib.util
import pathlib
import shutil

import pytest

import core.packs as packs
from core.packs import load_pack
from core.turn_loop import Session

ROOT = pathlib.Path(__file__).resolve().parent.parent


def test_the_template_is_a_complete_valid_service():
    p = load_pack("_template")
    assert p.shape == "order" and p.storage == "sheets" and p.faq and p.menu and p.owner_sms
    assert "KNOWLEDGE BASE" in Session("CA", "en-IN", p).history[0]["content"]


def _script(tmp_path, monkeypatch):
    shutil.copytree(ROOT / "packs", tmp_path / "packs")
    spec = importlib.util.spec_from_file_location("new_service", ROOT / "scripts" / "new_service.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "PACKS", tmp_path / "packs")
    monkeypatch.setattr(packs, "PACKS_DIR", tmp_path / "packs")
    return mod


def test_new_service_makes_a_loadable_service_with_a_free_prefix(tmp_path, monkeypatch):
    mod = _script(tmp_path, monkeypatch)
    mod.main(["school_office", "Green Valley School office"])
    p = load_pack("school_office")
    assert (p.id, p.service_type, p.title, p.ref_prefix) == ("school_office", "school_office",
                                                             "Green Valley School office", "GV")
    text = (tmp_path / "packs" / "school_office" / "manifest.yaml").read_text(encoding="utf-8")
    assert "TEMPLATE SERVICE" not in text and "references look like GV4821" in text
    mod.main(["school_two", "Green Valley School"])
    assert load_pack("school_two").ref_prefix not in {"GV", "WC", "DR", "PS", "CS"}


@pytest.mark.parametrize("args", [["Bad-Id", "X"], ["water_can", "Water"], ["ok_id"]])
def test_new_service_refuses_bad_input(tmp_path, monkeypatch, args):
    mod = _script(tmp_path, monkeypatch)
    with pytest.raises(SystemExit):
        mod.main(args)


def test_the_guide_exists_and_names_the_three_files():
    guide = (ROOT / "docs" / "MAKE_YOUR_OWN_HELPLINE.md").read_text(encoding="utf-8")
    assert all(f in guide for f in ("prompt.md", "faq.yaml", "manifest.yaml", "new_service.py"))
