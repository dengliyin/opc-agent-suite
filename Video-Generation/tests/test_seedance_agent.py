from pathlib import Path

from fastapi.testclient import TestClient

from agent.app import app
from agent.config import Settings, load_seedance_settings
from agent.files import ScriptFile, script_source_video_id, script_to_dict
from agent.markdown_parser import (
    build_seedance_character_prompt,
    build_seedance_storyboard_image_prompt,
    build_seedance_video_prompt,
    parse_segments,
)
from agent.seedance_client import build_seedance_payload, seedance_duration
from agent.exporter import dated_export_root
from agent.tasks import JobManager


SEEDANCE_MARKDOWN = """# Segment 1：00:00.000–00:04.200
## A. 人物造型参考板提示词
角色ID：character_01
生成方式：本段首次
参考来源：无
一位三十岁短发女性，穿日常家居服。
## B. 故事板图片提示词
### 01｜00:00.000–00:04.200
**画面内容：** 人物在浴室镜前整理头发。
**动作/景别：** 中景，动作自然。
**构图：** 人物居中。
**拍摄方式：** 手机固定机位。
**声音：** 室内环境声。
**台词：** 无。
**时间：** 00:00.000–00:04.200
"""


def settings_for(tmp_path: Path) -> Settings:
    return Settings(
        provider="seedance",
        provider_label="Seedance",
        api_base_path="/seedance/api",
        otu_api_key="otu",
        otu_base_url="https://zexapi.com",
        image_model="gpt-image-2-4K",
        image_fallback_models=[],
        omni_model="omni_flash-10s",
        grok_api_key="",
        grok_base_url="https://www.runninghub.cn",
        grok_image_aspect_ratio="9:16",
        grok_image_resolution="4k",
        grok_video_aspect_ratio="9:16",
        grok_video_resolution="720p",
        grok_video_duration=10,
        image_size="2160x3840",
        video_size="720x1280",
        overwrite=False,
        script_root=tmp_path / "04适配脚本" / "seedance",
        reference_root=tmp_path / "产品底图",
        video_output_root=tmp_path / "05AI片段" / "seedance",
        completed_root=tmp_path / "06合成工作区",
        segment_reference_root=tmp_path / "02参考脚本分镜图",
        seedance_api_key="seedance-key",
        seedance_base_url="https://notoken.pro",
        seedance_model="seedance-2.0-mini",
        video_api_model="seedance:seedance-2.0-mini",
        function_video_aspect_ratio="9:16",
        function_video_resolution="720p",
        function_video_duration=15,
        workflow="seedance",
    )


def test_seedance_prompt_uses_actual_numbered_storyboard_format() -> None:
    segment = parse_segments(SEEDANCE_MARKDOWN)[0]

    character = build_seedance_character_prompt(
        segment,
        has_identity_reference=False,
        realism_style="真实手机拍摄的纪实质感、自然噪点、轻微压缩感",
    )
    character_without_source = build_seedance_character_prompt(
        segment,
        has_identity_reference=False,
    )
    storyboard = build_seedance_storyboard_image_prompt(segment)
    video = build_seedance_video_prompt(segment)

    assert "原片图片未作为生图输入" in character
    assert "真实手机拍摄的纪实质感" in character
    assert "不提供任何人物身份、五官、发型、服装、动作、构图或场景设计" in character
    assert "当前Segment" not in character
    assert "原爆款" not in character_without_source
    assert "输入图2" not in character_without_source
    assert "来自真实手机视频的自然暂停帧" in character
    assert "五官自然且不完全对称" in character
    assert "真实毛孔" in character
    assert "禁止美颜、磨皮、塑料皮肤" in character
    assert "影棚布光、商业精修、广告模特姿势" in character
    assert "忽略其中关于人物造型参考板、左右并排展示" in character
    assert "禁止自拍透视、持机手臂和人物展示板构图" in character
    assert "本次只生成一个独立角色 character_01" in character
    assert "不要把角色编号画在图片里" in character
    assert character.rfind("最高优先级最终执行规则") > character.find("当前唯一角色 character_01 的文字描述")
    assert "### 01｜" in storyboard
    assert "单一9:16全屏画面" in video
    assert "禁止分屏、拼贴、网格、画中画" in video


def test_seedance_catalog_matches_derived_script_video_id_and_person_reference(tmp_path: Path) -> None:
    settings = settings_for(tmp_path)
    product = "DEMO04-DEMO泡泡染"
    video_id = "1234567890123456789"
    md_path = settings.script_root / product / (
        f"GB-example_user二创-{video_id}-DEMO_3-in-1_Black_Hair_Dye_Shampoo-{video_id}-b2ff31e3.md"
    )
    md_path.parent.mkdir(parents=True)
    md_path.write_text(SEEDANCE_MARKDOWN, encoding="utf-8")
    reference = settings.reference_root / f"{product}.png"
    reference.parent.mkdir(parents=True)
    reference.write_bytes(b"product")
    source = settings.segment_reference_root / product / video_id / "人物参考图.png"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"source")
    script = ScriptFile(product, md_path.parent, md_path, reference, parse_segments(SEEDANCE_MARKDOWN), (reference,))

    record = script_to_dict(settings, script)

    assert script_source_video_id(md_path.name) == video_id
    assert record["source_video_id"] == video_id
    assert all(segment["source_reference_exists"] is True for segment in record["segments"])
    assert {segment["source_reference_path"] for segment in record["segments"]} == {str(source)}


