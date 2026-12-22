import json
from pathlib import Path

import pytest
from PIL import Image

from agent import app as app_module
from agent.app import ArtifactDeleteRequest, ScriptDeleteRequest, _delete_artifact, _delete_scripts
from agent.character_boards import (
    character_board_assets,
    character_board_current,
    character_board_meta_path,
    character_portrait_path,
    compose_character_board,
    record_character_portrait,
)
from agent.config import Settings
from agent.exporter import export_completed_scripts, restore_exported_scripts
from agent.files import (
    ScriptFile,
    ScriptCandidate,
    character_image_path,
    export_marker_path,
    missing_assets_for_script,
    scan_scripts,
    script_to_dict,
    video_output_path,
)
from agent.markdown_parser import parse_segments, segment_character_roles
from agent.product_lock import storyboard_meta_path
from assembly.video_assembly import cleanup_candidates


MARKDOWN = """# Segment 1：00:00.000–00:10.000
## A. 人物造型参考板提示词
角色ID：character_01, character_02
生成方式：首次生成
参考来源：无
character_01：短发成年男子，黑色上衣。
character_02：长发成年女性，灰色上衣。
## B. 故事板图片提示词
### 01｜人物交流
两人交谈。
"""


def settings_for(tmp_path: Path, provider: str) -> Settings:
    return Settings(
        provider=provider, provider_label=provider, api_base_path=f"/{provider}/api",
        otu_api_key="test", otu_base_url="https://example.test", image_model="gpt-image-2.5",
        image_fallback_models=[], omni_model="omni_flash-10s", grok_api_key="", grok_base_url="",
        grok_image_aspect_ratio="9:16", grok_image_resolution="1k", grok_video_aspect_ratio="9:16",
        grok_video_resolution="720p", grok_video_duration=10, image_size="720x1280",
        video_size="720x1280", overwrite=False, workflow=provider,
        script_root=tmp_path / "scripts" / provider, reference_root=tmp_path / "refs",
        video_output_root=tmp_path / "clips" / provider, completed_root=tmp_path / "archive",
    )


def make_script(settings: Settings) -> ScriptFile:
    md_path = settings.script_root / "P1" / "demo.md"
    md_path.parent.mkdir(parents=True)
    md_path.write_text(MARKDOWN, encoding="utf-8")
    reference = settings.reference_root / "P1.png"
    reference.parent.mkdir(parents=True)
    Image.new("RGB", (90, 160), "green").save(reference)
    return ScriptFile("P1", md_path.parent, md_path, reference, parse_segments(MARKDOWN), (reference,))


def make_board(script: ScriptFile, settings: Settings) -> Path:
    board = character_image_path(script.md_path, 1, settings.artifact_prefix)
    roles = segment_character_roles(script.segments[0])
    for role in roles:
        portrait = character_portrait_path(board, role.character_id)
        Image.new("RGB", (90, 160), "blue").save(portrait)
        storyboard_meta_path(portrait).write_text("{}", encoding="utf-8")
        record_character_portrait(board, role, "test-signature")
    compose_character_board(board, roles)
    storyboard_meta_path(board).write_text("{}", encoding="utf-8")
    return board


@pytest.mark.parametrize("provider", ["seedance", "minimax"])
def test_catalog_marks_old_scene_image_stale_and_exposes_independent_roles(tmp_path: Path, provider: str) -> None:
    settings = settings_for(tmp_path, provider)
    script = make_script(settings)
    board = character_image_path(script.md_path, 1, settings.artifact_prefix)
    Image.new("RGB", (90, 160), "white").save(board)

    old = script_to_dict(settings, script)["segments"][0]
    assert old["character_exists"] is False
    assert old["character_stale"] is True
    assert "独立角色参考板" in old["character_stale_reason"]
    assert board.exists()
    assert "片段1人物图" in missing_assets_for_script(settings, script)

    make_board(script, settings)
    segment = script_to_dict(settings, script)["segments"][0]
    assert segment["character_exists"] is True
    assert [role["id"] for role in segment["character_roles"]] == ["character_01", "character_02"]
    assert all(role["exists"] and role["url"].startswith(f"/{provider}/api/artifact") for role in segment["character_roles"])


