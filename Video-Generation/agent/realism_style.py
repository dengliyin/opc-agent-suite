from __future__ import annotations

import base64
import hashlib
import json
import mimetypes
import tempfile
import threading
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import quote

import httpx

from opc_shared.global_ai import load_profile


STYLE_VERSION = 1
STYLE_FEATURES = {
    "lighting": {"soft": "柔和自然光线", "hard": "直接光照与自然阴影", "mixed": "日常混合光线", "dim": "弱光拍摄质感", "unknown": ""},
    "exposure": {"balanced": "自然曝光", "uneven": "局部曝光不均", "bright": "略偏亮的手机曝光", "dark": "略偏暗的手机曝光", "unknown": ""},
    "color": {"neutral": "自然中性色彩", "warm": "轻微偏暖白平衡", "cool": "轻微偏冷白平衡", "mixed": "轻微混合色温", "unknown": ""},
    "noise": {"minimal": "轻微手机颗粒", "fine": "细微感光噪点", "visible": "可见但不过度的感光噪点", "unknown": ""},
    "sharpness": {"clear": "清楚但不过度锐化", "soft": "自然轻微软化", "motion_blur": "轻微运动模糊", "unknown": ""},
    "compression": {"light": "轻微视频压缩质感", "visible": "可见的视频压缩质感", "unknown": ""},
}
_LOCKS: dict[Path, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def _validate_features(value: object) -> dict[str, str]:
    if not isinstance(value, dict) or set(value) != set(STYLE_FEATURES):
        raise ValueError("拍摄质感分析响应必须仅包含规定的六项质感属性")
    for field, choices in STYLE_FEATURES.items():
        if not isinstance(value[field], str) or value[field] not in choices:
            raise ValueError("拍摄质感分析响应包含不允许的属性值")
    return {field: value[field] for field in STYLE_FEATURES}


def _render_style(features: dict[str, str]) -> str:
    phrases = [STYLE_FEATURES[field][value] for field, value in features.items() if STYLE_FEATURES[field][value]]
    return "仅借鉴拍摄质感，不约束人物身份或具体场景：真实手机记录、未经商业精修" + ("，" + "，".join(phrases) if phrases else "") + "。"


def _analyze_style(source_bytes: bytes, mime_type: str, profile: dict[str, str]) -> dict[str, str]:
    if not profile["api_key"]:
        raise RuntimeError("原片拍摄质感分析缺少 API Key，请先配置全局“视频解析模型”；原图不会直接用于生图")
    schema = {
        "type": "OBJECT",
        "properties": {field: {"type": "STRING", "enum": list(choices)} for field, choices in STYLE_FEATURES.items()},
        "required": list(STYLE_FEATURES),
    }
    prompt = (
        "只分析这张视频截图的拍摄技术质感，严格返回六项枚举 JSON："
        + json.dumps({field: list(choices) for field, choices in STYLE_FEATURES.items()}, ensure_ascii=False)
        + "。无法判断时用 unknown。禁止输出人物身份、五官、脸型、年龄、性别、肤色、发型、服装、"
        "姿势、动作、人数、物品、品牌、文字、场景或背景内容；不模仿任何人，不返回解释或额外字段。"
    )
    payload = {
        "contents": [{"role": "user", "parts": [
            {"text": prompt},
            {"inlineData": {"mimeType": mime_type, "data": base64.b64encode(source_bytes).decode("ascii")}},
        ]}],
        "generationConfig": {"temperature": 0, "maxOutputTokens": 2048, "responseMimeType": "application/json", "responseSchema": schema},
    }
    base_url = profile["base_url"].rstrip("/")
    if base_url.endswith("/v1beta"):
        base_url = base_url[:-7]
    url = f"{base_url}/v1beta/models/{quote(profile['model'], safe='')}:generateContent"
    try:
        with httpx.Client(timeout=120.0) as client:
            response = client.post(url, headers={"x-goog-api-key": profile["api_key"]}, json=payload)
            response.raise_for_status()
            body = response.json()
    except httpx.HTTPStatusError as exc:
        raise RuntimeError(f"原片拍摄质感分析失败：HTTP {exc.response.status_code}；未提交人物生图，也不会改用原图") from None
    except httpx.HTTPError:
        raise RuntimeError("原片拍摄质感分析网络失败；未提交人物生图，也不会改用原图") from None
    except ValueError:
        raise RuntimeError("原片拍摄质感分析返回无效 JSON；未提交人物生图") from None
    try:
        parts = body["candidates"][0]["content"]["parts"]
        text = "".join(part.get("text", "") for part in parts if not part.get("thought"))
        return _validate_features(json.loads(text))
    except (KeyError, IndexError, TypeError, ValueError, AttributeError):
        raise RuntimeError("原片拍摄质感分析结果不符合安全格式；未提交人物生图，也不会改用原图") from None


def get_realism_style(source: Path, progress: Optional[Callable[[str], None]] = None) -> str:
    source = source.resolve()
    with _LOCKS_GUARD:
        lock = _LOCKS.setdefault(source, threading.Lock())
    with lock:
        profile = load_profile("video_analysis")
        source_bytes = source.read_bytes()
        identity = {
            "version": STYLE_VERSION,
            "source_sha256": hashlib.sha256(source_bytes).hexdigest(),
            "profile_sha256": hashlib.sha256(json.dumps([profile["base_url"], profile["model"]]).encode()).hexdigest(),
        }
        cache = source.with_suffix(source.suffix + ".realism-style.json")
        try:
            stored = json.loads(cache.read_text(encoding="utf-8"))
            if all(stored.get(key) == value for key, value in identity.items()):
                features = _validate_features(stored.get("features"))
                if progress:
                    progress("复用原片拍摄质感文字缓存（不传递原人物图）")
                return _render_style(features)
        except (OSError, ValueError, TypeError, AttributeError):
            pass
        if progress:
            progress("通过全局视频解析模型提取拍摄质感；人物身份、服装和背景不进入生图输入")
        features = _analyze_style(source_bytes, mimetypes.guess_type(source.name)[0] or "image/png", profile)
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=cache.parent, suffix=".tmp", delete=False) as handle:
                temporary = Path(handle.name)
                json.dump({**identity, "features": features}, handle, ensure_ascii=False, indent=2)
            temporary.replace(cache)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
        return _render_style(features)
