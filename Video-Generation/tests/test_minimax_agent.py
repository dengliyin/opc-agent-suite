from dataclasses import replace
from pathlib import Path

import agent.minimax_client as minimax_client
import httpx
import pytest
from fastapi.testclient import TestClient

from agent.api_clients import ApiError, Image2Client
from agent.app import app
from agent.config import Settings, load_minimax_settings
from agent.exporter import dated_export_root
from agent.minimax_client import build_minimax_form, minimax_duration


def settings_for(tmp_path: Path) -> Settings:
    return Settings(
        provider="minimax",
        provider_label="MiniMax",
        api_base_path="/minimax/api",
        otu_api_key="image-key",
        otu_base_url="https://zexapi.com",
        image_model="gpt-image-2.5",
        image_fallback_models=[],
        omni_model="omni_flash-10s",
        grok_api_key="",
        grok_base_url="https://www.runninghub.cn",
        grok_image_aspect_ratio="9:16",
        grok_image_resolution="4k",
        grok_video_aspect_ratio="9:16",
        grok_video_resolution="720p",
        grok_video_duration=10,
        image_size="720x1280",
        video_size="720x1280",
        overwrite=False,
        script_root=tmp_path / "04适配脚本" / "minimax",
        reference_root=tmp_path / "产品底图",
        video_output_root=tmp_path / "05AI片段" / "minimax",
        completed_root=tmp_path / "06合成工作区",
        segment_reference_root=tmp_path / "02参考脚本分镜图",
        minimax_api_key="video-key",
        minimax_base_url="https://zexapi.com",
        minimax_model="minimax-h3",
        video_api_model="minimax:minimax-h3",
        function_video_aspect_ratio="9:16",
        function_video_resolution="720p",
        function_video_duration=15,
        workflow="minimax",
    )


def test_minimax_duration_is_dynamic_between_4_and_15_seconds() -> None:
    assert minimax_duration(1.2) == 4
    assert minimax_duration(4.01) == 5
    assert minimax_duration(15) == 15
    with pytest.raises(ValueError, match="4-15"):
        minimax_duration(15.01)


def test_minimax_form_uses_documented_async_video_fields() -> None:
    form = build_minimax_form(
        model="minimax-h3",
        prompt="prompt",
        duration=7,
        aspect_ratio="9:16",
    )

    assert form == {
        "model": "minimax-h3",
        "prompt": "prompt",
        "aspect_ratio": "9:16",
        "seconds": "7",
    }


def test_minimax_http_error_includes_provider_message(monkeypatch, tmp_path: Path) -> None:
    request = httpx.Request("POST", "https://zexapi.com/v1/videos")
    response = httpx.Response(
        400,
        json={"error": {"code": "invalid_parameter", "message": "unsupported resolution"}},
        request=request,
    )

    class FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def request(self, *args, **kwargs):
            return response

    monkeypatch.setattr(minimax_client.httpx, "Client", lambda **kwargs: FakeClient())

    with pytest.raises(minimax_client.MiniMaxError, match="unsupported resolution"):
        minimax_client.MiniMaxClient(settings_for(tmp_path))._json("POST", "/v1/videos")


def test_minimax_retries_result_download_without_resubmitting(monkeypatch, tmp_path: Path) -> None:
    client = minimax_client.MiniMaxClient(settings_for(tmp_path))
    calls: list[tuple[str, str]] = []

    def fake_json(method: str, path: str, **kwargs) -> dict:
        calls.append((method, path))
        if method == "POST":
            return {"id": "paid-task-1"}
        return {
            "status": "completed",
            "progress": 100,
            "video_url": "https://download.example/result.mp4",
        }

    download_attempts = 0

    class FakeDownloadResponse:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def raise_for_status(self) -> None:
            return None

        def iter_bytes(self, chunk_size: int):
            yield b"\x00\x00\x00\x18ftypmp42" + b"video"

    def fake_stream(method: str, url: str, **kwargs):
        nonlocal download_attempts
        download_attempts += 1
        if download_attempts == 1:
            raise httpx.ConnectError("result not ready")
        return FakeDownloadResponse()

    sleeps: list[int] = []
    logs: list[str] = []
    reference = tmp_path / "reference.png"
    reference.write_bytes(b"image")
    output = tmp_path / "result.mp4"
    monkeypatch.setattr(client, "_json", fake_json)
    monkeypatch.setattr(minimax_client.httpx, "stream", fake_stream)
    monkeypatch.setattr(minimax_client.time, "sleep", sleeps.append)

    result = client.generate_video(
        "prompt",
        reference,
        output,
        logs.append,
        duration=10,
    )

    assert result == output
    assert output.read_bytes().startswith(b"\x00\x00\x00\x18ftyp")
    assert calls == [("POST", "/v1/videos"), ("GET", "/v1/videos/paid-task-1")]
    assert download_attempts == 2
    assert sleeps == [3]
    assert any("不重新生成、不重复扣费" in message for message in logs)


def test_minimax_is_served_by_9995_app() -> None:
    client = TestClient(app)

    page = client.get("/minimax")
    config = client.get("/minimax/api/config")

    assert page.status_code == 200
    assert "MiniMax 片段产出智能体" in page.text
    assert 'window.AGENT_API_BASE = "/minimax/api"' in page.text
    assert config.status_code == 200
    assert config.json()["provider"] == "minimax"
    assert config.json()["workflow"] == "minimax"


def test_minimax_export_uses_independent_archive(tmp_path: Path) -> None:
    settings = settings_for(tmp_path)

    assert dated_export_root(settings).parent == settings.completed_root / "minimax"


def test_minimax_image_and_video_profiles_are_independent(monkeypatch) -> None:
    monkeypatch.setenv("MINIMAX_IMAGE_BASE_URL", "https://image.example")
    monkeypatch.setenv("MINIMAX_IMAGE_MODEL", "gpt-image-2.5")
    monkeypatch.setenv("MINIMAX_IMAGE_API_KEY", "image-key")
    monkeypatch.setenv("MINIMAX_VIDEO_BASE_URL", "https://video.example")
    monkeypatch.setenv("MINIMAX_VIDEO_MODEL", "minimax-h3-max")
    monkeypatch.setenv("MINIMAX_VIDEO_API_KEY", "video-key")

    settings = load_minimax_settings()

    assert settings.otu_base_url == "https://image.example"
    assert settings.otu_api_key == "image-key"
    assert settings.character_api_model == "otu:gpt-image-2.5"
    assert settings.image_size == "720x1280"
    assert settings.minimax_base_url == "https://video.example"
    assert settings.minimax_api_key == "video-key"
    assert settings.video_api_model == "minimax:minimax-h3-max"
    assert settings.function_video_resolution == ""
    assert settings.video_display_summary == "minimax-h3-max 模型默认分辨率 9:16"


def test_minimax_missing_image_key_names_the_correct_setting(tmp_path: Path) -> None:
    settings = replace(settings_for(tmp_path), otu_api_key="")

    with pytest.raises(ApiError, match="MINIMAX_IMAGE_API_KEY 未配置"):
        Image2Client(settings).generate_from_prompt("prompt", tmp_path / "image.png")
