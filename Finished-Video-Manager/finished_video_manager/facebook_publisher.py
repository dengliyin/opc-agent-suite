"""Facebook Reels, using the signed-in session in the selected BitBrowser window."""
from __future__ import annotations

import re
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .web import bitbrowser_video_path, connect_bitbrowser_cdp


_HOME = "https://www.facebook.com/"
_REEL = re.compile(r"^(?:(?:Create|建立|创建|新增)\s*(?:a\s+)?)?(?:Reels?|連續短片|短片)$", re.I)
_NEXT = re.compile(r"^(?:Next|下一步|繼續|继续|Selanjutnya|Berikutnya|Seterusnya|Susunod)$", re.I)
_POST = re.compile(r"^(?:Post|Publish|Share reel|Post reel|發佈|發布|发布|分享 Reel|發佈 Reel|发布 Reel|Posting|Siarkan|I-post)$", re.I)
_PUBLIC = re.compile(r"^(?:貼文分享對象\s+所有人|(?:(?:Audience|分享對象|受众|分享对象)[:：]\s*)?(?:Public|公開|公开|Publik|Awam|Pampubliko))$", re.I)
_CAPTION = re.compile(
    r"describe|description|caption|write something|say something|on your mind|說明|说明|描述|簡介|简介|"
    r"介紹你的\s*Reel|寫些什麼|写点什么|在想些什麼|在想些什么|在想什么|keterangan|deskripsi|ilarawan", re.I
)


@contextmanager
def _profile(profile_id: str, mode: str):
    from playwright.sync_api import sync_playwright

    with sync_playwright() as playwright:
        browser = connect_bitbrowser_cdp(playwright, profile_id, mode)
        yield browser.contexts[0]  # Detach only; never close a user's profile.


def _check_origin(page: Any) -> None:
    url = urlsplit(page.url)
    if url.scheme != "https" or url.hostname not in ("www.facebook.com", "facebook.com"):
        raise RuntimeError("窗口未处于 Facebook，请确认登录状态")


def _reel_region(page: Any) -> Any:
    return page.get_by_role("main").get_by_role("region").filter(
        has=page.get_by_role("button", name=_REEL)
    )


def _open_home(context: Any) -> Any:
    page = context.new_page()
    try:
        page.goto(_HOME, wait_until="domcontentloaded", timeout=60000)
        return page
    except Exception:
        page.close()
        raise


def _choose_reel(page: Any) -> Any:
    _check_origin(page)
    with page.expect_file_chooser(timeout=15000) as event:
        _reel_region(page).get_by_role("button", name=_REEL).click(timeout=10000)
    chooser = event.value
    accept = (chooser.element.get_attribute("accept") or "").lower()
    if chooser.is_multiple() or "video" not in accept or "image" in accept:
        raise RuntimeError("Facebook 未打开 Reel 单视频选择器，未上传")
    return chooser


def _upload(page: Any, path: Path) -> None:
    chooser = _choose_reel(page)
    if path.stat().st_size < 50 * 1024 * 1024:
        chooser.set_files(str(path), timeout=60000)
        return
    # Large files must use the browser host's path rather than the container's /vault.
    selector = 'body > input[type="file"][accept^="video/"]:not([multiple])'
    if not chooser.element.evaluate(
        "(el, sel) => document.querySelectorAll(sel).length === 1 && document.querySelector(sel) === el", selector
    ):
        raise RuntimeError("不能唯一确认 Facebook Reel 大文件选择器，未上传")
    session = page.context.new_cdp_session(page)
    try:
        root = session.send("DOM.getDocument", {"depth": 0})["root"]
        node = session.send("DOM.querySelector", {"nodeId": root["nodeId"], "selector": selector})
        session.send("DOM.setFileInputFiles", {"nodeId": node["nodeId"], "files": [bitbrowser_video_path(path)]})
    finally:
        session.detach()


_EDITOR_TITLE = re.compile(
    r"^(?:(?:Create|Edit|New|建立|編輯|创建|编辑|新增|Buat|Gumawa ng)\s*(?:a\s+)?(?:Reels?|連續短片|短片)"
    r"|Reel\s*(?:details|settings|詳細資料|詳情|详情|設定|设置))(?:\s*·.*)?$", re.I
)
_UPLOAD_ERROR = re.compile(r"^(?:Upload failed|Couldn.t upload|上傳失敗|上传失败|無法上傳|无法上传)", re.I)
_CROSS_POST = re.compile(r"Instagram|Threads|story|限時動態|快拍", re.I)


def _editor(page: Any) -> Any:
    _check_origin(page)
    dialogs = page.get_by_role("dialog").filter(has=page.get_by_text(_EDITOR_TITLE)).filter(visible=True)
    if dialogs.count() == 1:
        return dialogs
    if re.match(r"^/reels?/create(?:/|$)", urlsplit(page.url).path) and not dialogs.count():
        return page.get_by_role("main")
    return None


def _caption_box(editor: Any) -> Any:
    return editor.get_by_role("textbox", name=_CAPTION).or_(
        editor.get_by_placeholder(_CAPTION)
    ).filter(visible=True)


