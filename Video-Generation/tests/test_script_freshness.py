import json
import os
from dataclasses import replace
from pathlib import Path

import pytest
from PIL import Image

from opc_shared.script_provenance import file_fingerprint, write_adaptation_provenance
from agent.config import load_hybrid_settings, load_minimax_settings, load_seedance_settings, load_settings
from agent.exporter import deliver_hybrid_scripts, export_completed_scripts, restore_exported_scripts, restore_hybrid_deliveries
from agent.files import (
    artifact_matches_script,
    character_image_path,
    generation_meta_path,
    record_generation_source,
    scan_scripts,
    script_exported,
    script_freshness_signature,
    script_to_dict,
    storyboard_image_path,
    video_output_path,
)
from agent.product_lock import write_storyboard_product_lock_meta
from agent.tasks import JobManager


MARKDOWN = """# Segment 1：00:00 - 00:04
## A. 人物造型参考板提示词
角色ID：无
生成方式：无人物场景
一张木桌。
## B. 故事板图片提示词
### 01｜静物
木桌上的物品。
### 镜头 1
* **[做什么动作]** 静物展示。
* **[音频文案]** 无口播
"""


def prepare(tmp_path, provider, line):
    loader = {"omni": lambda: load_settings("omni"), "grok": lambda: load_settings("grok"), "seedance": load_seedance_settings, "minimax": load_minimax_settings}[provider]
    settings = load_hybrid_settings(provider) if line == "hybrid" else loader()
    settings = replace(settings, script_root=tmp_path / "adapted", product_script_root=tmp_path / "source", reference_root=tmp_path / "refs", video_output_root=tmp_path / "videos", completed_root=tmp_path / "archive", image_size="90x160")
    relative = Path("混剪-钩子/P1/source/demo.md") if line == "hybrid" else Path("P1/demo.md")
    source = settings.product_script_root / relative
    source.parent.mkdir(parents=True)
    source.write_text("克隆脚本第一版", encoding="utf-8")
    output = settings.script_root / relative
    output.parent.mkdir(parents=True)
    output.write_text(MARKDOWN, encoding="utf-8")
    write_adaptation_provenance(output, source, source.read_text(encoding="utf-8"))
    reference = settings.reference_root / "P1.png"
    reference.parent.mkdir(parents=True)
    Image.new("RGB", (90, 160), "white").save(reference)
    script = scan_scripts(settings)[0]
    paths = [character_image_path(output, 1, settings.artifact_prefix), storyboard_image_path(output, 1, settings.artifact_prefix), video_output_path(settings, "P1", output, 1)]
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.suffix == ".png":
            Image.new("RGB", (90, 160), "white").save(path)
        else:
            path.write_bytes(b"original video")
        write_storyboard_product_lock_meta(path, "P1", reference, 1)
        record_generation_source(path, script)
    return settings, source, script, paths


@pytest.mark.parametrize("provider", ["omni", "grok", "seedance", "minimax"])
@pytest.mark.parametrize("line", ["pure_ai", "hybrid"])
def test_changed_clone_invalidates_downstream_and_blocks_jobs_and_export(tmp_path, provider, line):
    settings, source, script, paths = prepare(tmp_path, provider, line)
    assert script_to_dict(settings, script)["has_video"]
    signature = script_freshness_signature(script.md_path)
    source.write_text("克隆脚本第二版", encoding="utf-8")
    record = script_to_dict(settings, scan_scripts(settings)[0])
    assert record["adaptation_stale"]
    assert not record["has_video"]
    assert not record["full_mode_complete"]
    assert all(not record["segments"][0][key] for key in ("character_exists", "storyboard_exists", "video_exists"))
    assert script_freshness_signature(script.md_path) != signature
    manager = JobManager(settings)
    with pytest.raises(ValueError, match="需重新适配"):
        manager.start("direct_videos", script_paths=[str(script.md_path)])
    export = deliver_hybrid_scripts if line == "hybrid" else export_completed_scripts
    result = export(settings, [script], [str(script.md_path)])
    assert not result["exported"]
    assert "需重新适配" in result["skipped"][0]["reason"]
    assert all(path.is_file() for path in paths)
    assert paths[-1].read_bytes() == b"original video"


@pytest.mark.parametrize("provider", ["omni", "grok", "seedance", "minimax"])
@pytest.mark.parametrize("line", ["pure_ai", "hybrid"])
def test_readaptation_invalidates_assets_and_existing_video_is_not_skipped(tmp_path, provider, line, monkeypatch):
    settings, source, old_script, paths = prepare(tmp_path, provider, line)
    old_script.md_path.write_text(MARKDOWN.replace("木桌上的物品", "白桌上的物品"), encoding="utf-8")
    write_adaptation_provenance(old_script.md_path, source, source.read_text(encoding="utf-8"))
    script = scan_scripts(settings)[0]
    record = script_to_dict(settings, script)
    assert not record["adaptation_stale"]
    assert record["generation_stale"]
    assert record["segments"][0]["video_stale"]
    manager = JobManager(settings)
    manager._jobs["test"] = {"logs": []}
    monkeypatch.setattr(manager, "_image_client_for", lambda stage: (None, "otu", settings))
    monkeypatch.setattr(manager, "_require_character_board", lambda script, segment: None)

    class Video:
        calls = 0

        def generate_video(self, prompt, reference, output, **kwargs):
            self.calls += 1
            output.write_bytes(b"new video")

    client = Video()
    with pytest.raises(RuntimeError, match="已过期"):
        manager._process_direct_video("test", client, script, script.segments[0], False)
    assert client.calls == 0
    record_generation_source(paths[0], script)
    assert manager._process_direct_video("test", client, script, script.segments[0], False) == "已生成"
    assert manager._process_direct_video("test", client, script, script.segments[0], False) == "已存在，跳过"
    assert client.calls == 1
    assert artifact_matches_script(paths[-1], script)


