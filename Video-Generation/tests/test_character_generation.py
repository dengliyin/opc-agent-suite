import json
from dataclasses import replace
from pathlib import Path

import pytest
from PIL import Image

from agent.character_boards import character_board_current, character_board_meta_path, character_portrait_path, character_portrait_signature, character_role_records
from agent.files import ScriptFile, character_image_path
from agent.markdown_parser import parse_segments
from agent.tasks import JobManager
from test_seedance_agent import settings_for


def markdown(a: str, index: int = 1) -> str:
    return f"""# Segment {index}：00:00.000–00:10.000
## A. 人物造型参考板提示词
{a}
## B. 故事板图片提示词
### 01｜普通镜头
**画面内容：** 按角色执行。
**时间：** 00:00.000–00:10.000
"""


FOUR_ROLES = """角色ID：character_01, character_02, character_03, character_04
生成方式：首次生成
参考来源：无
character_01：男性顾客，花白短发，黑色围布。
character_02：成年理发师，蓝色上衣，戴手套。
character_03：成年女性，青绿色浴袍，卷发。
character_04：成年女助手，黑色口罩，棕色长发。
"""


class FakeImages:
    def __init__(self, fail_at: int = 0):
        self.calls = []
        self.fail_at = fail_at

    def generate_with_references(self, prompt, references, output, progress=None):
        self.calls.append((prompt, list(references)))
        if len(self.calls) == self.fail_at:
            raise RuntimeError("upstream failed")
        Image.new("RGB", (180, 320), (len(self.calls) * 40, 30, 80)).save(output)


def setup(tmp_path: Path, source: str, workflow: str = "seedance"):
    settings = replace(settings_for(tmp_path), workflow=workflow, provider=workflow)
    path = settings.script_root / "product" / "script.md"
    path.parent.mkdir(parents=True)
    path.write_text(source, encoding="utf-8")
    product = tmp_path / "product.png"
    Image.new("RGB", (180, 320), "white").save(product)
    script = ScriptFile("product", path.parent, path, product, parse_segments(source), (product,))
    manager = JobManager(settings)
    manager.get = lambda _job_id: {"source_reference_segments": {}}
    manager._log = lambda *_args: None
    manager._validate_generated_image_or_retry = lambda _job_id, generate, *_args: generate()
    return settings, manager, script


def process(settings, manager, script, images, index=0, overwrite=False):
    return manager._process_character("job", images, script, script.segments[index], overwrite, "otu", settings)


@pytest.mark.parametrize("workflow", ["seedance", "minimax"])
def test_four_roles_generate_four_isolated_portraits_and_one_labeled_board(tmp_path: Path, workflow: str):
    settings, manager, script = setup(tmp_path, markdown(FOUR_ROLES), workflow)
    images = FakeImages()
    process(settings, manager, script, images)
    board = character_image_path(script.md_path, 1, settings.artifact_prefix)

    assert len(images.calls) == 4
    assert character_board_current(board, script.segments[0])
    assert [item["id"] for item in character_role_records(board)] == [f"character_{index:02d}" for index in range(1, 5)]
    assert "青绿色浴袍" not in images.calls[0][0]
    assert "花白短发" not in images.calls[2][0]
    with Image.open(board) as image:
        assert image.size == (180, 320)
        assert image.getpixel((4, 4)) == (34, 34, 34)
        assert image.getpixel((94, 164)) == (34, 34, 34)
    for index in range(1, 5):
        assert character_portrait_path(board, f"character_{index:02d}").is_file()
    process(settings, manager, script, images)
    assert len(images.calls) == 4


def test_failed_batch_resumes_only_missing_roles_and_preserves_old_board(tmp_path: Path):
    settings, manager, script = setup(tmp_path, markdown(FOUR_ROLES))
    board = character_image_path(script.md_path, 1)
    Image.new("RGB", (180, 320), "green").save(board)
    previous = board.read_bytes()
    images = FakeImages(fail_at=3)
    with pytest.raises(RuntimeError, match="upstream failed"):
        process(settings, manager, script, images)
    assert board.read_bytes() == previous
    assert not character_board_current(board, script.segments[0])
    images.fail_at = 0
    process(settings, manager, script, images)
    assert len(images.calls) == 5  # two successful roles + failure + two missing roles
    assert character_board_current(board, script.segments[0])


