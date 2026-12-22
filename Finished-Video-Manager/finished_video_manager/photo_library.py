from __future__ import annotations

import os
import re
import stat
from datetime import datetime
from pathlib import Path
from shutil import rmtree
from tempfile import mkdtemp
from typing import Any


_PRODUCT_FOLDER = re.compile(r"([A-Za-z0-9]+)-[^/\\]+")
_GROUP_TAIL = re.compile(r"(?P<country>[A-Z]{2})-(?P<source>原创|参考(?:FB|XHS|TK))-(?P<name>.+)")
_PHOTO_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}
_HEADING = re.compile(r"^#{1,6}[ \t]+(.+?)\s*$")
_INLINE_TITLE = re.compile(r"^(?:\*\*标题\*\*|标题)\s*[：:]\s*(.+)$")
_HASHTAG = re.compile(r"(?<!\S)#[^\s#]+")
_HASHTAG_LINE = re.compile(r"#[^\s#]+(?:\s+#[^\s#]+)*")


def _archive_member(product: str, filename: str) -> tuple[str, str, str, str, int | None] | None:
    if "\\" in filename or not _PRODUCT_FOLDER.fullmatch(product) or not filename.startswith(product + "-"):
        return None
    file = Path(filename)
    group_stem, _, ending = file.stem.rpartition("-")
    if file.suffix.lower() == ".md" and ending == "文案":
        number = None
    elif file.suffix.lower() in _PHOTO_EXTENSIONS and re.fullmatch(r"[0-9]{2,}", ending):
        number = int(ending)
        if number == 0:
            return None
    else:
        return None
    match = _GROUP_TAIL.fullmatch(group_stem[len(product) + 1 :])
    if not match or not match["name"].strip(" -"):
        return None
    return group_stem, match["country"], match["source"], match["name"], number


def safe_photo_path(root: Path, value: str) -> Path:
    """Resolve a named image under one product directory, without accepting symlinks."""
    parts = value.split("/")
    if len(parts) != 2 or "\\" in value or "\x00" in value or any(part in {"", ".", ".."} for part in parts):
        raise ValueError("无效的图文图片路径")
    member = _archive_member(*parts)
    if not member or member[-1] is None:
        raise ValueError("图文图片文件名不符合归档规则")
    if root.is_symlink() or not root.is_dir():
        raise ValueError("成品图文目录不可用")
    archive = root.resolve()
    product = archive / parts[0]
    photo = product / parts[1]
    if product.is_symlink() or photo.is_symlink() or not photo.is_file():
        raise ValueError("图文图片不存在或不是归档中的普通文件")
    resolved = photo.resolve()
    if not resolved.is_relative_to(archive):
        raise ValueError("图文图片不在成品图文目录中")
    return resolved


def photo_file_revision(path: Path) -> str:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"图文图片不是普通文件：{path.name}")
    return f"{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}"


def _make_trash_batch(archive: Path) -> Path:
    trash = archive / "图文回收站"
    if trash.is_symlink():
        raise ValueError("图文回收站不能是链接")
    trash.mkdir(exist_ok=True)
    return Path(mkdtemp(prefix=datetime.now().strftime("%Y%m%d-%H%M%S-"), dir=trash))


def trash_photo_groups(root: Path, group_ids: list[str]) -> Path:
    if root.is_symlink() or not root.is_dir():
        raise ValueError("成品图文目录不可用")
    archive = root.resolve()
    files: list[Path] = []
    for group_id in group_ids:
        parts = group_id.split("/")
        if len(parts) != 2 or "\x00" in group_id:
            raise ValueError("无效的成品图文组")
        product, stem = parts
        if not _archive_member(product, f"{stem}-01.png"):
            raise ValueError("无效的成品图文组")
        folder = archive / product
        if folder.is_symlink() or not folder.is_dir():
            raise ValueError(f"找不到成品图文产品目录：{product}")
        members = []
        for entry in folder.iterdir():
            parsed = _archive_member(product, entry.name)
            if parsed and parsed[0] == stem:
                if entry.is_symlink() or not entry.is_file():
                    raise ValueError(f"图文组含有不安全的文件，未删除：{entry.name}")
                members.append(entry)
        if not members:
            raise ValueError(f"成品图文组不存在：{stem}")
        files.extend(members)

    batch = _make_trash_batch(archive)
    moved: list[tuple[Path, Path]] = []
    try:
        for source in files:
            target = batch / source.relative_to(archive)
            target.parent.mkdir(exist_ok=True)
            source.rename(target)
            moved.append((source, target))
    except OSError as exc:
        failed_restore = False
        for source, target in reversed(moved):
            try:
                if source.exists() or source.is_symlink():
                    raise FileExistsError(source)
                target.rename(source)
            except OSError:
                failed_restore = True
        if failed_restore:
            raise RuntimeError(f"批量删除中断，部分文件请到 {batch.relative_to(archive)} 找回：{exc}") from exc
        raise RuntimeError(f"批量删除失败，原文件未移除：{exc}") from exc
    return batch


