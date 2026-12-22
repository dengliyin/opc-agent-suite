from __future__ import annotations

import math
import time
import urllib.parse
from contextlib import ExitStack
from pathlib import Path
from typing import Callable, Iterable

import httpx

from .config import Settings


class MiniMaxError(RuntimeError):
    pass


def minimax_duration(seconds: float) -> int:
    value = max(4, math.ceil(seconds))
    if value > 15:
        raise ValueError(f"MiniMax 单个片段时长必须在 4-15 秒内，当前为 {seconds:g} 秒")
    return value


def build_minimax_form(
    *,
    model: str,
    prompt: str,
    duration: int,
    aspect_ratio: str,
) -> dict[str, str]:
    return {
        "model": model,
        "prompt": prompt,
        "aspect_ratio": aspect_ratio,
        "seconds": str(duration),
    }


def _http_error_detail(response: httpx.Response) -> str:
    try:
        payload = response.json()
        if isinstance(payload, dict):
            error = payload.get("error")
            if isinstance(error, dict):
                detail = str(error.get("message") or error.get("code") or "").strip()
            else:
                detail = str(payload.get("message") or payload.get("code") or "").strip()
            if not detail:
                detail = str(payload)
        else:
            detail = str(payload)
    except Exception:
        detail = response.text.strip()
    detail = " ".join(detail.split())
    return f"{detail[:800]}..." if len(detail) > 800 else detail


class MiniMaxClient:
    """MiniMax async video client. Paid task submission is never retried."""

    def __init__(self, settings: Settings) -> None:
        parsed = urllib.parse.urlsplit(settings.minimax_base_url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise ValueError("MiniMax API 地址必须是安全的 HTTPS 地址")
        if not settings.minimax_api_key:
            raise ValueError("请先配置 MiniMax API Key")
        self.settings = settings
        self.base_url = settings.minimax_base_url.rstrip("/")
        self.headers = {"Authorization": f"Bearer {settings.minimax_api_key.strip()}"}

    def _json(self, method: str, path: str, **kwargs) -> dict:
        try:
            with httpx.Client(timeout=90, follow_redirects=False) as client:
                response = client.request(method, self.base_url + path, headers=self.headers, **kwargs)
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict):
                raise ValueError("响应不是对象")
            return payload
        except httpx.HTTPStatusError as exc:
            detail = _http_error_detail(exc.response)
            suffix = f"，响应：{detail}" if detail else ""
            raise MiniMaxError(
                f"MiniMax 服务端返回 HTTP {exc.response.status_code}{suffix}，付费任务没有自动重试"
            ) from None
        except (httpx.HTTPError, ValueError):
            raise MiniMaxError("MiniMax 接口连接或响应异常，付费任务没有自动重试") from None

    def generate_video(
        self,
        prompt: str,
        primary_reference: Path,
        output_path: Path,
        progress: Callable[[str], None],
        *,
        duration: int,
        reference_paths: Iterable[Path] = (),
    ) -> Path:
        references = [Path(primary_reference), *(Path(path) for path in reference_paths)]
        for reference in references:
            if not reference.is_file():
                raise MiniMaxError(f"参考图不存在：{reference}")
        form = build_minimax_form(
            model=self.settings.minimax_model,
            prompt=prompt,
            duration=duration,
            aspect_ratio=self.settings.function_video_aspect_ratio or "9:16",
        )
        with ExitStack() as stack:
            files = [
                ("input_reference", (path.name, stack.enter_context(path.open("rb")), "application/octet-stream"))
                for path in references
            ]
            progress("提交 MiniMax 任务（本次提交不会自动重试）")
            submitted = self._json("POST", "/v1/videos", data=form, files=files)
        task_id = str(submitted.get("id") or "").strip()
        if not task_id:
            raise MiniMaxError("MiniMax 提交未返回任务编号，不可直接重发")
        progress(f"任务 {task_id} 已提交")
        deadline = time.monotonic() + self.settings.omni_timeout_seconds
        result_url = ""
        while time.monotonic() < deadline:
            payload = self._json("GET", f"/v1/videos/{urllib.parse.quote(task_id, safe='')}")
            status = str(payload.get("status") or "").lower()
            progress(f"任务 {task_id} 状态：{status or 'unknown'}，进度 {payload.get('progress', 0)}%")
            if status in {"completed", "succeeded", "success"}:
                result_url = str(payload.get("video_url") or payload.get("url") or "").strip()
                break
            if status in {"failed", "error", "canceled", "cancelled"}:
                error = payload.get("error") or {}
                message = error.get("message") if isinstance(error, dict) else ""
                raise MiniMaxError(f"MiniMax 任务 {task_id} 失败：{message or status}")
            time.sleep(max(1.0, self.settings.omni_poll_interval_seconds))
        if not result_url:
            raise MiniMaxError(f"MiniMax 任务 {task_id} 等待超时；可继续查询原任务，不应重新付费提交")
        parsed = urllib.parse.urlsplit(result_url)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
            raise MiniMaxError("MiniMax 返回了不安全的视频地址")
        output_path.parent.mkdir(parents=True, exist_ok=True)
        partial = output_path.with_suffix(f"{output_path.suffix}.part")
        download_delays = (3, 6, 12)
        last_error: Exception | None = None
        for attempt in range(len(download_delays) + 1):
            try:
                with httpx.stream("GET", result_url, timeout=90, follow_redirects=True) as response:
                    response.raise_for_status()
                    with partial.open("wb") as stream:
                        for chunk in response.iter_bytes(chunk_size=256 * 1024):
                            stream.write(chunk)
                with partial.open("rb") as stream:
                    if b"ftyp" not in stream.read(32):
                        raise MiniMaxError("MiniMax 结果不是有效 MP4 文件")
                partial.replace(output_path)
                return output_path
            except (OSError, TimeoutError, httpx.HTTPError, MiniMaxError) as exc:
                last_error = exc
                partial.unlink(missing_ok=True)
                if attempt < len(download_delays):
                    delay = download_delays[attempt]
                    progress(f"结果文件暂未就绪，{delay} 秒后重试下载（不重新生成、不重复扣费）")
                    time.sleep(delay)
        detail = type(last_error).__name__ if last_error else "unknown"
        raise MiniMaxError(
            f"MiniMax 视频下载失败（{detail}）；可继续原任务下载，不需要重新付费生成"
        ) from None
