from dataclasses import replace
from types import SimpleNamespace

from agent import app as app_module
from agent.config import load_settings
from agent.files import ScriptCandidate
from opc_shared.script_provenance import write_adaptation_provenance


def test_cold_catalog_signature_changes_with_upstream_content(tmp_path):
    source = tmp_path / "source.md"
    adapted = tmp_path / "omni-source.md"
    source.write_text("source version one", encoding="utf-8")
    adapted.write_text("adapted version one", encoding="utf-8")
    write_adaptation_provenance(adapted, source, source.read_text())
    candidate = ScriptCandidate("P1", tmp_path, adapted, None)
    settings = load_settings("omni")
    initial = app_module._candidate_signature(settings, candidate)

    source.write_text("source version two", encoding="utf-8")

    assert app_module._candidate_signature(settings, candidate) != initial


def test_old_export_cannot_hide_revised_active_adaptation(tmp_path):
    root = tmp_path / "active"
    active = root / "P1" / "omni-script.md"
    archived = tmp_path / "archive" / "omni-script.md"
    active.parent.mkdir(parents=True)
    archived.parent.mkdir(parents=True)
    active.write_text("old adaptation", encoding="utf-8")
    archived.write_text("old adaptation", encoding="utf-8")
    records = [{"exported": True, "product_name": "P1", "md_path": str(archived)}]
    settings = SimpleNamespace(script_root=root)
    assert app_module._archive_active_paths(settings, records) == [str(active.resolve())]

    active.write_text("new adaptation", encoding="utf-8")

    assert app_module._archive_active_paths(settings, records) == []
    assert archived.read_text() == "old adaptation"


def test_old_export_cannot_hide_script_needing_readaptation(tmp_path):
    root = tmp_path / "active"
    active = root / "P1" / "omni-script.md"
    archived = tmp_path / "archive" / "omni-script.md"
    source = tmp_path / "source.md"
    active.parent.mkdir(parents=True)
    archived.parent.mkdir(parents=True)
    source.write_text("source v1", encoding="utf-8")
    active.write_text("adaptation v1", encoding="utf-8")
    archived.write_text("adaptation v1", encoding="utf-8")
    write_adaptation_provenance(active, source, source.read_text())
    source.write_text("source v2", encoding="utf-8")
    records = [{"exported": True, "product_name": "P1", "md_path": str(archived)}]

    assert app_module._archive_active_paths(SimpleNamespace(script_root=root), records) == []


def test_cached_catalog_revokes_old_completion_without_directory_scan(tmp_path, monkeypatch):
    monkeypatch.setenv("OPC_SCAN_INDEX_ROOT", str(tmp_path / "index"))
    settings = replace(load_settings("omni"), script_root=tmp_path / "scripts")
    source = tmp_path / "source.md"
    adapted = settings.script_root / "P1" / "omni-source.md"
    adapted.parent.mkdir(parents=True)
    source.write_text("source v1", encoding="utf-8")
    adapted.write_text("# Segment 1：00:00 - 00:08\n## A. 人物造型参考板提示词\n人物\n## B. 故事板图片提示词\n故事\n", encoding="utf-8")
    write_adaptation_provenance(adapted, source, source.read_text())
    record = {
        "product_name": "P1", "md_path": str(adapted), "segments": [],
        "complete": True, "has_video": True, "full_mode_complete": True,
        "freshness_signature": app_module.script_freshness_signature(adapted),
    }
    monkeypatch.setattr(app_module, "cached_or_empty", lambda *_args: {"scripts": [record]})
    monkeypatch.setattr(app_module, "scan_scripts", lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("no directory scan")))
    app_module._clear_catalog_cache()
    source.write_text("source v2", encoding="utf-8")

    payload = app_module._catalog_payload(settings)

    assert payload["scripts"][0]["adaptation_stale"] is True
    assert payload["scripts"][0]["complete"] is False
    assert payload["summary"]["video_scripts"] == 0
    assert source.read_text() == "source v2"
    app_module._clear_catalog_cache()