@pytest.mark.parametrize("provider", ["seedance", "minimax"])
def test_export_restore_roundtrip_includes_role_images_and_manifest(tmp_path: Path, provider: str) -> None:
    settings = settings_for(tmp_path, provider)
    script = make_script(settings)
    board = make_board(script, settings)
    companions = character_board_assets(board)
    video = video_output_path(settings, script.product_name, script.md_path, 1)
    video.parent.mkdir(parents=True)
    video.write_bytes(b"video")

    exported = export_completed_scripts(settings, [script], [str(script.md_path)])
    assert len(exported["exported"]) == 1
    archived_md = Path(exported["exported"][0]["md_path"])
    marker = json.loads(export_marker_path(archived_md).read_text(encoding="utf-8"))
    assert {path.name for path in companions}.issubset({item["name"] for item in marker["media_files"]})
    assert all(not path.exists() and (archived_md.parent / path.name).exists() for path in companions)

    archived_script = next(item for item in scan_scripts(settings, include_archived=True) if item.exported)
    result = restore_exported_scripts(settings, [archived_script], [str(archived_md)])
    assert len(result["restored"]) == 1
    assert all(path.exists() for path in companions)
    assert character_board_current(board, script.segments[0])
    assert not video.exists()
    assert (archived_md.parent / video.name).exists()


def test_deleting_board_removes_only_its_role_assets(tmp_path: Path) -> None:
    settings = settings_for(tmp_path, "minimax")
    script = make_script(settings)
    board = make_board(script, settings)
    companions = character_board_assets(board)
    unrelated = board.parent / "keep-人物图-character_01.png"
    unrelated.write_bytes(b"unrelated")

    result = _delete_artifact(settings, ArtifactDeleteRequest(path=str(board)))

    assert all(not path.exists() for path in [board, *companions, storyboard_meta_path(board)])
    assert set(map(str, companions)).issubset(set(result["deleted"]))
    assert script.md_path.exists() and script.reference_image.exists() and unrelated.exists()


def test_catalog_and_delete_ignore_portrait_paths_outside_board_directory(tmp_path: Path) -> None:
    settings = settings_for(tmp_path, "minimax")
    script = make_script(settings)
    board = make_board(script, settings)
    outside = settings.script_root / "unrelated.png"
    outside.write_bytes(b"keep")
    metadata = character_board_meta_path(board)
    manifest = json.loads(metadata.read_text(encoding="utf-8"))
    manifest["roles"][0]["portrait"] = str(outside)
    metadata.write_text(json.dumps(manifest), encoding="utf-8")

    record = script_to_dict(settings, script)["segments"][0]
    assert all(role["path"] != str(outside) for role in record["character_roles"])
    _delete_artifact(settings, ArtifactDeleteRequest(path=str(board)))
    assert outside.read_bytes() == b"keep"


def test_deleting_one_role_invalidates_board_without_deleting_other_roles(tmp_path: Path) -> None:
    settings = settings_for(tmp_path, "seedance")
    script = make_script(settings)
    board = make_board(script, settings)
    role = character_portrait_path(board, "character_01")

    _delete_artifact(settings, ArtifactDeleteRequest(path=str(role)))

    assert not role.exists() and not storyboard_meta_path(role).exists()
    assert board.exists() and character_portrait_path(board, "character_02").exists()
    assert character_board_current(board, script.segments[0]) is False
    assert script_to_dict(settings, script)["segments"][0]["character_stale"] is True


def test_catalog_cache_signature_changes_when_a_role_is_deleted(tmp_path: Path) -> None:
    settings = settings_for(tmp_path, "seedance")
    script = make_script(settings)
    board = make_board(script, settings)
    candidate = ScriptCandidate(script.product_name, script.product_dir, script.md_path, script.reference_image)
    before = app_module._candidate_signature(settings, candidate)

    character_portrait_path(board, "character_01").unlink()

    assert app_module._candidate_signature(settings, candidate) != before


def test_bulk_script_delete_cleans_roles_but_preserves_script_and_references(monkeypatch, tmp_path: Path) -> None:
    settings = settings_for(tmp_path, "minimax")
    script = make_script(settings)
    board = make_board(script, settings)
    companions = character_board_assets(board)
    monkeypatch.setattr(app_module, "_settings_for", lambda _: settings)
    monkeypatch.setattr(app_module, "_manager_for", lambda _: type("Manager", (), {"list_jobs": lambda self: []})())

    _delete_scripts("minimax", ScriptDeleteRequest(script_paths=[str(script.md_path)]))

    assert all(not path.exists() for path in [board, *companions])
    assert script.md_path.exists() and script.reference_image.exists()


def test_assembly_cleanup_recognizes_role_manifest_but_preserves_script_and_export_marker(tmp_path: Path) -> None:
    settings = settings_for(tmp_path, "seedance")
    script = make_script(settings)
    board = make_board(script, settings)
    marker = export_marker_path(script.md_path)
    marker.write_text("{}", encoding="utf-8")
    unrelated = board.parent / "notes.json"
    unrelated.write_text("{}", encoding="utf-8")

    candidates = cleanup_candidates(script.md_path.parent, script.md_path, marker)

    assert character_board_meta_path(board) in candidates
    assert set(character_board_assets(board)).issubset(set(candidates))
    assert script.md_path not in candidates and marker not in candidates and unrelated not in candidates
