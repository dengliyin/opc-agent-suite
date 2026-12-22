import importlib.util
from pathlib import Path

from opc_shared.adaptation_retirement import retire_adaptation_model


MODULE_PATH = (
    Path(__file__).parents[1]
    / "software/Script-Adaptation-app/opc_engine/features/script_adaptation/script_adaptation_agent_web.py"
)
SPEC = importlib.util.spec_from_file_location("script_adaptation_agent_web", MODULE_PATH)
assert SPEC and SPEC.loader
web = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(web)


def seedance_markdown(*durations: int) -> str:
    blocks = []
    for index, duration in enumerate(durations, start=1):
        end = f"00:{duration:02d}.000"
        blocks.append(
            f"""---

# Segment {index}：00:00.000–{end}

## A. 人物造型参考板提示词

角色ID：无

生成方式：无人物场景

参考来源：无

本段无需要保持一致的人物或特殊主体，不分配 character。

## B. 故事板图片提示词

生成一张竖版 9:16 的逐镜头分镜故事板执行单。

### 01｜产品展示

**画面内容：**
[产品]位于生活化场景中。

**动作/景别：**
中景固定镜头，[产品]保持稳定。

**构图：**
[产品]居中，背景简洁。

**拍摄方式：**
真实手机固定机位拍摄。

**声音：**
自然室内环境声。

**台词：**
无口播。

**时间：**
00:00.000–{end}｜{duration:.1f}秒
"""
        )
    return "#\n## 每段生成提示词\n\n" + "\n\n".join(blocks)


def test_seedance_profile_uses_fixed_fifteen_seconds() -> None:
    assert web.normalize_target_model("seedance") == "seedance"
    assert web.segment_seconds_for_target("seedance", 9) == 15
    assert web.ADAPTATION_TARGET_PROFILES["seedance"]["label"] == "Seedance"


def test_seedance_validation_accepts_29_seconds_as_15_plus_14() -> None:
    source = """### 镜头 1 (00:00.000 - 00:29.000)
* **[主体]**：[产品]
"""

    result = web.seedance_output_validation_text(seedance_markdown(15, 14), source)

    assert result == {"valid": True, "state": "done", "message": "已适配"}


def test_seedance_validation_rejects_noncanonical_29_second_split() -> None:
    source = """### 镜头 1 (00:00.000 - 00:29.000)
* **[主体]**：[产品]
"""

    result = web.seedance_output_validation_text(seedance_markdown(14, 15), source)

    assert result["valid"] is False
    assert "Segment 1 应为 15.0s" in result["message"]
    assert "Segment 2 应为 14.0s" in result["message"]


def test_seedance_prompt_injects_exact_29_second_split() -> None:
    source = """### 镜头 1 (00:00.000 - 00:29.000)
* **[主体]**：[产品]
"""
    config = {
        "script_adaptation_prompt": "Seedance 模板",
        "script_adaptation_target_language": "英语",
    }

    prompt = web.workflow.build_adaptation_prompt(config, source, "seedance", 15, "")

    assert "必须输出 2 个 Segment" in prompt
    assert "Segment 1：00:00.000–00:15.000" in prompt
    assert "Segment 2：00:00.000–00:14.000" in prompt


def test_minimax_profile_and_validation_match_seedance_rules() -> None:
    source = """### 镜头 1 (00:00.000 - 00:29.000)
* **[主体]**：[产品]
"""

    assert web.normalize_target_model("minimax") == "minimax"
    assert web.segment_seconds_for_target("minimax", 9) == 15
    assert web.ADAPTATION_TARGET_PROFILES["minimax"]["label"] == "Minimax"
    assert web.seedance_output_validation_text(seedance_markdown(15, 14), source, "Minimax") == {
        "valid": True,
        "state": "done",
        "message": "已适配",
    }


def test_minimax_prompt_injects_exact_29_second_split() -> None:
    source = """### 镜头 1 (00:00.000 - 00:29.000)
* **[主体]**：[产品]
"""
    config = {
        "script_adaptation_prompt": "Minimax 模板",
        "script_adaptation_target_language": "英语",
    }

    prompt = web.workflow.build_adaptation_prompt(config, source, "minimax", 15, "")

    assert "Minimax 分段硬性要求" in prompt
    assert "必须输出 2 个 Segment" in prompt
    assert "Segment 1：00:00.000–00:15.000" in prompt
    assert "Segment 2：00:00.000–00:14.000" in prompt


