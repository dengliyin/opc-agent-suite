"""Publish one video via the Instagram desktop Reel composer in a BitBrowser window."""
from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .facebook_publisher import _profile
from .web import bitbrowser_video_path


_HOME = "https://www.instagram.com/"
_RECEIPT = "Your reel has been shared."
_RECEIPT_TIMEOUT = 120000


def _check_origin(page: Any) -> None:
    url = urlsplit(page.url)
    if url.scheme != "https" or url.hostname not in {"instagram.com", "www.instagram.com"}:
        raise RuntimeError("窗口未处于 Instagram，未提交")


def _dialog(page: Any, heading: str) -> Any:
    return page.get_by_role("dialog").filter(
        has=page.get_by_role("heading", name=heading, exact=True)
    ).filter(visible=True)


def _select_file(page: Any, chooser: Any, path: Path) -> None:
    if "video/" not in (chooser.element.get_attribute("accept") or "").lower():
        raise RuntimeError("Instagram 未打开视频选择器，未上传")
    if path.stat().st_size < 50 * 1024 * 1024:
        chooser.set_files(str(path), timeout=60000)
        return
    # For larger files Playwright refers to a local path on the browser machine.
    # Address the exact picker that Instagram opened, not another upload field.
    selector = 'input[type=file][accept*="video/"]'
    if not chooser.element.evaluate(
        "(e,s) => document.querySelectorAll(s).length===1 && document.querySelector(s)===e", selector
    ):
        raise RuntimeError("不能唯一确认 Instagram 大文件选择器，未上传")
    session = page.context.new_cdp_session(page)
    try:
        root = session.send("DOM.getDocument")["root"]
        node = session.send("DOM.querySelector", {"nodeId": root["nodeId"], "selector": selector})
        session.send("DOM.setFileInputFiles", {"nodeId": node["nodeId"], "files": [bitbrowser_video_path(path)]})
    finally:
        session.detach()


def _prepare(page: Any, path: Path, caption: str) -> tuple[Any, str]:
    page.goto(_HOME, wait_until="domcontentloaded", timeout=60000)
    _check_origin(page)
    menu = page.get_by_role("group", name="Create new", exact=True)
    menu.click()
    menu.get_by_role("link", name="Post Post", exact=True).click()
    with page.expect_file_chooser(timeout=15000) as event:
        _dialog(page, "Create new post").get_by_role("button", name="Select from computer", exact=True).click()
    _check_origin(page)
    _select_file(page, event.value, path)

    crop = _dialog(page, "Crop")
    crop.wait_for(timeout=120000)
    vertical = crop.locator("video").evaluate_all(
        "vs => vs.length === 1 && vs[0].videoWidth > 0 && vs[0].videoWidth*16 === vs[0].videoHeight*9"
    )
    crop.get_by_role("button", name="Select crop", exact=True).and_(page.locator("button")).click()
    crop.get_by_text("9:16" if vertical else "Original", exact=True).click()
    crop.get_by_role("button", name="Next", exact=True).click()
    _dialog(page, "Edit").get_by_role("button", name="Next", exact=True).click(timeout=120000)
    editor = _dialog(page, "New reel")
    box = editor.get_by_role("textbox", name="Add a caption...", exact=True)
    box.fill(caption)
    box.press("Tab")
    _check_origin(page)
    if " ".join(box.evaluate("(e) => e.value ?? e.innerText").split()) != " ".join(caption.split()):
        raise RuntimeError("Instagram Reel 文案或标签与队列不一致，未提交")
    avatar = editor.get_by_role("img", name=re.compile(r"^[\w.]+['’]s profile picture$", re.I))
    if avatar.count() != 1:
        raise RuntimeError("未识别 Instagram 编辑页的发布账号，未提交")
    username = re.split("['’]", avatar.get_attribute("alt") or avatar.get_attribute("aria-label") or "")[0]
    if not username or not editor.get_by_text(username, exact=True).is_visible():
        raise RuntimeError("未确认 Instagram 编辑页的发布账号，未提交")
    marker = editor.get_by_role("img", name="Share to Facebook", exact=True)
    # The AI-label switch is a different setting. Inspect just the Facebook row.
    row = marker.locator("xpath=ancestor::*[.//*[@role='switch' or @type='checkbox']][1]")
    toggle = row.get_by_role("switch").or_(row.get_by_role("checkbox"))
    if marker.count() != 1 or toggle.count() != 1 or toggle.is_checked():
        raise RuntimeError("未确认已关闭同步分享到 Facebook，未提交 Instagram Reel")
    return editor, username


def publish_instagram_reel(task: dict[str, Any], video_path: Path, *, submit: bool = False) -> dict[str, Any]:
    if task.get("platform") != "instagram" or task.get("content_type", "video") != "video":
        raise ValueError("仅支持 Instagram Reel 视频任务")
    profile = str(task.get("profile_id") or "").strip()
    caption = str(task.get("caption") or "").strip()
    if not profile or not caption or task.get("attach_product") or task.get("visibility") != "public":
        raise ValueError("Instagram Reel 需要比特浏览器窗口、有效文案且不挂载商品")
    with _profile(profile, task.get("execution_mode") or "visible") as context:
        page = context.new_page()
        page.set_default_timeout(15000)
        editor, username = _prepare(page, video_path, caption)
        share = editor.get_by_role("button", name="Share", exact=True)
        if share.count() != 1 or not share.is_enabled():
            raise RuntimeError("未找到可用的 Instagram Share 按钮，未提交")
        result = {"profile_id": profile, "instagram_username": username}
        if not submit:
            return {**result, "ready": True, "published": False}

        receipt = page.get_by_role("dialog").get_by_text(_RECEIPT, exact=True)
        if receipt.filter(visible=True).count():
            raise RuntimeError("Instagram 页面已有旧的发布回执，未提交")
        try:
            share.click(timeout=10000, no_wait_after=True)
            receipt.wait_for(state="visible", timeout=_RECEIPT_TIMEOUT)
            _check_origin(page)
        except Exception as exc:
            raise RuntimeError("Instagram Reel 发布后没有返回成功状态，请先核对窗口，勿重复提交") from exc
        try:
            page.close()
        except Exception:
            logging.getLogger(__name__).warning("Instagram Reel 已发布，但未能关闭本次发布标签页", exc_info=True)
        return {**result, "published": True, "url": ""}
