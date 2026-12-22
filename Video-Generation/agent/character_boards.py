from __future__ import annotations

import hashlib
import json
import math
import re
from glob import escape
from pathlib import Path
from typing import Any, Sequence

from PIL import Image, ImageDraw, ImageFont, ImageOps

from .markdown_parser import CharacterRole, Segment, segment_character_roles


CHARACTER_BOARD_VERSION = 1
CHARACTER_GENERATION_POLICY = "text-realism-v1"


def character_portrait_path(board_path: Path, character_id: str) -> Path:
    if not re.fullmatch(r"character_\d{2,}", character_id):
        raise ValueError(f"无效角色 ID：{character_id}")
    return board_path.with_name(f"{board_path.stem}-{character_id}.png")


def character_board_meta_path(board_path: Path) -> Path:
    return board_path.with_suffix(board_path.suffix + ".characters.json")


def _read_manifest(board_path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(character_board_meta_path(board_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) and payload.get("version") == CHARACTER_BOARD_VERSION else {}


def character_role_records(board_path: Path) -> list[dict[str, Any]]:
    records = []
    raw_records = _read_manifest(board_path).get("roles", [])
    if not isinstance(raw_records, list):
        return records
    for record in raw_records:
        if not isinstance(record, dict) or not re.fullmatch(r"character_\d{2,}", str(record.get("id", ""))):
            continue
        expected = character_portrait_path(board_path, record["id"])
        if record.get("portrait") == expected.name:
            records.append(record)
    return records


def character_board_assets(board_path: Path) -> list[Path]:
    assets = []
    for portrait in sorted(board_path.parent.glob(f"{escape(board_path.stem)}-character_*.png")):
        if not portrait.is_file() or not re.fullmatch(re.escape(board_path.stem) + r"-character_\d{2,}\.png", portrait.name):
            continue
        assets.append(portrait)
        metadata = portrait.with_suffix(portrait.suffix + ".product-lock.json")
        if metadata.is_file():
            assets.append(metadata)
    manifest = character_board_meta_path(board_path)
    if manifest.is_file():
        assets.append(manifest)
    return assets


def character_board_current(board_path: Path, segment: Segment) -> bool:
    manifest = _read_manifest(board_path)
    if not board_path.is_file() or not manifest.get("complete"):
        return False
    try:
        roles = segment_character_roles(segment)
        if manifest.get("board_mtime_ns") != board_path.stat().st_mtime_ns:
            return False
    except (OSError, ValueError):
        return False
    records = character_role_records(board_path)
    if [item["id"] for item in records] != [role.character_id for role in roles]:
        return False
    return all(
        character_portrait_path(board_path, role.character_id).is_file()
        and (not role.description or record.get("description") == role.description)
        for role, record in zip(roles, records)
    )


def character_portrait_signature(role: CharacterRole, references: Sequence[Path], prompt: str = "") -> str:
    digest = hashlib.sha256(f"{CHARACTER_GENERATION_POLICY}:{CHARACTER_BOARD_VERSION}:{role.character_id}:{role.description}:{prompt}".encode("utf-8"))
    for reference in references:
        digest.update(reference.read_bytes())
    return digest.hexdigest()


def character_portrait_current(board_path: Path, role: CharacterRole, signature: str) -> bool:
    return character_portrait_path(board_path, role.character_id).is_file() and any(
        record["id"] == role.character_id and record.get("signature") == signature
        for record in character_role_records(board_path)
    )


def record_character_portrait(board_path: Path, role: CharacterRole, signature: str) -> None:
    records = {record["id"]: record for record in character_role_records(board_path)}
    records[role.character_id] = {
        "id": role.character_id,
        "description": role.description,
        "portrait": character_portrait_path(board_path, role.character_id).name,
        "signature": signature,
        "generation_policy": CHARACTER_GENERATION_POLICY,
    }
    character_board_meta_path(board_path).write_text(
        json.dumps({"version": CHARACTER_BOARD_VERSION, "complete": False, "roles": list(records.values())}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def write_scene_board_manifest(board_path: Path) -> None:
    character_board_meta_path(board_path).write_text(
        json.dumps({"version": CHARACTER_BOARD_VERSION, "complete": True, "board_mtime_ns": board_path.stat().st_mtime_ns, "roles": []}),
        encoding="utf-8",
    )


def compose_character_board(board_path: Path, roles: Sequence[CharacterRole]) -> None:
    if not roles:
        raise ValueError("人物参考板缺少角色")
    with Image.open(character_portrait_path(board_path, roles[0].character_id)) as source:
        width, height = ImageOps.exif_transpose(source).size
    columns = 1 if len(roles) == 1 else 2
    rows = math.ceil(len(roles) / columns)
    board = Image.new("RGB", (width, height), "#e5e5e5")
    draw = ImageDraw.Draw(board)
    for index, role in enumerate(roles):
        left, top = (index % columns) * width // columns, (index // columns) * height // rows
        right, bottom = ((index % columns) + 1) * width // columns, ((index // columns) + 1) * height // rows
        label_height = max(12, (bottom - top) // 18)
        font = ImageFont.load_default(size=max(8, label_height * 2 // 3))
        draw.rectangle((left, top, right - 1, bottom - 1), fill="white", outline="#333333", width=2)
        draw.rectangle((left + 2, top + 2, right - 3, top + label_height), fill="#222222")
        draw.text((left + 5, top + 2), role.character_id, font=font, fill="white")
        with Image.open(character_portrait_path(board_path, role.character_id)) as source:
            portrait = ImageOps.contain(ImageOps.exif_transpose(source).convert("RGB"), (right - left - 6, bottom - top - label_height - 5))
            board.paste(portrait, (left + (right - left - portrait.width) // 2, top + label_height + (bottom - top - label_height - portrait.height) // 2))
    temporary = board_path.with_name(board_path.stem + ".board-tmp.png")
    try:
        board.save(temporary)
        temporary.replace(board_path)
    finally:
        temporary.unlink(missing_ok=True)
    records = {record["id"]: record for record in character_role_records(board_path)}
    character_board_meta_path(board_path).write_text(
        json.dumps({
            "version": CHARACTER_BOARD_VERSION,
            "complete": True,
            "board_mtime_ns": board_path.stat().st_mtime_ns,
            "roles": [records[role.character_id] for role in roles],
        }, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
