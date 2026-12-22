import json

import pytest

from test_script_adaptation_web import web
from opc_shared.script_provenance import adaptation_freshness, adaptation_provenance_path, content_fingerprint


@pytest.mark.parametrize("target_model", ["veo", "omni", "grok", "seedance", "minimax"])
def test_workflow_records_source_captured_before_model_call(monkeypatch, tmp_path, target_model):
    workflow = web.workflow
    source = tmp_path / "source.md"
    original = "### 镜头 1 (00:00.000 - 00:05.000)\n初版脚本"
    source.write_text(original, encoding="utf-8")
    config = {
        "script_adaptation_input_path": str(source),
        "script_adaptation_target_model": target_model,
        "script_adaptation_output_stem": "adapted",
    }
    monkeypatch.setattr(workflow, "output_dir_for_stage", lambda *args: tmp_path / "outputs")
    monkeypatch.setattr(workflow, "get_script_adaptation_prompt", lambda _config: "适配规则")
    monkeypatch.setattr(workflow, "require_omni_source_structure", lambda _text: None)
    monkeypatch.setattr(workflow, "build_adaptation_prompt", lambda config, text, *args: text)

    def generate(prompt, _config, _label):
        assert prompt == original
        source.write_text(original + "\n生成期间更新了脚本", encoding="utf-8")
        return "# Segment 1: 00:00.000 - 00:05.000\n适配指令", {}, "test"

    monkeypatch.setattr(workflow, "run_text_model", generate)

    workflow.run_adapt(config)

    output = tmp_path / "outputs/adapted.md"
    provenance = json.loads(adaptation_provenance_path(output).read_text(encoding="utf-8"))
    assert provenance["source_path"] == str(source)
    assert provenance["source_sha256"] == content_fingerprint(original)
    assert adaptation_freshness(output)["state"] == "stale"


def test_workflow_records_original_source_while_reading_runtime_snapshot(monkeypatch, tmp_path):
    workflow = web.workflow
    source = tmp_path / "original.md"
    source.write_text("调用期间已经变成新版", encoding="utf-8")
    runtime = tmp_path / "input.md"
    runtime.write_text("已捕获的旧版脚本", encoding="utf-8")
    config = {
        "script_adaptation_input_path": str(runtime),
        "script_adaptation_source_path": str(source),
        "script_adaptation_target_model": "veo",
        "script_adaptation_output_stem": "adapted",
    }
    monkeypatch.setattr(workflow, "output_dir_for_stage", lambda *args: tmp_path / "outputs")
    monkeypatch.setattr(workflow, "get_script_adaptation_prompt", lambda _config: "适配规则")
    monkeypatch.setattr(workflow, "build_adaptation_prompt", lambda config, text, *args: text)
    monkeypatch.setattr(workflow, "run_text_model", lambda *_args: ("适配稿", {}, "test"))

    workflow.run_adapt(config)

    output = tmp_path / "outputs/adapted.md"
    provenance = json.loads(adaptation_provenance_path(output).read_text(encoding="utf-8"))
    assert provenance["source_path"] == str(source)
    assert provenance["source_sha256"] == content_fingerprint("已捕获的旧版脚本")
    assert adaptation_freshness(output)["state"] == "stale"