def test_omni_validation_accepts_level_one_simple_structure_heading() -> None:
    markdown = """# 每段生成提示词

# Segment 1：00:00.000 - 00:10.000
## A. 人物造型参考板提示词
本段无人物，不需要生成人物造型参考板。

## B. 故事板图片提示词
生成一张单一全屏故事板。

下面是我的完整脚本：
### 镜头 1 (00:00.000 - 00:10.000)
* **[做什么动作]**：[产品]保持静止。
* **[音频文案]**：无口播
"""

    result = web.omni_output_validation_text(markdown)

    assert result == {"valid": True, "state": "done", "message": "已适配"}


def test_omni_validation_uses_segment_structure_when_model_renames_heading() -> None:
    markdown = """# 商业带货短视频 AI 生成流程规划

## Omni 主结构

# Segment 1：00:00.000 - 00:10.000
## A. 人物造型参考板提示词
本段无人物，不需要生成人物造型参考板。

## B. 故事板图片提示词
生成一张单一全屏故事板。

下面是本段镜头脚本（已过滤字段）：
### 镜头 1 (00:00.000 - 00:10.000)
* **[做什么动作]**：[产品]保持静止。
* **[音频文案]**：无口播
"""

    result = web.omni_output_validation_text(markdown)

    assert result == {"valid": True, "state": "done", "message": "已适配"}


def test_omni_validation_rejects_merged_source_shots() -> None:
    source = """### 镜头 1 (00:00.000 - 00:04.000)
* **[主体]**：人物
### 镜头 2 (00:04.000 - 00:10.000)
* **[主体]**：[产品]
"""
    markdown = """# 每段生成提示词

# Segment 1：00:00.000 - 00:10.000
## A. 人物造型参考板提示词
本段无人物，不需要生成人物造型参考板。

## B. 故事板图片提示词
生成一张单一全屏故事板。

下面是本段镜头脚本（已过滤字段）：
### 镜头 1 (00:00.000 - 00:10.000)
* **[做什么动作]**：[产品]保持静止。
* **[音频文案]**：无口播
"""

    result = web.omni_output_validation_text(markdown, source)

    assert result["valid"] is False
    assert "源镜头覆盖质检失败" in result["message"]
    assert "疑似遗漏或合并镜头" in result["message"]


def test_omni_validation_accepts_one_source_shot_split_across_segments() -> None:
    source = """### 镜头 1 (00:00.000 - 00:12.000)
* **[主体]**：[产品]
"""
    markdown = """# 每段生成提示词

# Segment 1：00:00.000 - 00:10.000
## A. 人物造型参考板提示词
本段无人物，不需要生成人物造型参考板。

## B. 故事板图片提示词
生成第一段故事板。

下面是本段镜头脚本（已过滤字段）：
### 镜头 1 (00:00.000 - 00:10.000)
* **[做什么动作]**：[产品]保持静止。
* **[音频文案]**：无口播

# Segment 2：00:00.000 - 00:02.000
## A. 人物造型参考板提示词
本段无人物，不需要生成人物造型参考板。

## B. 故事板图片提示词
生成第二段故事板。

下面是本段镜头脚本（已过滤字段）：
### 镜头 1 (00:00.000 - 00:02.000)
* **[做什么动作]**：[产品]保持静止。
* **[音频文案]**：无口播
"""

    result = web.omni_output_validation_text(markdown, source)

    assert result == {"valid": True, "state": "done", "message": "已适配"}


def test_normalize_segmented_markdown_inserts_canonical_heading_once() -> None:
    markdown = """# 生成流程规划

## Omni 主结构

# Segment 1：00:00.000 - 00:10.000
内容
"""

    normalized = web.normalize_segmented_markdown(markdown)

    assert normalized.count("## 每段生成提示词") == 1
    assert normalized.index("## 每段生成提示词") < normalized.index("# Segment 1")
    assert web.normalize_segmented_markdown(normalized) == normalized


def test_omni_prompt_keeps_full_character_appearance_out_of_embedded_shot_subjects() -> None:
    prompt_path = (
        MODULE_PATH.parent
        / "agent_config"
        / "omni_script_adaptation_prompt.md"
    )
    prompt = prompt_path.read_text(encoding="utf-8")

    assert "A 区人物造型参考板是人物固定外观的唯一文字来源" in prompt
    assert "B 区逐镜头脚本不得重复或重新设计上述固定外观" in prompt
    assert "源脚本含完整人物描述时，在这里改写为角色 ID，不得原样粘贴" in prompt
    assert "半写实 2.5D 数字人物概念设定图" in prompt
    assert "不得呈现为相机拍摄的真人照片" in prompt
    assert "真实手机实拍感" not in prompt