def test_seedance_character_only_uses_checked_source_reference(tmp_path: Path, monkeypatch) -> None:
    analyzed = []
    monkeypatch.setattr("agent.tasks.get_realism_style", lambda source, progress=None: analyzed.append(source) or "局部曝光不均、细微感光噪点")
    settings = settings_for(tmp_path)
    product = "DEMO04-DEMO泡泡染"
    video_id = "1234567890123456789"
    md_path = settings.script_root / product / f"seedance-复刻-{product}-MY-user-{video_id}.md"
    md_path.parent.mkdir(parents=True)
    md_path.write_text(SEEDANCE_MARKDOWN, encoding="utf-8")
    product_reference = settings.reference_root / f"{product}.png"
    product_reference.parent.mkdir(parents=True)
    product_reference.write_bytes(b"product")
    source_reference = settings.segment_reference_root / product / video_id / "人物参考图.png"
    source_reference.parent.mkdir(parents=True)
    source_reference.write_bytes(b"source")
    segment = parse_segments(SEEDANCE_MARKDOWN)[0]
    script = ScriptFile(product, md_path.parent, md_path, product_reference, [segment], (product_reference,))
    manager = JobManager(settings)
    generated = []

    class FakeImageClient:
        def generate_with_references(self, prompt, references, output, progress=None):
            from PIL import Image

            generated.append((prompt, list(references)))
            output.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (180, 320), "gray").save(output)
            return {"path": str(output)}

    manager._validate_generated_image_or_retry = lambda _job_id, generate, *_args: generate()
    manager._log = lambda *_args: None
    manager.get = lambda _job_id: {"source_reference_segments": {}}
    manager._process_seedance_character(
        "job",
        FakeImageClient(),
        script,
        segment,
        md_path.with_suffix(".no-source.png"),
        "otu",
        settings,
    )

    manager.get = lambda _job_id: {
        "source_reference_segments": {str(md_path.resolve()): [1]},
    }
    manager._process_seedance_character(
        "job",
        FakeImageClient(),
        script,
        segment,
        md_path.with_suffix(".with-source.png"),
        "otu",
        settings,
    )

    assert generated[0][1] == [product_reference]
    assert "原爆款" not in generated[0][0]
    assert generated[1][1] == [product_reference]
    assert "原片图片未作为生图输入" in generated[1][0]
    assert "局部曝光不均、细微感光噪点" in generated[1][0]
    assert analyzed == [source_reference]


def test_seedance_duration_rounds_up_and_rejects_over_15_seconds() -> None:
    assert seedance_duration(4.01) == 5
    assert seedance_duration(15.0) == 15
    try:
        seedance_duration(15.01)
    except ValueError as exc:
        assert "1-15" in str(exc)
    else:
        raise AssertionError("duration over 15 seconds must fail")


def test_seedance_payload_has_reference_images_and_dynamic_duration() -> None:
    payload = build_seedance_payload(
        model="seedance-2.0-mini",
        prompt="prompt",
        image_urls=["https://files.example/a.png", "https://files.example/b.png"],
        duration=5,
        ratio="9:16",
        resolution="720p",
    )

    assert payload["duration"] == 5
    assert payload["model"] == "seedance-2.0-mini"
    assert [item["role"] for item in payload["content"][1:]] == ["reference_image", "reference_image"]


def test_seedance_is_served_by_9995_app() -> None:
    client = TestClient(app)

    page = client.get("/seedance")
    config = client.get("/seedance/api/config")

    assert page.status_code == 200
    assert "Seedance 片段产出智能体" in page.text
    assert config.status_code == 200
    assert config.json()["provider"] == "seedance"
    assert config.json()["workflow"] == "seedance"


def test_seedance_export_uses_seedance_model_archive(tmp_path: Path) -> None:
    settings = settings_for(tmp_path)

    export_root = dated_export_root(settings)

    assert export_root.parent == settings.completed_root / "seedance"


def test_seedance_image_and_video_use_independent_api_profiles(monkeypatch) -> None:
    monkeypatch.setenv("SEEDANCE_IMAGE_BASE_URL", "https://image.example")
    monkeypatch.setenv("SEEDANCE_IMAGE_MODEL", "image-model")
    monkeypatch.setenv("SEEDANCE_IMAGE_API_KEY", "image-key")
    monkeypatch.setenv("SEEDANCE_VIDEO_BASE_URL", "https://video.example")
    monkeypatch.setenv("SEEDANCE_VIDEO_MODEL", "video-model")
    monkeypatch.setenv("SEEDANCE_VIDEO_API_KEY", "video-key")

    settings = load_seedance_settings()

    assert settings.otu_base_url == "https://image.example"
    assert settings.image_model == "image-model"
    assert settings.otu_api_key == "image-key"
    assert settings.character_api_model == "otu:image-model"
    assert settings.storyboard_api_model == "otu:image-model"
    assert settings.seedance_base_url == "https://video.example"
    assert settings.seedance_model == "video-model"
    assert settings.seedance_api_key == "video-key"
    assert settings.video_api_model == "seedance:video-model"


def test_seedance_gpt_image_2_5_forces_portrait_1k(monkeypatch) -> None:
    monkeypatch.setenv("SEEDANCE_IMAGE_MODEL", "gpt-image-2.5")
    monkeypatch.setenv("IMAGE_SIZE", "2160x3840")

    settings = load_seedance_settings()

    assert settings.image_size == "720x1280"
    assert settings.character_image_size == "720x1280"
    assert settings.storyboard_image_size == "720x1280"
