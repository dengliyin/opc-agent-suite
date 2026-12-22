from __future__ import annotations

import re
import time
from contextlib import suppress
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .photo_library import safe_photo_path


PHOTO_UPLOAD_URL = "https://www.tiktok.com/tiktokstudio/upload?from=webapp&tab=photo"
PHOTO_EDITOR_PATH = "/tiktokstudio/upload/post/photo"
_CONTROL_TIMEOUT = 12000
_OUTCOME_UNKNOWN = "TikTok 发布后没有返回成功状态"
_UPLOAD_COUNT = re.compile(r"^(\d+) photos? uploaded(?:\. Drag and drop to reorder\.)?\.?$", re.I)
_TAGS = re.compile(r"(?<!\S)#[^\s#]+")


def _is_tiktok_path(value: str, path: str) -> bool:
    url = urlsplit(value)
    return url.scheme == "https" and url.hostname in {"www.tiktok.com", "tiktok.com"} and url.path.rstrip("/") == path


def _section(page: Any, label: str, xpath_predicate: str) -> Any:
    return page.get_by_text(label, exact=True).locator(
        f"xpath=ancestor::*[position() <= 3][not(self::html or self::body or self::main or self::form) "
        f"and ({xpath_predicate})][1]"
    )


def _discard_unsaved_photo_prompt(page: Any) -> None:
    if not _is_tiktok_path(page.url, "/tiktokstudio/upload"):
        return
    prompt = page.get_by_text("You have an unsaved photo post. Continue editing?", exact=True).filter(visible=True)
    confirmation_title = page.get_by_text("Discard this post?", exact=True).filter(visible=True)
    if not confirmation_title.count():
        if page.get_by_role("dialog").count() or not prompt.count():
            return
        banner = prompt.locator("xpath=ancestor::*[.//button[normalize-space()='Discard']][1]")
        banner.get_by_role("button", name="Discard", exact=True).click(timeout=_CONTROL_TIMEOUT)
        confirmation_title.wait_for(state="visible", timeout=_CONTROL_TIMEOUT)
    confirmation = confirmation_title.locator("xpath=ancestor::*[.//button[normalize-space()='Discard']][1]")
    confirmation.get_by_text("Your photo post and all edits will be permanently discarded.", exact=True).wait_for(
        state="visible", timeout=_CONTROL_TIMEOUT
    )
    confirmation.get_by_role("button", name="Discard", exact=True).click(timeout=_CONTROL_TIMEOUT)
    confirmation.wait_for(state="hidden", timeout=_CONTROL_TIMEOUT)
    prompt.wait_for(state="hidden", timeout=_CONTROL_TIMEOUT)


def _upload_photos(page: Any, paths: list[Path]) -> None:
    page.goto(PHOTO_UPLOAD_URL, wait_until="domcontentloaded", timeout=60000)
    choose = page.get_by_role("button", name="Select photos", exact=True)
    choose.wait_for(state="visible", timeout=_CONTROL_TIMEOUT)
    _discard_unsaved_photo_prompt(page)
    if (
        not _is_tiktok_path(page.url, "/tiktokstudio/upload")
        or page.locator('[data-e2e="local_draft_container"]:visible').count()
        or page.get_by_text("Continue editing", exact=True).filter(visible=True).count()
        or page.get_by_role("dialog").count()
    ):
        raise RuntimeError("TikTok 上传页存在未完成的编辑或其他提示，请处理后重试；未弃用现有草稿")
    with page.expect_file_chooser(timeout=_CONTROL_TIMEOUT) as chooser:
        choose.click(timeout=_CONTROL_TIMEOUT)
    chooser.value.set_files([path.as_posix() for path in paths], timeout=60000)
    page.wait_for_url(lambda url: _is_tiktok_path(url, PHOTO_EDITOR_PATH), timeout=180000)
    page.get_by_text(re.compile(rf"^{len(paths)} photos? uploaded(?:\.|$)", re.I)).wait_for(
        state="visible", timeout=180000
    )
    _verify_upload(page, len(paths))