def test_reuse_copies_only_matching_role_ids_without_paid_calls(tmp_path: Path):
    reuse = """角色ID：character_03、character_01
生成方式：直接复用
参考来源：Segment 1
本段复用 character_03、character_01 人物图，不需要重新生成。
"""
    settings, manager, script = setup(tmp_path, markdown(FOUR_ROLES) + markdown(reuse, 2))
    images = FakeImages()
    process(settings, manager, script, images)
    process(settings, manager, script, images, 1)
    board1, board2 = [character_image_path(script.md_path, index) for index in (1, 2)]
    assert len(images.calls) == 4
    assert [record["id"] for record in character_role_records(board2)] == ["character_03", "character_01"]
    assert "青绿色浴袍" in character_role_records(board2)[0]["description"]
    assert character_portrait_path(board2, "character_03").read_bytes() == character_portrait_path(board1, "character_03").read_bytes()
    assert character_board_current(board2, script.segments[1])


def test_mixed_old_and_new_roles_does_not_treat_new_id_as_missing_reuse(tmp_path: Path):
    first = "角色ID：character_01\n生成方式：首次生成\ncharacter_01：成年男性，黑色上衣。"
    merged = """角色ID：character_01、character_02
生成方式：新角色合并
参考来源：Segment 1
本段复用 character_01 人物图，并新增以下角色。
character_01：成年男性，黑色上衣。
character_02：成年女性，绿色上衣。
"""
    settings, manager, script = setup(tmp_path, markdown(first) + markdown(merged, 2))
    images = FakeImages()
    process(settings, manager, script, images)
    process(settings, manager, script, images, 1)
    assert len(images.calls) == 2
    assert "character_02" in images.calls[-1][0]
    assert "黑色上衣" not in images.calls[-1][0]


def test_state_update_uses_only_that_characters_identity_reference(tmp_path: Path):
    update = """角色ID：character_03
生成方式：状态更新
参考来源：Segment 1
character_03：成年女性，青绿色浴袍，湿润卷发。
"""
    settings, manager, script = setup(tmp_path, markdown(FOUR_ROLES) + markdown(update, 2))
    images = FakeImages()
    process(settings, manager, script, images)
    process(settings, manager, script, images, 1)
    board = character_image_path(script.md_path, 1)
    assert len(images.calls) == 5
    assert images.calls[-1][1] == [script.reference_image, character_portrait_path(board, "character_03")]
    assert "湿润卷发" in images.calls[-1][0]
    assert "花白短发" not in images.calls[-1][0]


def test_missing_reuse_identity_rejects_before_paid_generation(tmp_path: Path):
    reuse = "角色ID：character_01\n生成方式：直接复用\n参考来源：Segment 1\n本段复用 character_01 人物图。"
    settings, manager, script = setup(tmp_path, markdown(FOUR_ROLES) + markdown(reuse, 2))
    images = FakeImages()
    with pytest.raises(RuntimeError, match="character_01"):
        process(settings, manager, script, images, 1)
    assert not images.calls


def test_changed_source_description_cannot_reuse_stale_identity(tmp_path: Path):
    reuse = "角色ID：character_01\n生成方式：直接复用\n参考来源：Segment 1\n本段复用 character_01 人物图。"
    settings, manager, script = setup(tmp_path, markdown(FOUR_ROLES) + markdown(reuse, 2))
    images = FakeImages()
    process(settings, manager, script, images)
    edited_first = replace(script.segments[0], character_prompt=script.segments[0].character_prompt.replace("花白短发", "黑色短发"))
    script = replace(script, segments=[edited_first, script.segments[1]])
    with pytest.raises(RuntimeError, match="描述已变化"):
        process(settings, manager, script, images, 1)
    assert len(images.calls) == 4


