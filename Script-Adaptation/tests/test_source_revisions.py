import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from test_script_adaptation_web import web
from opc_shared.script_provenance import adaptation_provenance_path, content_fingerprint, write_adaptation_provenance
from opc_shared.vault_snapshot import save_snapshot


def revision_files(tmp_path: Path, target: str, line: str) -> tuple[Path, Path, Path, dict]:
    root = tmp_path / "scripts"
    relative = Path("混剪-钩子/P1/creator") if line == "hybrid" else Path("P1")
    source = root / relative / "复刻-P1-US-demo-123.md"
    source.parent.mkdir(parents=True)
    source.write_text("原镜头脚本 A\n", encoding="utf-8")
    output_root = tmp_path / "adaptations" / target
    output = output_root / relative / f"{target}-{source.name}"
    output.parent.mkdir(parents=True)
    output.write_text("已质检的适配稿 A\n", encoding="utf-8")
    config = {
        "content_line": line,
        "material_type": "all",
        "script_adaptation_input_dir": str(root),
        "script_adaptation_target_model": target,
        "script_adaptation_output_root": str(output_root),
        "script_adaptation_prompt": "适配规则",
    }
    return root, source, output, config


def completed_revision(source: Path, output: Path, config: dict) -> None:
    text = source.read_text(encoding="utf-8").strip()
    write_adaptation_provenance(output, source, text)
    web.write_adaptation_status(output.parent, output.name, {
        "status": "completed",
        "source_path": str(source),
        "source_sha256": content_fingerprint(text),
        "request_fingerprint": web.source_adaptation_request_fingerprint(source, config, text),
    })


