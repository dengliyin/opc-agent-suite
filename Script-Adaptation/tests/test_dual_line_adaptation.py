from pathlib import Path
from types import SimpleNamespace

import pytest

from test_script_adaptation_web import seedance_markdown, web
from opc_shared.adaptation_retirement import retire_adaptation_model


def hybrid_test_config(monkeypatch, tmp_path: Path) -> dict:
    monkeypatch.setenv("OPC_VAULT_ROOT", str(tmp_path / "vault"))
    for name in ("HYBRID_OMNI_SCRIPT_ROOT", "HYBRID_SEEDANCE_SCRIPT_ROOT", "HYBRID_SCRIPT_GENERATION_OUTPUT_ROOT", "HYBRID_SCRIPT_ADAPTATION_OUTPUT_ROOT"):
        monkeypatch.delenv(name, raising=False)
    pure = {"script_adaptation_input_dir": str(tmp_path / "pure-input"), "script_adaptation_output_roots": {"seedance": str(tmp_path / "pure-output")}}
    monkeypatch.setattr(web, "load_local_agent_config", lambda: dict(pure))
    return web.route_config("hybrid")


def test_hybrid_route_uses_latest_models_and_keeps_source_subfolders(monkeypatch, tmp_path: Path) -> None:
    config = hybrid_test_config(monkeypatch, tmp_path)
    root = web.script_library_root(config)
    source = root / "混剪-CTA" / "P1" / "creator-123" / "复刻-P1-US-demo-123.md"
    source.parent.mkdir(parents=True)
    source.write_text("### 镜头 1 (00:00.000 - 00:05.000)\n* **[主体]**：[产品]", encoding="utf-8")

    assert set(config["script_adaptation_output_roots"]) == {"veo", "omni", "seedance", "minimax", "grok"}
    classification = web.hybrid_script_classification(source, config)
    assert classification["relative_dir"] == "混剪-CTA/P1/creator-123"
    for model in web.ADAPTATION_TARGET_PROFILES:
        scoped = {**config, "script_adaptation_target_model": model, "script_adaptation_output_relative_dir": classification["relative_dir"]}
        monkeypatch.setattr(web.workflow, "ensure_project_dirs", lambda _config: None)
        assert web.workflow.output_dir_for_stage("adapt", scoped, source) == Path(config["script_adaptation_output_roots"][model]) / "混剪-CTA/P1/creator-123"


def test_hybrid_scan_recognizes_old_output_and_retirement(monkeypatch, tmp_path: Path) -> None:
    config = hybrid_test_config(monkeypatch, tmp_path)
    root = web.script_library_root(config)
    source = root / "混剪-钩子" / "P1" / "creator-123" / "复刻-P1-US-demo-123.md"
    source.parent.mkdir(parents=True)
    source.write_text("### 镜头 1 (00:00.000 - 00:05.000)\n* **[主体]**：[产品]", encoding="utf-8")
    output = Path(config["script_adaptation_output_roots"]["seedance"]) / "混剪-钩子/P1/creator-123" / f"seedance-{source.name}"
    output.parent.mkdir(parents=True)
    output.write_text(seedance_markdown(5), encoding="utf-8")

    scanned = web.list_product_scripts("seedance", "hybrid", "混剪-钩子")
    assert scanned["adapted_count"] == 1
    assert scanned["products"][0]["name"] == "混剪-钩子 / P1"
    assert scanned["products"][0]["scripts"][0]["adapted_output_path"] == str(output)
    output.unlink()
    retire_adaptation_model(root, source, "seedance", "已删除归档")
    scanned = web.list_product_scripts("seedance", "hybrid", "混剪-钩子")
    assert scanned["retired_count"] == 1
    assert scanned["unused_count"] == 0
    assert web.list_product_scripts("seedance", "hybrid", "混剪-CTA")["total_count"] == 0


def test_hybrid_task_binds_material_type_and_rejects_wrong_line(monkeypatch, tmp_path: Path) -> None:
    config = hybrid_test_config(monkeypatch, tmp_path)
    source = web.script_library_root(config) / "混剪-CTA/P1/creator-123/demo.md"
    source.parent.mkdir(parents=True)
    source.write_text("脚本", encoding="utf-8")
    job = web.AgentWebJob()
    selected = job.selected_scripts({"content_line": "hybrid", "script_paths": [str(source)]})
    assert selected[0]["material_type"] == "混剪-CTA"
    with pytest.raises(ValueError, match="当前混剪类型"):
        job.selected_scripts({"content_line": "hybrid", "material_type": "混剪-钩子", "script_paths": [str(source)]})
    with pytest.raises(ValueError, match="当前纯 AI"):
        job.selected_scripts({"content_line": "pure_ai", "script_paths": [str(source)]})
    with pytest.raises(ValueError, match="当前内容线路"):
        web.route_local_path(str(source), "pure_ai", "all")
    assert web.JOBS["pure_ai"] is not web.JOBS["hybrid"]


def test_route_indexes_do_not_reuse_other_line_or_type() -> None:
    keys = {web.catalog_key("scripts", "omni", line, kind) for line, kind in (("pure_ai", "all"), ("hybrid", "all"), ("hybrid", "混剪-钩子"), ("hybrid", "混剪-CTA"))}
    assert len(keys) == 4