def test_changed_appearance_requires_explicit_state_update(tmp_path: Path):
    update = "角色ID：character_03\n生成方式：新角色合并\n参考来源：Segment 1\ncharacter_03：成年女性，红色浴袍，湿润卷发。"
    settings, manager, script = setup(tmp_path, markdown(FOUR_ROLES) + markdown(update, 2))
    images = FakeImages()
    process(settings, manager, script, images)
    with pytest.raises(RuntimeError, match="状态更新"):
        process(settings, manager, script, images, 1)
    assert len(images.calls) == 4


def test_scene_reference_does_not_invent_character_assets(tmp_path: Path):
    settings, manager, script = setup(tmp_path, markdown("角色ID：无\n生成方式：无人物场景\n空房间环境。"))
    images = FakeImages()
    process(settings, manager, script, images)
    board = character_image_path(script.md_path, 1)
    assert len(images.calls) == 1
    assert character_board_current(board, script.segments[0])
    assert character_role_records(board) == []


def test_old_scene_board_cannot_be_used_for_new_paid_video(tmp_path: Path):
    settings, manager, script = setup(tmp_path, markdown(FOUR_ROLES))
    board = character_image_path(script.md_path, 1)
    Image.new("RGB", (180, 320), "gray").save(board)
    with pytest.raises(RuntimeError, match="功能1"):
        manager._process_direct_video("job", None, script, script.segments[0], False, "seedance", settings)


def enable_style_reference(settings, manager, script, monkeypatch, analyzed):
    source = settings.segment_reference_root / "product" / "1234567890123456789" / "人物参考图.png"
    source.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (180, 320), "red").save(source)
    monkeypatch.setattr("agent.tasks.source_person_reference_path", lambda *_args: source)
    monkeypatch.setattr("agent.tasks.get_realism_style", lambda path, progress=None: analyzed.append(path) or "局部曝光不均、细微感光噪点")
    manager.get = lambda _job_id: {"source_reference_segments": {str(script.md_path.resolve()): [1, 2]}}
    return source


@pytest.mark.parametrize("workflow", ["seedance", "minimax"])
def test_style_reference_is_analyzed_once_for_four_roles_but_never_uploaded(tmp_path, monkeypatch, workflow):
    settings, manager, script = setup(tmp_path, markdown(FOUR_ROLES), workflow)
    analyzed = []
    source = enable_style_reference(settings, manager, script, monkeypatch, analyzed)
    images = FakeImages()
    process(settings, manager, script, images)
    assert analyzed == [source]
    assert len(images.calls) == 4
    for prompt, references in images.calls:
        assert references == [script.reference_image]
        assert "局部曝光不均、细微感光噪点" in prompt
        assert "原片图片未作为生图输入" in prompt
    source.unlink()
    process(settings, manager, script, images)
    assert len(images.calls) == 4
    assert analyzed == [source]  # existing board survives policy and checkbox changes


@pytest.mark.parametrize("workflow", ["seedance", "minimax"])
def test_unchecked_style_never_analyzes_source(tmp_path, monkeypatch, workflow):
    settings, manager, script = setup(tmp_path, markdown(FOUR_ROLES), workflow)
    monkeypatch.setattr("agent.tasks.get_realism_style", lambda *_args, **_kwargs: pytest.fail("must not analyze"))
    images = FakeImages()
    process(settings, manager, script, images)
    assert all(references == [script.reference_image] for _prompt, references in images.calls)


@pytest.mark.parametrize("workflow", ["seedance", "minimax"])
def test_analysis_failure_never_falls_back_to_original_image(tmp_path, monkeypatch, workflow):
    settings, manager, script = setup(tmp_path, markdown(FOUR_ROLES), workflow)
    enable_style_reference(settings, manager, script, monkeypatch, [])
    def fail(*_args, **_kwargs):
        raise RuntimeError("质感分析失败")
    monkeypatch.setattr("agent.tasks.get_realism_style", fail)
    images = FakeImages()
    with pytest.raises(RuntimeError, match="质感分析失败"):
        process(settings, manager, script, images)
    assert not images.calls