def trash_single_photo(root: Path, photo_path: str, expected_revision: str) -> Path:
    """Trash one image and compact the numbering of its remaining siblings."""
    selected = safe_photo_path(root, photo_path)
    folder, archive = selected.parent, selected.parent.parent
    member = _archive_member(folder.name, selected.name)
    if member is None or not expected_revision or photo_file_revision(selected) != expected_revision:
        raise ValueError("图文图片已变化，请刷新后重试")
    stem = member[0]

    photos = []
    for entry in folder.iterdir():
        parsed = _archive_member(folder.name, entry.name)
        if not parsed or parsed[0] != stem:
            continue
        if entry.is_symlink() or not entry.is_file():
            raise ValueError(f"图文组含有不安全的文件，未移除：{entry.name}")
        if parsed[-1] is not None:
            photos.append((parsed[-1], entry, photo_file_revision(entry)))
    if len({number for number, _, _ in photos}) != len(photos):
        raise ValueError("图文图片序号有重复，无法自动重新编号")
    if not any(path == selected and revision == expected_revision for _, path, revision in photos):
        raise ValueError("图文图片已变化，请刷新后重试")

    remaining = [photo for photo in sorted(photos) if photo[1] != selected]
    moves = []
    for number, (_, source, revision) in enumerate(remaining, 1):
        target = folder / f"{stem}-{number:02d}{source.suffix}"
        if target != source:
            moves.append((source, target, revision))
    moving = {selected, *(source for source, _, _ in moves)}
    for _, target, _ in moves:
        if target not in moving and (target.exists() or target.is_symlink()):
            raise ValueError(f"自动编号的目标已存在，未移除：{target.name}")

    batch = _make_trash_batch(archive)
    trash_folder = batch / folder.name
    trash_folder.mkdir()
    moves.insert(0, (selected, trash_folder / selected.name, expected_revision))
    stage = Path(mkdtemp(prefix=".photo-edit-", dir=folder))
    staged = {source: stage / source.name for source, _, _ in moves}
    detached = []
    placed = []
    rollback_failed = False
    try:
        # Retain every original until all copies are staged. A hard link reserves
        # the destination without ever replacing an existing file.
        for source, _, revision in moves:
            os.link(source, staged[source], follow_symlinks=False)
            if photo_file_revision(staged[source]) != revision:
                raise ValueError(f"图文图片已变化，请刷新后重试：{source.name}")
        for source, _, revision in moves:
            if photo_file_revision(source) != revision:
                raise ValueError(f"图文图片已变化，请刷新后重试：{source.name}")
            source.unlink()
            detached.append(source)
        for source, target, _ in moves:
            os.link(staged[source], target, follow_symlinks=False)
            placed.append((source, target))
    except (OSError, ValueError) as exc:
        for source, target in reversed(placed):
            try:
                if not os.path.samestat(target.lstat(), staged[source].lstat()):
                    raise FileExistsError(target)
                target.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                rollback_failed = True
        for source in reversed(detached):
            try:
                os.link(staged[source], source, follow_symlinks=False)
            except OSError:
                rollback_failed = True
        if rollback_failed:
            raise RuntimeError(f"移除图片中断，部分原图请到 {stage.relative_to(archive)} 找回：{exc}") from exc
        for directory in (trash_folder, batch):
            try:
                directory.rmdir()
            except OSError:
                pass
        raise RuntimeError(f"移除图片失败，原文件未移除：{exc}") from exc
    finally:
        if not rollback_failed:
            rmtree(stage, ignore_errors=True)
    return batch