def test_text_submission_cannot_use_source_from_other_line(monkeypatch, tmp_path: Path) -> None:
    config = hybrid_test_config(monkeypatch, tmp_path)
    source = web.script_library_root(config) / "混剪-CTA/P1/creator-123/demo.md"
    source.parent.mkdir(parents=True)
    source.write_text("脚本", encoding="utf-8")
    payload = {"content_line": "pure_ai", "script_filename": source.name, "script_text": "从混剪复制的文本", "script_source_path": str(source)}
    with pytest.raises(ValueError, match="当前纯 AI"):
        web.AgentWebJob().selected_scripts(payload)
    pure_source = Path(web.load_local_agent_config()["script_adaptation_input_dir"]) / "P1/demo.md"
    selected = web.AgentWebJob().selected_scripts({**payload, "script_source_path": str(pure_source)})
    assert selected[0]["source_path"] == str(pure_source)


def test_runtime_file_access_is_scoped_to_line_and_unassigned_root_files_are_denied(monkeypatch, tmp_path: Path) -> None:
    hybrid_test_config(monkeypatch, tmp_path)
    monkeypatch.setattr(web, "ROOT", tmp_path)
    monkeypatch.setattr(web, "product_project_root", lambda config: tmp_path / "projects" / config["content_line"])
    hybrid_runtime = tmp_path / "projects/hybrid/runtime_state/input.md"
    pure_runtime = tmp_path / "projects/pure_ai/runtime_state/input.md"
    for path in (hybrid_runtime, pure_runtime):
        path.parent.mkdir(parents=True)
        path.write_text("任务内容", encoding="utf-8")
    assert web.route_local_path(str(hybrid_runtime), "hybrid", "all") == hybrid_runtime
    assert web.route_local_path(str(pure_runtime), "pure_ai", "all") == pure_runtime
    with pytest.raises(ValueError, match="当前内容线路"):
        web.route_local_path(str(hybrid_runtime), "pure_ai", "all")
    with pytest.raises(ValueError, match="当前内容线路"):
        web.route_local_path(str(pure_runtime), "hybrid", "all")
    with pytest.raises(ValueError, match="允许访问"):
        web.route_local_path(str(tmp_path / "projects/unassigned/runtime.md"), "pure_ai", "all")
    with pytest.raises(ValueError, match="允许访问"):
        web.route_local_path(str(tmp_path / "other_config.json"), "hybrid", "all")


def test_shared_prompt_remains_accessible_in_both_lines(monkeypatch, tmp_path: Path) -> None:
    hybrid_test_config(monkeypatch, tmp_path)
    settings = web.read_json_object(web.AGENT_SETTINGS_PATH)
    prompt = web.target_prompt_path(settings, "omni").resolve()
    assert web.route_local_path(str(prompt), "pure_ai", "all") == prompt
    assert web.route_local_path(str(prompt), "hybrid", "混剪-CTA") == prompt
    with pytest.raises(ValueError, match="允许访问"):
        web.route_local_path(str(web.AGENT_CONFIG_DIR / "agent_secrets.local.json"), "pure_ai", "all")


def test_running_hybrid_task_keeps_captured_output_root(monkeypatch, tmp_path: Path) -> None:
    config = hybrid_test_config(monkeypatch, tmp_path)
    source = web.script_library_root(config) / "混剪-CTA/P1/creator-123/复刻-P1-US-demo-123.md"
    source.parent.mkdir(parents=True)
    source.write_text("### 镜头 1 (00:00.000 - 00:05.000)\n* **[主体]**：[产品]", encoding="utf-8")
    captured = {}
    monkeypatch.setattr(web.threading, "Thread", lambda **kwargs: captured.update(kwargs) or SimpleNamespace(start=lambda: None))
    monkeypatch.setattr(web, "ensure_thread_log_router", lambda: None)
    monkeypatch.setattr(web, "ensure_project_dirs", lambda _config: None)
    monkeypatch.setattr(web.workflow, "ensure_project_dirs", lambda _config: None)
    monkeypatch.setattr(web, "product_project_root", lambda _config: tmp_path / "runtime")
    job = web.AgentWebJob()
    job.start({"content_line": "hybrid", "script_paths": [str(source)], "script_adaptation_target_model": "seedance"})
    payload, _batch_id, indexed = captured["args"]
    monkeypatch.setenv("HYBRID_SCRIPT_ADAPTATION_OUTPUT_ROOT", str(tmp_path / "changed-output"))

    def generate(scoped):
        output_dir = web.workflow.output_dir_for_stage("adapt", scoped)
        output_dir.mkdir(parents=True, exist_ok=True)
        (output_dir / f"{scoped['script_adaptation_output_stem']}.md").write_text(seedance_markdown(5), encoding="utf-8")

    monkeypatch.setattr(web.workflow, "run_adapt", generate)
    script = indexed[0][1]
    _input, outputs = job.run_single_adaptation_attempt(web.ScriptAdaptationAgent(), payload, script, 1, 1, 1)
    expected_root = Path(config["script_adaptation_output_roots"]["seedance"]) / "混剪-CTA/P1/creator-123"
    assert any(Path(item["path"]).parent == expected_root for item in outputs)
    assert not (tmp_path / "changed-output").exists()