def _verify_upload(page: Any, count: int) -> None:
    status = page.get_by_text(_UPLOAD_COUNT).filter(visible=True)
    match = _UPLOAD_COUNT.fullmatch(status.inner_text(timeout=_CONTROL_TIMEOUT).strip())
    if not match or int(match[1]) != count:
        raise RuntimeError(f"TikTok 没有确认已上传全部 {count} 张图片，未发布")


def _verify_sound(page: Any, track: tuple[str, str]) -> None:
    title, details = track
    sound = _section(page, "Sound", ".//button[normalize-space()='Replace']")
    sound.get_by_role("img", name=title, exact=True).wait_for(state="visible", timeout=_CONTROL_TIMEOUT)
    sound.get_by_text(title, exact=True).wait_for(state="visible", timeout=_CONTROL_TIMEOUT)
    sound.get_by_text(details, exact=True).wait_for(state="visible", timeout=_CONTROL_TIMEOUT)


def _add_sound(page: Any) -> tuple[str, str]:
    page.get_by_role("button", name="Add sound", exact=True).click(timeout=_CONTROL_TIMEOUT)
    for_you = page.get_by_role("tab", name="For You", exact=True)
    if for_you.get_attribute("aria-selected", timeout=_CONTROL_TIMEOUT) != "true":
        for_you.click(timeout=_CONTROL_TIMEOUT)
    if for_you.get_attribute("aria-selected", timeout=_CONTROL_TIMEOUT) != "true":
        raise RuntimeError("没有确认打开 For You 配乐列表，未发布")
    dialog = page.get_by_role("dialog").filter(has=for_you)
    first = dialog.get_by_role("tabpanel").get_by_role("listitem").first
    track_lines = [line.strip() for line in first.inner_text(timeout=_CONTROL_TIMEOUT).splitlines() if line.strip()]
    if len(track_lines) < 2 or not re.fullmatch(r"\d{1,2}:\d{2}\s*·\s*.+", track_lines[1]):
        raise RuntimeError("无法识别 For You 第一首配乐，未发布")
    track = track_lines[0], track_lines[1]
    first.get_by_role("button", name="Use", exact=True).click(timeout=_CONTROL_TIMEOUT)
    dialog.wait_for(state="hidden", timeout=_CONTROL_TIMEOUT)
    _verify_sound(page, track)
    return track


def _product_section(page: Any) -> Any:
    return _section(page, "Add link", ".//button[normalize-space()='Add']")


def _verify_product_link(page: Any, short_name: str) -> None:
    _product_section(page).get_by_text(short_name, exact=True).wait_for(state="visible", timeout=_CONTROL_TIMEOUT)


def _verify_no_product_link(page: Any) -> None:
    if not page.get_by_text("Add link", exact=True).filter(visible=True).count():
        return
    text = _product_section(page).inner_text(timeout=_CONTROL_TIMEOUT)
    if " ".join(text.split()) != "Add link Add":
        raise RuntimeError("TikTok 图文可能已有商品链接，无法确认不挂链接，未发布")