def test_edit_during_generation_cannot_mark_new_script_complete(tmp_path, monkeypatch):
    settings, source, script, paths = prepare(tmp_path, "omni", "pure_ai")
    manager = JobManager(settings)
    manager._jobs["test"] = {"logs": []}
    monkeypatch.setattr(manager, "_image_client_for", lambda stage: (None, "otu", settings))

    class Video:
        def generate_video(self, prompt, reference, output, **kwargs):
            script.md_path.write_text(MARKDOWN + "\n脚本在调用期间更新。", encoding="utf-8")
            output.write_bytes(b"old version result")

    manager._process_direct_video("test", Video(), script, script.segments[0], True)
    assert json.loads(generation_meta_path(paths[-1]).read_text())["adaptation_sha256"] == script.adaptation_sha256
    assert script.adaptation_sha256 != file_fingerprint(script.md_path)
    assert script_to_dict(settings, scan_scripts(settings)[0])["segments"][0]["video_stale"]


def test_legacy_media_uses_time_but_fingerprinted_media_uses_content(tmp_path):
    settings, source, script, paths = prepare(tmp_path, "omni", "pure_ai")
    video = paths[-1]
    os.utime(video, ns=(1, 1))
    assert artifact_matches_script(video, script)  # Fingerprint takes precedence over timestamp.
    generation_meta_path(video).unlink()
    assert not artifact_matches_script(video, script)
    os.utime(video, ns=(script.md_path.stat().st_mtime_ns + 1, script.md_path.stat().st_mtime_ns + 1))
    assert artifact_matches_script(video, script)


def test_hybrid_delivery_preserves_generation_fingerprint_on_restore_and_changes_cancel_marker(tmp_path):
    settings, source, script, paths = prepare(tmp_path, "omni", "hybrid")
    result = deliver_hybrid_scripts(settings, [script], [str(script.md_path)])
    assert result["exported"]
    archived_video = Path(result["exported"][0]["export_dir"]) / paths[-1].name
    assert generation_meta_path(archived_video).is_file()
    assert script_exported(script.md_path)
    restore_hybrid_deliveries(settings, [script], [str(script.md_path)])
    assert artifact_matches_script(paths[-1], script)
    assert generation_meta_path(paths[-1]).is_file()
    deliver_hybrid_scripts(settings, [script], [str(script.md_path)])
    script.md_path.write_text(MARKDOWN + "\n新适配内容", encoding="utf-8")
    assert not script_exported(script.md_path)


def test_archived_old_version_does_not_hide_updated_active_script_and_restores_fingerprints(tmp_path):
    settings, source, script, paths = prepare(tmp_path, "omni", "pure_ai")
    exported = export_completed_scripts(settings, [script], [str(script.md_path)])
    assert exported["exported"]
    archived = scan_scripts(settings, include_archived=True)
    assert len(archived) == 1 and archived[0].exported
    source.write_text("克隆脚本更新后要重新适配", encoding="utf-8")
    assert len(scan_scripts(settings, include_archived=True)) == 2
    restore_exported_scripts(settings, archived, [str(archived[0].md_path)], restore_videos=True)
    assert generation_meta_path(paths[-1]).is_file()
    source.write_text("克隆脚本第一版", encoding="utf-8")
    assert artifact_matches_script(paths[-1], scan_scripts(settings)[0])


@pytest.mark.parametrize("line", ["pure_ai", "hybrid"])
def test_revised_same_name_can_export_again_without_overwriting_same_day_archive(tmp_path, line):
    settings, source, script, paths = prepare(tmp_path, "omni", line)
    export = deliver_hybrid_scripts if line == "hybrid" else export_completed_scripts
    first = export(settings, [script], [str(script.md_path)])
    old_archive = Path(first["exported"][0]["export_dir"])
    script.md_path.write_text(MARKDOWN + "\n更新后的适配内容", encoding="utf-8")
    write_adaptation_provenance(script.md_path, source, source.read_text(encoding="utf-8"))
    revised = scan_scripts(settings)[0]
    for path in paths:
        if path.suffix == ".png":
            Image.new("RGB", (90, 160), "blue").save(path)
        else:
            path.write_bytes(b"new version video")
        record_generation_source(path, revised)
    second = export(settings, [revised], [str(script.md_path)])
    assert second["exported"]
    new_archive = Path(second["exported"][0]["export_dir"])
    assert new_archive != old_archive
    assert (old_archive / paths[-1].name).read_bytes() == b"original video"
    assert (new_archive / paths[-1].name).read_bytes() == b"new version video"
    if line == "pure_ai":
        assert all(item.exported for item in scan_scripts(settings, include_archived=True))
    else:
        assert script_exported(script.md_path)