def test_status_record_uses_preloaded_log_without_reading_directory(monkeypatch, tmp_path: Path) -> None:
    output_path = tmp_path / "P1" / "adapted.md"
    preloaded = {
        "files": {
            "adapted.md": {
                "status": "completed",
                "source_filename": "source.md",
            }
        }
    }

    def unexpected_read(_output_dir: Path):
        raise AssertionError("preloaded status log should be reused")

    monkeypatch.setattr(web, "read_adaptation_status_log", unexpected_read)

    record = web.adaptation_status_record_for_script(
        output_path,
        "source.md",
        "/scripts/source.md",
        status_log=preloaded,
    )

    assert record["status"] == "completed"


def test_runtime_input_path_is_short_and_does_not_change_output_name(monkeypatch, tmp_path: Path) -> None:
    long_filename = (
        "裂变-EX01-示例无人机-IE-example_creator二创-"
        "1000000000000000005_019.md"
    )
    script = {
        "filename": long_filename,
        "source_path": f"F:/Obsidian Vault/wiki/视频/纯AI视频/03产品脚本/{long_filename}",
        "adaptation_batch_key": "20260809-204823-EX01-示例无人机-mixedsource-omni-001",
    }
    monkeypatch.setattr(web, "product_project_root", lambda _config: tmp_path)

    runtime_path = web.adaptation_runtime_input_path({}, script, "omni")

    assert runtime_path.name == "input.md"
    assert runtime_path.parent.parent.name == "adaptation_jobs"
    assert len(runtime_path.parent.name) == 16
    assert web.adaptation_output_stem({}, long_filename, "omni") == f"omni-{Path(long_filename).stem}"


def test_runtime_id_is_stable_and_separates_parallel_tasks() -> None:
    base_script = {
        "filename": "裂变-product-IE-author-1000000000000000005_019.md",
        "source_path": "F:/scripts/裂变-product-IE-author-1000000000000000005_019.md",
        "adaptation_batch_key": "batch-001",
    }

    first = web.adaptation_runtime_id(base_script, "omni")
    retry = web.adaptation_runtime_id(dict(base_script), "omni")
    other_model = web.adaptation_runtime_id(base_script, "veo")
    other_batch = web.adaptation_runtime_id({**base_script, "adaptation_batch_key": "batch-002"}, "omni")

    assert first == retry
    assert first != other_model
    assert first != other_batch


