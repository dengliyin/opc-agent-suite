from __future__ import annotations

import argparse
import hashlib
import json
import mimetypes
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.request
import urllib.parse
from contextlib import contextmanager
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PureWindowsPath
from typing import Any

from opc_shared.ui_theme import send_theme_css
from opc_shared.vault_snapshot import cached_or_empty, load_snapshot, refresh_snapshot

from . import comment_drafts, comment_execution, comments, history_collection, message_browser, messages, post_verification, video_stats
from .photo_library import photo_file_revision, safe_photo_path, scan_photo_groups, trash_photo_groups, trash_single_photo
from .photo_page import PHOTO_PAGE_HTML
from .publish_queue import REEL_PLATFORMS, PublishQueue, require_tiktok_platform, require_video_platform
from .verification_schedule import VerificationSchedule


HOST = "127.0.0.1"
DEFAULT_PORT = 9996
DEFAULT_BITBROWSER_API = "http://127.0.0.1:54345"
TIKTOK_UPLOAD_URL = "https://www.tiktok.com/tiktokstudio/upload?from=creator_center&tab=video"
TIKTOK_UPLOAD_FALLBACK_URL = "https://www.tiktok.com/tiktokstudio/upload?lang=en"
APP_ROOT = Path(__file__).resolve().parents[1]
DATA_ROOT = APP_ROOT / "data"
THUMBNAIL_ROOT = DATA_ROOT / "thumbnails"
THUMBNAIL_VERSION = "first-frame-v1"
PUBLISH_CONFIG_PATH = DATA_ROOT / "publish_config.json"
PRODUCT_MAPPINGS_PATH = APP_ROOT / "config" / "product_mappings.json"
PUBLISH_RECORDS_PATH = DATA_ROOT / "publish_records.json"
PUBLISH_QUEUE_PATH = DATA_ROOT / "publish_queue.sqlite3"
VAULT_ROOT = Path(
    os.environ.get("OPC_VAULT_ROOT") or "/__OPC_VAULT_ROOT_NOT_CONFIGURED__"
).expanduser()
FINISHED_VIDEO_ROOT = Path(
    os.environ.get(
        "VIDEO_ASSEMBLY_OUTPUT_ROOT",
        str(VAULT_ROOT / "wiki" / "视频" / "成品视频"),
    )
).expanduser()
FINISHED_PHOTO_ROOT = VAULT_ROOT / "wiki" / "图文" / "成品图文"
TITLE_LIBRARY_ROOT = Path(
    os.environ.get(
        "VIDEO_TITLE_LIBRARY_ROOT",
        str(VAULT_ROOT / "wiki" / "视频" / "成品视频" / "视频标题库"),
    )
).expanduser()
PRODUCT_INFO_ROOT = VAULT_ROOT / "wiki" / "产品" / "产品信息"
VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v", ".webm"}
COMMENT_LOCK = threading.Lock()
COMMENT_BATCH = comment_execution.Batch()
HISTORY_BATCH = history_collection.Batch()
MESSAGE_BATCH = messages.Batch()
VERIFICATION = post_verification.Verification()
PUBLISH_LOCK = threading.Lock()
PHOTO_LIBRARY_LOCK = threading.Lock()
PUBLISH_QUEUE: PublishQueue | None = None
_FINISHED_VIDEO_INDEX_LOCK = threading.Lock()
_FINISHED_VIDEO_INDEX_ROOT: Path | None = None
_FINISHED_VIDEO_INDEX_AT = 0.0
_FINISHED_VIDEO_INDEX: dict[tuple[str, str], Path] = {}
_FINISHED_VIDEO_INDEX_TTL_SECONDS = 600.0
STORAGE_POLL_SECONDS = 5
STORAGE_FAILURE_LIMIT = 3
STORAGE_STARTUP_RETRY_SECONDS = 30
BITBROWSER_CDP_CONNECT_ATTEMPTS = 5
BITBROWSER_CDP_RETRY_SECONDS = 1.0
TIKTOK_UPLOAD_TIMEOUT_SECONDS = 15 * 60
TIKTOK_HASHTAG_SUGGESTION_TIMEOUT_SECONDS = 15
TIKTOK_PRODUCT_NAME_TIMEOUT_MS = 60_000


def ffmpeg_path() -> Path:
    configured = os.environ.get("FFMPEG_BIN", "").strip()
    if configured and Path(configured).is_file():
        return Path(configured)
    executable = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
    bundled = APP_ROOT.parent / "Video-Generation" / "assembly" / "runtime" / "bin" / executable
    if bundled.is_file():
        return bundled
    direct = shutil.which("ffmpeg")
    if direct:
        return Path(direct)
    raise RuntimeError(f"未找到 FFmpeg：{bundled}")


COUNTRY_NAMES = {
    "US": "美国",
    "UK": "英国",
    "GB": "英国",
    "TH": "泰国",
    "BR": "巴西",
    "VN": "越南",
    "ID": "印度尼西亚",
    "MY": "马来西亚",
    "PH": "菲律宾",
    "SG": "新加坡",
    "JP": "日本",
    "MX": "墨西哥",
    "ES": "西班牙",
    "DE": "德国",
    "FR": "法国",
    "IT": "意大利",
    "IE": "爱尔兰",
}
DEFAULT_PUBLISH_CONFIG = {
    "accounts": {},
    "product_links_by_store": {},
    "product_short_names": {},
    "defaults": {
        "ai_generated": True,
        "visibility": "public",
    },
    "daily_kpis": {
        "target_per_account": 3,
    },
}
DEFAULT_PRODUCT_MAPPINGS = {
    "product_links_by_store": {},
    "product_short_names": {},
    "product_links": {},
}


def finished_storage_ready() -> bool:
    try:
        if not FINISHED_VIDEO_ROOT.is_dir() or not TITLE_LIBRARY_ROOT.is_dir():
            return False
        return any(path.is_file() for path in TITLE_LIBRARY_ROOT.glob("*.md"))
    except OSError:
        return False


def wait_for_finished_storage() -> None:
    waiting = False
    deadline = time.monotonic() + STORAGE_STARTUP_RETRY_SECONDS
    while not finished_storage_ready():
        if not waiting:
            print(
                f"等待成品视频外置存储就绪: {FINISHED_VIDEO_ROOT}",
                file=sys.stderr,
                flush=True,
            )
            waiting = True
        if time.monotonic() >= deadline:
            print("外置存储仍未就绪，将重新创建进程再试。", file=sys.stderr, flush=True)
            raise SystemExit(75)
        time.sleep(STORAGE_POLL_SECONDS)
    if waiting:
        print("成品视频外置存储已恢复，继续启动。", file=sys.stderr, flush=True)


def publish_task_is_running() -> bool:
    if not PUBLISH_QUEUE:
        return False
    try:
        return any(task.get("status") == "running" for task in PUBLISH_QUEUE.payload()["tasks"])
    except Exception:
        return True


def monitor_finished_storage(
    server: ThreadingHTTPServer,
    stop_event: threading.Event,
    storage_lost_event: threading.Event,
) -> None:
    failures = 0
    while not stop_event.wait(STORAGE_POLL_SECONDS):
        if finished_storage_ready():
            failures = 0
            continue
        failures += 1
        if failures < STORAGE_FAILURE_LIMIT or publish_task_is_running():
            continue
        print("成品视频外置存储已断开，正在等待恢复。", file=sys.stderr, flush=True)
        storage_lost_event.set()
        server.shutdown()
        return


def read_json_file(path: Path, default: Any) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default