@pytest.mark.parametrize("target", ["veo", "omni", "seedance", "minimax", "grok"])
@pytest.mark.parametrize("line", ["pure_ai", "hybrid"])
def test_same_name_changed_source_becomes_pending_and_recovers_after_readaptation(monkeypatch, tmp_path: Path, target: str, line: str) -> None:
    root, source, output, config = revision_files(tmp_path, target, line)
    monkeypatch.setattr(web, "adaptation_output_validation", lambda *_args: {"valid": True, "state": "done", "message": "已适配"})
    completed_revision(source, output, config)
    original_stat = source.stat()
    old_signature = web.script_scan_signature(source, config, root)
    assert web.indexed_script_file_payload(source, root, config)["adapted"] is True

    source.write_text("原镜头脚本 B\n", encoding="utf-8")
    os.utime(source, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
    changed = web.indexed_script_file_payload(source, root, config)
    assert changed["adapted"] is False
    assert changed["adaptation_state"] == "stale"
    assert changed["temperature"] == "hot"
    assert changed["adapted_output_path"] == ""
    assert web.script_scan_signature(source, config, root) != old_signature
    assert output.read_text(encoding="utf-8") == "已质检的适配稿 A\n"
    assert web.product_payload_from_records("P1", source.parent, [changed])["unused_count"] == 1

    output.write_text("已质检的适配稿 B\n", encoding="utf-8")
    completed_revision(source, output, config)
    assert web.indexed_script_file_payload(source, root, config)["adapted"] is True


def test_touching_unchanged_source_keeps_current_result(monkeypatch, tmp_path: Path) -> None:
    root, source, output, config = revision_files(tmp_path, "omni", "pure_ai")
    monkeypatch.setattr(web, "adaptation_output_validation", lambda *_args: {"valid": True, "state": "done", "message": "已适配"})
    completed_revision(source, output, config)
    newer = output.stat().st_mtime_ns + 5_000_000_000
    os.utime(source, ns=(newer, newer))
    assert web.script_file_payload(source, root, config)["adapted"] is True
    record = web.read_adaptation_status_log(output.parent)["files"][output.name]
    assert web.reusable_adaptation_output(output, {"valid": True}, record, record["request_fingerprint"], str(source)) is True


@pytest.mark.parametrize("language", ["", "法语", "跟随原脚本"])
def test_catalog_request_fingerprint_matches_runtime_language_inference(tmp_path: Path, language: str) -> None:
    _root, source, _output, config = revision_files(tmp_path, "omni", "pure_ai")
    config["script_adaptation_target_language"] = language
    runtime_config = {**config, "script_adaptation_input_path": str(tmp_path / "runtime/input.md")}
    if not language:
        runtime_config["script_adaptation_target_language"] = web.workflow.COUNTRY_DEFAULT_LANGUAGES["US"]
    text = source.read_text(encoding="utf-8").strip()
    assert web.source_adaptation_request_fingerprint(source, config, text) == web.adaptation_request_fingerprint(runtime_config, text, "omni", 10)


def test_legacy_output_uses_source_time_and_new_config_invalidates_saved_fingerprint(monkeypatch, tmp_path: Path) -> None:
    root, source, output, config = revision_files(tmp_path, "omni", "pure_ai")
    monkeypatch.setattr(web, "adaptation_output_validation", lambda *_args: {"valid": True, "state": "done", "message": "已适配"})
    newer = output.stat().st_mtime_ns + 5_000_000_000
    os.utime(source, ns=(newer, newer))
    assert web.script_file_payload(source, root, config)["adaptation_state"] == "stale"
    completed_revision(source, output, config)
    assert web.script_file_payload(source, root, config)["adapted"] is True
    config["script_adaptation_notes"] = "新执行要求"
    assert web.script_file_payload(source, root, config)["adaptation_state"] == "stale"


def test_completion_records_original_source_snapshot_and_does_not_reuse_changed_clone(monkeypatch, tmp_path: Path) -> None:
    root, source, output, config = revision_files(tmp_path, "omni", "pure_ai")
    completed_revision(source, output, config)
    source.write_text("原镜头脚本 B\n", encoding="utf-8")
    script = {"filename": source.name, "source_path": str(source), "text": "原镜头脚本 B", "target_model": "omni"}
    runtime = tmp_path / "input.md"
    calls = []
    monkeypatch.setattr(web, "ensure_project_dirs", lambda _config: None)
    monkeypatch.setattr(web, "adaptation_runtime_input_path", lambda *_args: runtime)
    monkeypatch.setattr(web.workflow, "output_dir_for_stage", lambda *_args: output.parent)
    monkeypatch.setattr(web.workflow, "require_omni_source_structure", lambda _text: None)
    monkeypatch.setattr(web, "normalize_adaptation_output", lambda *_args: False)
    monkeypatch.setattr(web, "adaptation_output_validation", lambda *_args: {"valid": True, "state": "done", "message": "已适配"})

    def fake_adapt(_config):
        assert _config["script_adaptation_source_path"] == str(source)
        calls.append(runtime.read_text(encoding="utf-8"))
        output.write_text("新的适配稿\n", encoding="utf-8")
        write_adaptation_provenance(output, runtime, runtime.read_text(encoding="utf-8"))
        source.write_text("任务执行时另行更新的脚本 C\n", encoding="utf-8")

    monkeypatch.setattr(web.workflow, "run_adapt", fake_adapt)
    payload = {"_route_config": config, "script_adaptation_target_model": "omni"}
    web.AgentWebJob().run_single_adaptation_attempt(SimpleNamespace(), payload, script, 1, 1, 1)
    assert calls == ["原镜头脚本 B\n"]
    provenance = json.loads(adaptation_provenance_path(output).read_text(encoding="utf-8"))
    assert provenance["source_path"] == str(source)
    assert provenance["source_sha256"] == content_fingerprint("原镜头脚本 B")
    record = web.read_adaptation_status_log(output.parent)["files"][output.name]
    assert record["source_sha256"] == content_fingerprint("原镜头脚本 B")
    assert record["adaptation_sha256"] == content_fingerprint("新的适配稿")
    assert web.script_file_payload(source, root, config)["adaptation_state"] == "stale"


def test_legacy_stale_output_is_not_normalized_into_a_reusable_result(monkeypatch, tmp_path: Path) -> None:
    _root, source, output, config = revision_files(tmp_path, "omni", "pure_ai")
    old_time = output.stat().st_mtime_ns
    source.write_text("原镜头脚本 B\n", encoding="utf-8")
    os.utime(source, ns=(old_time + 5_000_000_000, old_time + 5_000_000_000))
    script = {"filename": source.name, "source_path": str(source), "text": "原镜头脚本 B", "target_model": "omni"}
    runtime = tmp_path / "input.md"
    calls = []
    monkeypatch.setattr(web, "ensure_project_dirs", lambda _config: None)
    monkeypatch.setattr(web, "adaptation_runtime_input_path", lambda *_args: runtime)
    monkeypatch.setattr(web.workflow, "output_dir_for_stage", lambda *_args: output.parent)
    monkeypatch.setattr(web.workflow, "require_omni_source_structure", lambda _text: None)
    monkeypatch.setattr(web, "adaptation_output_validation", lambda *_args: {"valid": True, "state": "done", "message": "已适配"})

    def normalize(path, _target):
        calls.append(f"normalize:{path.read_text(encoding='utf-8').strip()}")
        path.touch()
        return True

    def fake_adapt(_config):
        calls.append("model")
        output.write_text("新适配稿", encoding="utf-8")

    monkeypatch.setattr(web, "normalize_adaptation_output", normalize)
    monkeypatch.setattr(web.workflow, "run_adapt", fake_adapt)
    web.AgentWebJob().run_single_adaptation_attempt(SimpleNamespace(), {"_route_config": config, "script_adaptation_target_model": "omni"}, script, 1, 1, 1)
    assert calls == ["model", "normalize:新适配稿"]


def test_adaptation_output_list_excludes_internal_provenance(monkeypatch, tmp_path: Path) -> None:
    _root, source, output, _config = revision_files(tmp_path, "omni", "pure_ai")
    write_adaptation_provenance(output, source, source.read_text(encoding="utf-8"))
    monkeypatch.setattr(web, "adaptation_output_roots", lambda *_args: [output.parent])
    monkeypatch.setattr(web, "configured_local_roots", lambda: [tmp_path])
    payload = web.list_adaptation_outputs("omni")
    assert [item["name"] for item in payload["outputs"]] == [output.name]


def test_old_completed_job_cannot_replace_pending_revision_badge(tmp_path: Path) -> None:
    node = Path.home() / (".cache/codex-runtimes/codex-primary-runtime/dependencies/node/bin/node")
    if not node.is_file():
        pytest.skip("Node runtime unavailable")
    start = web.HTML.index("    function applyTaskStatusesToVisibleScripts()")
    end = web.HTML.index("    function renderProgress", start)
    callback = web.HTML[start:end]
    script = """
const assert = require('node:assert/strict');
const badge = {className:'scriptStatus todo', textContent:'Omni 待重新适配', title:''};
const classes = new Set();
const item = {dataset:{adaptationState:'stale'}, querySelector:()=>badge,
  classList:{remove:(...names)=>names.forEach(name=>classes.delete(name)), add:name=>classes.add(name)}};
const document = {querySelectorAll:()=>[item]};
const taskForScriptElement = ()=>({status:'completed'});
const targetModelLabel = ()=>'Omni';
const taskLabel = ()=>'已完成';
""" + callback + """
applyTaskStatusesToVisibleScripts();
assert.equal(badge.textContent, 'Omni 待重新适配');
assert.equal(classes.has('completed'), false);
"""
    result = subprocess.run([str(node), "-e", script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("line", ["pure_ai", "hybrid"])
def test_cached_catalog_rechecks_known_revisions_without_discovering_new_files(monkeypatch, tmp_path: Path, line: str) -> None:
    root, source, output, config = revision_files(tmp_path, "omni", line)
    monkeypatch.setenv("OPC_SCAN_INDEX_ROOT", str(tmp_path / "index"))
    monkeypatch.setattr(web, "route_config", lambda *_args: dict(config))
    monkeypatch.setattr(web, "adaptation_output_validation", lambda *_args: {"valid": True, "state": "done", "message": "已适配"})
    completed_revision(source, output, config)
    record = web.indexed_script_file_payload(source, root, config)
    product = web.product_payload_from_records("P1", source.parent, [record])
    save_snapshot("script-adaptation", web.catalog_key("scripts", "omni", line, "all"), {
        "root": str(root), "target_model": "omni", "total_count": 1,
        "adapted_count": 1, "products": [product],
    })

    def no_scan(*_args):
        pytest.fail("Cached reads must not enumerate the script library")

    monkeypatch.setattr(web, "library_sources", no_scan)
    monkeypatch.setattr(web, "list_product_scripts", no_scan)
    monkeypatch.setattr(web, "list_product_scripts_incremental", no_scan)
    assert web.cached_product_scripts("omni", content_line=line)["adapted_count"] == 1
    previous = source.stat()
    source.write_text("原镜头脚本 B\n", encoding="utf-8")
    os.utime(source, ns=(previous.st_atime_ns, previous.st_mtime_ns))
    (source.parent / "new-undiscovered.md").write_text("刚新增的脚本", encoding="utf-8")

    cached = web.cached_product_scripts("omni", content_line=line)

    assert cached["total_count"] == 1
    assert cached["adapted_count"] == 0
    assert cached["unused_count"] == 1
    assert cached["products"][0]["scripts"][0]["adaptation_state"] == "stale"
    assert cached["products"][0]["batches"][0]["unused_count"] == 1
    assert cached["scan_state"]["mode"] == "known_revision_check"
    assert cached["scan_state"]["scanned"] == 0
    assert cached["scan_state"]["checked"] == 1
    assert output.read_text(encoding="utf-8") == "已质检的适配稿 A\n"

    completed_revision(source, output, config)
    assert web.cached_product_scripts("omni", content_line=line)["adapted_count"] == 1


def test_cached_catalog_uses_signature_for_unchanged_records(monkeypatch, tmp_path: Path) -> None:
    root, source, output, config = revision_files(tmp_path, "omni", "pure_ai")
    monkeypatch.setattr(web, "adaptation_output_validation", lambda *_args: {"valid": True, "state": "done", "message": "已适配"})
    completed_revision(source, output, config)
    record = web.indexed_script_file_payload(source, root, config)
    product = web.product_payload_from_records("P1", source.parent, [record])

    def no_rebuild(*_args):
        pytest.fail("An unchanged known record should not be validated again")

    monkeypatch.setattr(web, "indexed_script_file_payload", no_rebuild)

    cached = web.overlay_script_revisions({"products": [product]}, root, config)

    assert cached["adapted_count"] == 1
    assert cached["scan_state"]["cold_reused"] == 1