def _attach_product(page: Any, product_id: str, short_name: str) -> None:
    _product_section(page).get_by_role("button", name="Add", exact=True).click(timeout=_CONTROL_TIMEOUT)
    link_type = page.get_by_role("dialog", name="Add link", exact=True)
    link_type.get_by_role("combobox", name=re.compile(r"^Link type(?:\s|$)")).get_by_text(
        "Products", exact=True
    ).wait_for(state="visible", timeout=_CONTROL_TIMEOUT)
    link_type.get_by_role("button", name="Next", exact=True).click(timeout=_CONTROL_TIMEOUT)

    shop = page.get_by_role("dialog", name="Add product links", exact=True)
    shop.get_by_role("button", name="My shop", exact=True).click(timeout=_CONTROL_TIMEOUT)
    search = shop.get_by_placeholder("Search products", exact=True)
    search.fill(product_id, timeout=_CONTROL_TIMEOUT)
    if search.input_value(timeout=_CONTROL_TIMEOUT) != product_id:
        raise RuntimeError("TikTok 商品 ID 未完整填写，未发布")
    shop.locator(".product-search-icon:visible").click(timeout=_CONTROL_TIMEOUT)
    match = shop.get_by_role("row").filter(has=page.get_by_role("cell", name=product_id, exact=True))
    match.get_by_role("cell", name="Your shop", exact=False).wait_for(state="visible", timeout=_CONTROL_TIMEOUT)
    match.get_by_role("cell", name="Active", exact=True).wait_for(state="visible", timeout=_CONTROL_TIMEOUT)
    option = match.get_by_role("radio")
    option.check(timeout=_CONTROL_TIMEOUT)
    if not option.is_checked(timeout=_CONTROL_TIMEOUT):
        raise RuntimeError("没有确认选中匹配的商品，未发布")
    shop.get_by_role("button", name="Next", exact=True).click(timeout=_CONTROL_TIMEOUT)

    alias = shop.get_by_role("textbox", name="Product name", exact=True)
    alias.fill(short_name, timeout=_CONTROL_TIMEOUT)
    if alias.input_value(timeout=_CONTROL_TIMEOUT) != short_name:
        raise RuntimeError("TikTok 商品简称未完整填写，未发布")
    shop.get_by_role("button", name="Add", exact=True).click(timeout=_CONTROL_TIMEOUT)
    shop.wait_for(state="hidden", timeout=_CONTROL_TIMEOUT)
    _verify_product_link(page, short_name)


def _ensure_settings(page: Any, ai_generated: bool) -> None:
    if not page.get_by_role("radio", name="Now", exact=True).is_checked(timeout=_CONTROL_TIMEOUT):
        raise RuntimeError("TikTok 页面不是立即发布模式，未发布")
    visibility = _section(page, "Who can see this post", ".//*[@role='combobox']").get_by_role("combobox")
    visibility.get_by_text("Everyone", exact=True).wait_for(state="visible", timeout=_CONTROL_TIMEOUT)
    label = page.get_by_text("AI-generated content", exact=True)
    if not label.is_visible():
        page.get_by_text("Show more", exact=True).click(timeout=_CONTROL_TIMEOUT)
    row = _section(page, "AI-generated content", ".//input[@role='switch']")
    switch = row.locator('input[role="switch"]')
    if switch.is_checked(timeout=_CONTROL_TIMEOUT) != ai_generated:
        row.locator(".Switch__content:visible").click(timeout=_CONTROL_TIMEOUT)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if page.get_by_role("dialog").count():
            raise RuntimeError("TikTok 显示需要人工确认的提示，未替你确认，也未发布")
        if switch.is_checked(timeout=_CONTROL_TIMEOUT) == ai_generated:
            return
        page.wait_for_timeout(200)
    raise RuntimeError("TikTok AI 标识状态没有确认，未发布")


def _post_once(page: Any) -> None:
    button = page.get_by_role("button", name="Post", exact=True)
    button.wait_for(state="visible", timeout=_CONTROL_TIMEOUT)
    if page.get_by_role("dialog").count() or not button.is_enabled(timeout=_CONTROL_TIMEOUT):
        raise RuntimeError("TikTok 发布按钮不可用，或仍有提示需要人工处理；未点击发布")
    try:
        button.click(timeout=_CONTROL_TIMEOUT, no_wait_after=True)
    except Exception as exc:
        raise RuntimeError(f"{_OUTCOME_UNKNOWN}：无法确认 Post 点击是否完成，请先人工核对。{exc}") from exc