def test_cached_catalog_does_not_scan_until_refresh(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("OPC_SCAN_INDEX_ROOT", str(tmp_path))
    monkeypatch.setattr(web, "script_library_root", lambda _config: tmp_path / "scripts")
    monkeypatch.setattr(web, "load_local_agent_config", lambda: {})
    calls = []
    monkeypatch.setattr(web, "list_product_scripts", lambda *_route: calls.append("scan") or {"products": []})

    cached = web.cached_product_scripts("omni")
    refreshed = web.cached_product_scripts("omni", refresh=True)

    assert cached["scan_index"]["ready"] is False
    assert refreshed["scan_index"]["ready"] is True
    assert calls == ["scan"]


def test_switching_target_model_triggers_incremental_scan() -> None:
    handler_start = web.HTML.index("function setupTargetModelControls()")
    handler_end = web.HTML.index("function renderChecks", handler_start)
    handler = web.HTML[handler_start:handler_end]

    assert "refreshScripts(true).catch" in handler


def test_retired_model_is_not_counted_as_unadapted(tmp_path: Path) -> None:
    root = tmp_path / "03产品脚本"
    source = root / "P1" / "demo.md"
    source.parent.mkdir(parents=True)
    source.write_text("原始产品脚本", encoding="utf-8")
    retire_adaptation_model(root, source, "omni", "9995 删除归档")

    config = {
        "script_adaptation_target_model": "omni",
        "script_adaptation_output_root": str(tmp_path / "04适配脚本" / "omni"),
    }
    config["_adaptation_retirements"] = web.load_adaptation_retirements(root)
    script = web.indexed_script_file_payload(source, root, config)
    product = web.product_payload_from_records("P1", source.parent, [script])

    assert script["adapted"] is False
    assert script["retired"] is True
    assert script["adaptation_state"] == "retired"
    assert script["temperature"] == "cold"
    assert product["retired_count"] == 1
    assert product["unused_count"] == 0


def test_cached_adapted_script_is_overlaid_as_retired(tmp_path: Path) -> None:
    root = tmp_path / "03产品脚本"
    source = root / "P1" / "demo.md"
    source.parent.mkdir(parents=True)
    source.write_text("原始产品脚本", encoding="utf-8")
    retire_adaptation_model(root, source, "omni", "9995 删除归档")
    script = {
        "name": "demo.md",
        "path": source.as_posix(),
        "adapted": True,
        "adapted_output_path": "/old/04适配脚本/omni/P1/omni-demo.md",
    }
    payload = {
        "products": [
            {
                "name": "P1",
                "scripts": [dict(script)],
                "batches": [{"scripts": [dict(script)]}],
            }
        ]
    }

    result = web.overlay_retired_scripts(payload, root, "omni")

    assert result["adapted_count"] == 0
    assert result["retired_count"] == 1
    assert result["unused_count"] == 0
    assert result["products"][0]["scripts"][0]["adaptation_state"] == "retired"
    assert result["products"][0]["scripts"][0]["adapted_output_path"] == ""


def test_incremental_scan_reuses_unchanged_adapted_script(monkeypatch, tmp_path: Path) -> None:
    root = tmp_path / "scripts"
    product = root / "P1"
    product.mkdir(parents=True)
    cold = product / "cold.md"
    hot = product / "hot.md"
    cold.write_text("cold", encoding="utf-8")
    hot.write_text("hot", encoding="utf-8")
    previous_cold = {
        "name": cold.name,
        "path": cold.as_posix(),
        "product": "P1",
        "adapted": True,
        "adaptation_state": "done",
        "scan_key": cold.as_posix(),
        "scan_signature": "cold.md:signature",
        "temperature": "cold",
    }
    previous_hot = {
        "name": hot.name,
        "path": hot.as_posix(),
        "product": "P1",
        "adapted": False,
        "adaptation_state": "todo",
        "scan_key": hot.as_posix(),
        "scan_signature": "hot.md:signature",
        "temperature": "hot",
    }
    built = []
    monkeypatch.setattr(web, "load_local_agent_config", lambda: {})
    monkeypatch.setattr(web, "script_library_root", lambda _config: root)
    monkeypatch.setattr(web, "script_scan_signature", lambda path, _config, _root=None: f"{path.name}:signature")
    monkeypatch.setattr(
        web,
        "load_snapshot",
        lambda *_args: {
            "payload": {
                "scan_state": {"schema_version": 2},
                "products": [{"scripts": [previous_cold, previous_hot]}],
            }
        },
    )
    monkeypatch.setattr(
        web,
        "indexed_script_file_payload",
        lambda path, *_args: built.append(path.name)
        or {
            "name": path.name,
            "path": path.as_posix(),
            "product": "P1",
            "adapted": path.name == "hot.md",
            "adaptation_state": "done",
            "batch_id": "b1",
        },
    )

    payload = web.list_product_scripts_incremental("omni")

    assert built == ["hot.md"]
    assert payload["scan_state"]["cold_reused"] == 1
    assert payload["scan_state"]["scanned"] == 1
    assert payload["adapted_count"] == 2


def test_adaptation_batches_allow_any_total_and_cap_each_batch_at_three() -> None:
    batches = web.split_adaptation_batches(list(range(8)))

    assert [len(batch) for batch in batches] == [3, 3, 2]
    assert web.next_retry_batch_size(3) == 2
    assert web.next_retry_batch_size(2) == 1
    assert web.next_retry_batch_size(1) == 1


def test_openai_adaptation_payload_disables_thinking() -> None:
    payload = web.workflow.build_openai_text_payload("prompt", "deepseek-v4-pro", 32768, "disabled")

    assert payload["thinking"] == {"type": "disabled"}
    assert payload["max_tokens"] == 32768


def test_run_text_model_caps_adaptation_output_at_32k(monkeypatch) -> None:
    captured = {}
    monkeypatch.setattr(web.workflow, "get_api_key", lambda _config: "secret")

    def fake_post(_url, _headers, payload, _timeout):
        captured.update(payload)
        return 200, {"choices": [{"message": {"content": "ok"}}]}

    monkeypatch.setattr(web.workflow, "post_json", fake_post)
    text, _raw, _style = web.workflow.run_text_model(
        "prompt",
        {
            "modelmesh_base_url": "https://api.deepseek.com",
            "script_adaptation_text_model": "deepseek-v4-pro",
            "video_analysis_max_output_tokens": 98304,
        },
        "测试",
    )

    assert text == "ok"
    assert captured["max_tokens"] == 32768
    assert captured["thinking"] == {"type": "disabled"}


def test_prompt_injects_only_current_language_and_compact_product_facts() -> None:
    prompt = web.workflow.build_adaptation_prompt(
        {
            "script_adaptation_prompt": "OMNI ONLY",
            "script_adaptation_target_language": "法语",
            "product_profile": {
                "product_name": "Demo",
                "top_selling_points": "事实A",
                "_说明": "不应发送",
            },
        },
        "# 镜头 1 (00:00.000 - 00:05.000)\n[音频文案] Bonjour",
        "omni",
        10,
        "",
    )

    assert "本次仅使用 法语" in prompt
    assert "事实A" in prompt
    assert "不应发送" not in prompt
    assert "孟加拉语" not in prompt
    assert "马来语" not in prompt


def test_existing_valid_output_reuses_matching_fingerprint(tmp_path: Path) -> None:
    source = tmp_path / "source.md"
    output = tmp_path / "output.md"
    source.write_text("source", encoding="utf-8")
    output.write_text("adapted", encoding="utf-8")

    assert web.reusable_adaptation_output(
        output,
        {"valid": True},
        {"status": "completed", "request_fingerprint": "same"},
        "same",
        source.as_posix(),
    )
    assert not web.reusable_adaptation_output(
        output,
        {"valid": True},
        {"status": "completed", "request_fingerprint": "old"},
        "new",
        source.as_posix(),
    )


def test_local_repair_applies_only_exact_replacements() -> None:
    updated = web.apply_repair_replacements(
        "Segment 1\n错误动作\nSegment 2\n保持内容",
        [{"old": "错误动作", "new": "正确动作"}],
    )

    assert updated == "Segment 1\n正确动作\nSegment 2\n保持内容"


def test_repair_request_uses_local_excerpt_and_writes_patch(monkeypatch, tmp_path: Path) -> None:
    path = tmp_path / "adapted.md"
    path.write_text("开头\n" + ("稳定内容\n" * 2000) + "错误动作\n", encoding="utf-8")
    captured = {}

    def fake_model(prompt, _config, _label):
        captured["prompt"] = prompt
        return '{"replacements":[{"old":"错误动作","new":"正确动作"}]}', {}, "openai"

    monkeypatch.setattr(web.workflow, "run_text_model", fake_model)
    web.repair_adaptation_output(path, {}, "错误动作不符合要求")

    assert len(captured["prompt"]) < len("开头\n" + ("稳定内容\n" * 2000) + "错误动作\n")
    assert path.read_text(encoding="utf-8").endswith("正确动作\n")


def test_omni_source_structure_accepts_heading_suffix_and_single_digit_seconds() -> None:
    source = """### 镜头 1 (00:00.000 - 00:04.000) · 融合镜头
* **[主体]** 人物
### 镜头 6 (00:04.000 - 00:8.200)
* **[主体]** [产品]
### 镜头 8 (00:8.200 - 00:10.000)
* **[主体]** 人物
"""

    assert web.workflow.omni_source_structure_issues(source) == []
    assert web.workflow.omni_source_duration_seconds(source) == 10.0


def test_omni_source_structure_rejects_missing_shot_headings() -> None:
    source = """### 镜头 2 (00:04.000 - 00:05.100)
* **[主体]** 人物
* **[主体]** 人物
### 镜头 3 (00:05.100 - 00:06.500)
* **[主体]** [产品]
* **[主体]** 骑手
* **[主体]** 人物
"""

    issues = web.workflow.omni_source_structure_issues(source)

    assert any("镜头标题 2 个，[主体] 区块 5 个" in issue for issue in issues)
    assert any("第一个镜头必须从 00:00.000 开始" in issue for issue in issues)


def test_segment_count_error_requires_full_retry() -> None:
    assert web.requires_full_adaptation_retry("输出质检未通过：Omni 分段数量过多：当前 2 段")
    assert web.requires_full_adaptation_retry("源镜头覆盖质检失败：疑似遗漏或合并镜头")
    assert not web.requires_full_adaptation_retry("Segment 1 缺少 ## B. 故事板图片提示词")


def test_source_structure_error_is_non_retryable_for_one_task_only() -> None:
    message = "上游脚本结构损坏：镜头标题缺失"

    assert web.is_non_retryable_source_error(message)
    assert not web.is_non_retryable_model_error(message)