def _check_caption(box: Any, caption: str) -> None:
    actual = box.evaluate("el => el.value ?? el.innerText", timeout=3000)
    if " ".join(actual.split()) != " ".join(caption.split()):
        raise RuntimeError("Facebook Reel 文案或标签与队列不一致，未提交")


def _fill_caption(box: Any, caption: str) -> None:
    box.fill(caption, timeout=10000)
    box.blur()
    _check_caption(box, caption)


def _prepare_editor(page: Any, caption: str) -> Any:
    """Advance only within a Reel composer; never use Enter or generic primary clicks."""
    deadline = time.monotonic() + 60
    steps = 0
    previous = None
    caption_step = None
    upload_deadline = time.monotonic() + 900
    while time.monotonic() < deadline:
        editor = _editor(page)
        if editor is not None:
            if editor.get_by_text(_UPLOAD_ERROR).filter(visible=True).count():
                raise RuntimeError("Facebook Reel 视频上传失败，未提交")
            post = editor.get_by_role("button", name=_POST).filter(visible=True)
            box = _caption_box(editor)
            if box.count() == 1 and caption_step is None:
                _fill_caption(box, caption)
                caption_step = steps
            advance = editor.get_by_role("button", name=_NEXT).filter(visible=True)
            action = post if post.count() else advance
            if action.count() == 1 and not action.is_enabled():
                if time.monotonic() >= upload_deadline:
                    raise RuntimeError("Facebook Reel 上传或处理超过 15 分钟，未提交")
                deadline = upload_deadline
            elif post.count() == 1 and caption_step is not None:
                # On desktop the text box lives on Edit, not necessarily on Settings.
                if box.count() or steps > caption_step:
                    post.click(trial=True, timeout=5000)
                    return editor
            elif steps < 3 and not post.count() and advance.count() == 1:
                if caption_step is None and editor.get_by_role("textbox").filter(visible=True).count():
                    raise RuntimeError("未能确认当前编辑步骤的文案输入框，未进入下一步")
                # The same Next button can survive a re-render; avoid double clicking.
                stage = (page.url, editor.inner_text(timeout=3000)[:500])
                if stage != previous:
                    previous = stage
                    if box.count():
                        _check_caption(box, caption)
                    advance.click(timeout=10000)
                    steps += 1
                    deadline = time.monotonic() + 60
        page.wait_for_timeout(300)
    raise RuntimeError("未识别 Facebook Reel 编辑步骤或发布控件，请检查上传页面；未提交")


def _verify_ready(page: Any, editor: Any, caption: str) -> Any:
    _check_origin(page)
    if _editor(page) is None:
        raise RuntimeError("Facebook 已离开 Reel 编辑页，未提交")
    box = _caption_box(editor)
    if box.count():
        _check_caption(box, caption)
    audience = editor.get_by_role("button", name=_PUBLIC).or_(
        editor.get_by_role("radio", name=_PUBLIC, checked=True)
    ).or_(editor.get_by_role("img", name=_PUBLIC))
    if not audience.filter(visible=True).count():
        raise RuntimeError("未确认 Facebook Reel 为公开可见，未提交")
    for role in ("switch", "checkbox"):
        if editor.get_by_role(role, name=_CROSS_POST, checked=True).count():
            raise RuntimeError("检测到同步分享到其他位置，请先取消同步分享；未提交")
    if editor.get_by_role("button", name=re.compile(r"^分享到限時動態(?!\s+已關閉$)")).filter(visible=True).count():
        raise RuntimeError("未确认已关闭限时动态同步分享，未提交")
    post = editor.get_by_role("button", name=_POST).filter(visible=True)
    if post.count() != 1 or not post.is_enabled():
        raise RuntimeError("未找到唯一可用的 Facebook Reel 发布按钮，未提交")
    return post


def _submit_once(post: Any) -> dict[str, Any]:
    try:
        post.click(timeout=10000, no_wait_after=True)
    except Exception as exc:
        raise RuntimeError("Facebook Reel 发布后没有返回成功状态：无法确定发布按钮是否已点击，勿重复提交") from exc
    return {"published": True, "url": ""}


def publish_facebook_reel(task: dict[str, Any], video_path: Path, *, submit: bool = False) -> dict[str, Any]:
    if task.get("platform") != "facebook" or task.get("content_type", "video") != "video":
        raise ValueError("仅支持 Facebook Reel 视频任务")
    caption = str(task.get("caption") or "").strip()
    if not caption or task.get("visibility") != "public" or task.get("attach_product"):
        raise ValueError("Facebook Reel 需要公开可见、有效文案且不挂载 TikTok 商品")
    profile_id = str(task.get("profile_id") or "").strip()
    if not profile_id:
        raise ValueError("Facebook Reel 需要选择比特浏览器窗口")
    with _profile(profile_id, task.get("execution_mode", "visible")) as context:
        page = _open_home(context)
        _upload(page, video_path)
        editor = _prepare_editor(page, caption)
        post = _verify_ready(page, editor, caption)
        if not submit:
            return {"published": False, "ready": True, "profile_id": profile_id}
        # Facebook may still be sending the post after the click; leave its tab open.
        return _submit_once(post)
