from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any


def content_fingerprint(text: str) -> str:
    normalized = str(text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def file_fingerprint(path: str | Path) -> str:
    try:
        return content_fingerprint(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeError):
        return ""


def adaptation_provenance_path(output_path: str | Path) -> Path:
    output = Path(output_path)
    return output.with_name(output.name + ".provenance.json")


def write_adaptation_provenance(
    output_path: str | Path,
    source_path: str | Path,
    source_text: str,
) -> dict[str, Any]:
    output = Path(output_path)
    payload = {
        "schema_version": 1,
        "source_path": str(Path(source_path).expanduser().resolve()),
        "source_sha256": content_fingerprint(source_text),
        "output_sha256": file_fingerprint(output),
    }
    destination = adaptation_provenance_path(output)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=destination.parent, delete=False) as temporary:
        temporary.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
        temporary_path = Path(temporary.name)
    os.replace(temporary_path, destination)
    return payload


def _read_json(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _inferred_source(output: Path) -> Path | None:
    parts = output.parts
    try:
        index = parts.index("04适配脚本")
    except ValueError:
        return None
    if len(parts) <= index + 2:
        return None
    model = parts[index + 1]
    relative = Path(*parts[index + 2:])
    if relative.name.startswith(model + "-"):
        relative = relative.with_name(relative.name[len(model) + 1:])
    source_folder = "03复刻裂变脚本" if "AI实拍混剪" in parts[:index] else "03产品脚本"
    return Path(*parts[:index]) / source_folder / relative


def _existing_source(path: str | Path | None) -> Path | None:
    if not path:
        return None
    source = Path(path).expanduser()
    if source.is_file():
        return source
    if source.suffix.lower() == ".md":
        for suffix in (".md", ".MD", ".Md", ".mD"):
            candidate = source.with_suffix(suffix)
            if candidate.is_file():
                return candidate
    return None


def adaptation_freshness(
    output_path: str | Path,
    source_path: str | Path | None = None,
    *,
    source_text: str | None = None,
    status_record: dict[str, Any] | None = None,
) -> dict[str, Any]:
    output = Path(output_path)
    provenance = _read_json(adaptation_provenance_path(output))
    if status_record is None:
        log = _read_json(output.parent / "_adaptation_status_log.json")
        files = log.get("files")
        status_record = files.get(output.name, {}) if isinstance(files, dict) else {}
    record = {**(status_record if isinstance(status_record, dict) else {}), **provenance}
    source_value = source_path or record.get("source_path") or _inferred_source(output)
    source = _existing_source(source_value)
    if source is None and not source_path:
        source = _existing_source(_inferred_source(output))
    if source is None and source_value:
        source = Path(source_value).expanduser()
    output_digest = file_fingerprint(output)
    source_digest = content_fingerprint(source_text) if source_text is not None else file_fingerprint(source) if source else ""
    saved_output_digest = str(record.get("output_sha256") or record.get("adaptation_sha256") or "")
    result = {
        "state": "unknown",
        "source_path": str(source) if source else "",
        "source_sha256": source_digest,
        "output_sha256": output_digest,
        "output_changed": bool(saved_output_digest and output_digest and saved_output_digest != output_digest),
        "reason": "历史适配稿缺少可核对的来源脚本",
    }
    if not output_digest:
        return {**result, "state": "missing", "reason": "适配稿不存在或无法读取"}
    if not source_digest:
        return result
    saved_source_digest = str(record.get("source_sha256") or "")
    if saved_source_digest:
        current = saved_source_digest == source_digest
    elif source and source.is_file():
        try:
            current = source.stat().st_mtime_ns <= output.stat().st_mtime_ns
        except OSError:
            return result
    else:
        return result
    return {
        **result,
        "state": "current" if current else "stale",
        "reason": "来源脚本未变更" if current else "来源脚本已更新，需重新适配",
    }
