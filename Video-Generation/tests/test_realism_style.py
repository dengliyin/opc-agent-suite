import base64
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx
import pytest

import agent.realism_style as realism_style


FEATURES = {"lighting": "mixed", "exposure": "uneven", "color": "warm", "noise": "fine", "sharpness": "clear", "compression": "visible"}
PROFILE = {"base_url": "https://vision.example", "model": "gemini-test", "api_key": "test-secret-key"}


def response_body(value=FEATURES):
    return {"candidates": [{"content": {"parts": [{"text": json.dumps(value)}]}}]}


def setup(monkeypatch, tmp_path: Path, handler):
    source = tmp_path / "person.png"
    source.write_bytes(b"source-image-bytes")
    monkeypatch.setattr(realism_style, "load_profile", lambda name: dict(PROFILE))
    client = httpx.Client
    monkeypatch.setattr(realism_style.httpx, "Client", lambda **kwargs: client(transport=httpx.MockTransport(handler), **kwargs))
    return source


def test_extracts_controlled_style_and_caches_sanitized_values(monkeypatch, tmp_path: Path):
    calls = []

    def handler(request):
        calls.append(request)
        assert str(request.url) == "https://vision.example/v1beta/models/gemini-test:generateContent"
        assert request.headers["x-goog-api-key"] == "test-secret-key"
        payload = json.loads(request.content)
        parts = payload["contents"][0]["parts"]
        assert parts[1]["inlineData"] == {"mimeType": "image/png", "data": base64.b64encode(b"source-image-bytes").decode()}
        assert "禁止输出人物身份" in parts[0]["text"]
        schema = payload["generationConfig"]["responseSchema"]
        assert set(schema["required"]) == set(FEATURES)
        assert all("enum" in value for value in schema["properties"].values())
        return httpx.Response(200, json=response_body())

    source = setup(monkeypatch, tmp_path, handler)
    messages = []
    style = realism_style.get_realism_style(source, messages.append)
    assert "日常混合光线" in style
    assert "局部曝光不均" in style
    assert "未经商业精修" in style
    cache = source.with_suffix(".png.realism-style.json")
    stored = json.loads(cache.read_text())
    assert stored["features"] == FEATURES
    assert set(stored) == {"version", "source_sha256", "profile_sha256", "features"}
    assert "secret" not in cache.read_text()
    assert "vision.example" not in cache.read_text()
    monkeypatch.setattr(realism_style, "load_profile", lambda name: {**PROFILE, "api_key": ""})
    assert realism_style.get_realism_style(source, messages.append) == style
    assert len(calls) == 1
    assert "复用" in messages[-1]


@pytest.mark.parametrize("change", ["source", "version", "model", "base_url", "corrupt"])
def test_cache_invalidation(monkeypatch, tmp_path: Path, change):
    calls = []
    source = setup(monkeypatch, tmp_path, lambda request: calls.append(request) or httpx.Response(200, json=response_body()))
    realism_style.get_realism_style(source)
    if change == "source":
        source.write_bytes(b"changed-image")
    elif change == "version":
        monkeypatch.setattr(realism_style, "STYLE_VERSION", realism_style.STYLE_VERSION + 1)
    elif change in {"model", "base_url"}:
        monkeypatch.setattr(realism_style, "load_profile", lambda name: {**PROFILE, change: "https://changed.example" if change == "base_url" else "changed"})
    else:
        source.with_suffix(".png.realism-style.json").write_text("corrupt")
    realism_style.get_realism_style(source)
    assert len(calls) == 2


@pytest.mark.parametrize("value", [
    {**FEATURES, "identity": "original person with a striped towel"},
    {**FEATURES, "color": "match the person's blue shirt"},
    {key: value for key, value in FEATURES.items() if key != "noise"},
    {**FEATURES, "noise": ["fine"]},
    "some person with a particular face",
])
def test_identity_details_or_invalid_features_are_never_returned(monkeypatch, tmp_path: Path, value):
    source = setup(monkeypatch, tmp_path, lambda request: httpx.Response(200, json=response_body(value)))
    with pytest.raises(RuntimeError, match="安全格式") as exc:
        realism_style.get_realism_style(source)
    assert "striped towel" not in str(exc.value)
    assert "blue shirt" not in str(exc.value)
    assert not source.with_suffix(".png.realism-style.json").exists()


@pytest.mark.parametrize("body", [{}, {"candidates": []}, {"candidates": [{"content": {"parts": [{"text": "bad JSON"}]}}]}])
def test_malformed_response_does_not_fallback_to_source(monkeypatch, tmp_path: Path, body):
    source = setup(monkeypatch, tmp_path, lambda request: httpx.Response(200, json=body))
    with pytest.raises(RuntimeError, match="不会改用原图"):
        realism_style.get_realism_style(source)


def test_thought_parts_are_ignored(monkeypatch, tmp_path: Path):
    body = response_body()
    body["candidates"][0]["content"]["parts"].insert(0, {"thought": True, "text": "private subject description"})
    source = setup(monkeypatch, tmp_path, lambda request: httpx.Response(200, json=body))
    style = realism_style.get_realism_style(source)
    assert "private" not in style


@pytest.mark.parametrize("failure", ["http", "network", "json"])
def test_errors_do_not_leak_key_or_response(monkeypatch, tmp_path: Path, failure):
    def handler(request):
        if failure == "network":
            raise httpx.ConnectError("test-secret-key", request=request)
        if failure == "json":
            return httpx.Response(200, text="test-secret-key")
        return httpx.Response(503, text="upstream echoed test-secret-key")

    source = setup(monkeypatch, tmp_path, handler)
    messages = []
    with pytest.raises(RuntimeError) as exc:
        realism_style.get_realism_style(source, messages.append)
    assert "test-secret-key" not in str(exc.value)
    assert all("test-secret-key" not in message for message in messages)
    assert not source.with_suffix(".png.realism-style.json").exists()


def test_missing_key_fails_before_request(monkeypatch, tmp_path: Path):
    source = setup(monkeypatch, tmp_path, lambda request: pytest.fail("must not submit"))
    monkeypatch.setattr(realism_style, "load_profile", lambda name: {**PROFILE, "api_key": ""})
    with pytest.raises(RuntimeError, match="全局.*视频解析模型"):
        realism_style.get_realism_style(source)


def test_same_source_concurrent_calls_share_one_analysis(monkeypatch, tmp_path: Path):
    count = 0
    count_lock = threading.Lock()

    def handler(request):
        nonlocal count
        with count_lock:
            count += 1
        time.sleep(0.02)
        return httpx.Response(200, json=response_body())

    source = setup(monkeypatch, tmp_path, handler)
    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(realism_style.get_realism_style, [source] * 4))
    assert len(set(results)) == 1
    assert count == 1