@pytest.mark.parametrize("workflow", ["seedance", "minimax"])
def test_direct_reuse_does_not_require_original_or_analysis(tmp_path, monkeypatch, workflow):
    reuse = "角色ID：character_01\n生成方式：直接复用\n参考来源：Segment 1\n本段复用 character_01 人物图。"
    settings, manager, script = setup(tmp_path, markdown(FOUR_ROLES) + markdown(reuse, 2), workflow)
    images = FakeImages()
    process(settings, manager, script, images)
    manager.get = lambda _job_id: {"source_reference_segments": {str(script.md_path.resolve()): [2]}}
    monkeypatch.setattr("agent.tasks.source_person_reference_path", lambda *_args: pytest.fail("must not need source"))
    monkeypatch.setattr("agent.tasks.get_realism_style", lambda *_args, **_kwargs: pytest.fail("must not analyze"))
    process(settings, manager, script, images, 1)
    assert len(images.calls) == 4


@pytest.mark.parametrize("workflow", ["seedance", "minimax"])
def test_state_update_uses_style_text_and_own_identity_only(tmp_path, monkeypatch, workflow):
    update = "角色ID：character_03\n生成方式：状态更新\n参考来源：Segment 1\ncharacter_03：成年女性，青绿色浴袍，湿润卷发。"
    settings, manager, script = setup(tmp_path, markdown(FOUR_ROLES) + markdown(update, 2), workflow)
    images = FakeImages()
    process(settings, manager, script, images)
    analyzed = []
    source = enable_style_reference(settings, manager, script, monkeypatch, analyzed)
    process(settings, manager, script, images, 1)
    prompt, references = images.calls[-1]
    board = character_image_path(script.md_path, 1)
    assert references == [script.reference_image, character_portrait_path(board, "character_03")]
    assert source not in references
    assert "输入图2是此前已生成的同一角色 character_03" in prompt
    assert "输入图3" not in prompt
    assert analyzed == [source]


def test_no_people_style_reference_does_not_upload_source(tmp_path, monkeypatch):
    settings, manager, script = setup(tmp_path, markdown("角色ID：无\n生成方式：无人物场景\n空置房间。"))
    analyzed = []
    source = enable_style_reference(settings, manager, script, monkeypatch, analyzed)
    images = FakeImages()
    process(settings, manager, script, images)
    assert images.calls[0][1] == [script.reference_image]
    assert "不得添加人物、脸、手" in images.calls[0][0]
    assert "细微感光噪点" in images.calls[0][0]
    assert analyzed == [source]


def test_legacy_partial_role_is_preserved_without_paid_replacement(tmp_path, monkeypatch):
    settings, manager, script = setup(tmp_path, markdown(FOUR_ROLES))
    images = FakeImages(fail_at=2)
    with pytest.raises(RuntimeError):
        process(settings, manager, script, images)
    board = character_image_path(script.md_path, 1)
    manifest_path = character_board_meta_path(board)
    manifest = json.loads(manifest_path.read_text())
    manifest["roles"][0].pop("generation_policy")
    manifest["roles"][0]["signature"] = "old-policy-signature"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    original = character_portrait_path(board, "character_01").read_bytes()
    images.fail_at = 0
    process(settings, manager, script, images)
    assert len(images.calls) == 5
    assert character_portrait_path(board, "character_01").read_bytes() == original
    assert character_board_current(board, script.segments[0])


def test_portrait_signature_includes_generation_prompt(tmp_path):
    settings, _manager, script = setup(tmp_path, markdown(FOUR_ROLES))
    from agent.markdown_parser import segment_character_roles
    role = segment_character_roles(script.segments[0])[0]
    assert character_portrait_signature(role, [script.reference_image], "old prompt") != character_portrait_signature(role, [script.reference_image], "new prompt")
