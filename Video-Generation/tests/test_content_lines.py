from dataclasses import replace
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from agent import app as app_module
from agent.config import load_hybrid_settings, load_minimax_settings, load_seedance_settings, load_settings
from agent.exporter import deliver_hybrid_scripts, restore_hybrid_deliveries
from agent.files import discover_active_script_candidates, export_marker_path, scan_scripts, video_output_path


@pytest.mark.parametrize("provider", ["omni", "grok", "seedance", "minimax"])
def test_content_lines_keep_provider_engine_and_separate_business_roots(tmp_path, monkeypatch, provider):
    monkeypatch.setenv("OPC_VAULT_ROOT", str(tmp_path))
    pure = {"omni": lambda: load_settings("omni"), "grok": lambda: load_settings("grok"), "seedance": load_seedance_settings, "minimax": load_minimax_settings}[provider]()
    hybrid = load_hybrid_settings(provider)

    assert hybrid.provider == pure.provider
    assert hybrid.image_model == pure.image_model
    assert hybrid.video_api_model == pure.video_api_model
    assert hybrid.is_hybrid
    assert hybrid.script_root != pure.script_root
    assert hybrid.video_output_root != pure.video_output_root
    assert hybrid.completed_script_root != pure.completed_script_root
    assert hybrid.api_base_path == f"/hybrid-{provider}/api"
    if provider in {"seedance", "minimax"}:
        assert hybrid.workflow == provider  # Keeps role-board and provider-specific generation logic.


@pytest.mark.parametrize("provider", ["grok", "seedance", "minimax"])
def test_new_hybrid_engines_scan_deliver_and_restore_nested_scripts(tmp_path, provider):
    settings = replace(
        load_hybrid_settings(provider),
        script_root=tmp_path / "04适配脚本" / provider,
        reference_root=tmp_path / "产品底图",
        video_output_root=tmp_path / "05AI片段" / provider,
        completed_root=tmp_path / "08混剪工作区" / "片段产出归档",
    )
    source = settings.script_root / "混剪-钩子" / "P1" / "来源A" / f"{provider}-hook.md"
    source.parent.mkdir(parents=True)
    source.write_text("# Segment 1：00:00 - 00:04\n## A. 人物造型参考板提示词\n一位女性。\n## B. 故事板图片提示词\n人物转身。\n", encoding="utf-8")

    candidates = discover_active_script_candidates(settings)
    assert [(item.product_name, item.script_type, item.source_script) for item in candidates] == [("P1", "混剪-钩子", "来源A")]
    scripts = scan_scripts(settings)
    video = video_output_path(settings, "P1", source, 1)
    assert video.parent == settings.video_output_root / "混剪-钩子" / "P1"
    video.parent.mkdir(parents=True)
    video.write_bytes(b"video")
    result = deliver_hybrid_scripts(settings, scripts, [str(source)])
    assert len(result["exported"]) == 1
    assert source.is_file()
    assert export_marker_path(source).is_file()
    assert not video.exists()
    archived = Path(result["exported"][0]["export_dir"]) / video.name
    assert archived.is_file()

    result = restore_hybrid_deliveries(settings, scan_scripts(settings), [str(source)])
    assert len(result["restored"]) == 1
    assert video.is_file()
    assert not export_marker_path(source).exists()


@pytest.mark.parametrize("provider", ["omni", "grok", "seedance", "minimax"])
def test_hybrid_api_jobs_are_isolated_from_pure_ai_managers(monkeypatch, provider):
    class Manager:
        def __init__(self):
            self.started = []

        def list_jobs(self):
            return [{"id": "hybrid-job", "status": "queued"}]

        def start(self, **kwargs):
            self.started.append(kwargs)
            return {"id": "hybrid-job", "status": "queued"}

    pure = Manager()
    hybrid = Manager()
    monkeypatch.setattr(app_module, "job_managers", {provider: pure, f"hybrid_{provider}": hybrid})
    client = TestClient(app_module.app)

    config = client.get(f"/hybrid-{provider}/api/config").json()
    assert config["provider"] == provider
    assert config["content_line"] == "hybrid"
    pure_config = client.get(f"/{provider}/api/config").json()
    assert pure_config["content_line"] == "pure_ai"
    assert config["script_root"] != pure_config["script_root"]
    assert config["video_output_root"] != pure_config["video_output_root"]
    response = client.post(f"/hybrid-{provider}/api/run", json={"stage": "characters", "script_paths": ["/tmp/selected.md"]})
    assert response.status_code == 200
    assert len(hybrid.started) == 1
    assert not pure.started
    assert client.get(f"/hybrid-{provider}/api/jobs").json()["jobs"][0]["id"] == "hybrid-job"
    assert app_module._catalog_snapshot_key(app_module._settings_for(provider)) != app_module._catalog_snapshot_key(app_module._settings_for(f"hybrid_{provider}"))


def test_hybrid_catalog_uses_delivery_records_instead_of_pure_archive_layout():
    for provider in ("grok", "seedance", "minimax"):
        assert not app_module._uses_export_archive(load_hybrid_settings(provider))
