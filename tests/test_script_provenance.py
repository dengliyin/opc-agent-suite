from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from opc_shared.script_provenance import (
    adaptation_freshness,
    adaptation_provenance_path,
    content_fingerprint,
    file_fingerprint,
    write_adaptation_provenance,
)


def script_pair(tmp_path: Path) -> tuple[Path, Path]:
    source = tmp_path / "source.md"
    output = tmp_path / "adapted.md"
    source.write_text("第一版脚本\n", encoding="utf-8")
    output.write_text("适配后的片段指令\n", encoding="utf-8")
    return source, output


def test_fingerprint_ignores_line_endings_and_outer_whitespace(tmp_path):
    source = tmp_path / "source.md"
    source.write_bytes(b"\r\nfirst\r\nsecond\r\n")
    assert file_fingerprint(source) == content_fingerprint("first\nsecond")
    assert content_fingerprint("first\rsecond") == content_fingerprint("first\nsecond")
    assert content_fingerprint("first\nchanged") != file_fingerprint(source)


def test_provenance_detects_changed_source_even_with_original_timestamp(tmp_path):
    source, output = script_pair(tmp_path)
    captured_source = source.read_text(encoding="utf-8")
    write_adaptation_provenance(output, source, captured_source)
    original_stat = source.stat()
    source.write_text("另一版脚本\n", encoding="utf-8")
    os.utime(source, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))

    freshness = adaptation_freshness(output)

    assert freshness["state"] == "stale"
    assert freshness["source_path"] == str(source)
    assert freshness["source_sha256"] == file_fingerprint(source)
    assert output.read_text(encoding="utf-8") == "适配后的片段指令\n"


def test_rewriting_same_source_content_does_not_invalidate_current_adaptation(tmp_path):
    source, output = script_pair(tmp_path)
    write_adaptation_provenance(output, source, source.read_text(encoding="utf-8"))
    os.utime(source, ns=(output.stat().st_mtime_ns + 100, output.stat().st_mtime_ns + 100))

    assert adaptation_freshness(output)["state"] == "current"


def test_provenance_keeps_captured_source_if_source_changes_during_model_call(tmp_path):
    source, output = script_pair(tmp_path)
    captured = source.read_text(encoding="utf-8")
    source.write_text("调用期间修改了脚本", encoding="utf-8")

    payload = write_adaptation_provenance(output, source, captured)

    assert payload["source_sha256"] == content_fingerprint(captured)
    assert adaptation_freshness(output)["state"] == "stale"


def test_manual_adaptation_edit_preserves_source_link_but_changes_output_digest(tmp_path):
    source, output = script_pair(tmp_path)
    write_adaptation_provenance(output, source, source.read_text(encoding="utf-8"))
    previous = adaptation_freshness(output)
    output.write_text("手动修改过的适配片段指令", encoding="utf-8")

    current = adaptation_freshness(output)

    assert current["state"] == "current"
    assert current["output_changed"] is True
    assert current["output_sha256"] != previous["output_sha256"]


def test_legacy_status_log_source_hash_has_priority_over_file_dates(tmp_path):
    source, output = script_pair(tmp_path)
    (tmp_path / "_adaptation_status_log.json").write_text(json.dumps({"files": {output.name: {
        "source_path": str(source),
        "source_sha256": content_fingerprint("旧版脚本"),
    }}}), encoding="utf-8")
    assert adaptation_freshness(output)["state"] == "stale"


@pytest.mark.parametrize("hybrid", [False, True])
def test_legacy_path_inference_keeps_content_line_and_type(hybrid, tmp_path):
    base = tmp_path / ("AI实拍混剪" if hybrid else "纯AI视频")
    relative = Path("混剪-CTA/P1/creator/复刻-P1-US-demo-123.md") if hybrid else Path("P1/复刻-P1-US-demo-123.md")
    source = base / ("03复刻裂变脚本" if hybrid else "03产品脚本") / relative
    source.parent.mkdir(parents=True)
    source.write_text("初稿", encoding="utf-8")
    output = base / "04适配脚本/omni" / relative.with_name("omni-" + relative.name)
    output.parent.mkdir(parents=True)
    output.write_text("历史适配稿", encoding="utf-8")
    os.utime(output, ns=(source.stat().st_mtime_ns + 100, source.stat().st_mtime_ns + 100))

    assert adaptation_freshness(output)["state"] == "current"
    os.utime(source, ns=(output.stat().st_mtime_ns + 100, output.stat().st_mtime_ns + 100))
    changed = adaptation_freshness(output)
    assert changed["state"] == "stale"
    assert changed["source_path"] == str(source)


def test_legacy_explicit_source_and_captured_text_are_supported(tmp_path):
    source, output = script_pair(tmp_path)
    write_adaptation_provenance(output, source, "第一版脚本")
    assert adaptation_freshness(output, source, source_text="第一版脚本")["state"] == "current"
    assert adaptation_freshness(output, source, source_text="第二版脚本")["state"] == "stale"


def test_missing_source_is_unknown_and_missing_output_is_missing(tmp_path):
    source, output = script_pair(tmp_path)
    write_adaptation_provenance(output, source, source.read_text(encoding="utf-8"))
    source.unlink()
    assert adaptation_freshness(output)["state"] == "unknown"
    output.unlink()
    assert adaptation_freshness(output)["state"] == "missing"


def test_corrupt_sidecar_falls_back_to_legacy_status_log(tmp_path):
    source, output = script_pair(tmp_path)
    adaptation_provenance_path(output).write_text("{", encoding="utf-8")
    (tmp_path / "_adaptation_status_log.json").write_text(json.dumps({"files": {output.name: {
        "source_path": str(source), "source_sha256": content_fingerprint("第一版脚本"),
    }}}), encoding="utf-8")
    assert adaptation_freshness(output)["state"] == "current"


def test_legacy_inference_resolves_uppercase_markdown_extension(tmp_path):
    base = tmp_path / "纯AI视频"
    source = base / "03产品脚本/P1/复刻-P1-US-demo-123.MD"
    source.parent.mkdir(parents=True)
    source.write_text("新版脚本", encoding="utf-8")
    output = base / "04适配脚本/omni/P1/omni-复刻-P1-US-demo-123.md"
    output.parent.mkdir(parents=True)
    output.write_text("旧版适配", encoding="utf-8")
    os.utime(source, ns=(output.stat().st_mtime_ns + 100, output.stat().st_mtime_ns + 100))

    freshness = adaptation_freshness(output)

    assert freshness["state"] == "stale"
    assert Path(freshness["source_path"]).samefile(source)


def test_missing_legacy_source_location_falls_back_to_current_storage_layout(tmp_path):
    base = tmp_path / "纯AI视频"
    source = base / "03产品脚本/P1/复刻-P1-US-demo-123.md"
    source.parent.mkdir(parents=True)
    source.write_text("新版脚本", encoding="utf-8")
    output = base / "04适配脚本/omni/P1/omni-复刻-P1-US-demo-123.md"
    output.parent.mkdir(parents=True)
    output.write_text("旧版适配", encoding="utf-8")
    (output.parent / "_adaptation_status_log.json").write_text(json.dumps({"files": {output.name: {
        "source_path": str(tmp_path / "unavailable-old-volume/source.md"),
        "source_sha256": content_fingerprint("旧版脚本"),
    }}}), encoding="utf-8")

    freshness = adaptation_freshness(output)

    assert freshness["state"] == "stale"
    assert freshness["source_path"] == str(source)