def publish_tiktok_photo(task: dict, photo_root: Path) -> dict:
    from playwright.sync_api import sync_playwright

    from . import web

    relative_paths = task.get("photo_paths")
    if not isinstance(relative_paths, list) or not 1 <= len(relative_paths) <= 35 or not all(
        isinstance(path, str) for path in relative_paths
    ) or len(set(relative_paths)) != len(relative_paths):
        raise ValueError("一条 TikTok 图文需要 1–35 张不重复的归档图片")
    paths = [safe_photo_path(photo_root, path) for path in relative_paths]
    if any(not 0 < path.stat().st_size <= 50 * 1024 * 1024 for path in paths):
        raise ValueError("图片必须非空，且每张不能超过 50 MB")
    profile_id = str(task.get("profile_id") or "").strip()
    title = str(task.get("photo_title") or "").strip()
    caption = str(task.get("caption") or "").strip()
    product_id = str(task.get("product_id") or "").strip()
    short_name = str(task.get("product_short_name") or "").strip()
    attach = bool(task.get("attach_product", False))
    if not profile_id or not title or not _TAGS.sub("", caption).strip():
        raise ValueError("图文任务缺少发布窗口、标题或正文")
    if attach and (not re.fullmatch(r"[0-9]+", product_id) or not 1 <= len(short_name) <= 30):
        raise ValueError("图文挂链接需要有效的商品 ID 和 1–30 字的商品简称")
    if task.get("visibility", "public") != "public":
        raise ValueError("当前图文队列只支持所有人可见")

    playwright = sync_playwright().start()
    try:
        browser = web.connect_bitbrowser_cdp(playwright, profile_id, str(task.get("execution_mode") or "visible"))
        if len(browser.contexts) != 1:
            raise RuntimeError("无法确认唯一的比特浏览器登录环境，未发布")
        context = browser.contexts[0]
        if any(_is_tiktok_path(tab.url, PHOTO_EDITOR_PATH) for tab in context.pages):
            raise RuntimeError("窗口已有打开的 TikTok 图文编辑页，请先人工处理；未弃用现有草稿")
        page = context.new_page()
        page.bring_to_front()
        _upload_photos(page, paths)
        title_input = page.get_by_placeholder("Add a catchy title", exact=True)
        title_input.fill(title, timeout=_CONTROL_TIMEOUT)
        caption_input = page.locator('[contenteditable="true"][role="combobox"]:visible')
        caption_input.wait_for(state="visible", timeout=_CONTROL_TIMEOUT)
        editing = web.visible_tiktok_caption_input(page)
        if editing is None or not editing.evaluate('el => el.matches(\'[contenteditable="true"][role="combobox"]\')'):
            raise RuntimeError("没有确认 TikTok 图文描述框，未发布")
        filled = web.fill_tiktok_caption(page, caption)
        if not filled or not filled["caption"]:
            raise RuntimeError("TikTok 图文正文未能安全填写，未发布")

        track = _add_sound(page)
        if attach:
            _attach_product(page, product_id, short_name)
        _ensure_settings(page, bool(task.get("ai_generated", True)))
        _verify_upload(page, len(paths))
        _verify_sound(page, track)
        if attach:
            _verify_product_link(page, short_name)
        else:
            _verify_no_product_link(page)
        if (
            not _is_tiktok_path(page.url, PHOTO_EDITOR_PATH)
            or title_input.input_value(timeout=_CONTROL_TIMEOUT) != title
            or not web.captions_match(web.caption_text(caption_input), filled["caption"])
            or not web.tiktok_hashtags_are_mentions(caption_input, _TAGS.findall(filled["caption"]))
        ):
            raise RuntimeError("TikTok 图文标题、正文或标签未通过最终校验，未发布")
        _post_once(page)
        # Leave the tab open so TikTok can finish sending the post after the click.
        return {"published": True, "url": "", "skipped_hashtags": filled["skipped_hashtags"]}
    finally:
        with suppress(Exception):
            playwright.stop()