def _read_caption(path: Path) -> dict[str, Any]:
    sections: dict[str, list[str]] = {}
    lines: list[str] = []
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        heading = _HEADING.match(line)
        if heading:
            lines = []
            sections.setdefault(heading[1], lines)
        else:
            lines.append(line)

    def section(*names: str) -> str:
        return next(("\n".join(sections[name]).strip() for name in names if name in sections), "")

    title = section("标题", "马来语标题")
    body = section("正文", "马来语正文")
    tag_text = section("标签", "话题标签")
    draft = section("马来语文案草稿", "文案草稿", "发布文案").splitlines()
    if draft:
        inline_title = _INLINE_TITLE.fullmatch(draft[0].strip())
        if inline_title:
            title = title or inline_title[1].strip()
            draft.pop(0)
        trailing_tags = []
        while draft and (not draft[-1].strip() or _HASHTAG_LINE.fullmatch(draft[-1].strip())):
            trailing_tags.append(draft.pop())
        tag_text = tag_text or "\n".join(reversed(trailing_tags))
        body = body or "\n".join(draft).strip()

    status = re.search(r"^\s*-\s*状态\s*[：:]\s*([^（(\n]+)", section("归档"), re.MULTILINE)
    return {
        "title": title,
        "body": body,
        "hashtags": _HASHTAG.findall(tag_text),
        "status": status[1].strip() if status else "待核验",
    }


def scan_photo_groups(root: Path) -> dict[str, Any]:
    """Scan only `<product>/<group>-NN.ext` and matching Markdown copy."""
    result: dict[str, Any] = {"groups": [], "warnings": []}
    warnings = result["warnings"]
    if root.is_symlink() or not root.is_dir():
        warnings.append("成品图文目录未找到或不可访问。")
        return result
    try:
        products = sorted(root.iterdir())
    except OSError:
        warnings.append("成品图文目录无法读取。")
        return result

    groups: dict[str, dict[str, Any]] = {}
    captions: dict[str, Path] = {}
    for product in products:
        code = _PRODUCT_FOLDER.fullmatch(product.name)
        if not code or product.is_symlink() or not product.is_dir():
            continue
        try:
            entries = sorted(product.iterdir())
        except OSError:
            warnings.append(f"无法读取产品目录：{product.name}")
            continue
        for entry in entries:
            relative = entry.relative_to(root).as_posix()
            if entry.suffix.lower() not in _PHOTO_EXTENSIONS and not entry.name.lower().endswith("-文案.md"):
                continue
            if entry.is_symlink() or not entry.is_file():
                warnings.append(f"忽略非普通归档文件：{relative}")
                continue
            member = _archive_member(product.name, entry.name)
            if not member:
                warnings.append(f"文件名不符合成品图文命名规则：{relative}")
                continue
            stem, country, source, name, number = member
            key = f"{product.name}/{stem}"
            if key not in groups:
                groups[key] = {
                    "id": key, "product": product.name, "product_code": code[1].upper(),
                    "country": country, "source": source, "name": name,
                    "title": "", "body": "", "hashtags": [], "status": "待核验",
                    "photos": [], "issues": [],
                }
            group = groups[key]
            if number is not None:
                group["photos"].append({"path": relative, "number": number})
            elif key not in captions:
                captions[key] = entry
            else:
                group["issues"].append("找到多个同组文案文件")

    for key, group in groups.items():
        group["photos"].sort(key=lambda photo: (photo["number"], photo["path"]))
        numbers = [photo["number"] for photo in group["photos"]]
        issues = group["issues"]
        if not numbers:
            issues.append("缺少图片")
        else:
            if len(set(numbers)) != len(numbers):
                issues.append("图片序号有重复")
            if sorted(set(numbers)) != list(range(1, len(set(numbers)) + 1)):
                issues.append("图片序号未从 01 连续排列")
        if key not in captions:
            issues.append("缺少文案文件")
        else:
            try:
                group.update(_read_caption(captions[key]))
            except (OSError, UnicodeError):
                issues.append("文案文件无法读取")
            else:
                for field, label in (("title", "标题"), ("body", "正文")):
                    if not group[field]:
                        issues.append(f"文案缺少{label}")

    result["groups"] = [groups[key] for key in sorted(groups)]
    return result
