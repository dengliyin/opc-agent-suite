from __future__ import annotations

import json
import mimetypes
import re
import shutil
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Callable, Iterable, Optional

from .config import Settings


TASKS_PATH = "/api/v3/contents/generations/tasks"


class SeedanceError(RuntimeError):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def seedance_duration(seconds: float) -> int:
    value = int(seconds)
    if seconds > value:
        value += 1
    if value < 1 or value > 15:
        raise ValueError(f"Seedance 单个片段时长必须在 1-15 秒内，当前为 {seconds:g} 秒")
    return value


def build_seedance_payload(
    *,
    model: str,
    prompt: str,
    image_urls: Iterable[str],
    duration: int,
    ratio: str,
    resolution: str,
) -> dict:
    content = [{"type": "text", "text": prompt}]
    content.extend(
        {"type": "image_url", "image_url": {"url": url}, "role": "reference_image"}
        for url in image_urls
    )
    return {
        "model": model,
        "content": content,
        "duration": duration,
        "ratio": ratio,
        "resolution": resolution,
        "generate_audio": True,
        "watermark": False,
    }


class SeedanceClient:
    """NoToken Seedance client. Paid task submission is deliberately never retried."""

    def __init__(self, settings: Settings) -> None:
        parsed = urllib.parse.urlsplit(settings.seedance_base_url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("Seedance API 地址必须是安全的 HTTPS 地址")
        if not settings.seedance_api_key:
            raise ValueError("请先配置 Seedance API Key")
        self.settings = settings
        self.base_url = settings.seedance_base_url.rstrip("/")
        self.key = settings.seedance_api_key.strip()
        self.opener = urllib.request.build_opener(_NoRedirect)

    def _request(self, method: str, path: str, body: bytes | None = None, content_type: str = "application/json") -> dict:
        request = urllib.request.Request(
            self.base_url + path,
            data=body,
            method=method,
            headers={"Authorization": f"Bearer {self.key}", "Content-Type": content_type},
        )
        try:
            with self.opener.open(request, timeout=90) as response:
                payload = json.load(response)
            if not isinstance(payload, dict):
                raise ValueError("响应不是对象")
            return payload
        except urllib.error.HTTPError as exc:
            with exc:
                detail = self.error_detail(exc.read(8192))
            suffix = f"：{detail}" if detail else ""
            raise SeedanceError(f"{method} {path} 返回 HTTP {exc.code}{suffix}") from None
        except (urllib.error.URLError, TimeoutError, ValueError, OSError) as exc:
            detail = self.error_detail(str(exc))
            raise SeedanceError(f"{method} {path} 连接或响应异常：{detail}") from None

    def error_detail(self, value: object) -> str:
        if isinstance(value, bytes):
            try:
                value = json.loads(value)
            except ValueError:
                return ""
        if isinstance(value, dict):
            value = value.get("error", value)
        if isinstance(value, dict):
            value = " ".join(str(value[field]) for field in ("code", "message") if isinstance(value.get(field), str))
        if not isinstance(value, str):
            return ""
        value = value.replace(self.key, "[已隐藏]")
        value = re.sub(r"https?://[^\s\"'<>]+", "[URL 已隐藏]", value)
        value = re.sub(r"(?i)bearer\s+[^\s,;]+", "Bearer [已隐藏]", value)
        return " ".join(value.split())[:800]

    def upload_reference(self, path: Path) -> str:
        boundary = uuid.uuid4().hex
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        body = (
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="reference{path.suffix.lower()}"\r\n'
            f"Content-Type: {mime}\r\n\r\n"
        ).encode() + path.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
        uploaded = self._request("POST", "/api/v3/files/uploads", body, f"multipart/form-data; boundary={boundary}")
        file_id = uploaded.get("id")
        if not isinstance(file_id, str) or not file_id:
            raise SeedanceError("参考图上传没有返回文件 ID，尚未提交视频任务")
        resolved = self._request("GET", f"/api/v3/files/{urllib.parse.quote(file_id, safe='')}")
        url = resolved.get("url")
        if not isinstance(url, str) or not url.startswith("https://"):
            raise SeedanceError("参考图没有返回可用 HTTPS 地址，尚未提交视频任务")
        return url

    def submit_task(self, payload: dict) -> dict:
        submitted = self._request("POST", TASKS_PATH, json.dumps(payload, ensure_ascii=False).encode())
        task_id = submitted.get("id")
        if not isinstance(task_id, str) or not task_id:
            raise SeedanceError("Seedance 提交未返回任务编号，不可直接重发")
        return submitted

    def get_task(self, task_id: str) -> dict:
        return self._request("GET", f"{TASKS_PATH}/{urllib.parse.quote(task_id, safe='')}")

    def generate_video(
        self,
        prompt: str,
        image_path: Path,
        output_path: Path,
        *,
        progress: Optional[Callable[[str], None]] = None,
        duration: int,
        reference_paths: Optional[list[Path]] = None,
    ) -> Path:
        report = progress or (lambda _message: None)
        references = [image_path, *(reference_paths or [])]
        for reference in references:
            if not reference.exists():
                raise SeedanceError(f"参考图不存在：{reference}")
        image_urls = []
        for index, reference in enumerate(references, start=1):
            report(f"上传参考图 {index}/{len(references)}")
            image_urls.append(self.upload_reference(reference))
        payload = build_seedance_payload(
            model=self.settings.seedance_model,
            prompt=prompt,
            image_urls=image_urls,
            duration=duration,
            ratio=self.settings.function_video_aspect_ratio or "9:16",
            resolution=self.settings.function_video_resolution or "720p",
        )
        report("提交 Seedance 任务（本次提交不会自动重试）")
        task_id = self.submit_task(payload)["id"]
        report(f"任务 {task_id} 已提交")
        deadline = time.monotonic() + self.settings.omni_timeout_seconds
        result_url = ""
        while time.monotonic() < deadline:
            status_payload = self.get_task(task_id)
            status = str(status_payload.get("status") or "").lower()
            report(f"任务 {task_id} 状态：{status or 'unknown'}")
            if status in {"succeeded", "success", "completed"}:
                content = status_payload.get("content") or {}
                result_url = content.get("video_url", "") if isinstance(content, dict) else ""
                break
            if status in {"failed", "error", "canceled", "cancelled"}:
                raise SeedanceError(f"Seedance 任务 {task_id} 失败，状态：{status}")
            time.sleep(max(1.0, self.settings.omni_poll_interval_seconds))
        if not result_url:
            raise SeedanceError(f"Seedance 任务 {task_id} 等待超时；可继续查询原任务，不应重新付费提交")
        return self.download_result(result_url, output_path)

    def download_result(self, result_url: str, output_path: Path) -> Path:
        parsed = urllib.parse.urlsplit(result_url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise SeedanceError("Seedance 返回了不安全的视频地址")
        output_path.parent.mkdir(parents=True, exist_ok=True)
        partial = output_path.with_suffix(f"{output_path.suffix}.part")
        try:
            with urllib.request.urlopen(result_url, timeout=90) as response, partial.open("wb") as stream:
                shutil.copyfileobj(response, stream, length=256 * 1024)
            with partial.open("rb") as stream:
                if b"ftyp" not in stream.read(32):
                    raise SeedanceError("Seedance 结果不是有效 MP4 文件")
            partial.replace(output_path)
        except (urllib.error.URLError, TimeoutError, OSError):
            raise SeedanceError("Seedance 视频下载失败；可继续原任务下载，不需要重新付费生成") from None
        return output_path