def ensure_local_data_files() -> None:
    DATA_ROOT.mkdir(parents=True, exist_ok=True)
    if not PUBLISH_CONFIG_PATH.exists():
        PUBLISH_CONFIG_PATH.write_text(json.dumps(DEFAULT_PUBLISH_CONFIG, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if not PUBLISH_RECORDS_PATH.exists():
        PUBLISH_RECORDS_PATH.write_text("[]\n", encoding="utf-8")


def load_publish_config() -> dict[str, Any]:
    ensure_local_data_files()
    config = read_json_file(PUBLISH_CONFIG_PATH, DEFAULT_PUBLISH_CONFIG)
    if not isinstance(config, dict):
        config = dict(DEFAULT_PUBLISH_CONFIG)
    mappings = read_json_file(PRODUCT_MAPPINGS_PATH, DEFAULT_PRODUCT_MAPPINGS)
    if isinstance(mappings, dict):
        for key in DEFAULT_PRODUCT_MAPPINGS:
            if key in mappings:
                config[key] = mappings[key]
    return config


def load_publish_records() -> list[dict[str, Any]]:
    ensure_local_data_files()
    records = read_json_file(PUBLISH_RECORDS_PATH, [])
    return records if isinstance(records, list) else []


def write_json_file(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def save_publish_config(config: dict[str, Any]) -> None:
    mappings = {key: config.get(key) or {} for key in DEFAULT_PRODUCT_MAPPINGS}
    local_config = {key: value for key, value in config.items() if key not in DEFAULT_PRODUCT_MAPPINGS}
    write_json_file(PRODUCT_MAPPINGS_PATH, mappings)
    write_json_file(PUBLISH_CONFIG_PATH, local_config)


def save_publish_records(records: list[dict[str, Any]]) -> None:
    write_json_file(PUBLISH_RECORDS_PATH, records)


def parse_bitbrowser_profile_name(name: str) -> dict[str, str]:
    raw_name = str(name or "").strip()
    parts = [part.strip() for part in raw_name.split("-", 4)]
    country = parts[0].upper() if len(parts) > 0 else ""
    shop_name = parts[1] if len(parts) > 1 else ""
    shop_type = parts[2] if len(parts) > 2 else ""
    account_type = parts[3] if len(parts) > 3 else ""
    account_name = parts[4] if len(parts) > 4 else ""
    if country not in COUNTRY_NAMES and ("美区" in raw_name or "美国" in raw_name):
        country = "US"
        if len(parts) == 1:
            shop_name = raw_name
    store_name = "-".join(part for part in [shop_name, shop_type] if part)
    return {
        "country": country,
        "shop_name": shop_name,
        "shop_type": shop_type,
        "store_name": store_name,
        "account_type": account_type,
        "account_name": account_name,
    }


def flatten_product_id_rows(config: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    short_names = config.get("product_short_names") or {}
    for product_code, countries in sorted((config.get("product_links_by_store") or {}).items()):
        if not isinstance(countries, dict):
            continue
        for country, stores in sorted(countries.items()):
            if not isinstance(stores, dict):
                continue
            for store_name, account_types in sorted(stores.items()):
                if not isinstance(account_types, dict):
                    continue
                for account_type, product_id in sorted(account_types.items()):
                    label = "全部账号类型" if account_type == "*" else account_type
                    rows.append(
                        {
                            "product_code": product_code,
                            "country": country,
                            "store_name": store_name,
                            "account_type": account_type,
                            "account_type_label": label,
                            "product_id": str(product_id),
                            "product_short_name": str(((short_names.get(product_code) or {}).get(country)) or ""),
                        }
                    )
    for product_code, countries in sorted((config.get("product_links") or {}).items()):
        if not isinstance(countries, dict):
            continue
        for country, profiles in sorted(countries.items()):
            if not isinstance(profiles, dict):
                continue
            for profile_id, product_id in sorted(profiles.items()):
                rows.append(
                    {
                        "product_code": product_code,
                        "country": country,
                        "store_name": "",
                        "account_type": "",
                        "account_type_label": "旧窗口映射",
                        "profile_id": profile_id,
                        "product_id": str(product_id),
                        "product_short_name": str(((short_names.get(product_code) or {}).get(country)) or ""),
                    }
                )
    return rows


def load_product_info_catalog() -> list[dict[str, str]]:
    products: list[dict[str, str]] = []
    if not PRODUCT_INFO_ROOT.exists():
        return products
    for path in PRODUCT_INFO_ROOT.glob("*.md"):
        if path.name.startswith("_"):
            continue
        stem = re.sub(r"-产品信息$", "", path.stem).strip()
        code, separator, name = stem.partition("-")
        if not separator or not code.strip() or not name.strip():
            continue
        products.append({"code": code.strip().upper(), "name": name.strip()})
    products.sort(key=lambda product: (product["code"], product["name"].casefold()))
    return products


def product_ids_payload() -> dict[str, Any]:
    config = load_publish_config()
    return {
        "config_path": PRODUCT_MAPPINGS_PATH.as_posix(),
        "product_info_root": PRODUCT_INFO_ROOT.as_posix(),
        "products": load_product_info_catalog(),
        "accounts": config.get("accounts") or {},
        "defaults": config.get("defaults") or {},
        "rows": flatten_product_id_rows(config),
    }


def upsert_product_id(payload: dict[str, Any]) -> dict[str, Any]:
    product_code = str(payload.get("product_code", "")).strip().upper()
    country = str(payload.get("country", "")).strip().upper()
    store_name = str(payload.get("store_name", "")).strip()
    account_type = str(payload.get("account_type", "")).strip() or "*"
    product_id = str(payload.get("product_id", "")).strip()
    product_short_name = str(payload.get("product_short_name", "")).strip()
    if not product_code or not country or not store_name or not product_id:
        raise ValueError("产品代码、国家、店铺名称和商品 ID 都必须填写")
    if len(product_short_name) > 30:
        raise ValueError("商品简称不能超过 30 个字符")
    config = load_publish_config()
    product_links = config.setdefault("product_links_by_store", {})
    product_links.setdefault(product_code, {}).setdefault(country, {}).setdefault(store_name, {})[account_type] = product_id
    short_names = config.setdefault("product_short_names", {})
    if product_short_name:
        short_names.setdefault(product_code, {})[country] = product_short_name
    save_publish_config(config)
    return {
        "ok": True,
        "row": {
            "product_code": product_code,
            "country": country,
            "store_name": store_name,
            "account_type": account_type,
            "product_id": product_id,
            "product_short_name": product_short_name,
        },
    }


def delete_product_id(payload: dict[str, Any]) -> dict[str, Any]:
    product_code = str(payload.get("product_code", "")).strip().upper()
    country = str(payload.get("country", "")).strip().upper()
    store_name = str(payload.get("store_name", "")).strip()
    account_type = str(payload.get("account_type", "")).strip() or "*"
    config = load_publish_config()
    product_links = config.get("product_links_by_store") or {}
    try:
        del product_links[product_code][country][store_name][account_type]
        if not product_links[product_code][country][store_name]:
            del product_links[product_code][country][store_name]
        if not product_links[product_code][country]:
            del product_links[product_code][country]
        if not product_links[product_code]:
            del product_links[product_code]
    except KeyError as exc:
        raise ValueError("这条商品 ID 映射不存在") from exc
    save_publish_config(config)
    return {"ok": True}


def records_payload() -> dict[str, Any]:
    return {
        "records_path": PUBLISH_RECORDS_PATH.as_posix(),
        "records": load_publish_records(),
    }


def delete_publish_record(payload: dict[str, Any]) -> dict[str, Any]:
    index = int(payload.get("index", -1))
    records = load_publish_records()
    if index < 0 or index >= len(records):
        raise ValueError("发布记录序号无效")
    removed = records.pop(index)
    save_publish_records(records)
    return {"ok": True, "removed": removed}


def normalize_daily_kpi_date(value: str = "") -> str:
    selected = value.strip() or datetime.now().astimezone().strftime("%Y-%m-%d")
    try:
        return datetime.strptime(selected, "%Y-%m-%d").strftime("%Y-%m-%d")
    except ValueError as exc:
        raise ValueError("日期格式必须是 YYYY-MM-DD") from exc


def daily_kpi_target(config: dict[str, Any]) -> int:
    value = (config.get("daily_kpis") or {}).get("target_per_account", 3)
    try:
        target = int(value)
    except (TypeError, ValueError):
        target = 3
    return max(1, min(target, 100))


def build_daily_kpi_rows(
    profiles: list[dict[str, Any]],
    records: list[dict[str, Any]],
    selected_date: str,
    target: int,
) -> dict[str, Any]:
    counts: dict[str, int] = {}
    for record in records:
        if not isinstance(record, dict) or record.get("status") != "published":
            continue
        if str(record.get("published_at", ""))[:10] != selected_date:
            continue
        profile_id = str(record.get("profile_id", "")).strip()
        if profile_id:
            counts[profile_id] = counts.get(profile_id, 0) + 1

    rows: list[dict[str, Any]] = []
    for profile in profiles:
        profile_id = str(profile.get("id", "")).strip()
        if not profile_id:
            continue
        published = counts.get(profile_id, 0)
        remaining = max(0, target - published)
        rows.append(
            {
                **profile,
                "id": profile_id,
                "published": published,
                "target": target,
                "remaining": remaining,
                "completion_rate": round((published / target) * 100, 1),
                "met": published >= target,
            }
        )
    rows.sort(
        key=lambda row: (
            bool(row["met"]),
            str(row.get("country", "")),
            str(row.get("store_name", "")),
            str(row.get("account_type", "")),
            str(row.get("name", "")),
        )
    )
    account_count = len(rows)
    met_count = sum(1 for row in rows if row["met"])
    total_published = sum(int(row["published"]) for row in rows)
    total_target = account_count * target
    return {
        "rows": rows,
        "summary": {
            "account_count": account_count,
            "met_count": met_count,
            "unmet_count": account_count - met_count,
            "total_published": total_published,
            "total_target": total_target,
            "completion_rate": round((total_published / total_target) * 100, 1) if total_target else 0,
        },
    }


def daily_kpis_payload(date_value: str = "") -> dict[str, Any]:
    selected_date = normalize_daily_kpi_date(date_value)
    config = load_publish_config()
    records = load_publish_records()
    warning = ""
    try:
        live_profiles = list_bitbrowser_profiles().get("profiles", [])
    except Exception as exc:
        live_profiles = None
        warning = f"读取比特浏览器窗口失败，当前显示已保存账号和历史账号：{exc}"

    profiles_by_id: dict[str, dict[str, Any]] = {}

    def add_profile(profile_id: str, data: dict[str, Any], live: bool) -> None:
        profile_id = profile_id.strip()
        if not profile_id:
            return
        name = str(data.get("name") or data.get("account_name") or profile_id)
        parsed = parse_bitbrowser_profile_name(name)
        row = {
            "id": profile_id,
            "seq": data.get("seq"),
            "name": name,
            "country": str(data.get("country") or parsed["country"]),
            "store_name": str(data.get("store_name") or parsed["store_name"]),
            "account_type": str(data.get("account_type") or parsed["account_type"]),
            "account_name": str(data.get("account_name") or parsed["account_name"]),
            "live": live,
        }
        if profile_id not in profiles_by_id or live:
            profiles_by_id[profile_id] = row

    for profile in live_profiles or []:
        add_profile(str(profile.get("id", "")), profile, True)
    if live_profiles is None:
        for profile_id, account in (config.get("accounts") or {}).items():
            if isinstance(account, dict):
                add_profile(str(profile_id), account, False)
        for record in records:
            if not isinstance(record, dict):
                continue
            add_profile(
                str(record.get("profile_id", "")),
                {
                    "name": record.get("account_name", ""),
                    "country": record.get("country", ""),
                    "store_name": record.get("store_name", ""),
                    "account_type": record.get("account_type", ""),
                },
                False,
            )

    target = daily_kpi_target(config)
    result = build_daily_kpi_rows(list(profiles_by_id.values()), records, selected_date, target)
    daily_records = []
    for index, record in enumerate(records):
        if not isinstance(record, dict) or str(record.get("published_at", ""))[:10] != selected_date:
            continue
        video_name = str(record.get("video_name", "")).strip()
        if not video_name:
            video_name = Path(str(record.get("video_path", ""))).name
        daily_records.append({**record, "record_index": index, "video_name": video_name})
    daily_records.sort(key=lambda record: str(record.get("published_at", "")), reverse=True)
    return {
        "date": selected_date,
        "target_per_account": target,
        "countries": sorted({str(row.get("country", "")) for row in result["rows"] if row.get("country")}),
        "warning": warning,
        "records": daily_records,
        **result,
    }


def save_daily_kpi_settings(payload: dict[str, Any]) -> dict[str, Any]:
    try:
        target = int(payload.get("target_per_account", 3))
    except (TypeError, ValueError) as exc:
        raise ValueError("日发布目标必须是整数") from exc
    if target < 1 or target > 100:
        raise ValueError("日发布目标必须在 1 到 100 之间")
    config = load_publish_config()
    config.setdefault("daily_kpis", {})["target_per_account"] = target
    save_publish_config(config)
    return {"ok": True, "target_per_account": target}


def json_response(handler: BaseHTTPRequestHandler, status: int, payload: dict[str, Any]) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def text_response(handler: BaseHTTPRequestHandler, status: int, text: str, content_type: str = "text/plain; charset=utf-8") -> None:
    body = text.encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def serve_photo(handler: BaseHTTPRequestHandler, path: Path) -> None:
    with path.open("rb") as file:
        handler.send_response(200)
        handler.send_header("Content-Type", mimetypes.guess_type(path.name)[0] or "application/octet-stream")
        handler.send_header("Content-Length", str(os.fstat(file.fileno()).st_size))
        handler.send_header("X-Content-Type-Options", "nosniff")
        handler.send_header("Cache-Control", "no-cache")
        handler.end_headers()
        shutil.copyfileobj(file, handler.wfile)


def safe_video_path(value: str) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = FINISHED_VIDEO_ROOT / path
    path = path.resolve()
    root = FINISHED_VIDEO_ROOT.resolve()
    try:
        path.relative_to(root)
    except ValueError as exc:
        raise ValueError("视频路径不在成品视频目录内") from exc
    if path.suffix.lower() not in VIDEO_EXTENSIONS:
        raise ValueError("不支持的视频文件类型")
    return path


def video_identity(path: Path) -> tuple[str, str]:
    return path.parent.name.casefold(), path.name.casefold()


def _finished_video_lookup_key(path: Path) -> tuple[str, str]:
    return path.parent.name.casefold(), path.name


def _build_finished_video_index(root: Path) -> dict[tuple[str, str], Path]:
    if not root.exists():
        return {}
    index: dict[tuple[str, str], Path] = {}
    for candidate in root.rglob("*"):
        if candidate.is_file() and candidate.suffix.lower() in VIDEO_EXTENSIONS:
            index.setdefault(_finished_video_lookup_key(candidate), candidate)
    return index


def _snapshot_finished_video_index() -> dict[tuple[str, str], Path]:
    snapshot = load_snapshot("finished-video-manager", "state")
    if snapshot is None:
        return {}
    videos = snapshot.get("payload", {}).get("videos") or []
    index: dict[tuple[str, str], Path] = {}
    for video in videos:
        if not isinstance(video, dict) or not video.get("path"):
            continue
        path = Path(str(video["path"]))
        try:
            path.relative_to(FINISHED_VIDEO_ROOT)
        except ValueError:
            continue
        index.setdefault(_finished_video_lookup_key(path), path)
    return index


def _finished_video_index() -> dict[tuple[str, str], Path]:
    global _FINISHED_VIDEO_INDEX_ROOT, _FINISHED_VIDEO_INDEX_AT, _FINISHED_VIDEO_INDEX
    root = FINISHED_VIDEO_ROOT.resolve()
    now = time.monotonic()
    if _FINISHED_VIDEO_INDEX_ROOT == root and now - _FINISHED_VIDEO_INDEX_AT < _FINISHED_VIDEO_INDEX_TTL_SECONDS:
        return _FINISHED_VIDEO_INDEX
    with _FINISHED_VIDEO_INDEX_LOCK:
        now = time.monotonic()
        if _FINISHED_VIDEO_INDEX_ROOT != root or now - _FINISHED_VIDEO_INDEX_AT >= _FINISHED_VIDEO_INDEX_TTL_SECONDS:
            _FINISHED_VIDEO_INDEX = _snapshot_finished_video_index() or _build_finished_video_index(root)
            _FINISHED_VIDEO_INDEX_ROOT = root
            _FINISHED_VIDEO_INDEX_AT = time.monotonic()
    return _FINISHED_VIDEO_INDEX


def resolve_finished_video_path(value: str) -> str:
    path = safe_video_path(value)
    flat_path = FINISHED_VIDEO_ROOT / path.parent.name / path.name
    if flat_path.is_file():
        return flat_path.resolve().as_posix()
    if path.is_file():
        return path.as_posix()
    match = _finished_video_index().get(_finished_video_lookup_key(path))
    return (match.resolve() if match else path).as_posix()


def read_json_body(handler: BaseHTTPRequestHandler) -> dict[str, Any]:
    length = int(handler.headers.get("Content-Length", "0") or "0")
    if length <= 0:
        return {}
    body = handler.rfile.read(length)
    return json.loads(body.decode("utf-8"))


def bitbrowser_api_url() -> str:
    return os.environ.get("BITBROWSER_API_URL", DEFAULT_BITBROWSER_API).rstrip("/")


def bitbrowser_post(path: str, payload: dict[str, Any], timeout: int = 15) -> dict[str, Any]:
    request = urllib.request.Request(
        bitbrowser_api_url() + path,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8"))


def bitbrowser_open_payload(profile_id: str, execution_mode: str = "visible") -> dict[str, Any]:
    if execution_mode == "visible":
        return {"id": profile_id}
    if execution_mode == "headless":
        return {
            "id": profile_id,
            "args": ["--headless"],
            "queue": True,
            "ignoreDefaultUrls": True,
        }
    raise ValueError("不支持的执行方式")


def list_bitbrowser_profiles() -> dict[str, Any]:
    result = bitbrowser_post("/browser/list", {"page": 0, "pageSize": 100})
    if not result.get("success"):
        raise RuntimeError(result.get("msg") or "读取比特浏览器窗口失败")
    data = result.get("data") or {}
    profiles = []
    for item in data.get("list") or []:
        name = item.get("name", "") or item.get("code", "") or item.get("id", "")
        parsed_name = parse_bitbrowser_profile_name(name)
        profiles.append(
            {
                "id": item.get("id", ""),
                "seq": item.get("seq"),
                "code": item.get("code", ""),
                "name": name,
                "platform": item.get("platform", ""),
                "url": item.get("url", ""),
                **parsed_name,
            }
        )
    def natural_key(value: str) -> list[Any]:
        return [int(part) if part.isdigit() else part.casefold() for part in re.split(r"(\d+)", value)]

    profiles.sort(
        key=lambda profile: (
            re.fullmatch(r"[A-Z]{2}", str(profile.get("country", ""))) is None,
            str(profile.get("country", ""))
            if re.fullmatch(r"[A-Z]{2}", str(profile.get("country", "")))
            else "",
            natural_key(str(profile.get("store_name", ""))),
            natural_key(str(profile.get("account_type", ""))),
            str(profile.get("name", "")).casefold(),
            str(profile.get("id", "")),
        )
    )
    return {"profiles": profiles, "total": data.get("totalNum", len(profiles))}


VideoRecordIndex = dict[str | tuple[str, str], dict[str, dict[str, Any]]]


def video_record_index(records: list[dict[str, Any]]) -> VideoRecordIndex:
    published: VideoRecordIndex = {}
    for record in records:
        if not isinstance(record, dict) or record.get("content_type", "video") != "video":
            continue
        platform = record.get("platform", "tiktok")
        if record.get("status") != "published" or platform not in ("tiktok", "facebook", "instagram"):
            continue
        video_path = record.get("video_path")
        if video_path:
            published.setdefault(video_path, {})[platform] = record
            published.setdefault(video_identity(Path(video_path)), {}).setdefault(platform, record)
    return published


def video_publish_fields(path: Path, index: VideoRecordIndex) -> dict[str, Any]:
    # Merge old vault paths with the current path; exact matches take precedence per platform.
    by_platform = index.get(video_identity(path), {}) | index.get(path.as_posix(), {})
    return {
        "published_platforms": sorted(by_platform),
        "published": "tiktok" in by_platform,  # Compatibility with TikTok-only clients.
        "published_record": by_platform.get("tiktok"),
    }


def product_id_for_account(config: dict[str, Any], product_code: str, country: str, account: dict[str, Any]) -> str:
    store_name = str(account.get("store_name", ""))
    account_type = str(account.get("account_type", ""))
    product_links_by_store = config.get("product_links_by_store") or {}
    store_links = ((product_links_by_store.get(product_code) or {}).get(country) or {}).get(store_name) or {}
    if account_type and store_links.get(account_type):
        return str(store_links.get(account_type) or "")
    if store_links.get("*"):
        return str(store_links.get("*") or "")
    return ""


def product_id_for(config: dict[str, Any], product_code: str, country: str, profile_id: str) -> str:
    account = (config.get("accounts") or {}).get(profile_id) or {}
    product_id = product_id_for_account(config, product_code, country, account)
    if product_id:
        return product_id
    product_links = config.get("product_links") or {}
    return str(((product_links.get(product_code) or {}).get(country) or {}).get(profile_id) or "")


def normalize_cdp_endpoint(value: str) -> str:
    if not value:
        return ""
    endpoint = value
    if not endpoint.startswith(("http://", "https://", "ws://", "wss://")):
        endpoint = "http://" + endpoint
    parsed = urllib.parse.urlsplit(endpoint)
    api_host = urllib.parse.urlsplit(bitbrowser_api_url()).hostname
    if api_host == "host.docker.internal" and parsed.hostname in {"127.0.0.1", "localhost"}:
        try:
            host_gateway = socket.gethostbyname("host.docker.internal")
            parsed = parsed._replace(netloc=f"{host_gateway}:{parsed.port}")
            endpoint = urllib.parse.urlunsplit(parsed)
        except OSError:
            pass
    return endpoint


def connect_bitbrowser_cdp(playwright: Any, profile_id: str, execution_mode: str = "visible") -> Any:
    last_error: Exception | None = None
    for attempt in range(BITBROWSER_CDP_CONNECT_ATTEMPTS):
        try:
            open_result = bitbrowser_post(
                "/browser/open",
                bitbrowser_open_payload(profile_id, execution_mode),
                timeout=30,
            )
            if not open_result.get("success"):
                raise RuntimeError(open_result.get("msg") or "打开比特浏览器窗口失败")
            data = open_result.get("data") or {}
            endpoint = normalize_cdp_endpoint(data.get("http") or data.get("ws") or "")
            if not endpoint:
                raise RuntimeError("比特浏览器没有返回可连接的调试地址")
            return playwright.chromium.connect_over_cdp(endpoint)
        except Exception as exc:  # noqa: BLE001 - CDP startup errors are transient.
            last_error = exc
            if attempt + 1 < BITBROWSER_CDP_CONNECT_ATTEMPTS:
                time.sleep(BITBROWSER_CDP_RETRY_SECONDS)
    detail = str(last_error).strip().replace("\n", " ") if last_error else "未知错误"
    raise RuntimeError(
        f"比特浏览器调试端口连接失败（已重试 {BITBROWSER_CDP_CONNECT_ATTEMPTS} 次）：{detail[:500]}"
    ) from last_error


def comment_profiles() -> list[dict]:
    return [
        {key: profile.get(key) for key in ("id", "seq", "name")}
        for profile in list_bitbrowser_profiles()["profiles"]
        if profile.get("id") and urllib.parse.urlsplit(profile.get("platform") or "").hostname in {"www.tiktok.com", "tiktok.com"}
    ]


def close_comment_window(profile_id: str, *, scheduled_inbox=False) -> None:
    if PUBLISH_LOCK.locked():
        raise RuntimeError("正在发布，已保留窗口")
    try:
        close_bitbrowser_profile({"profile_id": profile_id})
    except (OSError, ValueError, RuntimeError):
        # Closing the last restored tab can already have closed the profile.
        if not scheduled_inbox:
            raise
        status = bitbrowser_post("/browser/ports", {}, timeout=3)
        if status.get("success") and isinstance(status.get("data"), dict) and profile_id not in status["data"]:
            return
        raise
    for _ in range(30 if scheduled_inbox else 10):
        status = bitbrowser_post("/browser/ports", {}, timeout=3)
        if not status.get("success") or not isinstance(status.get("data"), dict):
            break
        if profile_id not in status["data"]:
            return
        time.sleep(0.3)
    raise RuntimeError("未确认窗口已关闭")


def comment_browser(pw, profile_id, ports=None):
    if ports is None:
        ports = bitbrowser_post("/browser/ports", {}).get("data") or {}
    if profile_id in ports:
        endpoint = normalize_cdp_endpoint(f"127.0.0.1:{int(ports[profile_id])}")
        return pw.chromium.connect_over_cdp(endpoint, timeout=15000)
    return connect_bitbrowser_cdp(pw, profile_id)


@contextmanager
def verification_page(profile_id):
    from playwright.sync_api import sync_playwright

    visible_bitbrowser_profile(profile_id)
    with sync_playwright() as pw:
        status = bitbrowser_post("/browser/ports", {})
        ports = status.get("data")
        if not status.get("success") or not isinstance(ports, dict):
            raise ValueError("无法确认比特浏览器窗口状态")
        browser = comment_browser(pw, profile_id, ports)
        if len(browser.contexts) != 1:
            raise ValueError("无法确认比特浏览器会话")
        context = browser.contexts[0]
        original = {tab: tab.url for tab in context.pages}
        page = context.new_page()
        try:
            yield page
        finally:
            if not page.is_closed():
                page.close()
        # Avoid accumulating newly launched windows during a historical scan.
        # Never close a window that was open already or has since been used.
        if (profile_id not in ports and not PUBLISH_LOCK.locked() and browser.is_connected()
                and original == {tab: tab.url for tab in context.pages}):
            try:
                close_bitbrowser_profile({"profile_id": profile_id})
            except (OSError, RuntimeError, ValueError):
                print("作品核对完成，但未能关闭本次启动的比特浏览器窗口", file=sys.stderr, flush=True)


def request_verification(action, payload):
    return VERIFICATION.request(action, payload, get_publish_queue(), COMMENT_LOCK, PUBLISH_LOCK,
                                verification_page, verification_duration)


def verification_duration(value):
    try:
        path = safe_video_path(value)
        if path.is_file():
            result = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                capture_output=True, check=True, timeout=5,
            )
            return float(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass  # Historical videos may have been moved or removed.
    return None


@contextmanager
def history_window(profile, *, keep_open=False):
    from playwright.sync_api import sync_playwright

    if PUBLISH_LOCK.locked() or publish_task_is_running():
        raise ValueError("正在发布，请稍后续采")
    if not any(all(p[k] == profile[k] for k in ("id", "seq", "name")) for p in comment_profiles()):
        raise ValueError("窗口信息已变化，请重新采集近期评论")
    ports = bitbrowser_post("/browser/ports", {}).get("data")
    if not isinstance(ports, dict):
        raise ValueError("无法确认已打开的窗口")
    with sync_playwright() as pw:
        browser = comment_browser(pw, profile["id"], ports)
        if len(browser.contexts) != 1:
            raise ValueError("无法确认浏览器会话")
        try:
            yield browser
        except history_collection.RateLimited:
            if not keep_open and profile["id"] not in ports and not publish_task_is_running():
                close_comment_window(profile["id"])
            raise
        except history_collection.SiteMaintenance as exc:
            if publish_task_is_running():
                raise ValueError("正在发布，已保留窗口并暂停续采") from exc
            exc.keep_open = keep_open or profile["id"] in ports
            close_comment_window(profile["id"])
            raise
        if not keep_open and profile["id"] not in ports:
            close_comment_window(profile["id"])


@contextmanager
def execution_window(item):
    from playwright.sync_api import sync_playwright

    profile_id = item["profile_id"]
    if PUBLISH_LOCK.locked() or publish_task_is_running():
        raise ValueError("正在发布，已跳过")
    if not any(p["id"] == profile_id and p["seq"] == item["seq"] and p["name"] == item["name"]
               for p in comment_profiles()):
        raise ValueError("窗口信息已变化，请重新采集")
    with sync_playwright() as pw:
        browser = comment_browser(pw, profile_id)
        try:
            if len(browser.contexts) != 1:
                raise ValueError("无法确认浏览器会话")
            yield browser
        finally:
            close_comment_window(profile_id)


def collect_messages(path, profile, full, *, scheduled=False):
    from playwright.sync_api import sync_playwright

    if PUBLISH_LOCK.locked() or publish_task_is_running():
        raise ValueError("正在发布，请稍后再采集")
    profile_id = profile["id"]
    status = bitbrowser_post("/browser/ports", {})
    ports = status.get("data")
    if not status.get("success") or not isinstance(ports, dict):
        raise ValueError("无法确认比特浏览器窗口状态")
    result = dict(complete=False, browser_closed=False)
    close_window = False
    try:
        with sync_playwright() as pw:
            # A launch may succeed even when CDP fails. Do not close a pre-existing
            # browser that we never connected to.
            close_window = profile_id not in ports
            browser = comment_browser(pw, profile_id, ports)
            close_window = False
            result["page_closed"] = False
            try:
                result.update(message_browser.collect(browser, path, profile, full, scheduled=scheduled))
            except message_browser.InboxCloseError as exc:
                result["close_error"] = str(exc)
                return result
            except Exception as exc:
                result["error"] = str(exc)[:300] or "窗口采集失败"
            # inbox() closed the temporary page, including on collection failure.
            try:
                if not browser.is_connected():
                    status = bitbrowser_post("/browser/ports", {}, timeout=3)
                    ports = status.get("data")
                    if not status.get("success") or not isinstance(ports, dict) or profile_id in ports:
                        raise RuntimeError("比特窗口已断开连接，无法确认私信页关闭")
                    result.update(page_closed=True, browser_closed=True)
                    return result
                message_browser.close_restored_inboxes(browser)
            except Exception as exc:
                result["close_error"] = str(exc)[:240] or "未确认私信页关闭"
                return result
            close_window = result["page_closed"] = True
    except Exception as exc:
        result["error"] = str(exc)[:300] or "比特窗口连接失败"
    finally:
        if close_window:
            try:
                close_comment_window(profile_id, scheduled_inbox=True)
                result["browser_closed"] = True
            except (OSError, ValueError, RuntimeError) as exc:
                result["close_error"] = str(exc)[:240] or "未确认窗口关闭"
    return result


def sync_comments(profile_id: str) -> dict:
    from playwright.sync_api import Error, sync_playwright

    profile = next((p for p in comment_profiles() if p["id"] == profile_id), None)
    if not profile:
        raise ValueError("请选择有效的 TikTok 窗口")
    if not COMMENT_LOCK.acquire(blocking=False):
        raise ValueError("已有评论采集任务，请稍后再试")
    try:
        if PUBLISH_LOCK.locked():
            raise ValueError("正在发布，请稍后再采集")
        with sync_playwright() as pw:
            browser = comment_browser(pw, profile_id)
            result = comments.collect(browser)
        saved = comments.save(DATA_ROOT / "comments.sqlite3", profile, *result)
        saved["browser_closed"] = False
        if saved["complete"]:
            try:
                close_comment_window(profile_id)
                saved["browser_closed"] = True
            except (OSError, RuntimeError, ValueError) as exc:
                saved["close_error"] = str(exc) or "关闭窗口失败"
        return saved
    except (Error, RuntimeError, json.JSONDecodeError) as exc:
        raise ValueError("采集失败，请检查比特浏览器窗口、Studio 登录状态和网络") from exc
    finally:
        COMMENT_LOCK.release()


def find_tiktok_upload_page(context: Any) -> Any | None:
    pages = [
        page
        for page in context.pages
        if "tiktok" in page.url.lower() and "upload" in page.url.lower()
    ]
    for page in reversed(pages):
        try:
            if (
                page.locator('[data-e2e="caption_container"]').count() > 0
                or page.locator('[data-e2e="upload_status_container"]').count() > 0
            ):
                return page
        except Exception:
            continue
    return pages[-1] if pages else None


def visible_tiktok_caption_input(page: Any) -> Any | None:
    selectors = [
        '[data-e2e="caption_container"] [contenteditable="true"][role="combobox"]',
        '[data-e2e="caption-input"]',
        'div[contenteditable="true"]',
        'textarea[placeholder*="caption"]',
        'textarea',
    ]
    for selector in selectors:
        try:
            candidates = page.locator(selector)
            if candidates.count() > 0 and candidates.first.is_visible():
                return candidates.first
        except Exception:
            continue
    return None


def fill_tiktok_caption(page: Any, caption: str) -> dict[str, Any] | None:
    if not caption:
        return None
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        locator = visible_tiktok_caption_input(page)
        if locator:
            break
        page.wait_for_timeout(500)
    else:
        return None

    hashtags = re.findall(r"(?<!\S)#[^\s#]+", caption)
    plain_text = re.sub(r"(?<!\S)#[^\s#]+", "", caption)
    plain_text = re.sub(r"\s+", " ", plain_text).strip()
    if not replace_caption_text(page, locator, plain_text):
        return None

    expected = plain_text
    recognized: list[str] = []
    skipped: list[str] = []
    for hashtag in hashtags:
        hashtag = unicodedata.normalize("NFC", hashtag)
        locator = visible_tiktok_caption_input(page)
        if not locator:
            return None
        focus_tiktok_caption_end(locator)
        if caption_text(locator):
            page.keyboard.press("Space")
        type_tiktok_hashtag(page, hashtag)
        if select_tiktok_hashtag_suggestion(page, locator, hashtag):
            recognized.append(hashtag)
            expected = f"{expected} {hashtag}".strip()
        elif remove_unrecognized_tiktok_hashtag(page, locator, expected, recognized, hashtag):
            skipped.append(hashtag)
        else:
            return None

    deadline = time.monotonic() + 3
    while time.monotonic() < deadline:
        locator = visible_tiktok_caption_input(page)
        if locator and captions_match(caption_text(locator), expected) and tiktok_hashtags_are_mentions(locator, recognized):
            return {"caption": expected, "skipped_hashtags": skipped}
        page.wait_for_timeout(250)
    return None


def focus_tiktok_caption_end(locator: Any) -> None:
    locator.evaluate(
        """el => {
            el.focus();
            const selection = window.getSelection();
            const range = document.createRange();
            range.selectNodeContents(el);
            range.collapse(false);
            selection.removeAllRanges();
            selection.addRange(range);
        }"""
    )


def type_tiktok_hashtag(page: Any, hashtag: str) -> None:
    hashtag = unicodedata.normalize("NFC", hashtag)
    ascii_text = ""
    for character in hashtag:
        if character.isascii():
            ascii_text += character
            continue
        if ascii_text:
            page.keyboard.type(ascii_text, delay=40)
            ascii_text = ""
        page.keyboard.insert_text(character)
        page.wait_for_timeout(40)
    if ascii_text:
        page.keyboard.type(ascii_text, delay=40)


def normalize_hashtag(value: str) -> str:
    value = unicodedata.normalize("NFC", value)
    return re.sub(r"\s+", " ", value).strip().casefold()


def select_tiktok_hashtag_suggestion(page: Any, locator: Any, hashtag: str) -> bool:
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

    mentions = locator.locator('[data-testid="mentionText"]')
    existing_count = mentions.count()
    deadline = time.monotonic() + TIKTOK_HASHTAG_SUGGESTION_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if mentions.count() > existing_count:
            return True
        options = page.locator('[role="option"].hashtag-suggestion-item')
        for index in range(options.count()):
            option = options.nth(index)
            if not option.is_visible():
                continue
            topic = option.locator('.hash-tag-topic')
            remaining_ms = int((deadline - time.monotonic()) * 1000)
            if remaining_ms <= 0:
                break
            try:
                if topic.count() != 1:
                    continue
                label = topic.first.inner_text(timeout=min(5000, remaining_ms))
                if normalize_hashtag(label) != normalize_hashtag(hashtag):
                    continue
                option.click(force=True, timeout=min(5000, remaining_ms))
            except PlaywrightTimeoutError:
                continue
            page.wait_for_timeout(300)
            if mentions.count() > existing_count:
                return True
        page.wait_for_timeout(250)
    return mentions.count() > existing_count


def tiktok_hashtags_are_mentions(locator: Any, hashtags: list[str]) -> bool:
    mentions = [
        normalize_hashtag(value)
        for value in locator.locator('[data-testid="mentionText"]').all_inner_texts()
    ]
    return mentions == [normalize_hashtag(hashtag) for hashtag in hashtags]


def caption_text(locator: Any) -> str:
    return locator.evaluate(
        """el => {
            const value = 'value' in el ? el.value : el.innerText;
            return (value || '').replace(/\\s+/g, ' ').trim();
        }"""
    )


def captions_match(actual: str, expected: str) -> bool:
    def normalize(value: str) -> str:
        value = unicodedata.normalize("NFC", value)
        value = re.sub(r"\s+", " ", value).strip()
        return re.sub(r"(?<!\S)#[^\s#]+", lambda match: match.group(0).casefold(), value)

    return normalize(actual) == normalize(expected)


def remove_unrecognized_tiktok_hashtag(
    page: Any, locator: Any, expected_caption: str, recognized_hashtags: list[str], hashtag: str
) -> bool:
    if not tiktok_hashtags_are_mentions(locator, recognized_hashtags):
        return False
    current = caption_text(locator)
    if captions_match(current, expected_caption):
        return True
    prefix, _, tail = current.rpartition(" ")
    if not captions_match(prefix, expected_caption) or normalize_hashtag(tail) != normalize_hashtag(hashtag):
        return False

    # Select only the verified raw suffix, without counting Unicode keypresses.
    focus_tiktok_caption_end(locator)
    if not locator.evaluate(
        """(el, tail) => {
            const selection = window.getSelection();
            for (let i = 0; i <= tail.length + 4; i++) {
                if (!el.contains(selection.focusNode)) return false;
                const text = selection.toString().trim();
                if (text === tail) return true;
                if (!tail.endsWith(text)) return false;
                selection.modify('extend', 'backward', 'character');
            }
            return false;
        }""",
        tail,
    ):
        return False
    page.keyboard.press("Backspace")
    return captions_match(caption_text(locator), expected_caption) and tiktok_hashtags_are_mentions(
        locator, recognized_hashtags
    )


def replace_caption_text(page: Any, locator: Any, caption: str) -> bool:
    expected = re.sub(r"\s+", " ", caption).strip()

    def normalize_selection(value: str) -> str:
        value = re.sub(r"[\u200b-\u200d\ufeff]", "", value)
        return re.sub(r"\s+", " ", value).strip()

    try:
        is_contenteditable = bool(locator.evaluate("el => el.isContentEditable"))
    except Exception:
        return False

    if not is_contenteditable:
        try:
            locator.fill(caption, timeout=5000)
            return caption_text(locator) == expected
        except Exception:
            return False

    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        try:
            if locator.locator('[data-contents="true"]').count() > 0:
                break
        except Exception:
            pass
        page.wait_for_timeout(250)
    else:
        return False

    for _ in range(2):
        try:
            locator.click(timeout=5000)
            current = caption_text(locator)
            platform = str(locator.evaluate("el => navigator.platform || ''"))
            shortcut = "Meta+A" if platform.casefold().startswith("mac") else "Control+A"
            page.keyboard.press(shortcut)
            selected_text = locator.evaluate(
                "el => el.contains(window.getSelection().anchorNode) ? window.getSelection().toString() : ''"
            )
            selected_all = normalize_selection(selected_text) == normalize_selection(current)
            if not selected_all:
                selected_text = locator.evaluate(
                    """el => {
                        const selection = window.getSelection();
                        const range = document.createRange();
                        range.selectNodeContents(el);
                        selection.removeAllRanges();
                        selection.addRange(range);
                        return selection.toString();
                    }"""
                )
                selected_all = normalize_selection(selected_text) == normalize_selection(current)
            if not selected_all:
                return False
            page.keyboard.press("Backspace")
            page.keyboard.insert_text(caption)
            page.wait_for_timeout(300)
            if caption_text(locator) == expected:
                return True
        except Exception:
            pass
        page.wait_for_timeout(300)
    return False


def bitbrowser_video_path(video_path: Path) -> str:
    host_root = os.environ.get("OPC_HOST_VAULT_ROOT", "").strip()
    if not host_root:
        if VAULT_ROOT == Path("/vault"):
            raise RuntimeError("Docker 大视频上传缺少 OPC_HOST_VAULT_ROOT，不能把 /vault 路径交给本机浏览器")
        return str(video_path)
    try:
        relative = video_path.resolve().relative_to(VAULT_ROOT.resolve())
    except ValueError as exc:
        raise RuntimeError("视频不在已映射的资料库内，无法确定本机浏览器文件路径") from exc
    root = PureWindowsPath(host_root) if re.match(r"^[A-Za-z]:[\\/]|^\\\\", host_root) else Path(host_root)
    return str(root.joinpath(*relative.parts))


def select_tiktok_video(page: Any, video_path: Path) -> str:
    def set_file_via_cdp(selector: str, index: int) -> None:
        session = page.context.new_cdp_session(page)
        try:
            document = session.send("DOM.getDocument", {"depth": 0})
            nodes = session.send(
                "DOM.querySelectorAll",
                {"nodeId": document["root"]["nodeId"], "selector": selector},
            )["nodeIds"]
            if index >= len(nodes):
                raise RuntimeError(f"CDP 没有找到视频文件输入控件：{selector}:{index}")
            session.send(
                "DOM.setFileInputFiles",
                {"nodeId": nodes[index], "files": [bitbrowser_video_path(video_path)]},
            )
        finally:
            session.detach()

    direct_error: Exception | None = None
    button_error: Exception | None = None
    direct_selectors = [
        'input[type="file"][accept*="video"]',
        'input[type="file"][accept*=".mp4"]',
        'input[type="file"]',
    ]
    for selector in direct_selectors:
        try:
            inputs = page.locator(selector)
            count = inputs.count()
        except Exception:
            continue
        for index in range(count):
            try:
                inputs.nth(index).set_input_files(video_path.as_posix(), timeout=60000)
                return f"input:{selector}:{index}"
            except Exception as exc:
                direct_error = exc
                if "larger than 50mb" in str(exc).lower():
                    try:
                        set_file_via_cdp(selector, index)
                        return f"cdp:{selector}:{index}"
                    except Exception as cdp_exc:
                        direct_error = cdp_exc
                continue

    button_selectors = [
        '[data-e2e="select_video_button"]',
        'button:has-text("选择视频")',
        'button:has-text("เลือกวิดีโอ")',
        'button:has-text("Select video")',
        'text=选择视频',
        'text=เลือกวิดีโอ',
        'text=Select video',
    ]
    for selector in button_selectors:
        try:
            button = page.locator(selector).first
            button.wait_for(state="visible", timeout=5000)
            with page.expect_file_chooser(timeout=10000) as chooser_info:
                button.click(timeout=5000)
            chooser_info.value.set_files(video_path.as_posix())
            return f"chooser:{selector}"
        except Exception as exc:
            button_error = exc
            continue

    if direct_error:
        detail = str(direct_error).strip().replace("\n", " ")[:500]
        raise RuntimeError(f"TikTok 视频选择控件存在，但设置视频文件失败：{detail}")
    if button_error:
        detail = str(button_error).strip().replace("\n", " ")[:500]
        raise RuntimeError(f"TikTok 视频选择控件存在，但设置视频文件失败：{detail}")
    raise RuntimeError("没有找到 TikTok 上传页的视频选择控件")


def discard_tiktok_local_draft(page: Any) -> bool:
    def confirm_discard() -> bool:
        modals = page.locator('.TUXModal-overlay[data-transition-status="open"]')
        for modal_index in range(modals.count()):
            modal = modals.nth(modal_index)
            if not modal.is_visible():
                continue
            primary_buttons = modal.locator("button.TUXButton--primary")
            if primary_buttons.count() == 0:
                continue
            primary_buttons.last.click(timeout=5000)
            return True
        return False

    containers = page.locator('[data-e2e="local_draft_container"]')
    for index in range(containers.count()):
        container = containers.nth(index)
        if not container.is_visible():
            continue
        if confirm_discard():
            container.wait_for(state="hidden", timeout=10000)
            return True
        buttons = container.locator("button")
        if buttons.count() == 0:
            raise RuntimeError("TikTok 显示未保存视频提示，但没有找到丢弃按钮")
        buttons.first.click(timeout=5000)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and container.is_visible():
            if confirm_discard():
                break
            page.wait_for_timeout(100)
        container.wait_for(state="hidden", timeout=10000)
        return True
    return False


def wait_for_tiktok_upload_state(page: Any) -> bool:
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        if visible_tiktok_caption_input(page):
            return True
        page.wait_for_timeout(500)
    return False


def wait_for_tiktok_upload_ready(page: Any, timeout_ms: int = 180000) -> str:
    """Wait for the actual upload UI instead of TikTok's transient loading page."""
    selectors = [
        ('input[type="file"]', "视频文件选择控件"),
        ('[data-e2e="select_video_button"]', "选择视频按钮"),
        ('button:has-text("选择视频")', "选择视频按钮"),
        ('button:has-text("เลือกวิดีโอ")', "选择视频按钮"),
        ('button:has-text("Select video")', "选择视频按钮"),
    ]
    deadline = time.monotonic() + timeout_ms / 1000
    while time.monotonic() < deadline:
        for selector, description in selectors:
            try:
                if page.locator(selector).count() > 0:
                    return description
            except Exception:
                continue
        page.wait_for_timeout(1000)
    raise RuntimeError(
        f"TikTok 上传页在 {timeout_ms // 1000} 秒内没有加载出视频选择控件，当前页面：{page.url}"
    )


def tiktok_automatic_checks_dialog(page: Any) -> Any:
    title = re.compile(
        r"^(?:Turn on automatic content checks|"
        r"(?:Aktifkan|Nyalakan) (?:pemeriksaan|pengecekan) konten (?:secara )?otomatis|"
        r"(?:Hidupkan|Aktifkan|Dayakan) (?:semakan|pemeriksaan) kandungan automatik|"
        r"I-on ang (?:mga )?(?:awtomatikong (?:pagsusuri|pag[- ]?check) (?:ng |sa )?(?:content|nilalaman)|"
        r"automatic content checks)|Paganahin ang (?:mga )?awtomatikong pagsusuri (?:ng |sa )?(?:content|nilalaman))\?$",
        re.I,
    )
    music = re.compile(
        r"^(?:Music copyright(?: check)?|Pemeriksaan hak cipta musik|"
        r"(?:Semakan|Pemeriksaan) hak cipta muzik|"
        r"(?:Pag[- ]?check|Pagsusuri) (?:sa |ng )?copyright ng musika)$", re.I,
    )
    content = re.compile(
        r"^(?:Content check lite|Pemeriksaan konten (?:Lite|ringan)|"
        r"Semakan kandungan (?:Lite|ringkas)|(?:Pag[- ]?check|Pagsusuri) (?:ng )?content lite)$", re.I,
    )
    enable = re.compile(r"^\s*(?:Turn on|Aktifkan|Nyalakan|Hidupkan|Dayakan|I-on|Paganahin)\s*$", re.I)
    return page.get_by_text(title).filter(visible=True).locator(
        "xpath=ancestor::*[@role='dialog' or @aria-modal='true' or "
        "contains(concat(' ', normalize-space(@class), ' '), ' TUXModal-content ')][1]"
    ).filter(visible=True).filter(
        has=page.get_by_text(music).or_(page.get_by_text(content)).filter(visible=True)
    ).filter(has=page.get_by_role("button", name=enable).filter(visible=True))


def cancel_tiktok_automatic_checks(page: Any) -> bool:
    dialog = tiktok_automatic_checks_dialog(page)
    if dialog.count() == 0:
        return False
    if dialog.count() != 1:
        raise RuntimeError("自动内容检查引导不唯一，未自动点击")
    cancel = dialog.get_by_role(
        "button", name=re.compile(r"^(?:Cancel|Batal|Batalkan|Kanselahin)$", re.I)
    ).filter(visible=True)
    if cancel.count() != 1:
        raise RuntimeError("自动内容检查引导未找到唯一的取消按钮，未自动点击")
    if not cancel.is_enabled() or cancel.get_attribute("aria-disabled") == "true":
        raise RuntimeError("自动内容检查引导的取消按钮不可用，未自动点击")
    original = dialog.element_handle(timeout=5000)
    if original is None:
        raise RuntimeError("自动内容检查引导已变化，请重新确认页面")
    try:
        cancel.click(timeout=5000)
        original.wait_for_element_state("hidden", timeout=5000)
    except Exception as exc:
        raise RuntimeError("未能关闭自动内容检查引导，未自动确认其他选项") from exc
    return True


def dismiss_tiktok_upload_preview_dialog(page: Any) -> bool:
    """Cancel the optional checks prompt, then dismiss only the new-editor tour."""
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

    cancelled = cancel_tiktok_automatic_checks(page)
    guide = page.locator('.tutorial-tooltip:has(img[src*="/example."]):visible')
    if cancelled:
        # The second layer can be revealed asynchronously, or not offered at all.
        try:
            guide.wait_for(state="visible", timeout=1500)
        except PlaywrightTimeoutError:
            return True
    if not guide.count():
        return cancelled
    overlay = page.locator('.react-joyride__overlay[data-test-id="overlay"]:visible')
    if guide.count() != 1 or page.locator("#open-new-editor").count() != 1 or overlay.count() != 1:
        raise RuntimeError("未能确认视频编辑器新手引导的遮罩，未自动点击")
    # Joyride may cover the whole document rather than just the viewport.
    # Click only a visible point whose topmost element is the backdrop itself.
    point = overlay.evaluate("""el => {
        const r = el.getBoundingClientRect();
        for (const y of [8, innerHeight / 2, innerHeight - 8]) {
            for (const x of [8, innerWidth / 2, innerWidth - 8]) {
                if (document.elementFromPoint(x, y) === el)
                    return {x: x - r.left - el.clientLeft, y: y - r.top - el.clientTop};
            }
        }
        return null;
    }""")
    if not point:
        raise RuntimeError("视频编辑器新手引导被其他界面遮挡，未自动点击")
    try:
        overlay.click(position=point, timeout=3000)
        guide.wait_for(state="hidden", timeout=3000)
        overlay.wait_for(state="hidden", timeout=3000)
    except PlaywrightTimeoutError as exc:
        raise RuntimeError("视频编辑器新手引导未关闭，停止后续操作") from exc
    return True


def confirm_tiktok_ai_disclosure_dialog(page: Any) -> bool:
    """Confirm TikTok's one-time AI-content disclosure dialog when present."""
    dismiss_tiktok_upload_preview_dialog(page)
    try:
        clicked = page.evaluate(
            """() => {
                const visible = element => {
                    const rect = element.getBoundingClientRect();
                    const style = getComputedStyle(element);
                    return rect.width > 0 && rect.height > 0
                        && style.display !== 'none' && style.visibility !== 'hidden';
                };
                const overlays = Array.from(document.querySelectorAll(
                    '.TUXModal-overlay[data-transition-status="open"]'
                )).filter(visible);
                const overlay = overlays[overlays.length - 1];
                if (!overlay || overlay.querySelector('.modal-form .item-label .item-switch')) return false;
                const buttons = Array.from(overlay.querySelectorAll(
                    'button.TUXButton--primary, button[data-type="primary"]'
                )).filter(button => visible(button)
                    && !button.disabled && button.getAttribute('aria-disabled') !== 'true')
                  .sort((a, b) => b.getBoundingClientRect().y - a.getBoundingClientRect().y);
                if (!buttons.length) return false;
                buttons[0].click();
                return true;
            }"""
        )
        if clicked:
            page.wait_for_timeout(800)
        return bool(clicked)
    except Exception:
        return False


def set_tiktok_ai_label(page: Any, enabled: bool) -> bool:
    if not enabled:
        return False
    try:
        advanced = page.locator('[data-e2e="advanced_settings_container"]')
        if advanced.count() > 0 and "collapsed" in str(advanced.first.get_attribute("class") or ""):
            advanced.first.evaluate("el => (el.querySelector('.more-btn') || el).click()")
        deadline = time.monotonic() + 5
        state = None
        while time.monotonic() < deadline and not state:
            state = page.evaluate(
                """() => {
                    const container = document.querySelector('[data-e2e="aigc_container"]');
                    const input = container && container.querySelector('input[role="switch"]');
                    if (!container || !input) return null;
                    container.scrollIntoView({ block: 'center', inline: 'nearest' });
                    return { checked: Boolean(input.checked), disabled: Boolean(input.disabled) };
                }"""
            )
            if not state:
                page.wait_for_timeout(250)
        if not state or state.get("disabled"):
            return False
        if state.get("checked"):
            return True
        clicked = page.evaluate(
            """() => {
                const input = document.querySelector('[data-e2e="aigc_container"] input[role="switch"]');
                const control = input && input.closest('.Switch__content');
                if (!input || !control) return false;
                control.click();
                return true;
            }"""
        )
        if not clicked:
            return False
        page.wait_for_timeout(500)
        confirm_tiktok_ai_disclosure_dialog(page)
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if page.locator('[data-e2e="aigc_container"] input[role="switch"]').is_checked():
                return True
            page.wait_for_timeout(200)
        return False
    except Exception:
        return False


def confirm_tiktok_music_copyright_stop(page: Any) -> None:
    title_pattern = re.compile(
        r"^(?:Stop (?:the )?(?:(?:music )?copyright check(?:ing)?|checking (?:music )?copyright)|"
        r"Hentikan (?:pemeriksaan|semakan) hak cipta(?: muzik)?|"
        r"(?:Itigil|Ihinto) (?:ang )?(?:pag[- ]?check|pagsusuri) (?:ng |sa )?"
        r"(?:copyright|karapatang[- ]ari)(?: ng musika)?)\?$", re.I
    )
    stop_pattern = re.compile(r"^(?:Stop|Berhenti|Hentikan|Itigil|Ihinto)$", re.I)
    title = page.get_by_text(title_pattern).filter(visible=True)
    if not title.count():
        return
    dialog = title.locator("xpath=ancestor::*[.//button][1]")
    stop = dialog.get_by_role("button", name=stop_pattern).filter(visible=True)
    if stop.count() != 1:
        raise RuntimeError("版权检查确认框未找到唯一的停止按钮，未自动确认")
    stop.click(timeout=5000)
    dialog.wait_for(state="hidden", timeout=5000)


def disable_tiktok_switch(page: Any, labels: tuple[str, ...]) -> bool:
    found_label = False
    try:
        confirm_tiktok_music_copyright_stop(page)
        for text in labels:
            matches = page.get_by_text(text, exact=True)
            for index in range(matches.count()):
                label = matches.nth(index)
                if not label.is_visible():
                    continue
                found_label = True
                containers = label.locator(
                    "xpath=ancestor::*[.//span[@data-part='thumb']][1]"
                )
                if containers.count() == 0:
                    continue
                container = containers.first
                thumbs = container.locator("span[data-part='thumb']")
                if thumbs.count() == 0:
                    continue
                thumb = thumbs.first
                state = str(thumb.get_attribute("data-state") or "").lower()
                checked_class = "Switch__thumb--checked-true" in str(
                    thumb.get_attribute("class") or ""
                )
                if state != "checked" and not checked_class:
                    return True

                controls = container.locator(".Switch__content")
                control = controls.first if controls.count() > 0 else thumb.locator("xpath=..")
                control.scroll_into_view_if_needed()
                try:
                    control.click()
                except Exception:
                    # The first-use layers may have appeared after the editor was ready.
                    dismiss_tiktok_upload_preview_dialog(page)
                page.wait_for_timeout(500)
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    confirm_tiktok_music_copyright_stop(page)
                    state = str(thumb.get_attribute("data-state") or "").lower()
                    checked_class = "Switch__thumb--checked-true" in str(
                        thumb.get_attribute("class") or ""
                    )
                    if state != "checked" and not checked_class:
                        return True
                    # Content Check Lite can finish and re-render at the exact
                    # moment we click. Retry while it is still checked so a
                    # transient TikTok state change cannot swallow the click.
                    try:
                        control.click()
                    except Exception:
                        dismiss_tiktok_upload_preview_dialog(page)
                    page.wait_for_timeout(500)
                return False
        return not found_label
    except Exception:
        return False


def disable_tiktok_music_copyright_check(page: Any) -> bool:
    return disable_tiktok_switch(
        page,
        (
            "Music copyright check",
            "音乐版权检查",
            "Music copyright",
            "Pag-check sa copyright ng musika",
            "Pemeriksaan hak cipta musik",
            "Semakan hak cipta muzik",
            "Kiểm tra bản quyền nhạc",
        ),
    )


def disable_tiktok_content_quick_check(page: Any) -> bool:
    return disable_tiktok_switch(
        page,
        (
            "内容快速检查",
            "Quick content check",
            "Content check lite",
            "Content Check Lite",
            "Pag-check ng content lite",
            "Pemeriksaan konten Lite",
            "Pemeriksaan konten ringan",
            "Semakan kandungan Lite",
            "Semakan Kandungan Lite",
            "Semakan kandungan ringkas",
            "Kiểm tra Nội dung Lite",
            "Kiểm tra nội dung Lite",
            "Kiểm tra nội dung nhanh",
            "Kiểm tra nhanh nội dung",
        ),
    )


def tiktok_body_text(page: Any) -> str:
    return page.locator("body").inner_text(timeout=5000)


def visible_tiktok_buttons(page: Any) -> list[dict[str, Any]]:
    return page.evaluate(
        """() => Array.from(document.querySelectorAll('button')).map((button, index) => {
            const rect = button.getBoundingClientRect();
            const style = getComputedStyle(button);
            return {
                index,
                text: (button.innerText || button.textContent || '').trim(),
                x: rect.x,
                y: rect.y,
                w: rect.width,
                h: rect.height,
                disabled: Boolean(button.disabled),
                visible: rect.width > 0 && rect.height > 0 && style.display !== 'none' && style.visibility !== 'hidden'
            };
        }).filter(item => item.visible)"""
    )


def click_tiktok_button_index(page: Any, index: int) -> bool:
    return bool(
        page.evaluate(
            """index => {
                const button = document.querySelectorAll('button')[index];
                if (!button) return false;
                button.scrollIntoView({ block: 'center', inline: 'center' });
                button.click();
                return true;
            }""",
            index,
        )
    )


def click_visible_tiktok_button(page: Any, text: str, *, rightmost: bool = True) -> dict[str, Any] | None:
    candidates = [
        item
        for item in visible_tiktok_buttons(page)
        if item["text"] == text and not item["disabled"] and item["x"] > 80
    ]
    if not candidates:
        return None
    if rightmost:
        target = sorted(candidates, key=lambda item: (item["y"], item["x"]))[-1]
    else:
        target = sorted(candidates, key=lambda item: (item["y"], item["x"]))[0]
    click_tiktok_button_index(page, int(target["index"]))
    page.wait_for_timeout(1200)
    return target


def click_tiktok_dialog_primary_button(page: Any) -> bool:
    # A delayed onboarding prompt must never be confirmed as a product/post action.
    dismissed_onboarding = dismiss_tiktok_upload_preview_dialog(page)
    clicked = page.evaluate(
        """afterOnboarding => {
            const candidates = Array.from(document.querySelectorAll('button.TUXButton--primary')).filter(button => {
                const dialog = button.closest('[role="dialog"], [aria-modal="true"], .TUXModal-content');
                return (!afterOnboarding || dialog) && !button.closest('.tutorial-tooltip')
                    && !dialog?.querySelector('.modal-form .item-label .item-switch');
            }).map(button => {
                const rect = button.getBoundingClientRect();
                const style = getComputedStyle(button);
                const hit = document.elementFromPoint(rect.x + rect.width / 2, rect.y + rect.height / 2);
                return {
                    button,
                    rect,
                    visible: rect.width > 0 && rect.height > 0 && style.display !== 'none' && style.visibility !== 'hidden',
                    topmost: Boolean(hit && (hit === button || button.contains(hit))),
                    disabled: Boolean(button.disabled) || button.getAttribute('aria-disabled') === 'true'
                };
            }).filter(item => item.visible && item.topmost && !item.disabled)
              .sort((a, b) => b.rect.y - a.rect.y || b.rect.x - a.rect.x);
            const chosen = candidates[0];
            if (!chosen) return false;
            chosen.button.click();
            return true;
        }""",
        dismissed_onboarding,
    )
    if clicked:
        page.wait_for_timeout(800)
    return bool(clicked)


def confirm_tiktok_product_name(page: Any, short_name: str) -> None:
    from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

    label = re.compile(
        r"^(?:Product name|Nama produk|Pangalan ng produkto|商品名称|商品名稱|商品名|"
        r"Tên sản phẩm|ชื่อสินค้า|Nombre del producto)$", re.I
    )
    add = re.compile(r"^(?:Add|Tambah|Tambahkan|Idagdag|Magdagdag|添加|新增|Thêm|เพิ่ม|Agregar|Añadir)$", re.I)
    # The link-type dialog can remain visible behind the product-name dialog.
    dialog = page.get_by_role("dialog").filter(has=page.get_by_role("textbox", name=label))
    name_input = dialog.get_by_role("textbox", name=label).filter(visible=True)
    try:
        name_input.fill(short_name, timeout=TIKTOK_PRODUCT_NAME_TIMEOUT_MS)
    except PlaywrightTimeoutError as exc:
        raise RuntimeError("等待商品名称输入框可编辑超时，未添加商品") from exc
    if name_input.input_value(timeout=3000).strip() != short_name:
        raise RuntimeError("商品简称没有完整写入")
    try:
        dialog.get_by_role("button", name=add).click(timeout=min(TIKTOK_PRODUCT_NAME_TIMEOUT_MS, 10000))
        dialog.wait_for(state="hidden", timeout=15000)
    except PlaywrightTimeoutError as exc:
        raise RuntimeError("商品名称确认弹窗未能完成添加，停止发布") from exc


def click_main_add_link_button(page: Any) -> bool:
    container = page.locator('[data-e2e="anchor_container"]')
    if container.count() != 1:
        return False
    container.first.evaluate("el => el.scrollIntoView({ block: 'center', inline: 'nearest' })")
    button = container.first.locator('button:has([data-testid="Plus"])')
    if button.count() != 1 or not button.first.is_enabled():
        return False
    button.first.evaluate("el => el.click()")
    page.wait_for_timeout(1500)
    return True


def fill_tiktok_product_search(page: Any, product_id: str) -> None:
    deadline = time.monotonic() + 15
    search = None
    while time.monotonic() < deadline:
        candidates = page.locator('.TUXInputBox:has(.product-search-icon) input.TUXTextInputCore-input')
        if candidates.count() == 1 and candidates.first.is_visible() and candidates.first.is_enabled():
            search = candidates.first
            break
        page.wait_for_timeout(250)
    if not search:
        raise RuntimeError("商品选择页没有找到搜索框")
    search.fill(product_id)
    if str(search.input_value()).strip() != product_id:
        raise RuntimeError("商品 ID 没有完整写入搜索框")
    search.evaluate("input => input.closest('.TUXInputBox').querySelector('.product-search-icon').click()")
    page.wait_for_timeout(800)


def select_tiktok_product_row(page: Any, product_id: str) -> str:
    deadline = time.monotonic() + 15
    result = None
    while time.monotonic() < deadline:
        result = page.evaluate(
            """productId => {
                const textNodes = Array.from(document.querySelectorAll('body *'));
                const idNode = textNodes.find(el => (el.innerText || el.textContent || '').trim() === productId);
                if (!idNode) return null;
                let root = idNode;
                let radio = null;
                while (root && root !== document.body) {
                    radio = root.querySelector && root.querySelector('input[type="radio"]');
                    if (radio) break;
                    root = root.parentElement;
                }
                if (!radio) return null;
                radio.click();
                return { selected: Boolean(radio.checked), name: radio.name || radio.value || '' };
            }""",
            product_id,
        )
        if result and result.get("selected"):
            break
        page.wait_for_timeout(300)
    if not result or not result.get("selected"):
        raise RuntimeError(f"没有在 TikTok 商品列表里找到商品 ID：{product_id}")
    return str(result.get("name") or product_id)


def add_tiktok_product_link(page: Any, product_id: str, product_short_name: str) -> dict[str, Any]:
    if not product_id:
        raise ValueError("商品 ID 不能为空")
    product_short_name = product_short_name.strip()
    if not product_short_name:
        raise ValueError("没有配置当前产品和国家的商品简称")
    if len(product_short_name) > 30:
        raise ValueError("商品简称不能超过 30 个字符")
    if not click_main_add_link_button(page):
        raise RuntimeError("没有找到商品链接区域的添加按钮")
    if not click_tiktok_dialog_primary_button(page):
        raise RuntimeError("链接类型弹窗没有找到主操作按钮")

    fill_tiktok_product_search(page, product_id)
    product_name = select_tiktok_product_row(page, product_id)
    if not click_tiktok_dialog_primary_button(page):
        raise RuntimeError("商品选择页没有找到主操作按钮")

    confirm_tiktok_product_name(page, product_short_name)

    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        anchor = page.locator('[data-e2e="anchor_container"]')
        if anchor.count() == 1 and product_short_name in anchor.first.inner_text(timeout=3000):
            return {
                "product_linked": True,
                "product_name": product_short_name,
                "source_product_name": product_name,
            }
        page.wait_for_timeout(300)
    raise RuntimeError("商品链接流程完成后没有在页面确认到商品简称")


def ensure_tiktok_public_visibility(page: Any) -> bool:
    try:
        trigger = page.locator('[data-e2e="video_visibility_container"] button[role="combobox"]')
        if trigger.count() != 1:
            return False
        trigger.first.evaluate("el => el.click()")
        page.wait_for_timeout(300)
        state = page.evaluate(
            """() => {
                const options = Array.from(document.querySelectorAll('[role="option"]'));
                const publicOption = options.find(option =>
                    (option.getAttribute('data-value') || '').replaceAll('"', '') === '0'
                );
                if (!publicOption) return null;
                const selected = publicOption.getAttribute('aria-selected') === 'true';
                if (!selected) publicOption.click();
                return { selected };
            }"""
        )
        if not state:
            return False
        if state.get("selected"):
            trigger.first.evaluate("el => el.click()")
            return True
        page.wait_for_timeout(300)
        trigger.first.evaluate("el => el.click()")
        page.wait_for_timeout(300)
        verified = bool(
            page.evaluate(
                """() => Array.from(document.querySelectorAll('[role="option"]')).some(option =>
                    (option.getAttribute('data-value') || '').replaceAll('"', '') === '0' &&
                    option.getAttribute('aria-selected') === 'true'
                )"""
            )
        )
        trigger.first.evaluate("el => el.click()")
        return verified
    except Exception:
        return False


def raise_for_tiktok_upload_error(page: Any) -> None:
    titles = page.get_by_text(re.compile(
        r"^(?:Hindi ma-upload|Couldn['’]t upload(?: video)?|Unable to upload(?: video)?|"
        r"Could not upload(?: video)?|Tidak (?:dapat|bisa) mengunggah(?: video)?|"
        r"Gagal mengunggah(?: video)?|Tidak dapat memuat naik(?: video)?|"
        r"Gagal memuat naik(?: video)?|无法上传|上传失败)[.!。]?$", re.I
    )).filter(visible=True)
    if not titles.count():
        return
    title = titles.first
    dialog = title.locator(
        "xpath=ancestor::*[@role='dialog' or "
        "contains(concat(' ', normalize-space(@class), ' '), ' TUXModal-overlay ')][1]"
    )
    detail = (dialog if dialog.count() else title).inner_text(timeout=2000)
    raise RuntimeError(f"TikTok 视频上传失败，未发布：{' '.join(detail.split())[:600]}")


def wait_for_tiktok_upload_complete(
    page: Any, timeout_seconds: int = TIKTOK_UPLOAD_TIMEOUT_SECONDS
) -> bool:
    deadline = time.monotonic() + timeout_seconds
    next_onboarding_check = 0.0
    while time.monotonic() < deadline:
        raise_for_tiktok_upload_error(page)
        complete = page.evaluate(
            """() => {
                const container = document.querySelector('[data-e2e="upload_status_container"]');
                return Boolean(container && (
                    container.querySelector('.info-status.success') ||
                    container.querySelector('.info-progress.success') ||
                    container.querySelector('[data-testid="CheckCircleFill"]')
                ));
            }"""
        )
        if complete:
            return True
        if time.monotonic() >= next_onboarding_check:
            dismiss_tiktok_upload_preview_dialog(page)
            next_onboarding_check = time.monotonic() + 2
        page.wait_for_timeout(500)
    return False


def click_tiktok_publish_button(page: Any) -> dict[str, Any]:
    page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
    page.wait_for_timeout(800)
    button = page.locator('[data-e2e="post_video_button"]')
    if button.count() != 1:
        raise RuntimeError("没有找到 TikTok 底部发布按钮")
    if not button.first.is_enabled() or button.first.get_attribute("aria-disabled") == "true":
        raise RuntimeError("TikTok 发布按钮当前不可用")
    button.first.evaluate("el => el.click()")
    deadline = datetime.now().timestamp() + 90
    last_url = page.url
    confirmation_clicked = False
    while datetime.now().timestamp() < deadline:
        page.wait_for_timeout(500)
        if not confirmation_clicked and click_tiktok_dialog_primary_button(page):
            confirmation_clicked = True
        text = tiktok_body_text(page)
        last_url = page.url
        if "เผยแพร่วิดีโอแล้ว" in text or "/tiktokstudio/content" in last_url:
            return {
                "published": True,
                "url": last_url,
                "confirmation_clicked": confirmation_clicked,
            }
        if "คุณแน่ใจหรือไม่ว่าต้องการออก" in text:
            click_visible_tiktok_button(page, "ยกเลิก")
            raise RuntimeError("误触离开确认弹窗，已取消，没有发布")
    raise RuntimeError(f"TikTok 发布后没有返回成功状态，当前页面：{last_url}")


def close_confirmed_tiktok_publish_page(page: Any, timeout_seconds: int = 10) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_seconds
    last_url = ""
    while True:
        try:
            last_url = str(page.url or "")
            if "/tiktokstudio/content" in last_url:
                page.close()
                return {"publish_page_closed": True, "publish_page_url": last_url}
        except Exception:
            break
        if time.monotonic() >= deadline:
            break
        page.wait_for_timeout(250)
    return {"publish_page_closed": False, "publish_page_url": last_url}


def append_publish_record(
    video_path: Path,
    profile_id: str,
    product_id: str,
    ai_generated: bool,
    visibility: str,
    publish_mode: str = "auto",
    attach_product: bool = True,
) -> dict[str, Any]:
    records = load_publish_records()
    config = load_publish_config()
    libraries = load_title_library()
    videos = scan_finished_videos(libraries, records)
    video = next((item for item in videos if item["path"] == video_path.as_posix()), None)
    account = (config.get("accounts") or {}).get(profile_id) or {}
    if not account:
        try:
            account = next(
                (
                    profile
                    for profile in list_bitbrowser_profiles().get("profiles", [])
                    if profile.get("id") == profile_id
                ),
                {},
            )
        except Exception:
            account = {}
    country = ((video or {}).get("countries") or [account.get("country", "")])[0] or ""
    record = {
        "status": "published",
        "platform": "tiktok",
        "video_path": video_path.as_posix(),
        "video_name": video_path.name,
        "product_code": (video or {}).get("product_code", ""),
        "country": country,
        "profile_id": profile_id,
        "account_name": account.get("name", ""),
        "store_name": account.get("store_name", ""),
        "account_type": account.get("account_type", ""),
        "product_id": product_id,
        "attach_product": attach_product,
        "publish_mode": publish_mode,
        "ai_generated": ai_generated,
        "visibility": visibility,
        "published_at": datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %z"),
    }
    records.append(record)
    save_publish_records(records)
    return record


def publish_tiktok_video(
    profile_id: str,
    video_value: str,
    caption: str,
    product_id: str,
    product_short_name: str,
    ai_generated: bool = True,
    visibility: str = "public",
    execution_mode: str = "visible",
    attach_product: bool = True,
) -> dict[str, Any]:
    if visibility != "public":
        raise ValueError("当前脚本只允许发布为所有人可见")
    result = prepare_tiktok_upload(profile_id, video_value, caption, ai_generated, execution_mode)
    if caption and not result.get("caption_filled"):
        raise RuntimeError("视频已选择，但文案没有被完整替换，停止发布")
    expected_caption = result["caption"]

    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError("当前 Python 环境缺少 playwright，无法接管浏览器窗口") from exc

    video_path = safe_video_path(video_value)
    playwright = sync_playwright().start()
    try:
        browser = connect_bitbrowser_cdp(playwright, profile_id, execution_mode)
        context = browser.contexts[0] if browser.contexts else browser.new_context()
        page = find_tiktok_upload_page(context) or context.new_page()
        page.bring_to_front()
        dismiss_tiktok_upload_preview_dialog(page)
        caption_input = visible_tiktok_caption_input(page)
        current_caption = caption_text(caption_input) if caption_input else ""
        if caption and (not caption_input or not captions_match(current_caption, expected_caption)):
            raise RuntimeError(f"发布文案不匹配，停止发布。当前文案：{current_caption}")
        hashtags = re.findall(r"(?<!\S)#[^\s#]+", expected_caption)
        if caption and not tiktok_hashtags_are_mentions(caption_input, hashtags):
            raise RuntimeError("发布文案中的标签与已确认的 TikTok 话题不一致，停止发布")
        product_result = (
            add_tiktok_product_link(page, product_id, product_short_name)
            if attach_product
            else {"product_linked": False}
        )
        if ai_generated and not set_tiktok_ai_label(page, True):
            raise RuntimeError("AI 标识未确认开启，停止发布")
        if not ensure_tiktok_public_visibility(page):
            raise RuntimeError("可见性不是所有人，停止发布")
        if not disable_tiktok_music_copyright_check(page):
            raise RuntimeError("Music copyright check 未能关闭，停止发布")
        if not disable_tiktok_content_quick_check(page):
            raise RuntimeError("内容快速检查未能关闭，停止发布")
        if not wait_for_tiktok_upload_complete(page):
            raise RuntimeError("等待视频上传完成已超过 15 分钟，停止发布。请检查 TikTok 上传进度和网络。")
        dismiss_tiktok_upload_preview_dialog(page)
        publish_result = click_tiktok_publish_button(page)
        record = append_publish_record(
            video_path,
            profile_id,
            product_id,
            ai_generated,
            visibility,
            "auto",
            attach_product,
        )
        close_result = close_confirmed_tiktok_publish_page(page)
        return {
            **result,
            **product_result,
            **publish_result,
            **close_result,
            "record": record,
            "message": "已完成 TikTok 发布、写入本地发布记录，并关闭本次发布页面。"
            if close_result["publish_page_closed"]
            else "已完成 TikTok 发布并写入本地发布记录，但发布页面未自动关闭，请人工检查。",
        }
    finally:
        playwright.stop()


def prepare_tiktok_upload(
    profile_id: str,
    video_value: str,
    caption: str,
    ai_generated: bool = True,
    execution_mode: str = "visible",
) -> dict[str, Any]:
    if not profile_id:
        raise ValueError("请选择一个比特浏览器窗口")
    video_path = safe_video_path(video_value)
    if not video_path.exists() or not video_path.is_file():
        raise ValueError("视频文件不存在")

    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError("当前 Python 环境缺少 playwright，无法接管浏览器窗口") from exc

    playwright = sync_playwright().start()
    try:
        browser = connect_bitbrowser_cdp(playwright, profile_id, execution_mode)
        context = browser.contexts[0] if browser.contexts else browser.new_context()
        page = context.new_page()
        page.goto(TIKTOK_UPLOAD_URL, wait_until="domcontentloaded", timeout=60000)
        page.bring_to_front()
        try:
            upload_page_ready = wait_for_tiktok_upload_ready(page, timeout_ms=30000)
        except RuntimeError:
            page.goto(TIKTOK_UPLOAD_FALLBACK_URL, wait_until="domcontentloaded", timeout=60000)
        upload_page_ready = wait_for_tiktok_upload_ready(page)
        local_draft_discarded = discard_tiktok_local_draft(page)
        if local_draft_discarded:
            upload_page_ready = wait_for_tiktok_upload_ready(page, timeout_ms=30000)
        upload_method = select_tiktok_video(page, video_path)
        upload_started = wait_for_tiktok_upload_state(page)
        dismiss_tiktok_upload_preview_dialog(page)
        # Disable the pre-publish recommendation check as soon as its switch
        # appears. Waiting until product/caption setup is complete gives fast
        # checks time to finish and can make TikTok ignore the first click.
        content_quick_check_disabled = disable_tiktok_content_quick_check(page)
        music_copyright_check_disabled = disable_tiktok_music_copyright_check(page)
        caption_pre_filled = False
        upload_complete = wait_for_tiktok_upload_complete(page) if caption else False
        if caption and not upload_complete:
            raise RuntimeError("等待视频上传完成已超过 15 分钟，尚未填写文案。请检查 TikTok 上传进度和网络。")
        if upload_complete:
            page.wait_for_timeout(1500)
            dismiss_tiktok_upload_preview_dialog(page)
        caption_result = fill_tiktok_caption(page, caption) if upload_complete else None
        if caption and upload_complete and caption_result is None:
            page.wait_for_timeout(1000)
            caption_result = fill_tiktok_caption(page, caption)
        if caption and caption_result is None:
            raise RuntimeError("视频已确认上传完成，但无法核对描述框正文或安全清理未识别标签。")
        ai_label_set = False
        page.bring_to_front()
        return {
            "ok": True,
            "message": "已打开 TikTok 上传页并选择视频。请人工确认页面状态后点击发布。"
            if upload_started
            else "已尝试选择视频，但没有检测到 TikTok 上传状态变化。请检查页面是否弹出文件选择或权限提示。",
            "profile_id": profile_id,
            "video_path": video_path.as_posix(),
            "upload_method": upload_method,
            "upload_page_ready": upload_page_ready,
            "local_draft_discarded": local_draft_discarded,
            "upload_started": upload_started,
            "content_quick_check_disabled": content_quick_check_disabled,
            "music_copyright_check_disabled": music_copyright_check_disabled,
            "upload_complete": upload_complete,
            "caption_pre_filled": caption_pre_filled,
            "caption_filled": caption_result is not None,
            **(caption_result or {"caption": "", "skipped_hashtags": []}),
            "ai_generated": ai_generated,
            "execution_mode": execution_mode,
            "ai_label_set": ai_label_set,
            "tiktok_upload_url": TIKTOK_UPLOAD_URL,
        }
    finally:
        playwright.stop()


def serve_video(handler: BaseHTTPRequestHandler, path: Path) -> None:
    file_size = path.stat().st_size
    content_type = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
    range_header = handler.headers.get("Range", "")
    start = 0
    end = file_size - 1
    status = 200
    match = re.match(r"bytes=(\d*)-(\d*)", range_header)
    if match:
        status = 206
        if match.group(1):
            start = int(match.group(1))
        if match.group(2):
            end = min(int(match.group(2)), file_size - 1)
    length = max(0, end - start + 1)
    handler.send_response(status)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Accept-Ranges", "bytes")
    handler.send_header("Content-Length", str(length))
    if status == 206:
        handler.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
    handler.end_headers()
    try:
        with path.open("rb") as file:
            file.seek(start)
            remaining = length
            while remaining > 0:
                chunk = file.read(min(1024 * 1024, remaining))
                if not chunk:
                    break
                handler.wfile.write(chunk)
                remaining -= len(chunk)
    except (BrokenPipeError, ConnectionResetError):
        return


def video_thumbnail_path(path: Path) -> Path:
    stat = path.stat()
    cache_key = hashlib.sha256(
        f"{THUMBNAIL_VERSION}:{path.as_posix()}:{stat.st_size}:{stat.st_mtime_ns}".encode("utf-8")
    ).hexdigest()[:24]
    cache_dir = THUMBNAIL_ROOT / cache_key
    thumbnail = cache_dir / "first-frame.png"
    if thumbnail.is_file():
        return thumbnail
    cache_dir.mkdir(parents=True, exist_ok=True)
    result = subprocess.run(
        [
            str(ffmpeg_path()),
            "-y",
            "-i",
            str(path),
            "-frames:v",
            "1",
            "-vf",
            "scale=-2:480",
            str(thumbnail),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=30,
        check=False,
    )
    if result.returncode != 0 or not thumbnail.is_file():
        raise RuntimeError("生成视频封面失败")
    return thumbnail


def serve_video_thumbnail(handler: BaseHTTPRequestHandler, path: Path) -> None:
    thumbnail = video_thumbnail_path(path)
    file_size = thumbnail.stat().st_size
    handler.send_response(200)
    handler.send_header("Content-Type", "image/png")
    handler.send_header("Content-Length", str(file_size))
    handler.send_header("Cache-Control", "public, max-age=31536000, immutable")
    handler.end_headers()
    try:
        with thumbnail.open("rb") as file:
            while chunk := file.read(256 * 1024):
                handler.wfile.write(chunk)
    except (BrokenPipeError, ConnectionResetError):
        return


def delete_finished_video(video_value: str) -> dict[str, Any]:
    path = safe_video_path(video_value)
    if not path.exists() or not path.is_file():
        raise ValueError("视频文件不存在")
    path.unlink()
    return {"ok": True, "deleted_path": path.as_posix()}


def display_path(path: Path) -> str:
    try:
        return path.resolve().relative_to(Path.home()).as_posix()
    except ValueError:
        return path.as_posix()


def heading(line: str) -> tuple[int, str] | None:
    match = re.match(r"^(#{1,6})\s+(.+?)\s*$", line.strip())
    if not match:
        return None
    return len(match.group(1)), match.group(2).strip()


def parse_title_tag_range(lines: list[str], start: int, end: int) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    for raw_line in lines[start:end]:
        line = raw_line.strip()
        match = re.match(r"^(\d+)[\.、]\s*(.+)$", line)
        if match:
            content = match.group(2).strip()
            tags = re.findall(r"#[^\s#]+", content)
            text = re.sub(r"\s*#[^\s#]+", "", content).strip()
            current = {
                "index": match.group(1),
                "text": text,
                "language": "",
                "tags": tags[:5],
                "translation": "",
                "tag_translation": "",
                "full_text": content,
            }
            rows.append(current)
            continue
        if current and (line.startswith("中文翻译：") or line.startswith("中文翻译:")):
            current["translation"] = re.split(r"[:：]", line, maxsplit=1)[-1].strip()
            continue
        if current and (line.startswith("标签翻译：") or line.startswith("标签翻译:")):
            current["tag_translation"] = re.split(r"[:：]", line, maxsplit=1)[-1].strip()
            continue
        if current and line and not line.startswith("#") and not line.startswith("|"):
            current["translation"] = line
            continue
        if not line.startswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if not cells or cells[0] in {"#", "---"} or set(cells[0]) <= {"-", ":"}:
            continue
        if len(cells) >= 8:
            tags = cells[3:8]
            rows.append(
                {
                    "index": cells[0],
                    "text": cells[1],
                    "language": cells[2],
                    "tags": tags,
                    "translation": cells[8] if len(cells) > 8 else "",
                    "tag_translation": "",
                    "full_text": " ".join([cells[1], *[tag for tag in tags if tag]]).strip(),
                }
            )
    return rows


def parse_country_heading(text: str) -> tuple[str, str] | None:
    normalized = re.sub(r"^国家\s*[:：]\s*", "", text.strip())
    match = re.match(r"(.+?)\s*\(([A-Za-z]{2})\)\s*$", normalized)
    if match:
        code = match.group(2).upper()
        return code, match.group(1).strip()
    match = re.match(r"([A-Za-z]{2})\s*[｜|/\-]\s*(.+)$", normalized)
    if match:
        code = match.group(1).upper()
        return code, match.group(2).strip()
    code = normalized.upper()
    if code in COUNTRY_NAMES:
        return code, COUNTRY_NAMES[code]
    return None


def parse_country_libraries(lines: list[str]) -> list[dict[str, Any]]:
    country_libraries: list[dict[str, Any]] = []
    index = 0
    while index < len(lines):
        parsed_heading = heading(lines[index])
        if not parsed_heading or parsed_heading[0] != 2:
            index += 1
            continue
        country = parse_country_heading(parsed_heading[1])
        if not country:
            index += 1
            continue
        code, name = country
        section_end = index + 1
        while section_end < len(lines):
            next_heading = heading(lines[section_end])
            if next_heading and next_heading[0] <= 2:
                break
            section_end += 1
        items: list[dict[str, Any]] = []
        child_index = index + 1
        while child_index < section_end:
            child_heading = heading(lines[child_index])
            if child_heading and child_heading[1] == "标题标签池":
                table_end = child_index + 1
                while table_end < section_end:
                    next_heading = heading(lines[table_end])
                    if next_heading and next_heading[0] <= child_heading[0]:
                        break
                    table_end += 1
                items = parse_title_tag_range(lines, child_index + 1, table_end)
                child_index = table_end
                continue
            child_index += 1
        country_libraries.append({"code": code, "name": name, "items": items})
        index = section_end
    return country_libraries


def parse_title_file(path: Path) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8", errors="ignore")
    lines = text.splitlines()
    product = ""
    title = ""
    code = path.stem.split("-", 1)[0]
    in_frontmatter = False
    if lines and lines[0].strip() == "---":
        in_frontmatter = True
        for line in lines[1:]:
            if line.strip() == "---":
                break
            if ":" not in line:
                continue
            key, value = line.split(":", 1)
            value = value.strip().strip('"')
            if key.strip() == "product":
                product = value
            elif key.strip() == "title":
                title = value
    match = re.search(r"项目代码\*\*:\s*([A-Za-z0-9_-]+)", text)
    if match:
        code = match.group(1).strip()
    if not product and "-" in path.stem:
        product = path.stem.split("-", 1)[1]
    country_libraries = parse_country_libraries(lines)
    return {
        "key": path.stem,
        "code": code,
        "name": product or path.stem,
        "title": title or path.stem,
        "path": path.as_posix(),
        "display_path": display_path(path),
        "country_libraries": country_libraries,
        "by_country": {item["code"]: item for item in country_libraries},
    }


def load_title_library() -> dict[str, dict[str, Any]]:
    libraries: dict[str, dict[str, Any]] = {}
    if not TITLE_LIBRARY_ROOT.exists():
        return libraries
    for path in sorted(TITLE_LIBRARY_ROOT.glob("*.md"), key=lambda item: item.name.lower()):
        if path.name.startswith("_"):
            continue
        try:
            library = parse_title_file(path)
        except OSError:
            continue
        libraries[library["key"]] = library
    return libraries


def extract_countries(filename: str, product_key: str) -> list[str]:
    stem = Path(filename).stem
    prefix_match = re.search(re.escape(product_key) + r"-(.+)$", stem)
    if not prefix_match:
        return []
    for token in prefix_match.group(1).split("-"):
        code = token.strip().upper()
        if code in COUNTRY_NAMES:
            return [code]
        break
    return []


def scan_finished_videos(libraries: dict[str, dict[str, Any]], records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    videos: list[dict[str, Any]] = []
    if not FINISHED_VIDEO_ROOT.exists():
        return videos
    published_records = video_record_index(records)
    paths = sorted(
        (
            path
            for path in FINISHED_VIDEO_ROOT.rglob("*")
            if path.is_file() and path.suffix.lower() in VIDEO_EXTENSIONS
        ),
        key=lambda item: item.as_posix().lower(),
    )
    flat_identities = {
        video_identity(path)
        for path in paths
        if len(path.relative_to(FINISHED_VIDEO_ROOT).parts) == 2
    }
    for path in paths:
        product_key = path.parent.name
        identity = video_identity(path)
        relative_parts = path.relative_to(FINISHED_VIDEO_ROOT).parts
        is_flat_layout = len(relative_parts) == 2
        if not is_flat_layout and identity in flat_identities:
            continue
        library = libraries.get(product_key)
        if library is None and "-" in product_key:
            code = product_key.split("-", 1)[0]
            library = next((item for item in libraries.values() if item.get("code") == code), None)
        countries = extract_countries(path.name, product_key)
        stat = path.stat()
        workflow = relative_parts[0] if len(relative_parts) > 3 else ""
        date = (
            datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d")
            if is_flat_layout
            else relative_parts[1] if len(relative_parts) > 3 else ""
        )
        stem_parts = path.stem.split("-")
        videos.append(
            {
                "id": path.as_posix(),
                "name": path.name,
                "path": path.as_posix(),
                "display_path": display_path(path),
                "product_key": product_key,
                "product_code": (product_key.split("-", 1)[0] if "-" in product_key else product_key).upper(),
                "product_name": library["name"] if library else product_key.split("-", 1)[-1],
                "workflow": workflow,
                "date": date,
                "mode": stem_parts[1] if len(stem_parts) > 1 else "",
                "countries": countries,
                "country_names": [COUNTRY_NAMES.get(code, code) for code in countries],
                "size_mb": round(stat.st_size / 1024 / 1024, 1),
                "modified": datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M"),
                "video_url": "/api/video?path=" + urllib.parse.quote(path.as_posix()),
                "thumbnail_url": (
                    "/api/video/thumbnail?path="
                    + urllib.parse.quote(path.as_posix())
                    + "&v="
                    + THUMBNAIL_VERSION
                ),
                "has_title_library": library is not None,
                **video_publish_fields(path, published_records),
            }
        )
    return videos


def build_products(videos: list[dict[str, Any]], libraries: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    products: dict[str, dict[str, Any]] = {}
    for key, library in libraries.items():
        products[key] = {
            "key": key,
            "code": library["code"],
            "name": library["name"],
            "video_count": 0,
            "countries": [],
            "title_count": max([len(item["items"]) for item in library["country_libraries"]] or [0]),
            "tag_count": 5,
            "library": library,
        }
    for video in videos:
        key = video["product_key"]
        product = products.setdefault(
            key,
            {
                "key": key,
                "code": video["product_code"],
                "name": video["product_name"],
                "video_count": 0,
                "countries": [],
                "title_count": 0,
                "tag_count": 0,
                "library": None,
            },
        )
        product["video_count"] += 1
        for code in video["countries"]:
            if code not in product["countries"]:
                product["countries"].append(code)
    return sorted(products.values(), key=lambda item: (-item["video_count"], item["key"].lower()))


def state_for_client() -> dict[str, Any]:
    libraries = load_title_library()
    publish_config = load_publish_config()
    publish_records = load_publish_records()
    videos = scan_finished_videos(libraries, publish_records)
    products = build_products(videos, libraries)
    countries = sorted({code for video in videos for code in video["countries"]})
    return {
        "finished_video_root": FINISHED_VIDEO_ROOT.as_posix(),
        "title_library_root": TITLE_LIBRARY_ROOT.as_posix(),
        "video_count": len(videos),
        "product_count": len(products),
        "library_count": len(libraries),
        "countries": [{"code": code, "name": COUNTRY_NAMES.get(code, code)} for code in countries],
        "products": products,
        "videos": videos,
        "publish_config": publish_config,
        "publish_records": publish_records,
        "warnings": [
            {"level": "warn", "message": f"成品视频目录不存在: {FINISHED_VIDEO_ROOT}"}
            if not FINISHED_VIDEO_ROOT.exists()
            else None,
            {"level": "warn", "message": f"视频标题库目录不存在: {TITLE_LIBRARY_ROOT}"}
            if not TITLE_LIBRARY_ROOT.exists()
            else None,
        ],
    }


def overlay_live_publish_state(state: dict[str, Any]) -> dict[str, Any]:
    records = load_publish_records()
    published = video_record_index(records)
    result = dict(state)
    videos: list[dict[str, Any]] = []
    for cached_video in state.get("videos") or []:
        if not isinstance(cached_video, dict):
            continue
        video = dict(cached_video)
        video.update(video_publish_fields(Path(video["path"]), published))
        videos.append(video)
    result["videos"] = videos
    result["publish_records"] = records
    return result


def cached_state_for_client(refresh: bool = False) -> dict[str, Any]:
    if refresh:
        state = refresh_snapshot("finished-video-manager", "state", state_for_client)
    else:
        state = cached_or_empty(
            "finished-video-manager",
            "state",
            lambda: {
                "finished_video_root": FINISHED_VIDEO_ROOT.as_posix(),
                "title_library_root": TITLE_LIBRARY_ROOT.as_posix(),
                "video_count": 0,
                "product_count": 0,
                "library_count": 0,
                "countries": [],
                "products": [],
                "videos": [],
                "publish_config": load_publish_config(),
                "publish_records": [],
                "warnings": [],
            },
        )
    result = overlay_live_publish_state(state)
    result["publish_config"] = load_publish_config()
    return result


def get_publish_queue() -> PublishQueue:
    if PUBLISH_QUEUE is None:
        raise RuntimeError("发布队列尚未启动")
    return PUBLISH_QUEUE


PHOTO_QUEUE_LABELS = {
    "pending": "等待发布",
    "running": "发布中",
    "published": "已发布",
    "needs_review": "结果待核对",
    "failed": "失败",
}


def published_photo_ids(records: list[dict[str, Any]]) -> set[str]:
    return {
        str(record["photo_group_id"])
        for record in records
        if isinstance(record, dict) and record.get("status") == "published" and record.get("photo_group_id")
    }


def photo_catalogue_payload() -> dict[str, Any]:
    with PHOTO_LIBRARY_LOCK:
        catalogue = scan_photo_groups(FINISHED_PHOTO_ROOT)
        for group in catalogue["groups"]:
            for photo in group["photos"]:
                try:
                    photo["revision"] = photo_file_revision(safe_photo_path(FINISHED_PHOTO_ROOT, photo["path"]))
                except (OSError, ValueError):
                    photo["revision"] = ""
    published = published_photo_ids(load_publish_records())
    tasks = get_publish_queue().payload()["tasks"] if PUBLISH_QUEUE is not None else []
    statuses = {
        task["video_path"]: task["status"]
        for task in sorted(tasks, key=lambda task: task["id"])
        if task.get("content_type") == "photo" and task["status"] in PHOTO_QUEUE_LABELS
    }
    for group in catalogue["groups"]:
        status = "published" if group["id"] in published or group["status"] == "已发布" else statuses.get(group["id"], "")
        group["queue_status"] = status
        if status:
            group["status"] = PHOTO_QUEUE_LABELS[status]
    return catalogue


def require_unlocked_photo_groups(group_ids: set[str]) -> None:
    for task in get_publish_queue().payload()["tasks"]:
        if (
            task["content_type"] == "photo" and task["video_path"] in group_ids
            and task["status"] in {"pending", "running", "needs_review"}
        ):
            raise ValueError(f"请先处理队列中的任务，再删除图文：{task['video_name']}")


def delete_finished_photo_groups(group_ids: Any) -> dict[str, Any]:
    if not isinstance(group_ids, list) or not group_ids or any(not isinstance(group_id, str) or not group_id for group_id in group_ids):
        raise ValueError("请至少勾选一组图文")
    selected = set(group_ids)
    if len(selected) != len(group_ids):
        raise ValueError("批量删除不能包含重复图文组")
    with PHOTO_LIBRARY_LOCK:
        require_unlocked_photo_groups(selected)
        batch = trash_photo_groups(FINISHED_PHOTO_ROOT, group_ids)
    return {"ok": True, "deleted_group_ids": group_ids, "trash_path": batch.relative_to(FINISHED_PHOTO_ROOT.resolve()).as_posix()}


def delete_finished_photo(photo_path: Any, revision: Any) -> dict[str, Any]:
    if not isinstance(photo_path, str) or not photo_path or not isinstance(revision, str) or not revision:
        raise ValueError("缺少图片路径或版本，请刷新图文后再试")
    with PHOTO_LIBRARY_LOCK:
        safe_photo_path(FINISHED_PHOTO_ROOT, photo_path)
        require_unlocked_photo_groups({photo_path.rsplit("-", 1)[0]})
        batch = trash_single_photo(FINISHED_PHOTO_ROOT, photo_path, revision)
    return {"ok": True, "trash_path": batch.relative_to(FINISHED_PHOTO_ROOT.resolve()).as_posix()}


def build_photo_queue_tasks(payload: dict[str, Any]) -> list[dict[str, Any]]:
    require_tiktok_platform(payload.get("platform", "tiktok"))
    entries = payload.get("tasks", [payload])
    if not isinstance(entries, list) or not entries:
        raise ValueError("请至少选择一组图文")
    if not all(isinstance(entry, dict) for entry in entries):
        raise ValueError("图文任务格式无效")
    for entry in entries:
        require_tiktok_platform(entry.get("platform", "tiktok"))

    profile_id = str(payload.get("profile_id", "")).strip()
    if not profile_id:
        raise ValueError("请选择一个比特浏览器窗口")
    profiles = list_bitbrowser_profiles().get("profiles", [])
    profile = next((item for item in profiles if item.get("id") == profile_id), None)
    if not profile:
        raise ValueError("选中的比特浏览器窗口不存在")

    groups = {group["id"]: group for group in scan_photo_groups(FINISHED_PHOTO_ROOT)["groups"]}
    published = published_photo_ids(load_publish_records())
    attach_product = bool(payload.get("attach_product", True))
    ai_generated = bool(payload.get("ai_generated", True))
    config = load_publish_config() if attach_product else {}
    tasks = []
    for index, entry in enumerate(entries, 1):
        group_id = str(entry.get("group_id", "")).strip()
        group = groups.get(group_id)
        if group is None:
            raise ValueError(f"第 {index} 组：成品图文不存在，请重新扫描资料库")
        if group["status"] == "已发布" or group_id in published:
            raise ValueError(f"{group['name']}：已发布的图文不能重复入队")
        try:
            tasks.append(build_photo_queue_task(entry, group, profile, config, attach_product, ai_generated))
        except ValueError as exc:
            raise ValueError(f"{group['name']}：{exc}") from exc
    return tasks


def build_photo_queue_task(
    entry: dict[str, Any], group: dict[str, Any], profile: dict[str, Any], config: dict[str, Any],
    attach_product: bool, ai_generated: bool,
) -> dict[str, Any]:
    photos = group["photos"]
    if not 1 <= len(photos) <= 35:
        raise ValueError("每组图文需包含 1 至 35 张图片")
    if [photo["number"] for photo in photos] != list(range(1, len(photos) + 1)):
        raise ValueError("图文图片序号须从 01 开始连续排列，不可重复")

    values = [entry.get(field, "") for field in ("title", "body", "hashtags")]
    if not all(isinstance(value, str) for value in values):
        raise ValueError("图文标题、正文和标签必须为文本")
    title, body, hashtags = (value.strip() for value in values)
    if not title or not body:
        raise ValueError("请填写图文标题和正文")
    if re.search(r"(?<!\S)#[^\s#]+", title):
        raise ValueError("请把话题标签填在标签栏，不要放进标题")
    if any(not re.fullmatch(r"#[^\s#]+", tag) for tag in hashtags.split()):
        raise ValueError("标签须以 # 开头，并使用空格分隔")
    caption = f"{body}\n\n{' '.join(hashtags.split())}" if hashtags else body
    if len(title.encode("utf-16-le")) // 2 > 90:
        raise ValueError("图文标题不能超过 90 字符")
    if len(caption.encode("utf-16-le")) // 2 > 4000:
        raise ValueError("图文正文和标签合计不能超过 4000 字符")

    profile_id = profile["id"]
    country, product_code = group["country"], group["product_code"]
    if country != profile.get("country"):
        raise ValueError(f"账号国家与图文不一致：{profile.get('country') or '未识别'} / {country}")

    product_id = product_short_name = ""
    if attach_product:
        product_id = product_id_for_account(config, product_code, country, profile)
        if not product_id:
            product_id = str(((config.get("product_links") or {}).get(product_code) or {}).get(country, {}).get(profile_id, ""))
        if not product_id:
            raise ValueError(f"商品 ID 未配置：{product_code} / {country} / {profile.get('store_name', '')}")
        product_short_name = str(((config.get("product_short_names") or {}).get(product_code) or {}).get(country) or "")
        if not product_short_name or len(product_short_name.encode("utf-16-le")) // 2 > 30:
            raise ValueError(f"请配置不超过 30 字符的商品简称：{product_code} / {country}")
    return {
        "content_type": "photo",
        "video_path": group["id"],
        "video_name": group["name"],
        "photo_paths": [photo["path"] for photo in photos],
        "photo_title": title,
        "caption": caption,
        "country": country,
        "product_code": product_code,
        "profile_id": profile_id,
        "profile_name": profile.get("name", ""),
        "product_id": product_id,
        "product_short_name": product_short_name,
        "attach_product": attach_product,
        "ai_generated": ai_generated,
        "visibility": "public",
    }


def append_photo_publish_record(task: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    records = load_publish_records()
    account = parse_bitbrowser_profile_name(str(task.get("profile_name") or ""))
    record = {
        "status": "published",
        "content_type": "photo",
        "platform": "tiktok",
        "photo_group_id": task["video_path"],
        "photo_title": task["photo_title"],
        "photo_paths": task["photo_paths"],
        "video_name": f"图文 · {task['video_name']}",
        "product_code": task["product_code"],
        "country": task["country"],
        "profile_id": task["profile_id"],
        "account_name": task["profile_name"],
        "store_name": account["store_name"],
        "account_type": account["account_type"],
        "product_id": task["product_id"],
        "attach_product": task["attach_product"],
        "publish_mode": "auto",
        "ai_generated": task["ai_generated"],
        "visibility": task["visibility"],
        "result_url": result.get("url", ""),
        "published_at": datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %z"),
    }
    records.append(record)
    save_publish_records(records)
    return record


def visible_bitbrowser_profile(profile_id: str) -> dict[str, Any]:
    if not profile_id:
        raise ValueError("请选择一个比特浏览器窗口")
    profiles = list_bitbrowser_profiles().get("profiles", [])
    profile = next((item for item in profiles if item.get("id") == profile_id), None)
    if not profile:
        raise ValueError("选中的比特浏览器窗口不存在")
    return profile


def build_queue_tasks(payload: dict[str, Any]) -> list[dict[str, Any]]:
    platform = payload.get("platform", "tiktok")
    require_video_platform(platform)
    profile_id = str(payload.get("profile_id", "")).strip()
    attach_product = platform == "tiktok" and bool(payload.get("attach_product", True))
    raw_tasks = payload.get("tasks") or []
    if not isinstance(raw_tasks, list) or not raw_tasks:
        raise ValueError("请至少选择一个视频")
    for item in raw_tasks:
        if not isinstance(item, dict):
            raise ValueError("队列任务格式无效")
        if item.get("platform", platform) != platform or item.get("content_type", "video") != "video":
            raise ValueError("不支持混合平台或内容类型的视频任务")

    if platform != "facebook" and (payload.get("facebook_page_key") or payload.get("facebook_page_name")):
        raise ValueError("Facebook 公共主页不能用于其他发布平台")

    profile = visible_bitbrowser_profile(profile_id)
    profile_name = profile.get("name", "")
    if platform in REEL_PLATFORMS and profile.get("seq"):
        profile_name = f"#{profile['seq']} {profile_name or profile_id}"
    config = load_publish_config() if attach_product else {}
    state = cached_state_for_client()
    videos = state.get("videos") or []
    if not state.get("scan_index", {}).get("ready"):
        raise ValueError("成品资料库索引尚未建立，请先点击“扫描资料库”")
    videos_by_path = {item["path"]: item for item in videos}
    tasks: list[dict[str, Any]] = []
    for raw_task in raw_tasks:
        video_path = safe_video_path(str(raw_task.get("video_path", ""))).as_posix()
        video = videos_by_path.get(video_path)
        if not video:
            raise ValueError(f"成品视频不存在：{Path(video_path).name}")
        if platform in (video.get("published_platforms") or []) or (platform == "tiktok" and video.get("published")):
            raise ValueError(f"已发布视频不能重复入队：{video['name']}")
        country = str((video.get("countries") or [""])[0])
        if profile.get("country") != country:
            raise ValueError(
                f"账号国家与视频不匹配：{profile.get('country') or '未识别'} / {country or '未识别'} / {video['name']}"
            )
        product_code = str(video.get("product_code", ""))
        product_id = ""
        product_short_name = ""
        if attach_product:
            product_id = product_id_for_account(config, product_code, country, profile)
            if not product_id:
                product_id = str(((config.get("product_links") or {}).get(product_code) or {}).get(country, {}).get(profile_id, ""))
            if not product_id:
                raise ValueError(f"商品 ID 未配置：{product_code} / {country} / {profile.get('store_name', '')}")
            product_short_name = str(((config.get("product_short_names") or {}).get(product_code) or {}).get(country) or "")
            if not product_short_name:
                raise ValueError(f"商品简称未配置：{product_code} / {country}")
        caption = str(raw_task.get("caption", "")).strip()
        if not caption:
            raise ValueError(f"发布文案为空：{video['name']}")
        if len(re.findall(r"(?<!\S)#[^\s#]+", caption)) != 5:
            raise ValueError(f"发布文案必须包含 5 个标签：{video['name']}")
        tasks.append(
            {
                "platform": platform,
                "video_path": video_path,
                "video_name": video["name"],
                "product_code": product_code,
                "country": country,
                "profile_id": profile_id,
                "profile_name": profile_name,
                "caption": caption,
                "product_id": product_id,
                "product_short_name": product_short_name,
                "attach_product": attach_product,
                "ai_generated": platform == "tiktok" and bool(payload.get("ai_generated", True)),
                "visibility": "public",
            }
        )
    return tasks


def _run_reel_task(task: dict[str, Any]) -> dict[str, Any]:
    platform = task["platform"]
    label = platform.title()
    video_path = safe_video_path(task["video_path"])
    if not video_path.is_file():
        raise ValueError("视频文件不存在")
    published = video_record_index(load_publish_records())
    if platform in video_publish_fields(video_path, published)["published_platforms"]:
        raise RuntimeError(f"此视频已有 {label} 发布记录，未重复提交")
    profile = visible_bitbrowser_profile(task["profile_id"])
    if profile.get("country") != task["country"]:
        raise ValueError(f"比特浏览器窗口国家已变更，未提交 {label} Reel")
    if platform == "instagram":
        from .instagram_publisher import publish_instagram_reel as publish_reel
    else:  # Validated by run_tiktok_publish_locked.
        from .facebook_publisher import publish_facebook_reel as publish_reel
    result = publish_reel(task, video_path, submit=True)
    if not isinstance(result, dict) or result.get("published") is not True:
        raise RuntimeError(f"{label} Reel 发布后没有返回成功状态，请先在发布窗口核对")
    try:
        record = {
            "status": "published",
            "platform": platform,
            "content_type": "video",
            "video_path": video_path.as_posix(),
            "video_name": video_path.name,
            "product_code": task["product_code"],
            "country": task["country"],
            "profile_id": task["profile_id"],
            "profile_seq": profile.get("seq"),
            "account_name": profile["name"],
            "store_name": profile.get("store_name", ""),
            "account_type": profile.get("account_type", ""),
            "attach_product": False,
            "product_id": "",
            "publish_mode": "auto",
            "visibility": task["visibility"],
            "result_url": result.get("url", ""),
            "published_at": datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %z"),
        }
        if platform == "instagram" and result.get("instagram_username"):
            record["instagram_username"] = result["instagram_username"]
        save_publish_records([*load_publish_records(), record])
    except Exception as exc:
        raise RuntimeError(f"{label} Reel 发布后没有返回成功状态到本地队列：写入记录失败，请先在发布窗口核对。{exc}") from exc
    return {**result, "record": record}


def run_tiktok_publish_locked(task: dict[str, Any]) -> dict[str, Any]:
    platform = task.get("platform", "tiktok")
    content_type = task.get("content_type", "video")
    if content_type == "photo":
        require_tiktok_platform(platform)
    elif content_type == "video":
        require_video_platform(platform)
    else:
        raise ValueError("不支持的发布内容类型")
    if not PUBLISH_LOCK.acquire(blocking=False):
        raise RuntimeError("另一个发布任务正在执行")
    try:
        if platform in REEL_PLATFORMS:
            return _run_reel_task(task)
        if content_type == "photo":
            from .photo_publisher import publish_tiktok_photo

            if task["video_path"] in published_photo_ids(load_publish_records()):
                raise RuntimeError("此图文已有发布记录，未重复提交")
            result = publish_tiktok_photo(task, FINISHED_PHOTO_ROOT)
            if not result.get("published"):
                raise RuntimeError("图文发布后没有返回成功状态，请人工核对")
            try:
                record = append_photo_publish_record(task, result)
            except Exception as exc:
                raise RuntimeError(f"图文发布后没有返回成功状态到本地队列：已点击 Post，但写入本地记录失败，请人工核对。{exc}") from exc
            return {**result, "record": record}
        return publish_tiktok_video(
            str(task.get("profile_id", "")),
            str(task.get("video_path", "")),
            str(task.get("caption", "")),
            str(task.get("product_id", "")),
            str(task.get("product_short_name", "")),
            bool(task.get("ai_generated", True)),
            str(task.get("visibility", "public")),
            str(task.get("execution_mode", "visible")),
            bool(task.get("attach_product", True)),
        )
    finally:
        PUBLISH_LOCK.release()


def close_bitbrowser_profile(task: dict[str, Any]) -> dict[str, Any]:
    profile_id = str(task.get("profile_id", "")).strip()
    if not profile_id:
        raise ValueError("缺少需要关闭的比特浏览器窗口 ID")
    result = bitbrowser_post("/browser/close", {"id": profile_id}, timeout=30)
    if not result.get("success"):
        raise RuntimeError(result.get("msg") or "关闭比特浏览器窗口失败")
    return {"browser_closed": True, "profile_id": profile_id}


def prepare_tiktok_upload_locked(
    profile_id: str,
    video_path: str,
    caption: str,
    ai_generated: bool,
) -> dict[str, Any]:
    if not PUBLISH_LOCK.acquire(blocking=False):
        raise RuntimeError("另一个发布任务正在执行")
    try:
        return prepare_tiktok_upload(profile_id, video_path, caption, ai_generated)
    finally:
        PUBLISH_LOCK.release()


APP_HEADER_MARKER = "<!-- APP_HEADER_ACTIONS -->"

APP_HEADER_HTML = r"""<div class="appHeaderActions">
      <a class="appHeaderControl opc-home-link" href="http://127.0.0.1:8888/">返回控制台</a>
      <a id="videoBadge" class="appHeaderControl appHeaderBadge" href="/" title="成品管理">视频 0</a>
      <span id="productBadge" class="appHeaderControl appHeaderBadge">产品 0</span>
      <span id="libraryBadge" class="appHeaderControl appHeaderBadge">标题库 0</span>
      <a class="appHeaderControl" href="/product-id">商品映射库</a>
      <a class="appHeaderControl" href="/Daily-KPIs">每日 KPI</a>
      <a id="queueBadge" class="appHeaderControl" href="/queue">发布队列 0</a>
      <button class="appHeaderControl" type="button" onclick="refreshCurrentPage()">扫描资料库</button>
    </div>"""

APP_HEADER_STYLE = r"""<style>
    .finishedManagerHeader {
      min-height:72px;
      display:flex;
      align-items:center;
      justify-content:space-between;
      gap:18px;
      padding:0 22px;
      background:rgba(255,253,247,.86);
      border-bottom:1px solid var(--line);
      backdrop-filter:blur(14px);
      position:sticky;
      top:0;
      z-index:5;
    }
    .finishedManagerHeader h1 { margin:0; font-size:24px; font-weight:820; line-height:1; }
    .finishedManagerHeader .sub { color:var(--muted); font-size:12px; margin-top:7px; text-transform:uppercase; }
    .appHeaderActions {
      display:flex;
      align-items:center;
      justify-content:flex-end;
      gap:8px;
      flex-wrap:wrap;
    }
    .appHeaderActions .appHeaderControl {
      display:inline-flex;
      align-items:center;
      box-sizing:border-box;
      height:32px;
      margin:0;
      border:1px solid var(--line, #151515);
      background:var(--surface, #fffdf7);
      color:var(--ink, #101010);
      padding:7px 10px;
      font:inherit;
      font-size:12px;
      font-weight:800;
      line-height:1.2;
      text-decoration:none;
      white-space:nowrap;
      cursor:pointer;
      box-shadow:3px 3px 0 rgba(16,16,16,.12);
    }
    .appHeaderActions .appHeaderControl:hover { background:var(--accent, #d9ff63); }
    .appHeaderActions .appHeaderBadge { font-size:11px; cursor:default; }
    .appHeaderActions a.appHeaderBadge { cursor:pointer; }
    .finishedContentNav { display:flex; flex-wrap:wrap; gap:8px; padding:12px 14px 0; }
    .finishedContentNav a {
      display:inline-flex;
      align-items:center;
      min-height:42px;
      padding:8px 16px;
      border:1px solid var(--line, #151515);
      border-radius:8px;
      background:var(--surface, #fffdf7);
      color:var(--ink, #101010);
      font-size:14px;
      font-weight:800;
      text-decoration:none;
    }
    .finishedContentNav a:hover, .finishedContentNav a[aria-current="page"] {
      border-color:var(--accent, #d9ff63);
      box-shadow:inset 0 -3px var(--accent, #d9ff63);
    }
    @media (max-width:760px) {
      header, .finishedManagerHeader { align-items:flex-start; flex-direction:column; padding:12px; }
      .appHeaderActions { width:100%; justify-content:flex-start; }
    }
  </style>"""

APP_HEADER_SCRIPT = r"""<script>
    async function loadAppHeader() {
      const [stateResult, queueResult] = await Promise.all([
        fetch('/api/state').then(async response => response.ok ? response.json() : null).catch(() => null),
        fetch('/api/queue').then(async response => response.ok ? response.json() : null).catch(() => null),
      ]);
      if (stateResult) {
        document.getElementById('videoBadge').textContent = `视频 ${stateResult.video_count || 0}`;
        document.getElementById('productBadge').textContent = `产品 ${stateResult.product_count || 0}`;
        document.getElementById('libraryBadge').textContent = `标题库 ${stateResult.library_count || 0}`;
      }
      if (queueResult) {
        const counts = queueResult.counts || {};
        const activeCount = Number(counts.pending || 0) + Number(counts.running || 0);
        document.getElementById('queueBadge').textContent = `发布队列 ${activeCount}`;
      }
    }

    async function refreshCurrentPage() {
      const loaders = {
        '/': 'loadState',
        '/photos': 'loadPhotos',
        '/product-id': 'loadRows',
        '/Daily-KPIs': 'loadKpis',
        '/daily-kpis': 'loadKpis',
        '/queue': 'loadQueue',
      };
      const loader = window[loaders[window.location.pathname] || ''];
      try {
        if (typeof loader === 'function') await loader(true);
      } finally {
        await loadAppHeader();
      }
    }

    loadAppHeader().catch(() => {});
  </script>"""


def render_app_page(html: str) -> str:
    if APP_HEADER_MARKER not in html:
        raise ValueError("app page is missing the shared header marker")
    return (
        html.replace(APP_HEADER_MARKER, APP_HEADER_HTML)
        .replace("</head>", f'{APP_HEADER_STYLE}\n<link rel="stylesheet" href="/opc-theme.css?v=20260828-contrast1">\n</head>', 1)
        .replace("<body>", '<body class="opc-agent">', 1)
        .replace("</body>", f"{APP_HEADER_SCRIPT}\n</body>", 1)
    )


HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>成品管理</title>
  <style>
    :root {
      color-scheme: light;
      --bg:#f6f3ea;
      --surface:#fffdf7;
      --surface-soft:#eee9dd;
      --ink:#101010;
      --muted:#5e5a51;
      --soft:#888276;
      --line:#151515;
      --line-soft:rgba(16,16,16,.16);
      --accent:#d9ff63;
      --teal:#0e766e;
      --blue:#2463eb;
      --red:#b42318;
      --shadow:0 14px 0 rgba(16,16,16,.08);
    }
    * { box-sizing:border-box; }
    html, body { min-height:100%; margin:0; }
    body {
      background:
        linear-gradient(rgba(16,16,16,.035) 1px, transparent 1px),
        linear-gradient(90deg, rgba(16,16,16,.035) 1px, transparent 1px),
        var(--bg);
      background-size:28px 28px;
      color:var(--ink);
      font-family:-apple-system,BlinkMacSystemFont,"SF Pro Text","Segoe UI",Arial,"PingFang SC","Microsoft YaHei",sans-serif;
      letter-spacing:0;
      -webkit-font-smoothing:antialiased;
    }
    main {
      height:calc(100vh - 72px);
      padding:14px;
      display:grid;
      grid-template-columns:300px minmax(420px,1fr) 420px;
      gap:14px;
      overflow:hidden;
    }
    section {
      min-height:0;
      min-width:0;
      display:flex;
      flex-direction:column;
      overflow:hidden;
      border:1px solid var(--line);
      background:var(--surface);
      box-shadow:var(--shadow);
    }
    .panelHead {
      min-height:50px;
      padding:10px 12px;
      display:flex;
      align-items:center;
      justify-content:space-between;
      gap:10px;
      border-bottom:1px solid var(--line);
      background:var(--surface-soft);
    }
    h2 { margin:0; font-size:12px; font-weight:820; color:var(--ink); text-transform:uppercase; }
    .panelBody { flex:1; min-height:0; overflow:auto; padding:12px; }
    .panelActions { display:flex; align-items:center; justify-content:flex-end; gap:8px; flex-wrap:wrap; }
    label {
      display:block;
      margin:8px 0 4px;
      color:var(--muted);
      font-size:11px;
      font-weight:780;
      text-transform:uppercase;
    }
    input, select, textarea {
      width:100%;
      border:1px solid var(--line);
      background:#fff;
      color:var(--ink);
      font:inherit;
      font-size:13px;
      padding:8px 9px;
      outline:none;
    }
    textarea { min-height:92px; resize:vertical; line-height:1.45; }
    input:focus, select:focus, textarea:focus { box-shadow:4px 4px 0 var(--accent); }
    button {
      border:1px solid var(--line);
      background:#fff;
      color:var(--ink);
      padding:8px 11px;
      font-size:12px;
      font-weight:820;
      line-height:1.2;
      cursor:pointer;
      box-shadow:3px 3px 0 rgba(16,16,16,.13);
    }
    button:hover { background:var(--accent); }
    button.primary { background:var(--ink); color:#fff; box-shadow:4px 4px 0 var(--accent); }
    button.danger { color:var(--red); }
    .filters { display:grid; grid-template-columns:1fr 1fr; gap:8px; margin-bottom:10px; }
    .filters .wide { grid-column:1 / -1; }
    .platformBar { display:flex; flex-wrap:wrap; align-items:center; gap:6px; padding:10px 14px 0; font-size:12px; font-weight:780; }
    .platformBar button { padding:6px 12px; }
    body .platformBar button[aria-pressed="true"] { border-color:var(--accent); box-shadow:inset 0 -3px var(--accent); }
    .publishBox [hidden] { display:none !important; }
    .publishBox button:disabled { opacity:.6; cursor:not-allowed; }
    .statusFilterLabel { font-size:11px; margin-bottom:4px; color:var(--muted); }
    .statusFilters { display:grid; grid-template-columns:repeat(3,1fr); gap:8px; margin-bottom:10px; }
    .statusFilters button { width:100%; }
    .statusFilters button.active { background:var(--ink); color:#fff; box-shadow:4px 4px 0 var(--accent); }
    .productList { display:flex; flex-direction:column; gap:8px; }
    .productItem {
      width:100%;
      text-align:left;
      display:grid;
      grid-template-columns:1fr auto;
      gap:8px;
      box-shadow:3px 3px 0 rgba(16,16,16,.1);
    }
    .productItem.active { background:var(--ink); color:#fff; }
    .productName { font-size:13px; font-weight:820; overflow-wrap:anywhere; }
    .productMeta { margin-top:4px; color:var(--muted); font-size:11px; }
    .productItem.active .productMeta { color:#d9d9d9; }
    .count { font-size:18px; font-weight:860; align-self:start; }
    .videoGrid {
      display:grid;
      grid-template-columns:repeat(auto-fill,minmax(250px,1fr));
      gap:10px;
    }
    .videoPager {
      display:flex;
      align-items:center;
      justify-content:center;
      gap:10px;
      margin-top:12px;
    }
    .videoCard {
      border:1px solid var(--line);
      background:#fff;
      min-width:0;
      overflow:hidden;
      position:relative;
    }
    .videoCard.active { box-shadow:5px 5px 0 var(--accent); }
    .videoCard.selectedForQueue { outline:3px solid var(--blue); outline-offset:-3px; }
    .videoCard.published { border-color:var(--teal); }
    .publishedFlag {
      position:absolute;
      top:8px;
      left:8px;
      z-index:2;
      border:1px solid var(--line);
      background:var(--accent);
      color:var(--ink);
      padding:4px 7px;
      font-size:11px;
      font-weight:860;
      box-shadow:3px 3px 0 rgba(16,16,16,.16);
    }
    .queueFlag {
      position:absolute;
      top:8px;
      right:8px;
      z-index:2;
      border:1px solid var(--line);
      background:var(--blue);
      color:#fff;
      padding:4px 7px;
      font-size:11px;
      font-weight:860;
      box-shadow:3px 3px 0 rgba(16,16,16,.16);
    }
    .videoSelectControl {
      width:auto;
      height:30px;
      margin:0;
      padding:0 6px;
      display:flex;
      align-items:center;
      gap:5px;
      border:1px solid var(--line);
      background:#fff;
      box-shadow:none;
    }
    .videoSelectControl input { width:16px; height:16px; margin:0; accent-color:var(--blue); }
    .orderFlag {
      min-width:20px;
      height:20px;
      display:grid;
      place-items:center;
      background:var(--blue);
      color:#fff;
      font-size:10px;
      font-weight:860;
    }
    .selectionBar {
      min-height:40px;
      margin-bottom:10px;
      padding:7px 8px;
      display:flex;
      align-items:center;
      justify-content:space-between;
      gap:8px;
      border:1px solid var(--line);
      background:var(--surface-soft);
      font-size:12px;
      font-weight:760;
    }
    .selectionBar.emptySelection { color:var(--muted); font-weight:600; }
    video { width:100%; aspect-ratio:9/16; display:block; background:#111; object-fit:contain; }
    .videoInfo { padding:9px; }
    .videoTitleRow { display:grid; grid-template-columns:minmax(0,1fr) auto; gap:8px; align-items:start; }
    .videoTitle { font-size:13px; font-weight:820; line-height:1.35; overflow-wrap:anywhere; }
    .chips { display:flex; flex-wrap:wrap; gap:5px; margin-top:8px; }
    .chip {
      border:1px solid var(--line);
      background:#f8f8f8;
      padding:3px 6px;
      font-size:10px;
      font-weight:760;
      color:var(--ink);
    }
    .chip.teal { color:#fff; background:var(--teal); }
    .chip.blue { color:#fff; background:var(--blue); }
    .muted { color:var(--muted); }
    .empty {
      border:1px dashed var(--line);
      padding:18px;
      background:#fff;
      color:var(--muted);
      font-size:13px;
      line-height:1.5;
    }
    .libraryBlock { margin-bottom:14px; }
    .publishBox {
      padding:12px;
      border-bottom:1px solid var(--line);
      background:#fff;
    }
    .publishActions {
      display:grid;
      grid-template-columns:minmax(0,1fr) auto;
      gap:8px;
      align-items:end;
      margin-top:8px;
    }
    .statusLine {
      min-height:18px;
      margin-top:8px;
      font-size:11px;
      color:var(--muted);
      line-height:1.45;
      overflow-wrap:anywhere;
    }
    .statusLine.error { color:var(--red); }
    .statusLine.ok { color:var(--teal); }
    .publishMeta {
      margin-top:8px;
      padding:8px;
      border:1px solid var(--line-soft);
      background:#fff;
      font-size:11px;
      line-height:1.55;
      color:var(--muted);
      overflow-wrap:anywhere;
    }
    .publishMeta strong { color:var(--ink); }
    .publishMeta.warn { color:var(--red); border-color:rgba(180,35,24,.45); }
    .settingsRow {
      display:grid;
      grid-template-columns:1fr 1fr 1fr;
      gap:8px;
      margin-top:8px;
      align-items:stretch;
    }
    .optionRow {
      display:flex;
      align-items:center;
      justify-content:space-between;
      gap:10px;
      margin:0;
      padding:8px;
      border:1px solid var(--line-soft);
      background:#fff;
      font-size:12px;
      color:var(--ink);
    }
    .optionRow input {
      width:auto;
      margin:0;
      accent-color:#20c7d8;
    }
    .visibilityInline {
      padding:8px;
      border:1px solid var(--line-soft);
      background:#fff;
      font-size:11px;
      line-height:1.55;
      color:var(--muted);
    }
    .visibilityInline strong { color:var(--ink); }
    .libraryTitle {
      display:flex;
      align-items:center;
      justify-content:space-between;
      gap:8px;
      margin-bottom:8px;
    }
    .itemList { display:flex; flex-direction:column; gap:7px; }
    .captionActions { display:flex; flex-direction:column; gap:6px; }
    .titleTagItem.selectedCaption { outline:2px solid var(--blue); outline-offset:-2px; }
    .copyItem {
      display:grid;
      grid-template-columns:1fr auto;
      gap:8px;
      align-items:start;
      border:1px solid var(--line);
      background:#fff;
      padding:8px;
      font-size:12px;
    }
    .copyText { line-height:1.4; overflow-wrap:anywhere; }
    .smallPath {
      color:var(--soft);
      font-size:11px;
      line-height:1.35;
      overflow-wrap:anywhere;
      margin-top:6px;
    }
    .chipButton {
      border:1px solid var(--line);
      background:#fff;
      padding:3px 6px;
      font-size:10px;
      font-weight:760;
      box-shadow:none;
    }
    .chipButton.danger { color:var(--red); }
    .chipButton:hover { background:#fff0f0; }
    .kv {
      display:grid;
      grid-template-columns:72px 1fr;
      gap:8px;
      padding:6px 0;
      border-bottom:1px solid var(--line-soft);
      font-size:11px;
    }
    .k { color:var(--muted); }
    .v { overflow-wrap:anywhere; }
    @media (max-width:1180px) {
      main { grid-template-columns:280px 1fr; height:auto; min-height:calc(100vh - 72px); overflow:auto; }
      section.library { grid-column:1 / -1; min-height:520px; }
    }
    @media (max-width:760px) {
      main { grid-template-columns:1fr; padding:10px; }
      section.library { grid-column:auto; }
      .filters { grid-template-columns:1fr; }
      .filters .wide { grid-column:auto; }
      .publishActions { grid-template-columns:1fr; }
      .settingsRow { grid-template-columns:1fr; }
    }
  </style>
</head>
<body>
  <header class="finishedManagerHeader">
    <div>
      <h1>成品管理</h1>
      <div class="sub">成品视频 · 成品图文 · 本地归档</div>
    </div>
    <!-- APP_HEADER_ACTIONS -->
  </header>
  <nav class="finishedContentNav" aria-label="成品类型">
    <a href="/" aria-current="page">成品视频</a>
    <a href="/photos">成品图文</a>
  </nav>
  <div class="platformBar" role="group" aria-label="发布平台">
    <span>发布到：</span>
    <button data-platform="tiktok" aria-pressed="true" onclick="setPublishPlatform(this.dataset.platform)">TikTok</button>
    <button data-platform="facebook" aria-pressed="false" onclick="setPublishPlatform(this.dataset.platform)">Facebook</button>
    <button data-platform="instagram" aria-pressed="false" onclick="setPublishPlatform(this.dataset.platform)">Instagram</button>
  </div>
  <main>
    <section>
      <div class="panelHead"><h2>产品与筛选</h2></div>
      <div class="panelBody">
        <div class="filters">
          <div>
            <label>产品名称</label>
            <select id="productSelect" onchange="onProductFilterChange()"></select>
          </div>
          <div>
            <label>国家</label>
            <select id="country" onchange="onCountryFilterChange()"></select>
          </div>
        </div>
        <div id="statusFilterLabel" class="statusFilterLabel">TikTok 发布状态</div>
        <div class="statusFilters" role="group" aria-labelledby="statusFilterLabel">
          <button id="statusAll" class="active" onclick="setPublishStatusFilter('all')">全部</button>
          <button id="statusUnpublished" onclick="setPublishStatusFilter('unpublished')">未发布</button>
          <button id="statusPublished" onclick="setPublishStatusFilter('published')">已发布</button>
        </div>
        <div id="productList" class="productList"></div>
      </div>
    </section>
    <section>
      <div class="panelHead">
        <h2>成品视频</h2>
        <div class="panelActions">
          <button onclick="selectAllVisibleVideos()">全选</button>
          <button class="danger" onclick="deleteSelectedVideos()">批量删除</button>
          <span id="resultCount" class="muted"></span>
        </div>
      </div>
      <div class="panelBody">
        <div id="selectionBar" class="selectionBar emptySelection">勾选视频后可加入队列或批量删除。</div>
        <div id="videoGrid" class="videoGrid"></div>
        <div id="videoPager" class="videoPager"></div>
      </div>
    </section>
    <section class="library">
      <div class="panelHead">
        <h2>发布设置</h2>
      </div>
      <div class="publishBox">
        <label for="bitProfile">比特浏览器窗口</label>
        <select id="bitProfile" onchange="onBitProfileChange()"><option value="">选择一个比特浏览器窗口</option></select>
        <div id="tiktokSettings">
          <div id="productIdLine" class="publishMeta">请选择视频和 TikTok 账号窗口后显示商品 ID。</div>
          <div class="settingsRow">
            <label class="optionRow">
              <span>挂载商品链接</span>
              <input id="attachProduct" type="checkbox" checked onchange="renderPublishContext()" />
            </label>
            <label class="optionRow">
              <span>标注为 AI 生成内容</span>
              <input id="aiGenerated" type="checkbox" checked />
            </label>
            <div class="visibilityInline"><strong>可见性</strong>：所有人</div>
          </div>
        </div>
        <div id="metaSummary" class="publishMeta" aria-live="polite" hidden></div>
        <div class="publishActions">
          <button id="refreshProfiles" onclick="loadBitProfiles()">刷新窗口</button>
          <button id="enqueueButton" class="primary" onclick="enqueueSelected()">加入 TikTok 队列</button>
        </div>
        <div id="captionSelection" class="publishMeta" aria-live="polite"></div>
        <div id="publishStatus" class="statusLine">可在下方选用标题与标签；不选时按产品/国家随机分配。</div>
      </div>
      <div id="libraryPanel" class="panelBody"></div>
    </section>
  </main>
  <script>
    const PAGE_SIZE = 24;
    const PLATFORM_NAMES = {tiktok:'TikTok', facebook:'Facebook', instagram:'Instagram'};
    let publishPlatform = 'tiktok';
    let platformRevision = 0;
    let state = null;
    let selectedProduct = '';
    let selectedVideo = '';
    let selectedVideoOrder = [];
    let bitProfiles = [];
    let captionPool = [];
    let selectedCaption = null;
    let publishStatusFilter = 'all';
    let queuedVideoPaths = new Set();
    let currentPage = 1;

    async function loadState(scan = false) {
      const res = await fetch(scan ? '/api/state?refresh=1' : '/api/state');
      state = await res.json();
      if (!res.ok || state.error) throw new Error(state.error || '读取成品管理数据失败');
      document.getElementById('videoBadge').textContent = `视频 ${state.video_count}`;
      document.getElementById('productBadge').textContent = `产品 ${state.product_count}`;
      document.getElementById('libraryBadge').textContent = `标题库 ${state.library_count}`;
      const aiDefault = state.publish_config && state.publish_config.defaults
        ? state.publish_config.defaults.ai_generated !== false
        : true;
      document.getElementById('aiGenerated').checked = aiDefault;
      const availableIds = new Set(state.videos.map(video => video.id));
      selectedVideoOrder = selectedVideoOrder.filter(id => availableIds.has(id));
      renderProductOptions();
      renderCountryOptions();
      renderPlatformSettings();
      render();
      loadQueueSummary().catch(() => {});
      loadBitProfiles();
    }

    function setPublishPlatform(platform) {
      if (platform === publishPlatform || !Object.hasOwn(PLATFORM_NAMES, platform)) return;
      publishPlatform = platform;
      platformRevision += 1;
      currentPage = 1;
      selectedVideoOrder = [];
      selectedVideo = null; // Cleared explicitly, rather than auto-previewing the first result.
      document.getElementById('bitProfile').value = '';
      setPublishStatus('');
      renderPlatformSettings();
      render();
      if (state) loadBitProfiles();
    }

    function renderPlatformSettings() {
      const tiktok = publishPlatform === 'tiktok';
      const name = PLATFORM_NAMES[publishPlatform];
      document.getElementById('statusFilterLabel').textContent = name + ' 发布状态';
      document.querySelectorAll('.platformBar [data-platform]').forEach(button =>
        button.setAttribute('aria-pressed', String(button.dataset.platform === publishPlatform)));
      document.getElementById('tiktokSettings').hidden = !tiktok;
      document.getElementById('metaSummary').hidden = tiktok;
      const enqueue = document.getElementById('enqueueButton');
      enqueue.textContent = `加入 ${name} 队列`;
      enqueue.disabled = !tiktok;
    }

    function isPublishedOnPlatform(video) {
      return video.published_platforms?.includes(publishPlatform)
        ?? (publishPlatform === 'tiktok' && !!video.published);
    }

    function renderProductOptions() {
      const select = document.getElementById('productSelect');
      select.innerHTML = '<option value="">全部产品</option>' + state.products.map(product => {
        const meta = `${product.video_count} 视频 / ${product.title_count} 标题`;
        return `<option value="${escapeAttr(product.key)}">${escapeHtml(product.key)} · ${escapeHtml(meta)}</option>`;
      }).join('');
      if (state.products.some(product => product.key === selectedProduct)) {
        select.value = selectedProduct;
      } else {
        selectedProduct = '';
        select.value = '';
      }
    }

    function renderCountryOptions() {
      const select = document.getElementById('country');
      const current = select.value;
      const product = state.products.find(item => item.key === selectedProduct);
      const codes = product && product.countries && product.countries.length
        ? product.countries
        : state.countries.map(item => item.code);
      const options = codes.map(code => ({code, name: countryNameFromState(code)}));
      select.innerHTML = '<option value="">全部</option>' + options
        .map(c => `<option value="${escapeHtml(c.code)}">${escapeHtml(c.name)} (${escapeHtml(c.code)})</option>`)
        .join('');
      select.value = options.some(item => item.code === current) ? current : '';
    }

    async function loadBitProfiles() {
      const revision = platformRevision;
      const select = document.getElementById('bitProfile');
      const current = select.value;
      select.innerHTML = '<option value="">读取中...</option>';
      if (publishPlatform !== 'tiktok') renderPublishContext();
      let payload;
      try {
        const res = await fetch('/api/bitbrowser/profiles');
        payload = await res.json();
        if (!res.ok || payload.error) throw new Error(payload.error || '读取失败');
      } catch (err) {
        if (revision === platformRevision) {
          select.innerHTML = '<option value="">窗口读取失败，请刷新窗口</option>';
          bitProfiles = [];
          if (state) onBitProfileChange();
          setPublishStatus(`比特浏览器窗口读取失败: ${err.message}`, 'error');
        }
        return;
      }
      if (revision !== platformRevision) return;
      bitProfiles = payload.profiles || [];
      select.innerHTML = '<option value="">选择一个比特浏览器窗口</option>' + bitProfiles.map(profile => {
        return `<option value="${escapeAttr(profile.id)}">${escapeHtml(profileLabel(profile))}</option>`;
      }).join('');
      if (bitProfiles.some(profile => profile.id === current)) select.value = current;
      onBitProfileChange();
      setPublishStatus(`已读取当前比特浏览器子账号可见的 ${bitProfiles.length} 个窗口`, 'ok');
    }

    function onBitProfileChange() {
      if (publishPlatform !== 'tiktok') setPublishStatus('');
      renderLibrary();
      renderCaptionSelection();
      renderPublishContext();
    }

    function profileLabel(profile) {
      return [profile.seq ? `#${profile.seq}` : '', profile.name || profile.code || profile.id].filter(Boolean).join(' ');
    }

    function filteredVideos() {
      const country = document.getElementById('country').value;
      const videos = state.videos.filter(v => videoMatchesProductCardFilter(v, selectedProduct, country));
      videos.sort((a,b) => b.modified.localeCompare(a.modified));
      return videos;
    }

    function render() {
      if (!state) return;

      const allVideos = filteredVideos();
      const pageCount = Math.max(1, Math.ceil(allVideos.length / PAGE_SIZE));
      currentPage = Math.min(currentPage, pageCount);

      const start = (currentPage - 1) * PAGE_SIZE;
      const pageVideos = allVideos.slice(start, start + PAGE_SIZE);

      document.getElementById('resultCount').textContent =
        `${allVideos.length} 个结果 · 第 ${currentPage}/${pageCount} 页`;

      if (selectedVideo !== null && !pageVideos.some(v => v.id === selectedVideo)) selectedVideo = pageVideos[0]?.id || '';
      renderProductCards();
      renderVideos(pageVideos);
      renderPager(pageCount);
      renderSelectionBar();
      renderLibrary();
      renderCaptionSelection();
      renderPublishContext();
    }

    function renderPager(pageCount) {
      const host = document.getElementById('videoPager');
      host.innerHTML = `
        <button ${currentPage <= 1 ? 'disabled' : ''} onclick="changePage(-1)">上一页</button>
        <span>第 ${currentPage} / ${pageCount} 页</span>
        <button ${currentPage >= pageCount ? 'disabled' : ''} onclick="changePage(1)">下一页</button>
      `;
    }

    function changePage(delta) {
      currentPage += delta;
      selectedVideo = '';
      render();
    }

    function onCountryFilterChange() {
      currentPage = 1;
      selectedVideo = '';
      render();
    }

    function setPublishStatusFilter(value) {
      publishStatusFilter = value;
      currentPage = 1;
      selectedVideo = '';
      render();
    }

    function renderPublishStatusButtons() {
      const buttons = {
        all: document.getElementById('statusAll'),
        unpublished: document.getElementById('statusUnpublished'),
        published: document.getElementById('statusPublished'),
      };
      Object.entries(buttons).forEach(([key, button]) => {
        if (!button) return;
        button.classList.toggle('active', key === publishStatusFilter);
        button.setAttribute('aria-pressed', key === publishStatusFilter ? 'true' : 'false');
      });
    }

    function videoMatchesProductCardFilter(video, productKey, country) {
      if (productKey && video.product_key !== productKey) return false;
      if (country && !video.countries.includes(country)) return false;
      if (publishStatusFilter === 'published' && !isPublishedOnPlatform(video)) return false;
      if (publishStatusFilter === 'unpublished' && isPublishedOnPlatform(video)) return false;
      return true;
    }

    function renderProductCards() {
      const host = document.getElementById('productList');
      const country = document.getElementById('country').value;
      renderPublishStatusButtons();
      let products = state.products;
      if (selectedProduct) {
        products = products.filter(product => product.key === selectedProduct);
      }
      if (country) {
        products = products.filter(product => (product.countries || []).includes(country));
      }
      const productRows = products.map(product => ({
        ...product,
        visible_video_count: state.videos.filter(video => videoMatchesProductCardFilter(video, product.key, country)).length,
      })).filter(product => product.visible_video_count > 0 || selectedProduct === product.key);
      host.innerHTML = productRows.map(p => `
        <button class="productItem ${p.key === selectedProduct ? 'active' : ''}" onclick="selectProduct('${escapeAttr(p.key)}')">
          <div>
            <div class="productName">${escapeHtml(p.key)}</div>
            <div class="productMeta">${escapeHtml(p.title_count + ' 标题 / 每条5标签 / ' + countryLabel(p.countries))}</div>
          </div>
          <div class="count">${p.visible_video_count}</div>
        </button>
      `).join('') || '<div class="empty">当前筛选下没有产品。</div>';
    }

    function onProductFilterChange() {
      selectedProduct = document.getElementById('productSelect').value;
      currentPage = 1;
      selectedVideo = '';
      renderCountryOptions();
      render();
    }

    function renderVideos(videos) {
      const host = document.getElementById('videoGrid');
      if (!videos.length) {
        host.innerHTML = '<div class="empty">当前筛选下没有成品视频。</div>';
        return;
      }
      const name = PLATFORM_NAMES[publishPlatform];
      host.innerHTML = videos.map(v => {
        const published = isPublishedOnPlatform(v);
        return `
        <div class="videoCard ${v.id === selectedVideo ? 'active' : ''} ${published ? 'published' : ''} ${selectedVideoOrder.includes(v.id) ? 'selectedForQueue' : ''}" data-video-id="${escapeAttr(v.id)}" onclick="selectVideo('${escapeAttr(v.id)}')">
          ${published ? `<div class="publishedFlag">${name} 已发布</div>` : ''}
          ${isQueuedOnPlatform(v) ? `<div class="queueFlag">${name} 队列中</div>` : ''}
          <video src="${escapeAttr(v.video_url)}" poster="${escapeAttr(v.thumbnail_url)}" preload="none" muted controls></video>
            <div class="videoInfo">
              <div class="videoTitleRow">
                <div class="videoTitle">${escapeHtml(v.name)}</div>
              <label class="videoSelectControl" title="勾选视频" onclick="event.stopPropagation()">${selectedVideoOrder.includes(v.id) ? `<span class="orderFlag">${selectedVideoOrder.indexOf(v.id) + 1}</span>` : ''}<input type="checkbox" ${selectedVideoOrder.includes(v.id) ? 'checked' : ''} onchange="toggleQueueVideo(event, '${escapeAttr(v.id)}')" /></label>
            </div>
            <div class="chips">
              ${(v.countries || []).map(c => `<span class="chip teal">${escapeHtml(countryName(c))}</span>`).join('')}
              ${v.mode ? `<span class="chip blue">${escapeHtml(v.mode)}</span>` : ''}
              ${v.date ? `<span class="chip">${escapeHtml(v.date)}</span>` : ''}
              <span class="chip">${escapeHtml(v.size_mb + ' MB')}</span>
              <span class="chip ${published ? 'teal' : ''}">${name} ${published ? '已发布' : '未发布'}</span>
              <button class="chipButton danger" onclick="deleteVideo(event, '${escapeAttr(v.id)}')">删除</button>
            </div>
          </div>
        </div>
      `; }).join('');
    }

    function selectedQueueVideos() {
      return selectedVideoOrder.map(id => state.videos.find(video => video.id === id)).filter(Boolean);
    }

    function refreshQueueSelectionUi() {
      const focusFirst = selectedVideo === null && selectedVideoOrder.length > 0;
      if (focusFirst) selectedVideo = selectedVideoOrder[0];
      document.querySelectorAll('#videoGrid .videoCard[data-video-id]').forEach(card => {
        const orderIndex = selectedVideoOrder.indexOf(card.dataset.videoId);
        const control = card.querySelector('.videoSelectControl');
        const checkbox = control?.querySelector('input[type="checkbox"]');
        let orderFlag = control?.querySelector('.orderFlag');
        if (focusFirst) card.classList.toggle('active', card.dataset.videoId === selectedVideo);
        card.classList.toggle('selectedForQueue', orderIndex >= 0);
        if (checkbox) checkbox.checked = orderIndex >= 0;
        if (orderIndex < 0) {
          orderFlag?.remove();
          return;
        }
        if (!orderFlag) {
          orderFlag = document.createElement('span');
          orderFlag.className = 'orderFlag';
          control.insertBefore(orderFlag, checkbox);
        }
        orderFlag.textContent = String(orderIndex + 1);
      });
      if (focusFirst) {
        renderLibrary();
        renderCaptionSelection();
      }
      renderSelectionBar();
      renderPublishContext();
    }

    function toggleQueueVideo(event, id) {
      event.stopPropagation();
      const video = state.videos.find(item => item.id === id);
      if (!video) return;
      const index = selectedVideoOrder.indexOf(id);
      if (index >= 0) selectedVideoOrder.splice(index, 1);
      else selectedVideoOrder.push(id);
      refreshQueueSelectionUi();
    }

    function clearQueueSelection() {
      selectedVideoOrder = [];
      refreshQueueSelectionUi();
    }

    function selectAllVisibleVideos() {
      const known = new Set(selectedVideoOrder);
      filteredVideos().forEach(video => {
        if (!known.has(video.id)) selectedVideoOrder.push(video.id);
      });
      refreshQueueSelectionUi();
    }

    function renderSelectionBar() {
      const host = document.getElementById('selectionBar');
      const selected = selectedQueueVideos();
      if (!selected.length) {
        host.className = 'selectionBar emptySelection';
        host.textContent = '勾选视频后可加入队列或批量删除。';
        return;
      }
      host.className = 'selectionBar';
      host.innerHTML = `<span>已选 ${selected.length} 个。按卡片编号入队，可在队列中选择执行顺序。批量删除会移除本地视频文件，影响所有平台。</span><button onclick="clearQueueSelection()">清空选择</button>`;
    }

    function renderLibrary() {
      const selected = state.videos.find(v => v.id === selectedVideo);
      const productKey = selectedProduct || selected?.product_key || selectedCaption?.productKey;
      const product = state.products.find(p => p.key === productKey);
      const host = document.getElementById('libraryPanel');
      if (!product) {
        captionPool = [];
        selectedCaption = null;
        host.innerHTML = '<div class="empty">请选择一个产品。</div>';
        return;
      }
      const library = product.library;
      const groups = library ? currentLibraryGroups(product, library, selected) : [];
      let html = '';
      if (!library) {
        captionPool = [];
        selectedCaption = null;
        host.innerHTML = '<div class="empty">这个产品还没有匹配到标题库 Markdown。</div>';
        return;
      }
      if (!groups.length) {
        captionPool = [];
        selectedCaption = null;
        host.innerHTML = '<div class="empty">当前产品、国家和窗口没有匹配的标题与标签。</div>';
        return;
      }
      captionPool = groups.flatMap(group => group.items || []).map(copyValue).filter(Boolean);
      if (selectedCaption && (selectedCaption.productKey !== product.key || !groups.some(group =>
        group.code === selectedCaption.country && group.items.some(item => copyValue(item) === selectedCaption.text)))) {
        selectedCaption = null;
      }
      html += groups.map(group => `
        <div class="libraryBlock">
          <div class="libraryTitle">
            <h2>${escapeHtml(group.label)}</h2>
            <span class="muted">${group.items.length} 条</span>
          </div>
          ${renderTitleTagList(group.items, product.key, group.code)}
        </div>
      `).join('');
      host.innerHTML = html;
    }

    function currentLibraryGroups(product, library, selected) {
      const byCountry = library.by_country || {};
      const countryCodes = Object.keys(byCountry);
      if (!countryCodes.length) return [];
      const countryFilter = document.getElementById('country').value;
      const videoCountries = selected?.countries || [];
      const windowCountry = selectedProfileItem()?.country;
      const knownWindowCountry = /^[A-Z]{2}$/.test(windowCountry || '');
      const codes = countryCodes.filter(code =>
        (!countryFilter || code === countryFilter) &&
        (!videoCountries.length || videoCountries.includes(code)) &&
        (!knownWindowCountry || code === windowCountry) &&
        (!product.countries.length || product.countries.includes(code)));
      return codes.map(code => ({
        code,
        label: countryName(code),
        items: byCountry[code].items || [],
      }));
    }

    function renderTitleTagList(items, productKey, country) {
      if (!items.length) return '<div class="empty">暂无标题标签。</div>';
      return `
        <div class="itemList">
          ${items.map(item => {
            const chosen = !!(selectedCaption && selectedCaption.productKey === productKey
              && selectedCaption.country === country && selectedCaption.text === copyValue(item));
            return `
            <div class="copyItem titleTagItem ${chosen ? 'selectedCaption' : ''}">
              <div>
                <div class="copyText">${escapeHtml(copyValue(item))}</div>
                ${item.translation ? `<div class="smallPath">${escapeHtml(item.translation)}</div>` : ''}
              </div>
              <div class="captionActions">
                <button data-caption="${escapeAttr(copyValue(item))}" data-product="${escapeAttr(productKey)}" data-country="${escapeAttr(country)}" aria-pressed="${chosen}" onclick="selectCaption(this.dataset.product, this.dataset.country, this.dataset.caption)">${chosen ? '已选用' : '选用'}</button>
                <button data-copy="${escapeAttr(copyValue(item))}" onclick="copyText(this.dataset.copy)">复制</button>
              </div>
            </div>
          `; }).join('')}
        </div>
      `;
    }

    function copyValue(item) {
      return item.full_text || [item.text, ...((item.tags || []).filter(Boolean))].join(' ');
    }

    function selectCaption(productKey, country, text) {
      selectedCaption = {productKey, country, text};
      renderLibrary();
      renderCaptionSelection();
    }

    function clearCaptionSelection() {
      selectedCaption = null;
      renderLibrary();
      renderCaptionSelection();
    }

    function renderCaptionSelection() {
      const host = document.getElementById('captionSelection');
      host.innerHTML = selectedCaption
        ? `<strong>已选标题与标签</strong>（本批视频共用，可跨平台沿用）：<div class="copyText">${escapeHtml(selectedCaption.text)}</div><button onclick="clearCaptionSelection()">恢复随机</button>`
        : '三个平台共用标题与标签。未指定时按视频的产品和国家随机分配，也可在下方“选用”。';
    }

    function selectedVideoItem() {
      return state && state.videos ? state.videos.find(v => v.id === selectedVideo) : null;
    }

    function selectedProfileItem() {
      const profileId = document.getElementById('bitProfile').value;
      return bitProfiles.find(profile => profile.id === profileId) || null;
    }

    function productIdFor(video, profileId) {
      if (!video || !profileId) return '';
      const config = state.publish_config || {};
      const country = (video.countries || [])[0] || '';
      const profile = selectedProfileItem();
      const storeName = profile ? (profile.store_name || '') : '';
      const accountType = profile ? (profile.account_type || '') : '';
      const productLinksByStore = config.product_links_by_store || {};
      const storeLinks = (((productLinksByStore[video.product_code] || {})[country] || {})[storeName] || {});
      if (accountType && storeLinks[accountType]) return storeLinks[accountType];
      if (storeLinks['*']) return storeLinks['*'];
      const productLinks = config.product_links || {};
      return (((productLinks[video.product_code] || {})[country] || {})[profileId]) || '';
    }

    function productShortNameFor(video) {
      if (!video) return '';
      const country = (video.countries || [])[0] || '';
      const shortNames = (state.publish_config || {}).product_short_names || {};
      return ((shortNames[video.product_code] || {})[country]) || '';
    }

    function renderPublishContext() {
      if (!state) return;
      if (publishPlatform !== 'tiktok') {
        const profile = selectedProfileItem();
        document.getElementById('enqueueButton').disabled = !profile || !selectedVideoOrder.length;
        const detail = publishPlatform === 'instagram' ? '仅发布到 Instagram，不同步到 Facebook' : '公开可见';
        const target = profile ? `发布窗口：${profileLabel(profile)} · ${detail}` : '请选择比特浏览器窗口。';
        document.getElementById('metaSummary').textContent =
          `${PLATFORM_NAMES[publishPlatform]} Reel · 已选 ${selectedVideoOrder.length} 个视频 · ${target}`;
        return;
      }
      const host = document.getElementById('productIdLine');
      const video = selectedVideoItem();
      const profileId = document.getElementById('bitProfile').value;
      const profile = selectedProfileItem();
      const batchVideos = selectedQueueVideos();
      const attachProduct = document.getElementById('attachProduct').checked;
      if (batchVideos.length) {
        if (!profileId || !profile) {
          host.className = 'publishMeta warn';
          host.innerHTML = `已选 <strong>${batchVideos.length}</strong> 个视频。请选择这一批任务使用的 TikTok 账号窗口。`;
          return;
        }
        const invalid = batchVideos.filter(item => {
          const country = (item.countries || [])[0] || '';
          return isPublishedOnPlatform(item) || isQueuedOnPlatform(item)
            || country !== profile.country
            || (attachProduct && (!productIdFor(item, profileId) || !productShortNameFor(item)));
        });
        host.className = `publishMeta ${invalid.length ? 'warn' : ''}`;
        const validationText = invalid.length
          ? `${invalid.length} 个视频已发布、已在队列，或国家${attachProduct ? '、商品映射' : ''}不匹配`
          : `可以加入队列（${attachProduct ? '挂载商品链接' : '不挂商品链接'}）`;
        host.innerHTML = `<strong>批量任务</strong>：${batchVideos.length} 个视频<br><strong>窗口</strong>：${escapeHtml(profile.name)}<br><strong>校验</strong>：${validationText}<br><strong>执行</strong>：在队列中选择顺序或随机执行`;
        return;
      }
      if (!video || !profileId) {
        host.className = 'publishMeta';
        host.innerHTML = '请选择视频和 TikTok 账号窗口后显示商品 ID。';
        return;
      }
      const country = (video.countries || [])[0] || '';
      const productId = productIdFor(video, profileId);
      const productShortName = productShortNameFor(video);
      const accountName = profile ? profile.name : profileId;
      const storeName = profile ? (profile.store_name || '未解析店铺') : '';
      const accountType = profile ? (profile.account_type || '未解析账号类型') : '';
      if (!attachProduct) {
        host.className = 'publishMeta';
        host.innerHTML = `<strong>商品链接</strong>：不挂载<br><strong>产品/国家</strong>：${escapeHtml(video.product_code)} / ${escapeHtml(country)}<br><strong>窗口</strong>：${escapeHtml(accountName)}`;
        return;
      }
      if (!productId) {
        host.className = 'publishMeta warn';
        host.innerHTML = `<strong>商品 ID 未配置</strong>：${escapeHtml(video.product_code)} / ${escapeHtml(country || '未识别国家')} / ${escapeHtml(storeName)} / ${escapeHtml(accountType)}。请先补充商品 ID 映射。`;
        return;
      }
      if (!productShortName) {
        host.className = 'publishMeta warn';
        host.innerHTML = `<strong>商品简称未配置</strong>：${escapeHtml(video.product_code)} / ${escapeHtml(country || '未识别国家')}。请先到商品映射库补充不超过 30 个字符的商品简称。`;
        return;
      }
      host.className = 'publishMeta';
      host.innerHTML = `<strong>商品 ID</strong>：${escapeHtml(productId)}<br><strong>商品简称</strong>：${escapeHtml(productShortName)}<br><strong>店铺</strong>：${escapeHtml(storeName)}<br><strong>账号类型</strong>：${escapeHtml(accountType)}<br><strong>产品/国家</strong>：${escapeHtml(video.product_code)} / ${escapeHtml(country)}<br><strong>窗口</strong>：${escapeHtml(accountName)}`;
    }

    function selectProduct(key) {
      selectedProduct = key;
      currentPage = 1;
      selectedVideo = '';
      const productSelect = document.getElementById('productSelect');
      if (productSelect) productSelect.value = selectedProduct;
      renderCountryOptions();
      render();
    }

    function selectVideo(id) {
      selectedVideo = id;
      render();
    }

    async function copyText(text) {
      await navigator.clipboard.writeText(text);
    }

    async function deleteVideo(event, id) {
      event.stopPropagation();
      const video = state.videos.find(v => v.id === id);
      if (!video) return;
      const ok = window.confirm(`确认删除这个成品视频？\n\n${video.name}`);
      if (!ok) return;
      const res = await fetch('/api/video/delete', {
        method: 'POST',
        headers: {'Content-Type': 'application/json'},
        body: JSON.stringify({video_path: video.path}),
      });
      const payload = await res.json();
      if (!res.ok || payload.error) {
        setPublishStatus(payload.error || '删除失败', 'error');
        return;
      }
      if (selectedVideo === id) selectedVideo = '';
      setPublishStatus(`已删除: ${video.name}`, 'ok');
      await loadState(true);
    }

    async function deleteSelectedVideos() {
      const videos = selectedQueueVideos();
      if (!videos.length) return setPublishStatus('请先勾选要删除的视频。', 'error');
      const preview = videos.slice(0, 8).map(video => `- ${video.name}`).join('\n');
      const more = videos.length > 8 ? `\n... 还有 ${videos.length - 8} 个` : '';
      const ok = window.confirm(`确认批量删除 ${videos.length} 个成品视频？\n删除后文件会从本地成品视频目录移除。\n\n${preview}${more}`);
      if (!ok) return;
      setPublishStatus(`正在删除 ${videos.length} 个视频...`, '');
      let deleted = 0;
      for (const video of videos) {
        const res = await fetch('/api/video/delete', {
          method: 'POST',
          headers: {'Content-Type': 'application/json'},
          body: JSON.stringify({video_path: video.path}),
        });
        const payload = await res.json();
        if (!res.ok || payload.error) {
          setPublishStatus(`批量删除中断：${video.name}，${payload.error || '删除失败'}`, 'error');
          await loadState(true);
          return;
        }
        deleted += 1;
      }
      selectedVideo = '';
      selectedVideoOrder = [];
      setPublishStatus(`已批量删除 ${deleted} 个视频。`, 'ok');
      await loadState(true);
    }

    function captionPoolForVideo(video, profile) {
      const product = state.products.find(item => item.key === video.product_key);
      const byCountry = product && product.library ? (product.library.by_country || {}) : {};
      const videoCountry = (video.countries || [])[0] || '';
      const country = profile && byCountry[profile.country] ? profile.country : videoCountry;
      const group = byCountry[country];
      return group ? (group.items || []).map(copyValue).filter(Boolean) : [];
    }

    function randomCaptionForVideo(video, profile) {
      const pool = captionPoolForVideo(video, profile);
      if (!pool.length) throw new Error(`没有可用文案：${video.name}`);
      return pool[Math.floor(Math.random() * pool.length)];
    }

    function captionForVideo(video, profile) {
      if (!selectedCaption) return randomCaptionForVideo(video, profile);
      if (selectedCaption.productKey !== video.product_key || selectedCaption.country !== profile.country
          || !captionPoolForVideo(video, profile).includes(selectedCaption.text)) {
        throw new Error(`所选标题与标签不适用于：${video.name}。请按产品/国家分批入队，或恢复随机。`);
      }
      return selectedCaption.text;
    }

    function isQueuedOnPlatform(video) {
      return queuedVideoPaths.has(`${publishPlatform}:${video.path}`);
    }

    async function loadQueueSummary() {
      const res = await fetch('/api/queue');
      const payload = await res.json();
      if (!res.ok || payload.error) throw new Error(payload.error || '读取队列失败');
      const waiting = Number((payload.counts || {}).pending || 0);
      const running = Number((payload.counts || {}).running || 0);
      queuedVideoPaths = new Set((payload.tasks || [])
        .filter(task => (task.content_type || 'video') === 'video' && task.video_path &&
          (task.status === 'pending' || task.status === 'running'))
        .map(task => `${task.platform || 'tiktok'}:${task.video_path}`));
      document.getElementById('queueBadge').textContent = `发布队列 ${waiting + running}`;
      if (state) render();
    }

    async function enqueueSelected() {
      const tiktok = publishPlatform === 'tiktok';
      const name = PLATFORM_NAMES[publishPlatform];
      const revision = platformRevision;
      const videos = selectedQueueVideos();
      const profileId = document.getElementById('bitProfile').value;
      const sameTarget = () => revision === platformRevision && (tiktok || selectedProfileItem()?.id === profileId);
      const profile = selectedProfileItem();
      const attachProduct = tiktok && document.getElementById('attachProduct').checked;
      if (!videos.length) return setPublishStatus('请勾选至少一个未发布视频。', 'error');
      if (!profileId || !profile) return setPublishStatus('请选择一个比特浏览器窗口。', 'error');

      const tasks = [];
      for (const video of videos) {
        const country = (video.countries || [])[0] || '';
        if (isPublishedOnPlatform(video)) return setPublishStatus(`${name} 已发布，不能重复入队：${video.name}`, 'error');
        if (isQueuedOnPlatform(video)) return setPublishStatus(`已在 ${name} 队列中：${video.name}`, 'error');
        if (country !== profile.country) return setPublishStatus(`账号国家与视频不匹配：${profile.country} / ${country}`, 'error');
        if (attachProduct && !productIdFor(video, profileId)) return setPublishStatus(`商品 ID 未配置：${video.product_code} / ${country}`, 'error');
        if (attachProduct && !productShortNameFor(video)) return setPublishStatus(`商品简称未配置：${video.product_code} / ${country}`, 'error');
        let caption = '';
        try { caption = captionForVideo(video, profile); }
        catch (err) { return setPublishStatus(err.message, 'error'); }
        tasks.push({video_path: video.path, caption});
      }

      const destination = tiktok
        ? `TikTok 账号：${profile.name}\n商品链接：${attachProduct ? '挂载' : '不挂载'}`
        : `${name} Reel\n比特浏览器窗口：${profileLabel(profile)}\n${publishPlatform === 'instagram' ? '不同步到 Facebook' : '可见性：公开'}`;
      if (!window.confirm(`按当前顺序加入队列？\n${tasks.length} 个视频 → ${destination}\n标题与标签：${selectedCaption ? '本批共用所选文案\n' + selectedCaption.text : '按各视频产品/国家随机分配'}\n\n加入后不会立即发布，可在队列中选择顺序或随机执行。`)) return;
      setPublishStatus(`正在加入 ${tasks.length} 个队列任务...`, '');
      const controller = new AbortController();
      const timeout = window.setTimeout(() => controller.abort(), 45000);
      try {
        const res = await fetch('/api/queue/enqueue', {
          method:'POST',
          headers:{'Content-Type':'application/json'},
          signal:controller.signal,
          body:JSON.stringify({
            platform:publishPlatform,
            profile_id:profileId,
            tasks,
            attach_product:attachProduct,
            ...(tiktok && {ai_generated:document.getElementById('aiGenerated').checked}),
          }),
        });
        const payload = await res.json();
        if (!sameTarget()) {
          if (res.ok && !payload.error) await loadQueueSummary();
          return;
        }
        if (!res.ok || payload.error) return setPublishStatus(payload.error || '加入队列失败', 'error');
        selectedVideoOrder = [];
        render();
        await loadQueueSummary();
        if (sameTarget()) setPublishStatus(`已加入 ${tasks.length} 个 ${name} 待执行任务。请前往发布队列选择“可视执行”或“后台执行”。`, 'ok');
      } catch (err) {
        const message = err?.name === 'AbortError' ? '加入队列超时，请检查 Docker 数据目录和 BitBrowser。' : `加入队列失败：${err.message || err}`;
        if (sameTarget()) setPublishStatus(message, 'error');
      } finally {
        window.clearTimeout(timeout);
      }
    }

    function setPublishStatus(text, kind = '') {
      const host = document.getElementById('publishStatus');
      host.textContent = text;
      host.className = `statusLine ${kind}`;
    }

    function countryName(code) {
      const name = countryNameFromState(code);
      return name ? `${name} (${code})` : code;
    }

    function countryNameFromState(code) {
      const item = state.countries.find(c => c.code === code);
      const known = {
        US:'美国', UK:'英国', GB:'英国', TH:'泰国', BR:'巴西',
        VN:'越南', ID:'印度尼西亚', MY:'马来西亚', PH:'菲律宾',
        SG:'新加坡', JP:'日本', MX:'墨西哥', ES:'西班牙',
        DE:'德国', FR:'法国', IT:'意大利', IE:'爱尔兰'
      };
      return item ? item.name : (known[code] || code);
    }

    function countryLabel(codes) {
      if (!codes || !codes.length) return '未识别';
      return codes.map(countryName).join(' / ');
    }

    function escapeHtml(value) {
      return String(value ?? '').replace(/[&<>"']/g, ch => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));
    }

    function escapeAttr(value) {
      return escapeHtml(value).replace(/`/g, '&#96;');
    }

    loadState().catch(err => {
      document.body.innerHTML = `<pre>页面初始化失败: ${escapeHtml(err.message)}</pre>`;
    });
  </script>
</body>
</html>"""


DAILY_KPI_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>每日发布 KPI</title>
  <style>
    :root { --bg:#f6f3ea; --surface:#fffdf7; --soft:#eee9dd; --ink:#101010; --muted:#666157; --line:#151515; --accent:#d9ff63; --teal:#0e766e; --red:#b42318; --blue:#2463eb; }
    * { box-sizing:border-box; }
    body { margin:0; background:var(--bg); color:var(--ink); font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Arial,"PingFang SC",sans-serif; font-size:13px; }
    header { min-height:72px; padding:12px 22px; display:flex; align-items:center; justify-content:space-between; gap:16px; border-bottom:1px solid var(--line); background:var(--surface); }
    h1 { margin:0; font-size:24px; }
    .sub { margin-top:5px; color:var(--muted); font-size:12px; }
    nav, .actions { display:flex; gap:8px; align-items:center; flex-wrap:wrap; }
    button, a.button { border:1px solid var(--line); background:#fff; color:var(--ink); padding:8px 11px; font-weight:800; font-size:12px; text-decoration:none; cursor:pointer; box-shadow:3px 3px 0 rgba(16,16,16,.12); }
    button:hover, a.button:hover { background:var(--accent); }
    button.primary { background:var(--ink); color:#fff; box-shadow:4px 4px 0 var(--accent); }
    button.danger { color:var(--red); }
    main { min-width:0; padding:16px; display:grid; gap:14px; }
    section { min-width:0; border:1px solid var(--line); background:var(--surface); }
    .sectionHead { min-height:42px; padding:9px 12px; display:flex; align-items:center; justify-content:space-between; gap:12px; border-bottom:1px solid var(--line); background:var(--soft); }
    .sectionHead h2 { margin:0; font-size:14px; }
    .filters { padding:12px; display:grid; grid-template-columns:minmax(150px,1fr) minmax(130px,1fr) minmax(130px,1fr) minmax(130px,1fr) auto auto; gap:10px; align-items:end; }
    label { display:block; margin-bottom:4px; color:var(--muted); font-size:11px; font-weight:800; }
    input, select { width:100%; height:36px; border:1px solid var(--line); background:#fff; color:var(--ink); padding:7px 9px; font:inherit; }
    .statusLine { min-height:20px; padding:0 12px 10px; color:var(--teal); font-size:12px; }
    .statusLine.error { color:var(--red); }
    .summary { display:grid; grid-template-columns:repeat(5,minmax(120px,1fr)); }
    .metric { min-height:78px; padding:12px; border-right:1px solid var(--line); }
    .metric:last-child { border-right:0; }
    .metricLabel { color:var(--muted); font-size:11px; font-weight:800; }
    .metricValue { margin-top:7px; font-size:22px; font-weight:900; }
    .tableWrap { min-width:0; max-width:100%; overflow:auto; }
    table { width:100%; min-width:1100px; border-collapse:collapse; }
    th, td { padding:9px 8px; text-align:left; vertical-align:middle; border-bottom:1px solid rgba(16,16,16,.16); }
    th { background:var(--soft); font-size:11px; white-space:nowrap; }
    .kpiTable td { height:54px; }
    .status { display:inline-block; min-width:46px; padding:3px 6px; border:1px solid var(--line); font-size:10px; font-weight:900; text-align:center; white-space:nowrap; }
    .status.met { background:var(--teal); color:#fff; }
    .status.unmet { background:#fff0f0; color:var(--red); }
    .windowName { max-width:330px; font-weight:780; overflow-wrap:anywhere; }
    .muted { color:var(--muted); font-size:11px; }
    .number { font-size:17px; font-weight:900; }
    .progressTrack { width:150px; height:9px; border:1px solid var(--line); background:#fff; overflow:hidden; }
    .progressFill { height:100%; background:var(--blue); }
    .recordVideo { max-width:360px; overflow-wrap:anywhere; }
    .empty { padding:28px; color:var(--muted); text-align:center; }
    @media (max-width:900px) { header { align-items:flex-start; flex-direction:column; } .filters { grid-template-columns:1fr 1fr; } .summary { grid-template-columns:1fr 1fr; } .metric { border-bottom:1px solid var(--line); } .metric:last-child { grid-column:1 / -1; } }
    @media (max-width:560px) { main { padding:10px; } .filters { grid-template-columns:1fr; } .summary { grid-template-columns:1fr 1fr; } }
  </style>
</head>
<body>
  <header>
    <div><h1>每日发布 KPI</h1><div class="sub">按比特浏览器窗口核对日发目标与发布明细</div></div>
    <!-- APP_HEADER_ACTIONS -->
  </header>
  <main>
    <section>
      <div class="filters">
        <div><label>统计日期</label><input id="selectedDate" type="date" onchange="loadKpis()" /></div>
        <div><label>每窗口日目标</label><input id="dailyTarget" type="number" min="1" max="100" step="1" value="3" /></div>
        <div><label>国家</label><select id="countryFilter" onchange="renderKpiRows()"><option value="">全部国家</option></select></div>
        <div><label>达标状态</label><select id="statusFilter" onchange="renderKpiRows()"><option value="">全部状态</option><option value="unmet">未达标</option><option value="met">已达标</option></select></div>
        <button class="primary" onclick="saveTarget()">保存目标</button>
        <button onclick="setToday()">回到今天</button>
      </div>
      <div id="statusLine" class="statusLine"></div>
    </section>

    <section>
      <div class="summary">
        <div class="metric"><div class="metricLabel">窗口总数</div><div id="accountCount" class="metricValue">0</div></div>
        <div class="metric"><div class="metricLabel">已达标</div><div id="metCount" class="metricValue">0</div></div>
        <div class="metric"><div class="metricLabel">未达标</div><div id="unmetCount" class="metricValue">0</div></div>
        <div class="metric"><div class="metricLabel">当日发布</div><div id="publishedCount" class="metricValue">0</div></div>
        <div class="metric"><div class="metricLabel">总体完成率</div><div id="overallRate" class="metricValue">0%</div></div>
      </div>
    </section>

    <section>
      <div class="sectionHead"><h2>窗口达标情况</h2><span id="kpiCount" class="muted"></span></div>
      <div class="tableWrap">
        <table class="kpiTable">
          <thead><tr><th>#</th><th>状态</th><th>比特浏览器窗口</th><th>国家</th><th>店铺</th><th>账号类型</th><th>已发布</th><th>目标</th><th>还差</th><th>完成率</th></tr></thead>
          <tbody id="kpiRows"></tbody>
        </table>
      </div>
    </section>

    <section>
      <div class="sectionHead"><h2>发布明细</h2><span id="recordCount" class="muted"></span></div>
      <div class="tableWrap">
        <table>
          <thead><tr><th>#</th><th>时间</th><th>账号</th><th>方式</th><th>产品/国家</th><th>商品 ID</th><th>成品</th><th>操作</th></tr></thead>
          <tbody id="recordRows"></tbody>
        </table>
      </div>
    </section>
  </main>
  <script>
    let kpiData = null;

    async function loadKpis() {
      const dateValue = document.getElementById('selectedDate').value;
      const url = '/api/daily-kpis' + (dateValue ? `?date=${encodeURIComponent(dateValue)}` : '');
      const res = await fetch(url);
      const body = await res.json();
      if (!res.ok || body.error) return setStatus(body.error || '读取每日 KPI 失败', true);
      kpiData = body;
      document.getElementById('selectedDate').value = body.date;
      document.getElementById('dailyTarget').value = body.target_per_account;
      renderCountryOptions();
      renderSummary();
      renderKpiRows();
      renderRecords();
      setStatus(body.warning || `已读取 ${body.summary.account_count} 个窗口。`, Boolean(body.warning));
    }

    function renderCountryOptions() {
      const select = document.getElementById('countryFilter');
      const selected = select.value;
      select.innerHTML = '<option value="">全部国家</option>' + (kpiData.countries || []).map(code => `<option value="${escapeHtml(code)}">${escapeHtml(code)}</option>`).join('');
      if ((kpiData.countries || []).includes(selected)) select.value = selected;
    }

    function renderSummary() {
      const summary = kpiData.summary || {};
      document.getElementById('accountCount').textContent = summary.account_count || 0;
      document.getElementById('metCount').textContent = summary.met_count || 0;
      document.getElementById('unmetCount').textContent = summary.unmet_count || 0;
      document.getElementById('publishedCount').textContent = `${summary.total_published || 0} / ${summary.total_target || 0}`;
      document.getElementById('overallRate').textContent = `${formatRate(summary.completion_rate)}%`;
    }

    function filteredKpiRows() {
      const country = document.getElementById('countryFilter').value;
      const status = document.getElementById('statusFilter').value;
      return (kpiData.rows || []).filter(row => (!country || row.country === country) && (!status || (status === 'met') === Boolean(row.met)));
    }

    function renderKpiRows() {
      if (!kpiData) return;
      const rows = filteredKpiRows();
      document.getElementById('kpiCount').textContent = `${rows.length} 个窗口`;
      document.getElementById('kpiRows').innerHTML = rows.length ? rows.map((row, index) => {
        const rateWidth = Math.min(100, Number(row.completion_rate || 0));
        return `<tr>
          <td>${index + 1}</td>
          <td><span class="status ${row.met ? 'met' : 'unmet'}">${row.met ? '达标' : '未达标'}</span></td>
          <td><div class="windowName">${escapeHtml(row.name)}</div><div class="muted">${escapeHtml(row.account_name || '')}${row.live ? '' : ' · 历史账号'}</div></td>
          <td>${escapeHtml(row.country || '未识别')}</td><td>${escapeHtml(row.store_name || '-')}</td><td>${escapeHtml(row.account_type || '-')}</td>
          <td class="number">${row.published}</td><td>${row.target}</td><td>${row.remaining}</td>
          <td><div>${formatRate(row.completion_rate)}%</div><div class="progressTrack"><div class="progressFill" style="width:${rateWidth}%"></div></div></td>
        </tr>`;
      }).join('') : '<tr><td colspan="10" class="empty">当前筛选下没有窗口。</td></tr>';
    }

    function renderRecords() {
      const rows = kpiData.records || [];
      document.getElementById('recordCount').textContent = `${rows.length} 条`;
      document.getElementById('recordRows').innerHTML = rows.length ? rows.map((row, index) => `<tr>
        <td>${index + 1}</td><td>${escapeHtml(row.published_at || '')}</td><td>${escapeHtml(row.account_name || row.profile_id || '')}</td>
        <td>${row.publish_mode === 'manual' ? '手动' : '自动'}</td><td>${escapeHtml(row.product_code || '')} / ${escapeHtml(row.country || '')}</td>
        <td>${escapeHtml(row.product_id || '')}</td><td class="recordVideo">${escapeHtml(row.video_name || '')}</td>
        <td><button class="danger" onclick="deleteRecord(${row.record_index})">删除记录</button></td>
      </tr>`).join('') : '<tr><td colspan="8" class="empty">所选日期没有发布记录。</td></tr>';
    }

    async function saveTarget() {
      const target = Number(document.getElementById('dailyTarget').value);
      const res = await fetch('/api/daily-kpis/settings', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({target_per_account:target})});
      const body = await res.json();
      if (!res.ok || body.error) return setStatus(body.error || '保存失败', true);
      setStatus(`已将每窗口日目标设置为 ${body.target_per_account} 条。`);
      await loadKpis();
    }

    async function deleteRecord(recordIndex) {
      if (!confirm('确认删除这条发布记录？这不会删除成品文件。')) return;
      const res = await fetch('/api/records/delete', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({index:recordIndex})});
      const body = await res.json();
      if (!res.ok || body.error) return setStatus(body.error || '删除失败', true);
      await loadKpis();
    }

    function setToday() { document.getElementById('selectedDate').value = ''; loadKpis(); }
    function setStatus(text, error=false) { const el=document.getElementById('statusLine'); el.textContent=text; el.className=`statusLine ${error ? 'error' : ''}`; }
    function formatRate(value) { return Number(value || 0).toFixed(1).replace(/\.0$/, ''); }
    function escapeHtml(value) { return String(value ?? '').replace(/[&<>"']/g, ch => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch])); }
    loadKpis().catch(err => setStatus(err.message, true));
  </script>
</body>
</html>"""


PRODUCT_ID_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>商品 ID 映射表</title>
  <style>
    body { margin:0; background:var(--bg); color:var(--text); font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC",Arial,sans-serif; }
    header { display:flex; align-items:center; justify-content:space-between; gap:12px; padding:16px 22px; border-bottom:1px solid var(--line); background:var(--surface); }
    h1 { margin:0; font-size:22px; }
    main { padding:16px; }
    a, button { color:var(--text); }
    .actions { display:flex; gap:8px; align-items:center; flex-wrap:wrap; }
    button { border:1px solid var(--line); background:var(--surface-raised); padding:8px 12px; font-weight:800; cursor:pointer; box-shadow:none; }
    button.primary { background:#e7edf5; color:#11161d; box-shadow:none; }
    button.danger { color:var(--red); }
    section { border:1px solid var(--line); background:var(--surface); margin-bottom:14px; }
    .head { padding:10px 12px; border-bottom:1px solid var(--line); background:var(--surface-soft); color:var(--text); font-weight:850; }
    .body { padding:12px; overflow:auto; }
    label { display:block; font-size:11px; font-weight:800; color:var(--muted); margin-bottom:4px; }
    input, select { width:100%; border:1px solid var(--line); background:#0d1116; color:var(--text); padding:8px; font:inherit; box-sizing:border-box; }
    .grid { display:grid; grid-template-columns:repeat(7,minmax(120px,1fr)) auto; gap:10px; align-items:end; }
    table { width:100%; border-collapse:collapse; font-size:13px; }
    th, td { border-bottom:1px solid var(--line-soft); color:var(--text); padding:8px; text-align:left; vertical-align:top; }
    th { background:var(--surface-soft); font-size:11px; text-transform:uppercase; }
    .muted { color:var(--muted); font-size:12px; overflow-wrap:anywhere; }
    .status { min-height:18px; margin-top:8px; font-size:12px; color:var(--teal); }
    .status.error { color:var(--red); }
    @media (max-width:900px) { .grid { grid-template-columns:1fr; } }
  </style>
</head>
<body>
  <header>
    <div>
      <h1>商品 ID 映射表</h1>
      <div class="muted" id="configPath"></div>
    </div>
    <!-- APP_HEADER_ACTIONS -->
  </header>
  <main>
    <section>
      <div class="head">新增 / 更新映射</div>
      <div class="body">
        <div class="grid">
          <div><label>产品</label><select id="productCode" onchange="fillShortNameFromExisting()"></select></div>
          <div><label>比特窗口</label><select id="profileSelect" onchange="fillFromProfile()"></select></div>
          <div><label>国家</label><input id="country" readonly placeholder="自动填入" /></div>
          <div><label>店铺名称</label><input id="storeName" readonly placeholder="自动填入" /></div>
          <div><label>账号类型</label><input id="accountType" readonly placeholder="自动填入" /></div>
          <div><label>商品 ID</label><input id="productId" placeholder="1735..." /></div>
          <div><label>商品简称（最多 30 字符）</label><input id="productShortName" maxlength="30" placeholder="按产品和国家共用" /></div>
          <button class="primary" onclick="saveRow()">保存</button>
        </div>
        <div id="status" class="status"></div>
      </div>
    </section>
    <section>
      <div class="head">映射列表</div>
      <div class="body">
        <table>
          <thead><tr><th>产品</th><th>国家</th><th>店铺名称</th><th>账号类型</th><th>商品 ID</th><th>商品简称</th><th>操作</th></tr></thead>
          <tbody id="rows"></tbody>
        </table>
      </div>
    </section>
  </main>
  <script>
    let rows = [];
    let groupedRows = [];
    let products = [];
    let bitProfiles = [];
    async function loadRows() {
      const res = await fetch('/api/product-ids');
      const payload = await res.json();
      rows = payload.rows || [];
      products = payload.products || [];
      document.getElementById('configPath').textContent = payload.config_path || '';
      renderProductOptions();
      await loadProfiles();
      groupedRows = groupProductIdRows(rows);
      document.getElementById('rows').innerHTML = groupedRows.map((row, index) => `
        <tr>
          <td>${escapeHtml(productLabel(row.product_code))}</td>
          <td>${escapeHtml(row.country)}</td>
          <td>${escapeHtml(row.store_name || '')}</td>
          <td>${escapeHtml(row.account_type_label || row.account_type || '')}</td>
          <td>${escapeHtml(row.product_id)}</td>
          <td>${escapeHtml(row.product_short_name || '')}</td>
          <td>
            <button onclick="editRow(${index})">编辑</button>
            <button class="danger" onclick="deleteRow(${index})">删除</button>
          </td>
        </tr>
      `).join('');
    }
    function groupProductIdRows(sourceRows) {
      const groups = new Map();
      for (const row of sourceRows) {
        const key = [row.product_code, row.country, row.store_name || '', row.product_id || ''].join('||');
        if (!groups.has(key)) {
          groups.set(key, {
            ...row,
            children: [],
            account_types: [],
          });
        }
        const group = groups.get(key);
        group.children.push(row);
        const accountType = row.account_type || '*';
        if (!group.account_types.includes(accountType)) group.account_types.push(accountType);
      }
      return Array.from(groups.values()).map(group => ({
        ...group,
        account_type_label: group.account_types
          .map(value => value === '*' ? '全部账号类型' : value)
          .join('/'),
      }));
    }
    function renderProductOptions() {
      const select = document.getElementById('productCode');
      const current = select.value;
      const productOptions = products.length
        ? products.map(product => {
            const code = product.code || product.key || '';
            const name = product.name || product.key || '';
            return { code, label: `${code} - ${name}` };
          })
        : uniqueRows().map(row => ({ code: row.product_code, label: row.product_code }));
      select.innerHTML = productOptions.map(item => `<option value="${escapeHtml(item.code)}">${escapeHtml(item.label)}</option>`).join('');
      if (productOptions.some(item => item.code === current)) select.value = current;
      else if (productOptions.length) select.value = productOptions[0].code;
    }
    function productLabel(code) {
      const product = products.find(item => (item.code || item.key || '') === code);
      if (!product) return code || '';
      return `${product.code || product.key || ''} - ${product.name || product.key || ''}`;
    }
    function uniqueRows() {
      const seen = new Set();
      return rows.filter(row => {
        if (seen.has(row.product_code)) return false;
        seen.add(row.product_code);
        return true;
      });
    }
    async function loadProfiles() {
      const select = document.getElementById('profileSelect');
      const current = select.value;
      select.innerHTML = '<option value="">读取窗口中...</option>';
      try {
        const res = await fetch('/api/bitbrowser/profiles');
        const payload = await res.json();
        if (!res.ok || payload.error) throw new Error(payload.error || '读取失败');
        bitProfiles = payload.profiles || [];
        select.innerHTML = '<option value="">选择一个比特窗口</option>' + bitProfiles.map(profile => {
          const label = [profile.seq ? `#${profile.seq}` : '', profile.name || profile.id].filter(Boolean).join(' ');
          return `<option value="${escapeHtml(profile.id)}">${escapeHtml(label)}</option>`;
        }).join('');
        if (bitProfiles.some(profile => profile.id === current)) select.value = current;
        else if (bitProfiles.length) select.value = bitProfiles[0].id;
        fillFromProfile();
      } catch (error) {
        bitProfiles = [];
        select.innerHTML = '<option value="">比特窗口读取失败</option>';
        setStatus(`比特窗口读取失败: ${error.message}`, true);
      }
    }
    function fillFromProfile() {
      const profileId = document.getElementById('profileSelect').value;
      const profile = bitProfiles.find(item => item.id === profileId);
      document.getElementById('country').value = profile ? (profile.country || '') : '';
      document.getElementById('storeName').value = profile ? (profile.store_name || '') : '';
      document.getElementById('accountType').value = profile ? (profile.account_type || '') : '';
      fillShortNameFromExisting();
    }
    function fillShortNameFromExisting() {
      const productCode = document.getElementById('productCode').value;
      const country = document.getElementById('country').value;
      const existing = rows.find(row => row.product_code === productCode && row.country === country && row.product_short_name);
      document.getElementById('productShortName').value = existing ? existing.product_short_name : '';
    }
    function editRow(index) {
      const row = (groupedRows[index] && groupedRows[index].children[0]) || groupedRows[index] || rows[index];
      document.getElementById('productCode').value = row.product_code || '';
      const profile = bitProfiles.find(item =>
        item.country === row.country &&
        item.store_name === row.store_name &&
        item.account_type === row.account_type
      );
      document.getElementById('profileSelect').value = profile ? profile.id : '';
      if (profile) fillFromProfile();
      else {
        document.getElementById('country').value = row.country || '';
        document.getElementById('storeName').value = row.store_name || '';
        document.getElementById('accountType').value = row.account_type === '*' ? '' : (row.account_type || '');
      }
      document.getElementById('productId').value = row.product_id || '';
      document.getElementById('productShortName').value = row.product_short_name || '';
      setStatus('已载入，可修改后保存。');
    }
    async function saveRow() {
      const payload = {
        product_code: document.getElementById('productCode').value,
        country: document.getElementById('country').value,
        store_name: document.getElementById('storeName').value,
        account_type: document.getElementById('accountType').value,
        product_id: document.getElementById('productId').value,
        product_short_name: document.getElementById('productShortName').value,
      };
      const res = await fetch('/api/product-ids/upsert', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload)});
      const body = await res.json();
      if (!res.ok || body.error) return setStatus(body.error || '保存失败', true);
      setStatus('已保存。');
      await loadRows();
    }
    async function deleteRow(index) {
      const row = groupedRows[index];
      if (!confirm(`确认删除映射？\n${row.product_code} / ${row.country} / ${row.store_name} / ${row.account_type_label || row.account_type} / ${row.product_id}`)) return;
      const targets = row.children && row.children.length ? row.children : [row];
      for (const target of targets) {
        const res = await fetch('/api/product-ids/delete', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(target)});
        const body = await res.json();
        if (!res.ok || body.error) return setStatus(body.error || '删除失败', true);
      }
      setStatus('已删除。');
      await loadRows();
    }
    function setStatus(text, error=false) {
      const el = document.getElementById('status');
      el.textContent = text;
      el.className = `status ${error ? 'error' : ''}`;
    }
    function escapeHtml(value) {
      return String(value ?? '').replace(/[&<>"']/g, ch => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));
    }
    loadRows().catch(err => setStatus(err.message, true));
  </script>
</body>
</html>"""


RECORDS_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>发布记录表</title>
  <style>
    body { margin:0; background:#f6f3ea; color:#101010; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC",Arial,sans-serif; }
    header { display:flex; align-items:center; justify-content:space-between; gap:12px; padding:16px 22px; border-bottom:1px solid #111; background:#fffdf7; }
    h1 { margin:0; font-size:22px; }
    main { padding:16px; }
    button { border:1px solid #111; background:#fff; padding:8px 12px; font-weight:800; cursor:pointer; box-shadow:3px 3px 0 rgba(16,16,16,.13); }
    button.danger { color:#b42318; }
    section { border:1px solid #111; background:#fffdf7; }
    .head { padding:10px 12px; border-bottom:1px solid #111; background:#eee9dd; font-weight:850; display:flex; justify-content:space-between; gap:10px; }
    .body { padding:12px; overflow:auto; }
    table { width:100%; border-collapse:collapse; font-size:12px; }
    th, td { border-bottom:1px solid rgba(16,16,16,.16); padding:8px; text-align:left; vertical-align:top; }
    th { background:#eee9dd; font-size:11px; text-transform:uppercase; white-space:nowrap; }
    .muted { color:#5e5a51; font-size:12px; overflow-wrap:anywhere; }
    .status { min-height:18px; margin-top:8px; font-size:12px; color:#0e766e; }
    .status.error { color:#b42318; }
    .actions { display:flex; gap:8px; align-items:center; flex-wrap:wrap; }
  </style>
</head>
<body>
  <header>
    <div>
      <h1>发布记录表</h1>
      <div class="muted" id="recordsPath"></div>
    </div>
    <div class="actions">
      <a href="/"><button>成品管理</button></a>
      <a href="/product-id"><button>商品 ID 映射</button></a>
      <button onclick="loadRows()">刷新</button>
    </div>
  </header>
  <main>
    <section>
      <div class="head"><span>记录列表</span><span id="count" class="muted"></span></div>
      <div class="body">
        <table>
          <thead><tr><th>#</th><th>状态</th><th>方式</th><th>产品</th><th>国家</th><th>账号</th><th>商品 ID</th><th>AI</th><th>可见性</th><th>时间</th><th>视频文件</th><th>操作</th></tr></thead>
          <tbody id="rows"></tbody>
        </table>
        <div id="status" class="status"></div>
      </div>
    </section>
  </main>
  <script>
    let records = [];
    async function loadRows() {
      const res = await fetch('/api/records');
      const payload = await res.json();
      records = payload.records || [];
      document.getElementById('recordsPath').textContent = payload.records_path || '';
      document.getElementById('count').textContent = `${records.length} 条`;
      document.getElementById('rows').innerHTML = records.map((row, index) => `
        <tr>
          <td>${index + 1}</td>
          <td>${escapeHtml(row.status || '')}</td>
          <td>${escapeHtml(publishModeLabel(row.publish_mode))}</td>
          <td>${escapeHtml(row.product_code || '')}</td>
          <td>${escapeHtml(row.country || '')}</td>
          <td>${escapeHtml(row.account_name || row.profile_id || '')}</td>
          <td>${row.attach_product === false ? '不挂车' : escapeHtml(row.product_id || '')}</td>
          <td>${row.ai_generated ? '是' : '否'}</td>
          <td>${escapeHtml(row.visibility || '')}</td>
          <td>${escapeHtml(row.published_at || '')}</td>
          <td class="muted">${escapeHtml(videoFileName(row))}</td>
          <td><button class="danger" onclick="deleteRow(${index})">删除记录</button></td>
        </tr>
      `).join('');
    }
    async function deleteRow(index) {
      if (!confirm(`确认删除第 ${index + 1} 条发布记录？\\n这不会删除视频文件。`)) return;
      const res = await fetch('/api/records/delete', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({index})});
      const body = await res.json();
      if (!res.ok || body.error) return setStatus(body.error || '删除失败', true);
      setStatus('已删除记录。');
      await loadRows();
    }
    function setStatus(text, error=false) {
      const el = document.getElementById('status');
      el.textContent = text;
      el.className = `status ${error ? 'error' : ''}`;
    }
    function videoFileName(row) {
      if (row.video_name) return row.video_name;
      const path = row.video_path || '';
      return path.split('/').filter(Boolean).pop() || '';
    }
    function publishModeLabel(value) {
      if (value === 'manual') return '手动';
      if (value === 'auto') return '自动';
      return '自动';
    }
    function escapeHtml(value) {
      return String(value ?? '').replace(/[&<>"']/g, ch => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));
    }
    loadRows().catch(err => setStatus(err.message, true));
  </script>
</body>
</html>"""


QUEUE_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>发布队列</title>
  <style>
    :root { --bg:#f6f3ea; --surface:#fffdf7; --soft:#eee9dd; --ink:#101010; --muted:#666157; --line:#151515; --accent:#d9ff63; --blue:#2463eb; --teal:#0e766e; --red:#b42318; --amber:#9a6700; }
    * { box-sizing:border-box; }
    body { margin:0; background:var(--bg); color:var(--ink); font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Arial,"PingFang SC",sans-serif; font-size:13px; }
    header { min-height:72px; padding:0 22px; display:flex; align-items:center; justify-content:space-between; gap:16px; border-bottom:1px solid var(--line); background:var(--surface); }
    h1 { margin:0; font-size:24px; }
    .sub { margin-top:6px; color:var(--muted); font-size:12px; }
    nav { display:flex; gap:8px; flex-wrap:wrap; }
    button, a.button { border:1px solid var(--line); background:#fff; color:var(--ink); padding:8px 11px; font-weight:800; font-size:12px; text-decoration:none; cursor:pointer; box-shadow:3px 3px 0 rgba(16,16,16,.12); }
    input, select { min-height:34px; border:1px solid var(--line); background:#fff; color:var(--ink); padding:6px 8px; font:inherit; }
    button:hover, a.button:hover { background:var(--accent); }
    button.primary { background:var(--ink); color:#fff; box-shadow:4px 4px 0 var(--accent); }
    button:disabled { background:#e3e0d8; color:#777; cursor:not-allowed; opacity:.65; box-shadow:none; }
    button.danger { color:var(--red); }
    main { padding:16px; }
    section { border:1px solid var(--line); background:var(--surface); }
    .summary { display:grid; grid-template-columns:repeat(7,minmax(105px,1fr)); border-bottom:1px solid var(--line); }
    .metric { padding:12px; border-right:1px solid var(--line); }
    .metric:last-child { border-right:0; }
    button.metric { border:0; border-right:1px solid var(--line); border-radius:0; background:transparent; color:inherit; text-align:left; box-shadow:none; }
    button.metric:hover { background:var(--accent); }
    button.metric.active { background:var(--ink); color:var(--bg); box-shadow:inset 0 -4px 0 var(--accent); }
    button.metric.active .metricLabel { color:inherit; }
    .metricLabel { color:var(--muted); font-size:11px; font-weight:760; }
    .metricValue { margin-top:5px; font-size:19px; font-weight:860; }
    .toolbar { min-height:54px; padding:9px 12px; display:flex; align-items:center; justify-content:space-between; gap:12px; border-bottom:1px solid var(--line); background:var(--soft); }
    .toolbarActions { display:flex; gap:8px; flex-wrap:wrap; }
    .statusText { color:var(--muted); font-size:12px; }
    .listFilters { display:flex; align-items:center; flex-wrap:wrap; gap:8px; padding:8px 12px; border-bottom:1px solid var(--line); }
    #queueProfile { width:min(340px,100%); }
    #queueProduct { max-width:min(240px,100%); }
    #verificationTools:not([hidden]), #verificationProgress:not([hidden]), #selectionTools:not([hidden]) { display:flex; align-items:center; flex-wrap:wrap; gap:8px; }
    #verificationProgress { padding:8px 12px; border-bottom:1px solid var(--line); }
    .verifyCheck { white-space:nowrap; }
    .verifyCheck input { min-height:0; vertical-align:middle; margin:0 5px 0 0; }
    .postId { color:var(--blue); white-space:nowrap; font-variant-numeric:tabular-nums; }
    .verificationNote { max-width:240px; min-width:100px; overflow-wrap:anywhere; }
    #dailyVerification:not([hidden]) { margin-left:auto; display:flex; flex-wrap:wrap; gap:8px; align-items:center; }
    #dailyVerification button { color:var(--blue); }
    dialog { width:min(620px,95vw); color:var(--ink); background:var(--surface); border:1px solid var(--line); overflow-wrap:anywhere; }
    dialog::backdrop { background:#0008; }
    #verifyTimeDialog { width:min(410px,95vw); }
    #verifyTimeDialog label { display:flex; align-items:center; justify-content:space-between; }
    #verifyTimeDialog .toolbarActions { margin-top:16px; justify-content:flex-end; }
    #verifyRuns { max-height:60vh; overflow:auto; }
    #verifyRuns article { padding:12px 0; line-height:1.8; border-bottom:1px solid var(--line); }
    #verifyRuns summary { color:var(--blue); cursor:pointer; }
    #candidateList > div { padding:12px 0; border-top:1px solid var(--line); }
    #candidateList button { float:right; }
    .tableWrap { overflow:auto; }
    table { width:100%; border-collapse:collapse; min-width:1380px; }
    th, td { padding:9px 8px; text-align:left; vertical-align:top; border-bottom:1px solid rgba(16,16,16,.16); }
    th { position:sticky; top:0; background:var(--soft); font-size:11px; z-index:1; }
    td { line-height:1.4; }
    .status { display:inline-block; padding:3px 6px; border:1px solid var(--line); font-weight:800; font-size:10px; white-space:nowrap; }
    .status.pending { background:#fff; }
    .status.running { background:var(--blue); color:#fff; }
    .status.published { background:var(--teal); color:#fff; }
    .status.failed, .status.needs_review { background:#fff0f0; color:var(--red); }
    .status.canceled { color:var(--muted); }
    .videoName { max-width:250px; font-weight:760; overflow-wrap:anywhere; }
    .caption { max-width:330px; color:var(--muted); overflow-wrap:anywhere; }
    .error { max-width:260px; color:var(--red); overflow-wrap:anywhere; }
    .actions { display:flex; gap:5px; flex-wrap:wrap; min-width:170px; }
    .actions button { padding:5px 7px; box-shadow:none; }
    .empty { padding:28px; color:var(--muted); text-align:center; }
    .pagination { position:sticky; bottom:0; z-index:2; min-height:48px; padding:9px 12px; display:flex; flex-wrap:wrap; align-items:center; justify-content:flex-end; gap:8px; border-top:1px solid var(--line); background:var(--soft); }
    .pagination[hidden] { display:none; }
    .pageInfo { min-width:180px; color:var(--muted); text-align:center; font-size:12px; }
    @media (max-width:760px) { header { padding:12px; align-items:flex-start; flex-direction:column; } .summary { grid-template-columns:1fr 1fr; } .metric { border-bottom:1px solid var(--line); } .toolbar { align-items:flex-start; flex-direction:column; } }
  </style>
</head>
<body>
  <header>
    <div><h1>发布队列</h1><div class="sub" id="queueOrderHint">全局串行执行 · 每次执行一条任务</div></div>
    <!-- APP_HEADER_ACTIONS -->
  </header>
  <main>
    <section>
      <div class="summary">
        <div class="metric"><div class="metricLabel">队列状态</div><div id="workerState" class="metricValue">-</div></div>
        <button type="button" class="metric filterMetric" data-filter="running" aria-pressed="false" onclick="selectTaskFilter('running')"><div class="metricLabel">正在发布</div><div id="runningCount" class="metricValue">0</div></button>
        <button type="button" class="metric filterMetric active" data-filter="pending" aria-pressed="true" onclick="selectTaskFilter('pending')"><div class="metricLabel">等待任务</div><div id="pendingCount" class="metricValue">0</div></button>
        <button type="button" class="metric filterMetric" data-filter="problem" aria-pressed="false" onclick="selectTaskFilter('problem')"><div class="metricLabel">异常任务</div><div id="problemCount" class="metricValue">0</div></button>
        <button type="button" class="metric filterMetric" data-filter="published" aria-pressed="false" onclick="selectTaskFilter('published')"><div class="metricLabel">已发布</div><div id="publishedCount" class="metricValue">0</div></button>
        <button type="button" class="metric filterMetric" data-filter="canceled" aria-pressed="false" onclick="selectTaskFilter('canceled')"><div class="metricLabel">已取消</div><div id="canceledCount" class="metricValue">0</div></button>
        <div class="metric"><div class="metricLabel">下一条倒计时</div><div id="countdown" class="metricValue">--</div></div>
      </div>
      <div class="toolbar">
        <div id="queueStatus" class="statusText">正在读取队列...</div>
        <div class="toolbarActions">
          <select id="executionOrder" aria-label="执行顺序" onchange="render()" disabled>
            <option value="sequential">顺序执行（10 秒）</option>
            <option value="random">随机执行（10～30 秒）</option>
          </select>
          <input id="scheduleTime" type="datetime-local" aria-label="预约执行时间" />
          <select id="scheduleMode" aria-label="预约执行方式"><option value="visible">可视执行</option><option value="headless">后台执行</option></select>
          <button id="scheduleButton" onclick="scheduleQueue()">预约执行</button>
          <button id="cancelScheduleButton" onclick="controlQueue('cancel_schedule')">取消预约</button>
          <button id="visibleButton" class="primary" onclick="startQueue('visible')">可视执行</button>
          <button id="headlessButton" onclick="startQueue('headless')">后台执行</button>
          <button id="pauseButton" onclick="controlQueue('pause')">暂停队列</button>
          <button class="danger" onclick="clearPending()">清空等待任务</button>
        </div>
      </div>
      <div class="listFilters">
        <label for="queuePlatform">任务平台</label>
        <select id="queuePlatform" onchange="selectTaskFilter(activeStatus)">
          <option value="">全部平台</option><option value="tiktok">TikTok</option><option value="facebook">Facebook</option><option value="instagram">Instagram</option>
        </select>
        <label for="queueProfile">窗口名称</label>
        <input id="queueProfile" type="search" list="queueProfileNames" autocomplete="off" placeholder="输入窗口名称或账号关键词" oninput="selectTaskFilter(activeStatus)">
        <datalist id="queueProfileNames"></datalist>
        <label for="queueProduct">产品</label>
        <select id="queueProduct" onchange="selectTaskFilter(activeStatus)"><option value="">全部产品</option></select>
        <button type="button" onclick="clearQueueFilters()">重置筛选</button>
        <span class="statusText">仅筛选下方列表，上方统计和队列操作仍针对全部任务。</span>
        <div id="selectionTools" hidden>
          <button id="selectPage" onclick="toggleTaskSelection(true)">全选本页</button>
          <button id="selectAllTasks" onclick="toggleTaskSelection()">全选</button>
          <button id="deleteSelected" class="danger" onclick="deleteRecords()" disabled>删除选中 (0)</button>
          <span class="statusText">全选包含当前筛选结果的所有页，仅删除队列记录。</span>
          <span id="deleteMessage" role="status"></span>
        </div>
        <div id="verificationTools" hidden>
          <button id="verifySelected" onclick="verifyBatch(false)">核对选中</button>
          <button id="verifyAll" onclick="verifyBatch(true)">核对全部未核对作品</button>
          <span class="statusText">仅核对 TikTok 视频，不会重新发布。</span>
        </div>
        <span id="verificationError" class="error" role="alert"></span>
        <div id="dailyVerification" hidden>
          <span id="verifyTimeLabel">正在读取自动核对时间…</span>
          <button id="editVerifyTime" aria-haspopup="dialog" onclick="loadVerifyTime(true)">修改</button>
          <button aria-haspopup="dialog" onclick="showVerifyLogs()">执行日志 →</button>
        </div>
      </div>
      <div id="verificationProgress" hidden>
        <span id="verificationSummary" role="status"></span>
        <button class="danger" id="stopVerification" onclick="verificationRequest('/stop', {})">停止核对</button>
      </div>
      <div class="tableWrap">
        <table>
          <thead><tr><th>#</th><th>状态</th><th>平台</th><th>成品</th><th>产品/国家</th><th>发布目标</th><th>发布文案</th><th>商品 ID</th><th>时间</th><th id="taskResultHeading">错误</th><th>操作</th></tr></thead>
          <tbody id="rows"></tbody>
        </table>
      </div>
      <div id="pagination" class="pagination" hidden>
        <button id="previousPage" type="button" onclick="changePage(-1)">上一页</button>
        <span id="pageInfo" class="pageInfo"></span>
        <button id="nextPage" type="button" onclick="changePage(1)">下一页</button>
        <label for="pageSelect">跳至</label>
        <select id="pageSelect" aria-label="选择页码" onchange="goToPage(Number(this.value))"></select>
      </div>
    </section>
  </main>
  <dialog id="candidateDialog" aria-labelledby="candidateHeading">
    <div class="toolbar"><strong id="candidateHeading">人工确认 TikTok 作品</strong><form method="dialog"><button>关闭</button></form></div>
    <p id="candidateTask"></p>
    <div id="candidateList"></div>
  </dialog>
  <dialog id="verifyTimeDialog" aria-labelledby="verifyTimeHeading">
    <form onsubmit="event.preventDefault(); saveVerifyTime()">
      <h2 id="verifyTimeHeading">每日自动核对作品</h2>
      <label>核对时间（北京时间）<input id="verifyTime" type="time" required></label>
      <p>逐个窗口核对发布 7 天内缺少作品 ID 的 TikTok 视频。超过 7 天的作品可手动核对，不会重新发布。</p>
      <p class="statusText" id="verifyNextRun"></p>
      <div class="error" id="verifyTimeError" role="alert"></div>
      <div class="toolbarActions">
        <button type="button" onclick="this.closest('dialog').close()">取消</button>
        <button class="primary" id="saveVerifyTimeButton">保存时间</button>
      </div>
    </form>
  </dialog>
  <dialog id="verifyLogsDialog" aria-labelledby="verifyLogsHeading">
    <div class="toolbar"><strong id="verifyLogsHeading">自动核对执行日志（北京时间）</strong>
      <form method="dialog"><button type="button" onclick="showVerifyLogs()">刷新</button> <button>关闭</button></form>
    </div>
    <div id="verifyRuns" role="status"></div>
  </dialog>
  <script>
    let queue = null;
    const taskSelection = new Set();
    let verificationBusy = false;
    let deletingRecords = false;
    const PAGE_SIZE = 20;
    let activeStatus = 'pending';
    let currentPage = 1;
    const statusLabels = {pending:'等待中',running:'发布中',published:'已发布',failed:'失败',needs_review:'结果待确认',canceled:'已取消'};
    const filterLabels = {running:'正在发布',pending:'等待任务',problem:'异常任务',published:'已发布',canceled:'已取消'};
    const platformLabels = {tiktok:'TikTok',facebook:'Facebook Reel',instagram:'Instagram Reel'};
    async function loadQueue() {
      const res = await fetch('/api/queue');
      const body = await res.json();
      if (!res.ok || body.error) return setStatus(body.error || '读取失败', true);
      queue = body;
      render();
    }
    function render() {
      const counts = queue.counts || {};
      renderQueueFilters();
      const running = Number(counts.running || 0);
      const pending = Number(counts.pending || 0);
      const scheduledAt = Number(queue.scheduled_at || 0);
      const executionLabel = queue.execution_mode === 'headless' ? '后台执行' : '可视执行';
      const order = document.getElementById('executionOrder');
      order.disabled = Boolean(running || scheduledAt || (!queue.paused && pending));
      if (!order.dataset.initialized || order.disabled) {
        order.value = queue.execution_order === 'random' ? 'random' : 'sequential';
        order.dataset.initialized = '1';
      }
      const isRandom = order.value === 'random';
      const orderLabel = isRandom ? '随机执行' : '顺序执行';
      document.getElementById('queueOrderHint').textContent = isRandom
        ? '全局串行 · 每次从全部等待任务中随机抽一条，完成后随机等待 10～30 秒'
        : '全局串行 · 按队列顺序执行，完成后等待 10 秒';
      const workerState = scheduledAt && queue.paused && pending ? '已预约' : (running || (!queue.paused && pending) ? executionLabel : (queue.paused && pending ? '待执行' : (queue.paused ? '已暂停' : '空闲')));
      document.getElementById('workerState').textContent = workerState;
      document.getElementById('queueBadge').textContent = `发布队列 ${pending + running}`;
      document.getElementById('runningCount').textContent = running;
      document.getElementById('pendingCount').textContent = pending;
      document.getElementById('problemCount').textContent = Number(counts.failed || 0) + Number(counts.needs_review || 0);
      document.getElementById('publishedCount').textContent = counts.published || 0;
      document.getElementById('canceledCount').textContent = counts.canceled || 0;
      const startDisabled = !queue.paused || !pending || Boolean(running);
      document.getElementById('visibleButton').disabled = startDisabled;
      document.getElementById('headlessButton').disabled = startDisabled;
      document.getElementById('pauseButton').disabled = queue.paused || (!pending && !running);
      document.getElementById('scheduleButton').disabled = !queue.paused || !pending || Boolean(running);
      document.getElementById('cancelScheduleButton').disabled = !scheduledAt;
      const scheduleMode = document.getElementById('scheduleMode');
      if (!scheduleMode.dataset.initialized || scheduledAt) {
        scheduleMode.value = queue.execution_mode === 'headless' ? 'headless' : 'visible';
        scheduleMode.dataset.initialized = '1';
      }
      renderTaskList();
      if (running) setStatus(`${executionLabel} · ${orderLabel} · 正在发布。`);
      else if (scheduledAt && queue.paused && pending) setStatus(`已预约 ${formatDateTime(scheduledAt)} · ${executionLabel} · ${orderLabel} · ${pending} 个等待任务。`);
      else if (queue.paused && pending) setStatus(`${pending} 个任务待执行，请选择“可视执行”或“后台执行”。`);
      else if (queue.paused) setStatus('队列已暂停，当前没有待执行任务。');
      else if (pending) setStatus(`${executionLabel} · ${orderLabel} · 等待下一条。`);
      else setStatus('当前没有待执行任务。');
      updateCountdown();
    }
    function renderQueueFilters() {
      const profiles = new Set();
      const products = new Map();
      for (const task of queue.tasks || []) {
        const name = task.profile_name || task.profile_id;
        if (name) profiles.add(name);
        const code = task.product_code;
        if (!code || products.has(code)) continue;
        const folder = (task.video_path || '').split(/[\\/]/).at(-2);
        products.set(code, folder?.startsWith(code + '-') ? folder : code);
      }
      const compare = new Intl.Collator('zh-CN', {numeric:true}).compare;
      const names = document.getElementById('queueProfileNames');
      const options = [...profiles].sort(compare).map(name => `<option value="${escapeHtml(name)}"></option>`).join('');
      if (names.innerHTML !== options) names.innerHTML = options;
      const select = document.getElementById('queueProduct');
      const choices = '<option value="">全部产品</option>' + [...products.keys()].sort(compare)
        .map(code => `<option value="${escapeHtml(code)}">${escapeHtml(products.get(code))}</option>`).join('');
      if (select.innerHTML !== choices) {
        const previous = select.value;
        select.innerHTML = choices;
        select.value = products.has(previous) ? previous : '';
      }
    }
    function clearQueueFilters() {
      for (const id of ['queuePlatform', 'queueProfile', 'queueProduct']) document.getElementById(id).value = '';
      selectTaskFilter(activeStatus);
    }
    function hasQueueFilters() {
      return ['queuePlatform', 'queueProfile', 'queueProduct'].some(id => document.getElementById(id).value.trim());
    }
    function selectTaskFilter(status) {
      taskSelection.clear();
      document.getElementById('deleteMessage').textContent = '';
      document.getElementById('verificationError').textContent = '';
      activeStatus = status;
      currentPage = 1;
      renderTaskList();
    }
    function filteredTasks() {
      const platform = document.getElementById('queuePlatform').value;
      const profile = document.getElementById('queueProfile').value.trim().toLowerCase();
      const product = document.getElementById('queueProduct').value;
      const tasks = (queue?.tasks || []).filter(task => (!platform || (task.platform || 'tiktok') === platform)
        && (!profile || (task.profile_name || task.profile_id || '').toLowerCase().includes(profile))
        && (!product || task.product_code === product)
        && (activeStatus === 'problem' ? ['failed', 'needs_review'].includes(task.status) : task.status === activeStatus));
      if (activeStatus === 'published') {
        const publishedTime = task => {
          const stamp = task.completed_at || task.started_at || task.created_at || '';
          return Date.parse(stamp.replace(' ', 'T').replace(/ ([+-]\d{2})(\d{2})$/, '$1:$2')) || 0;
        };
        tasks.sort((a, b) => publishedTime(b) - publishedTime(a));
      }
      return tasks;
    }
    function renderTaskList() {
      const tasks = filteredTasks();
      const totalPages = Math.max(1, Math.ceil(tasks.length / PAGE_SIZE));
      currentPage = Math.max(1, Math.min(currentPage, totalPages));
      const pageTasks = tasks.slice((currentPage - 1) * PAGE_SIZE, currentPage * PAGE_SIZE);
      renderSelectionTools(tasks, pageTasks);
      renderVerification(tasks);
      document.getElementById('rows').innerHTML = pageTasks.length
        ? pageTasks.map(rowHtml).join('')
        : `<tr><td colspan="11" class="empty">当前筛选下没有${escapeHtml(filterLabels[activeStatus])}的任务。</td></tr>`;
      document.querySelectorAll('.filterMetric').forEach(metric => {
        const active = metric.dataset.filter === activeStatus;
        metric.classList.toggle('active', active);
        metric.setAttribute('aria-pressed', String(active));
      });
      const pagination = document.getElementById('pagination');
      pagination.hidden = tasks.length === 0;
      const select = document.getElementById('pageSelect');
      if (select.childElementCount !== totalPages) {
        select.innerHTML = Array.from({length:totalPages}, (_, i) => `<option value="${i+1}">第 ${i+1} 页</option>`).join('');
      }
      if (select.value !== String(currentPage)) select.value = String(currentPage);
      select.disabled = totalPages === 1;
      document.getElementById('pageInfo').textContent = `第 ${currentPage} / ${totalPages} 页 · 共 ${tasks.length} 条 · 每页 ${PAGE_SIZE} 条`;
      document.getElementById('previousPage').disabled = currentPage <= 1;
      document.getElementById('nextPage').disabled = currentPage >= totalPages;
    }
    function changePage(offset) {
      goToPage(currentPage + offset);
    }
    function goToPage(page) {
      currentPage = page;
      renderTaskList();
      const table = document.querySelector('.tableWrap');
      table.scrollTo({top:0, behavior:'smooth'});
      if (table.getBoundingClientRect().top < 0) table.scrollIntoView({block:'start'});
    }
    function isPublishedVideo(task) {
      return task.status === 'published' && (task.platform || 'tiktok') === 'tiktok' && (task.content_type || 'video') === 'video';
    }
    function deletionLocked() {
      return deletingRecords || (activeStatus === 'published' && verificationLocked());
    }
    function renderSelectionTools(tasks, pageTasks) {
      const visible = activeStatus === 'published' || activeStatus === 'canceled';
      document.getElementById('selectionTools').hidden = !visible;
      if (!visible) return;
      const ids = new Set(tasks.map(t => t.id));
      for (const id of taskSelection) if (!ids.has(id)) taskSelection.delete(id);
      const page = document.getElementById('selectPage');
      page.disabled = !pageTasks.length || deletionLocked();
      page.textContent = pageTasks.length && pageTasks.every(t => taskSelection.has(t.id)) ? '取消本页全选' : '全选本页';
      const all = document.getElementById('selectAllTasks');
      all.disabled = !ids.size || deletionLocked();
      all.textContent = ids.size && taskSelection.size === ids.size ? '取消全选' : `全选 (${ids.size})`;
      const remove = document.getElementById('deleteSelected');
      remove.disabled = !taskSelection.size || deletionLocked();
      remove.textContent = `删除选中 (${taskSelection.size})`;
    }
    function selectTask(id, checked) {
      if (checked) taskSelection.add(id);
      else taskSelection.delete(id);
    }
    function toggleTaskSelection(pageOnly = false) {
      const tasks = filteredTasks();
      const scope = pageOnly ? tasks.slice((currentPage - 1) * PAGE_SIZE, currentPage * PAGE_SIZE) : tasks;
      const checked = !scope.every(t => taskSelection.has(t.id));
      scope.forEach(t => selectTask(t.id, checked));
      renderTaskList();
    }
    async function deleteRecords(id) {
      const status = activeStatus;
      if (!['published', 'canceled'].includes(status) || deletionLocked()) return;
      const tasks = filteredTasks().filter(t => id === undefined ? taskSelection.has(t.id) : t.id === id);
      if (!tasks.length) return;
      const label = statusLabels[status] + '记录';
      const target = tasks.length === 1 ? `任务 #${tasks[0].position} 的${label}` : `选中的 ${tasks.length} 条${label}（含跨页选择）`;
      const scope = status === 'published' ? '仅删除队列记录及关联的作品 ID，保留成品库发布历史。删除后可能影响图文和 Reel 重复入队检查。' : '仅删除队列记录。';
      if (!confirm(`确认永久删除${target}？\n${scope}\n不会删除本地素材或平台作品。此操作不可撤销。`)) return;
      const message = document.getElementById('deleteMessage');
      message.textContent = '';
      deletingRecords = true;
      renderTaskList();
      try {
        const res = await fetch('/api/queue/delete-' + status, {
          method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({task_ids:tasks.map(t => t.id)})
        });
        const body = await res.json();
        if (!res.ok || !body.ok) throw new Error(body.error || '删除失败');
        queue = body.queue;
        render();
        if (activeStatus !== status) return;
        message.className = 'statusText';
        message.textContent = `已删除 ${body.deleted} 条${label}。`;
      } catch (err) {
        if (activeStatus !== status) return;
        message.className = 'error';
        message.textContent = err.message;
      } finally {
        deletingRecords = false;
        renderTaskList();
      }
    }
    function needsVerification(task) { return isPublishedVideo(task) && !task.post_id; }
    async function verifySettings(path, payload) {
      const res = await fetch('/api/queue/verify/' + path, payload
        ? {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(payload)}
        : {cache:'no-store'});
      const data = await res.json();
      if (!res.ok || data.error) throw new Error(data.error || '请求失败');
      return data;
    }
    function displayVerifyTime(data) {
      document.getElementById('verifyTimeLabel').textContent = `每日 ${data.time} 自动核对（北京时间）`;
      document.getElementById('verifyTime').value = data.time;
      document.getElementById('verifyNextRun').textContent = `下次计划：${data.next_run}。` +
        (data.ran_today ? '今天已运行，新时间从明天起生效。' : '每天只运行一次，已过的时间从明天起生效。');
    }
    async function loadVerifyTime(edit = false) {
      const button = document.getElementById('editVerifyTime');
      button.disabled = true;
      try {
        displayVerifyTime(await verifySettings('schedule'));
        if (edit) {
          document.getElementById('verifyTimeError').textContent = '';
          document.getElementById('verifyTimeDialog').showModal();
        }
      } catch (err) {
        document.getElementById('verifyTimeLabel').textContent = '自动核对时间读取失败，点击修改重试';
      } finally { button.disabled = false; }
    }
    async function saveVerifyTime() {
      const button = document.getElementById('saveVerifyTimeButton');
      button.disabled = true;
      try {
        displayVerifyTime(await verifySettings('schedule', {time:document.getElementById('verifyTime').value}));
        document.getElementById('verifyTimeDialog').close();
      } catch (err) {
        document.getElementById('verifyTimeError').textContent = err.message;
      } finally { button.disabled = false; }
    }
    async function showVerifyLogs() {
      const dialog = document.getElementById('verifyLogsDialog');
      const host = document.getElementById('verifyRuns');
      host.textContent = '正在读取…';
      if (!dialog.open) dialog.showModal();
      const labels = {waiting:'等待中', running:'核对中', finished:'已完成', interrupted:'已中断', error:'出错'};
      const counts = r => escapeHtml(`核对 ${r.done || 0}/${r.total || 0} · 匹配 ${r.matched || 0} · 未找到 ${r.not_found || 0} · 待确认 ${r.ambiguous || 0} · 出错 ${r.errors || 0}`);
      try {
        const {runs} = await verifySettings('logs');
        host.innerHTML = runs.map(r => {
          const windows = r.windows || [];
          const details = windows.map(w => `<div>${escapeHtml(w.profile_name)}<br>${counts(w)}</div>`).join('');
          return `<article><strong>${escapeHtml(r.started_at || r.day)} · ${escapeHtml(labels[r.status] || r.status)}</strong>
            ${r.finished_at ? ' · 结束 ' + escapeHtml(r.finished_at) : ''}
            <div>${r.status === 'running' ? '请在发布队列查看实时进度' : r.total == null ? '' : counts(r)}</div>
            <div class="statusText">${escapeHtml(r.message)}</div>
            ${details ? '<details><summary>窗口明细（' + windows.length + '）</summary>' + details + '</details>' : ''}</article>`;
        }).join('') || '暂无自动核对记录。';
      } catch (err) { host.textContent = '日志读取失败：' + err.message; }
    }
    function verificationLocked() { return deletingRecords || verificationBusy || queue?.verification?.running; }
    function renderVerification(tasks) {
      const visible = activeStatus === 'published' && ['', 'tiktok'].includes(document.getElementById('queuePlatform').value);
      document.getElementById('taskResultHeading').textContent = visible ? '作品 ID' : '错误';
      document.getElementById('verificationTools').hidden = !visible;
      document.getElementById('dailyVerification').hidden = activeStatus !== 'published';
      const progress = queue?.verification || {};
      document.getElementById('verificationProgress').hidden = !progress.running && !(visible && progress.total);
      document.getElementById('verificationSummary').textContent = [
        `TikTok 核对 ${progress.done || 0}/${progress.total || 0}`, progress.profile_name,
        `匹配 ${progress.matched || 0} · 未找到 ${progress.not_found || 0} · 待确认 ${progress.ambiguous || 0} · 出错 ${progress.errors || 0}`,
        progress.message
      ].filter(Boolean).join(' · ');
      const stop = document.getElementById('stopVerification');
      stop.hidden = !progress.running;
      stop.disabled = progress.stopping || verificationBusy;
      stop.textContent = progress.stopping ? '正在停止…' : '停止核对';
      if (!visible) return;
      const eligible = tasks.filter(needsVerification);
      const count = eligible.filter(t => taskSelection.has(t.id)).length;
      const selected = document.getElementById('verifySelected');
      selected.disabled = !count || verificationLocked();
      selected.textContent = `核对选中 (${count})`;
      const all = document.getElementById('verifyAll');
      all.disabled = !eligible.length || verificationLocked();
      all.textContent = hasQueueFilters() ? `核对筛选结果 (${eligible.length})` : `核对全部未核对作品 (${eligible.length})`;
    }
    function verifyBatch(all) {
      const tasks = filteredTasks().filter(t => needsVerification(t) && (all || taskSelection.has(t.id)));
      const profiles = new Set(tasks.map(t => t.profile_id));
      const global = all && !hasQueueFilters();
      const scope = !all ? '跨页选中的' : global ? '所有页面中尚无作品 ID 的' : '当前筛选结果中所有页面尚无作品 ID 的';
      if (!tasks.length || !confirm(`确认核对${scope} ${tasks.length} 条 TikTok 视频？\n将依次读取 ${profiles.size} 个比特浏览器窗口的作品列表，不会重新发布。`)) return;
      return verificationRequest('', global ? {all_unverified:true,expected_count:tasks.length} : {task_ids:tasks.map(t => t.id)});
    }
    async function verificationRequest(path, payload) {
      if (verificationBusy || (path !== '/stop' && verificationLocked())) return;
      verificationBusy = true;
      const error = document.getElementById('verificationError');
      error.textContent = '';
      renderTaskList();
      try {
        const res = await fetch('/api/queue/verify' + path, {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
        const body = await res.json();
        if (!res.ok || !body.ok) throw new Error(body.error || '核对请求失败');
        queue.verification = body.verification;
        if (activeStatus === 'published' && !path) taskSelection.clear();
        await loadQueue();
      } catch (err) {
        error.textContent = err.message;
      } finally {
        verificationBusy = false;
        renderTaskList();
      }
    }
    function postLink(item) {
      const id = escapeHtml(item.post_id);
      const match = /^https:\/\/www\.tiktok\.com\/@[\w.]+\/video\/(\d+)$/.exec(item.post_url);
      return match && match[1] === item.post_id ? `<a class="postId" href="${escapeHtml(item.post_url)}" target="_blank" rel="noopener noreferrer">${id}</a>` : id;
    }
    async function copyPostId(id, button) {
      const postId = queue.tasks.find(t => t.id === id).post_id;
      try { await navigator.clipboard.writeText(postId); button.textContent = '已复制'; }
      catch { prompt('请手动复制作品 ID', postId); }
    }
    function showCandidates(id) {
      const task = queue.tasks.find(t => t.id === id);
      document.getElementById('candidateTask').textContent = `#${task.position} · ${task.profile_name} · ${task.completed_at} · ${task.caption}`;
      document.getElementById('candidateList').innerHTML = task.verification_candidates.map(item => `<div>
        <button data-post="${escapeHtml(item.post_id)}" onclick="confirmCandidate(${id},this.dataset.post)">确认此作品</button>
        ${postLink(item)} · ${escapeHtml(item.created_at)} ${item.duration ? ' · ' + escapeHtml(item.duration) + ' 秒' : ''}
        <p>${escapeHtml(item.caption)}</p></div>`).join('');
      document.getElementById('candidateDialog').showModal();
    }
    function confirmCandidate(id, postId) {
      if (!confirm(`确认将作品 ID ${postId} 绑定到这条任务？确认后不能覆盖。`)) return;
      document.getElementById('candidateDialog').close();
      return verificationRequest('/confirm', {task_id:id,post_id:postId});
    }
    function verificationResult(task) {
      const labels = {not_found:'未找到', ambiguous:'待确认', error:'核对失败'};
      const result = task.post_id ? postLink(task) : escapeHtml(labels[task.verification_status] || '未核对');
      const note = task.verification_message ? `<br><small class="statusText">${escapeHtml(task.verification_message)}</small>` : '';
      return `<td class="verificationNote" title="${escapeHtml(task.verified_at)}">${result}${note}</td>`;
    }
    function rowHtml(task) {
      const time = [task.created_at && `入队 ${task.created_at}`, task.started_at && `开始 ${task.started_at}`, task.completed_at && `完成 ${task.completed_at}`].filter(Boolean).join('<br>');
      const skipped = Array.isArray(task.skipped_hashtags) ? task.skipped_hashtags : [];
      const skippedNote = skipped.length ? `<br><small>已跳过未识别标签：${escapeHtml(skipped.join(' '))}</small>` : '';
      const photo = task.content_type === 'photo';
      const photoDetails = photo ? `<small>图文 · ${Array.isArray(task.photo_paths) ? task.photo_paths.length : 0} 张</small><br>` : '';
      const photoTitle = photo ? `<strong>${escapeHtml(task.photo_title)}</strong><br>` : '';
      const platform = task.platform || 'tiktok';
      const profile = escapeHtml(task.profile_name || task.profile_id || '—');
      const target = platform === 'facebook' || platform === 'instagram' ? `窗口：${profile}` : `账号：${profile}`;
      const check = ['published', 'canceled'].includes(task.status) ? `<input type="checkbox" aria-label="选中${statusLabels[task.status]}任务 ${task.position}" onchange="selectTask(${task.id},this.checked);renderTaskList()" ${taskSelection.has(task.id) ? 'checked' : ''} ${deletionLocked() ? 'disabled' : ''}>` : '';
      return `<tr>
        <td class="verifyCheck">${check}${task.position}</td><td><span class="status ${escapeHtml(task.status)}">${escapeHtml(statusLabels[task.status] || task.status)}</span><br><small>尝试 ${task.attempts}</small></td>
        <td>${escapeHtml(platformLabels[platform] || platform)}</td>
        <td class="videoName">${photoDetails}${escapeHtml(task.video_name)}</td><td>${escapeHtml(task.product_code)} / ${escapeHtml(task.country)}</td>
        <td>${target}</td><td class="caption">${photoTitle}${escapeHtml(task.caption)}${skippedNote}</td><td>${platform !== 'tiktok' ? '—' : task.attach_product ? escapeHtml(task.product_id) : '不挂车'}</td>
        <td>${time}</td>${isPublishedVideo(task) ? verificationResult(task) : `<td class="error">${escapeHtml(task.error || '')}</td>`}<td><div class="actions">${taskActions(task)}</div></td>
      </tr>`;
    }
    function taskActions(task) {
      if (task.status === 'published' || task.status === 'canceled') {
        const remove = `<button class="danger" onclick="deleteRecords(${task.id})" ${deletionLocked() ? 'disabled' : ''}>删除</button>`;
        if (!isPublishedVideo(task)) return remove;
        if (task.post_id) return `<button onclick="copyPostId(${task.id},this)">复制 ID</button>${remove}`;
        const disabled = verificationLocked() ? 'disabled' : '';
        const manual = task.verification_candidates?.length ? `<button ${disabled} onclick="showCandidates(${task.id})">人工确认</button>` : '';
        return `<button ${disabled} onclick="verificationRequest('',{task_ids:[${task.id}]})">${task.verification_status ? '重新核对' : '核对'}</button>${manual}${remove}`;
      }
      if (task.platform && !Object.hasOwn(platformLabels, task.platform)) {
        return ['pending', 'failed', 'needs_review'].includes(task.status)
          ? `<span>尚未接通</span><button class="danger" onclick="taskAction(${task.id},'cancel')">取消</button>` : '';
      }
      if (task.status === 'pending') return `<button onclick="taskAction(${task.id},'move_up')">↑</button><button onclick="taskAction(${task.id},'move_down')">↓</button><button class="danger" onclick="taskAction(${task.id},'cancel')">取消</button>`;
      if ((task.platform === 'facebook' || task.platform === 'instagram') && task.status === 'needs_review') return `<button class="danger" onclick="cancelUnpublishedReel(${task.id},'${task.platform}')">确认未发布并取消</button>`;
      if (task.content_type === 'photo' && task.status === 'needs_review') return `<button class="danger" onclick="cancelUnpublishedPhoto(${task.id})">确认未发布并取消</button>`;
      if (task.status === 'failed' || task.status === 'needs_review') return `<button onclick="retryTask(${task.id},'${task.status}')">重试</button><button class="danger" onclick="taskAction(${task.id},'cancel')">取消</button>`;
      return '';
    }
    async function startQueue(executionMode) {
      await controlQueue('resume', executionMode);
    }
    async function scheduleQueue() {
      const value = document.getElementById('scheduleTime').value;
      const scheduledAt = new Date(value).getTime() / 1000;
      if (!value || !Number.isFinite(scheduledAt)) return setStatus('请选择预约执行时间。', true);
      await controlQueue('schedule', document.getElementById('scheduleMode').value, scheduledAt);
    }
    async function controlQueue(action, executionMode='', scheduledAt=0) {
      const payload = {action, execution_mode:executionMode, scheduled_at:scheduledAt};
      if (action === 'resume' || action === 'schedule') payload.execution_order = document.getElementById('executionOrder').value;
      await post('/api/queue/control',payload);
    }
    async function clearPending() {
      if (!confirm('确认取消全部平台的等待中任务？当前筛选不影响此操作，正在发布的任务不受影响。')) return;
      await controlQueue('clear_pending');
    }
    async function cancelUnpublishedPhoto(id) {
      if (!confirm('请先在 TikTok 核对这条图文。只有确认未发布，才取消任务以便重新入队。\n\n确认 TikTok 未发布这条图文？')) return;
      await taskAction(id,'cancel');
    }
    async function cancelUnpublishedReel(id, platform) {
      if (!confirm(`请先在该比特浏览器窗口内核对这条 ${platformLabels[platform]}。只有确认未发布，才取消任务以便重新入队。\n\n确认这条 Reel 未发布？`)) return;
      await taskAction(id,'cancel');
    }
    async function retryTask(id, status) {
      const warning = status === 'needs_review' ? '这个任务的发布结果不明确，重试可能造成重复发布。\n\n' : '';
      if (!confirm(`${warning}确认将任务重新加到队尾并强制使用可视执行？`)) return;
      await taskAction(id,'retry');
    }
    async function taskAction(taskId, action) { await post('/api/queue/task',{task_id:taskId,action}); }
    async function post(url, payload) {
      const res = await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
      const body = await res.json();
      if (!res.ok || body.error) return setStatus(body.error || '操作失败', true);
      queue = body.queue || body;
      render();
    }
    function updateCountdown() {
      if (!queue) return;
      const remaining = Math.max(0, Math.ceil(Number(queue.next_run_at || 0) - Date.now()/1000));
      const pending = Number((queue.counts || {}).pending || 0);
      const scheduledRemaining = Math.max(0, Math.ceil(Number(queue.scheduled_at || 0) - Date.now()/1000));
      document.getElementById('countdown').textContent = scheduledRemaining ? formatDuration(scheduledRemaining) : (queue.paused ? (pending ? '待执行' : '--') : (remaining ? `${remaining}s` : '就绪'));
    }
    function formatDateTime(epoch) { return new Date(epoch * 1000).toLocaleString('zh-CN', {hour12:false}); }
    function formatDuration(seconds) { const h=Math.floor(seconds/3600); const m=Math.floor(seconds%3600/60); const s=seconds%60; return [h,m,s].map(value=>String(value).padStart(2,'0')).join(':'); }
    function setStatus(text, error=false) { const el=document.getElementById('queueStatus'); el.textContent=text; el.style.color=error?'var(--red)':'var(--muted)'; }
    function escapeHtml(value) { return String(value ?? '').replace(/[&<>"']/g, ch => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch])); }
    loadQueue().catch(err => setStatus(err.message,true));
    loadVerifyTime();
    setInterval(() => { updateCountdown(); loadQueue().catch(() => {}); }, 2000);
  </script>
</body>
</html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return None

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API.
        parsed = urllib.parse.urlparse(self.path)
        try:
            if parsed.path == "/":
                text_response(self, 200, render_app_page(HTML), "text/html; charset=utf-8")
            elif parsed.path == "/photos":
                text_response(self, 200, render_app_page(PHOTO_PAGE_HTML), "text/html; charset=utf-8")
            elif parsed.path == "/product-id":
                text_response(self, 200, render_app_page(PRODUCT_ID_HTML), "text/html; charset=utf-8")
            elif parsed.path == "/records":
                self.send_response(302)
                self.send_header("Location", "/Daily-KPIs")
                self.end_headers()
            elif parsed.path in ("/Daily-KPIs", "/daily-kpis"):
                text_response(self, 200, render_app_page(DAILY_KPI_HTML), "text/html; charset=utf-8")
            elif parsed.path == "/queue":
                text_response(self, 200, render_app_page(QUEUE_HTML), "text/html; charset=utf-8")
            elif parsed.path == "/favicon.ico":
                self.send_response(204)
                self.end_headers()
            elif parsed.path == "/opc-theme.css":
                send_theme_css(self)
            elif parsed.path == "/health":
                json_response(self, 200, {"status": "ok"})
            elif parsed.path == "/api/state":
                query = urllib.parse.parse_qs(parsed.query)
                json_response(self, 200, cached_state_for_client(query.get("refresh", [""])[0] == "1"))
            elif parsed.path == "/api/photos":
                json_response(self, 200, photo_catalogue_payload())
            elif parsed.path == "/api/photo":
                query = urllib.parse.parse_qs(parsed.query)
                path = safe_photo_path(FINISHED_PHOTO_ROOT, query.get("path", [""])[0])
                serve_photo(self, path)
            elif parsed.path == "/api/product-ids":
                json_response(self, 200, product_ids_payload())
            elif parsed.path == "/api/records":
                json_response(self, 200, records_payload())
            elif parsed.path == "/api/daily-kpis":
                query = urllib.parse.parse_qs(parsed.query)
                json_response(self, 200, daily_kpis_payload(query.get("date", [""])[0]))
            elif parsed.path == "/api/queue":
                json_response(self, 200, {**get_publish_queue().payload(), "verification": VERIFICATION.status()})
            elif parsed.path == "/api/queue/verify/schedule":
                json_response(self, 200, self.server.verification_schedule.settings())
            elif parsed.path == "/api/queue/verify/logs":
                json_response(self, 200, self.server.verification_schedule.logs())
            elif parsed.path == "/api/video-stats/history":
                query = urllib.parse.parse_qs(parsed.query)
                json_response(self, 200, video_stats.history(DATA_ROOT / "video_stats.sqlite3",
                                                            query.get("profile_id", [""])[0],
                                                            query.get("post_id", [""])[0]))
            elif parsed.path == "/api/video-stats":
                json_response(self, 200, video_stats.report(DATA_ROOT / "video_stats.sqlite3", get_publish_queue().payload()))
            elif parsed.path == "/api/messages":
                payload = messages.history(DATA_ROOT / "comments.sqlite3")
                json_response(self, 200, dict(payload, batch=MESSAGE_BATCH.status, limit=messages.limit()))
            elif parsed.path == "/api/messages/logs":
                json_response(self, 200, MESSAGE_BATCH.logs(DATA_ROOT / "comments.sqlite3"))
            elif parsed.path == "/api/messages/pending":
                with messages.database(DATA_ROOT / "comments.sqlite3") as db:
                    pending = db.execute("""SELECT 1 FROM dm_threads WHERE status='pending'
                        OR (status='replied' AND intent='') LIMIT 1""").fetchone()
                batch = MESSAGE_BATCH.status
                payload = {"pending": bool(pending)}
                if batch.get("scheduled") and not batch["running"] and batch.get("error"):
                    payload["stopped"] = {"id": batch["id"], "seq": batch["seq"]}
                json_response(self, 200, payload)
            elif parsed.path == "/api/comments":
                payload = comments.history(DATA_ROOT / "comments.sqlite3")
                payload["batch"] = COMMENT_BATCH.status
                json_response(self, 200, payload)
            elif parsed.path == "/api/comments/pending":
                json_response(self, 200, {"rows": comment_drafts.pending(DATA_ROOT / "comments.sqlite3")})
            elif parsed.path == "/api/comments/history":
                profile_id = urllib.parse.parse_qs(parsed.query).get("profile_id", [""])[0]
                json_response(self, 200, HISTORY_BATCH.status(DATA_ROOT / "comments.sqlite3", profile_id))
            elif parsed.path == "/api/comments/logs":
                json_response(self, 200, COMMENT_BATCH.logs(DATA_ROOT / "comments.sqlite3"))
            elif parsed.path in ("/api/comments/profiles", "/api/messages/profiles"):
                json_response(self, 200, {"profiles": comment_profiles()})
            elif parsed.path == "/api/bitbrowser/profiles":
                json_response(self, 200, list_bitbrowser_profiles())
            elif parsed.path == "/api/video":
                query = urllib.parse.parse_qs(parsed.query)
                path = safe_video_path(query.get("path", [""])[0])
                if not path.exists() or not path.is_file():
                    raise ValueError("视频文件不存在")
                serve_video(self, path)
            elif parsed.path == "/api/video/thumbnail":
                query = urllib.parse.parse_qs(parsed.query)
                path = safe_video_path(query.get("path", [""])[0])
                if not path.exists() or not path.is_file():
                    raise ValueError("视频文件不存在")
                serve_video_thumbnail(self, path)
            else:
                json_response(self, 404, {"error": "not found"})
        except Exception as exc:  # noqa: BLE001 - keep UI/API failures readable.
            json_response(self, 400, {"error": str(exc)})

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API.
        parsed = urllib.parse.urlparse(self.path)
        try:
            if parsed.path in ("/api/queue/verify", "/api/queue/verify/stop", "/api/queue/verify/confirm",
                                "/api/queue/verify/schedule"):
                origin = self.headers.get("Origin")
                if self.headers.get_content_type() != "application/json" or (
                    origin and urllib.parse.urlsplit(origin).netloc != self.headers.get("Host")
                ):
                    raise ValueError("请从发布队列页面操作")
                payload = read_json_body(self)
                if parsed.path == "/api/queue/verify/schedule":
                    if not isinstance(payload, dict) or set(payload) != {"time"}:
                        raise ValueError("请填写每日核对时间")
                    json_response(self, 200, self.server.verification_schedule.settings(update=payload))
                    return
                progress = request_verification(parsed.path.rsplit("/", 1)[-1], payload)
                json_response(self, 200, {"ok": True, "verification": progress})
            elif parsed.path == "/api/video-stats/sync":
                if self.headers.get_content_type() != "application/json" or self.headers.get("Origin"):
                    raise ValueError("请从控制台视频数据页操作")
                payload = read_json_body(self)
                profile_id = payload.get("profile_id")
                post_id = payload.get("post_id")
                if "post_id" in payload and (not isinstance(post_id, str) or not post_id.isdecimal()):
                    raise ValueError("作品 ID 无效")
                if not COMMENT_LOCK.acquire(blocking=False):
                    raise ValueError("浏览器正在处理其他任务，请稍后重试")
                try:
                    result = video_stats.sync(DATA_ROOT / "video_stats.sqlite3", get_publish_queue().payload(),
                                              profile_id, verification_page, PUBLISH_LOCK.locked,
                                              scheduled=payload.get("scheduled") is True, post_id=post_id,
                                              retrack=payload.get("retrack") is True)
                except ValueError:
                    raise
                except Exception:
                    raise ValueError("采集失败，请检查比特浏览器窗口、Studio 登录状态和网络") from None
                finally:
                    COMMENT_LOCK.release()
                json_response(self, 200, result)
            elif parsed.path in ("/api/messages/sync", "/api/messages/edit", "/api/messages/ignore",
                                 "/api/messages/regenerate", "/api/messages/preview", "/api/messages/execute"):
                if self.headers.get_content_type() != "application/json" or self.headers.get("Origin"):
                    raise ValueError("请从私信管理页面操作")
                result = MESSAGE_BATCH.request(DATA_ROOT / "comments.sqlite3", parsed.path.split("/")[-1],
                                               read_json_body(self), COMMENT_LOCK, comment_profiles,
                                               collect_messages, execution_window)
                json_response(self, 200, result)
            elif parsed.path == "/api/comments/history":
                if self.headers.get_content_type() != "application/json" or self.headers.get("Origin"):
                    raise ValueError("请从评论管理页面操作")
                result = HISTORY_BATCH.start(DATA_ROOT / "comments.sqlite3", read_json_body(self),
                                             COMMENT_LOCK, history_window)
                json_response(self, 200, result)
            elif parsed.path == "/api/comments/sync":
                if self.headers.get_content_type() != "application/json":
                    raise ValueError("需要 JSON 请求")
                json_response(self, 200, sync_comments(read_json_body(self).get("profile_id")))
            elif parsed.path in ("/api/comments/preview", "/api/comments/execute", "/api/comments/edit",
                                 "/api/comments/ignore", "/api/comments/regenerate"):
                if self.headers.get_content_type() != "application/json" or self.headers.get("Origin"):
                    raise ValueError("请从评论管理页面操作")
                payload = read_json_body(self)
                path = DATA_ROOT / "comments.sqlite3"
                operation = parsed.path.split("/")[-1]
                if operation == "preview":
                    result = COMMENT_BATCH.prepare(path, payload.get("keys"), payload.get("revisions"))
                elif operation == "execute":
                    result = COMMENT_BATCH.start(path, payload, COMMENT_LOCK, execution_window)
                else:
                    result = COMMENT_BATCH.change(path, operation, payload)
                json_response(self, 200, result)
            elif parsed.path == "/api/tiktok/prepare-upload":
                payload = read_json_body(self)
                require_tiktok_platform(payload.get("platform", "tiktok"))
                result = prepare_tiktok_upload_locked(
                    str(payload.get("profile_id", "")),
                    str(payload.get("video_path", "")),
                    str(payload.get("caption", "")),
                    bool(payload.get("ai_generated", True)),
                )
                json_response(self, 200, result)
            elif parsed.path == "/api/queue/enqueue":
                payload = read_json_body(self)
                content_type = payload.get("content_type", "video")
                if content_type == "photo":
                    with PHOTO_LIBRARY_LOCK:
                        task_ids = get_publish_queue().enqueue(build_photo_queue_tasks(payload))
                elif content_type == "video":
                    task_ids = get_publish_queue().enqueue(build_queue_tasks(payload))
                else:
                    raise ValueError("不支持的发布内容类型")
                json_response(self, 200, {"ok": True, "task_ids": task_ids, "queue": get_publish_queue().payload()})
            elif parsed.path in ("/api/queue/delete-canceled", "/api/queue/delete-published"):
                origin = self.headers.get("Origin")
                if self.headers.get_content_type() != "application/json" or (
                    origin and urllib.parse.urlsplit(origin).netloc != self.headers.get("Host")
                ):
                    raise ValueError("请从发布队列页面操作")
                payload = read_json_body(self)
                if not isinstance(payload, dict) or set(payload) != {"task_ids"}:
                    raise ValueError("请选择要删除的队列记录")
                queue = get_publish_queue()
                if parsed.path == "/api/queue/delete-published":
                    with VERIFICATION.lock:
                        if VERIFICATION.progress["running"]:
                            raise ValueError("请先停止作品核对，再删除已发布记录")
                        deleted = queue.delete_published(payload["task_ids"])
                else:
                    deleted = queue.delete_canceled(payload["task_ids"])
                json_response(self, 200, {"ok": True, "deleted": deleted,
                                          "queue": {**queue.payload(), "verification": VERIFICATION.status()}})
            elif parsed.path == "/api/queue/control":
                payload = read_json_body(self)
                action = str(payload.get("action", ""))
                with VERIFICATION.lock:
                    if action in ("resume", "schedule") and VERIFICATION.progress["running"]:
                        raise ValueError("请先停止作品核对，再启动或预约发布")
                    result = get_publish_queue().control(
                        action, str(payload.get("execution_mode", "")), float(payload.get("scheduled_at", 0) or 0),
                        execution_order=payload.get("execution_order", "sequential"),
                    )
                json_response(self, 200, {**result, "verification": VERIFICATION.status()})
            elif parsed.path == "/api/queue/task":
                payload = read_json_body(self)
                task_id, action = int(payload.get("task_id", 0)), str(payload.get("action", ""))
                queue = get_publish_queue()
                if action == "retry":
                    with VERIFICATION.lock, PHOTO_LIBRARY_LOCK:
                        if VERIFICATION.progress["running"]:
                            raise ValueError("请先停止作品核对，再重试发布")
                        task = next((item for item in queue.payload()["tasks"] if item["id"] == task_id), None)
                        if task and task["content_type"] == "photo" and task["status"] == "failed":
                            for path in task["photo_paths"]:
                                safe_photo_path(FINISHED_PHOTO_ROOT, path)
                        result = queue.task_action(task_id, action)
                else:
                    result = queue.task_action(task_id, action)
                json_response(self, 200, {**result, "verification": VERIFICATION.status()})
            elif parsed.path == "/api/photos/delete":
                if self.headers.get_content_type() != "application/json":
                    raise ValueError("批量删除须提交 JSON 请求")
                payload = read_json_body(self)
                json_response(self, 200, delete_finished_photo_groups(payload.get("group_ids")))
            elif parsed.path == "/api/photos/image/delete":
                if self.headers.get_content_type() != "application/json":
                    raise ValueError("删除图片须提交 JSON 请求")
                payload = read_json_body(self)
                json_response(self, 200, delete_finished_photo(payload.get("photo_path"), payload.get("revision")))
            elif parsed.path == "/api/video/delete":
                payload = read_json_body(self)
                result = delete_finished_video(str(payload.get("video_path", "")))
                json_response(self, 200, result)
            elif parsed.path == "/api/product-ids/upsert":
                payload = read_json_body(self)
                json_response(self, 200, upsert_product_id(payload))
            elif parsed.path == "/api/product-ids/delete":
                payload = read_json_body(self)
                json_response(self, 200, delete_product_id(payload))
            elif parsed.path == "/api/records/delete":
                payload = read_json_body(self)
                json_response(self, 200, delete_publish_record(payload))
            elif parsed.path == "/api/daily-kpis/settings":
                payload = read_json_body(self)
                json_response(self, 200, save_daily_kpi_settings(payload))
            else:
                json_response(self, 404, {"error": "not found"})
        except Exception as exc:  # noqa: BLE001 - keep UI/API failures readable.
            json_response(self, 400, {"error": str(exc)})


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    args_list = list(argv if argv is not None else sys.argv[1:])
    if not args_list or args_list[0].startswith("-"):
        args_list.insert(0, "web")
    parser = argparse.ArgumentParser(description="Finished video manager.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    web_parser = subparsers.add_parser("web", help="Run the local web UI.")
    web_parser.add_argument("--host", default=HOST)
    web_parser.add_argument("--port", type=int, default=DEFAULT_PORT)

    publish_parser = subparsers.add_parser("publish", help="Publish one video to TikTok through BitBrowser.")
    publish_parser.add_argument("--profile-id", required=True)
    publish_parser.add_argument("--video-path", required=True)
    publish_parser.add_argument("--caption", required=True)
    publish_parser.add_argument("--product-id", required=True)
    publish_parser.add_argument("--product-short-name", required=True)
    publish_parser.add_argument("--visibility", default="public", choices=["public"])
    publish_parser.add_argument("--no-ai", action="store_true", help="Do not enable the TikTok AI-generated label.")
    return parser.parse_args(args_list)


def main(argv: list[str] | None = None) -> None:
    global PUBLISH_QUEUE
    args = parse_args(argv)
    if args.command == "publish":
        result = publish_tiktok_video(
            args.profile_id,
            args.video_path,
            args.caption,
            args.product_id,
            args.product_short_name,
            not args.no_ai,
            args.visibility,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2), flush=True)
        return
    wait_for_finished_storage()
    server = ThreadingHTTPServer((args.host, args.port), Handler)
    PUBLISH_QUEUE = PublishQueue(
        PUBLISH_QUEUE_PATH,
        run_tiktok_publish_locked,
        interval_seconds=10,
        profile_closer=close_bitbrowser_profile,
        video_path_resolver=resolve_finished_video_path,
    )
    server.verification_schedule = VerificationSchedule(DATA_ROOT / "verification_schedule.sqlite3")
    PUBLISH_QUEUE.start()
    monitor_stop_event = threading.Event()
    threading.Thread(
        target=server.verification_schedule.run,
        args=(monitor_stop_event, lambda: request_verification("scheduled", {})),
        name="daily-verification", daemon=True,
    ).start()
    storage_lost_event = threading.Event()
    monitor_thread = threading.Thread(
        target=monitor_finished_storage,
        args=(server, monitor_stop_event, storage_lost_event),
        name="finished-storage-monitor",
        daemon=True,
    )
    monitor_thread.start()
    print(f"成品管理 Web 界面: http://{args.host}:{args.port}", flush=True)
    try:
        server.serve_forever()
    finally:
        monitor_stop_event.set()
        PUBLISH_QUEUE.stop()
        server.server_close()
    if storage_lost_event.is_set():
        raise SystemExit(75)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
