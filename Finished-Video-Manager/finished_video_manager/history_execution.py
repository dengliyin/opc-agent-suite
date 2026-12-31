"""Locate an approved historical comment on its original video in BitBrowser."""
from __future__ import annotations

import re
from urllib.parse import parse_qs, urlsplit

from . import history_collection

HOST = "https://www.tiktok.com"


def validate(item):
    source = item["history"]
    if not source or any(source.get(k) for k in ("private", "missing", "media", "replied")):
        raise ValueError("历史评论需人工复核或已由本人回复")
    vid = source["vid"]
    if (not re.fullmatch(r"[0-9]+", vid) or not re.fullmatch(r"[0-9]+", item["cid"])
            or source["cid"] != item["cid"]
            or not all(re.fullmatch(r"[\w.-]+", item[k]) for k in ("handle", "author"))
            or item["author"] == item["handle"]
            or source["url"] not in (f"{HOST}/@{item['handle']}/{kind}/{vid}" for kind in ("video", "photo"))):
        raise ValueError("原视频、账号或评论编号无法核实")


def check_page(page, item):
    if page.url.split("?")[0] != item["history"]["url"]:
        raise ValueError("当前页面与采集的原视频不符")


def verify_thread(item, rows):
    cid = item["cid"]
    target = rows.get(cid)
    thread = [r for r in rows.values() if r["parent"] == cid]
    if (not target or target["parent"] != "0" or target["author"] != item["author"]
            or target["text"] != item["body"] or target["created"] != item["created_at"]
            or target["own"] or target["media"] or target["n"] != item["replies"]
            or len(thread) != item["replies"]):
        raise ValueError("原评论已变化、已有新回复或跟帖不完整")
    if target.get("replied") or any(r["own"] for r in thread):
        raise ValueError("本人已回复该评论")
    if sum(r["parent"] == "0" and r["author"] == item["author"]
           and r["text"].strip() == item["body"].strip() for r in rows.values()) != 1:
        raise ValueError("同一用户有多条相同留言，无法准确定位")


def locate(page, item):
    validate(item)
    if not item["body"].strip():
        raise ValueError("原评论无可核对的文字")
    history_collection.verify(page, item)
    vid = item["history"]["vid"]
    responses = []

    def receive(response):
        url = urlsplit(response.url)
        if url.hostname == "www.tiktok.com" and url.path in (history_collection.TOP, history_collection.REPLIES):
            responses.append(response)

    page.on("response", receive)
    video = history_collection.open_video(page, item, vid)
    check_page(page, item)
    out = dict(rows={}, complete=False, total=0)
    if history_collection._read(page, item, video, responses, out) != "done" or not out["complete"]:
        raise ValueError("未能完整核对原视频评论，未提交")
    return locate_cell(page, item, out["rows"])


def locate_cell(page, item, rows):
    verify_thread(item, rows)
    author = item["author"]
    link = page.locator(f'[data-e2e="comment-username-1"] a:is([href="/@{author}"],[href="{HOST}/@{author}"]):visible')
    text = page.locator('[data-e2e="comment-level-1"]:visible').filter(
        has_text=re.compile(r"^\s*" + re.escape(item["body"].strip()) + r"\s*$"))
    cell = page.locator('[data-tt-cv="comment-item"]').filter(has=link).filter(has=text)
    # TikTok virtualizes long threads, so reading the last page can unload the target.
    if not cell.count() and page.evaluate(history_collection.SCROLL, True):
        for _ in range(100):
            page.wait_for_timeout(220)
            if cell.count() or not page.evaluate(history_collection.SCROLL, False):
                break
    cell.first.wait_for(state="visible")
    if cell.count() != 1 or cell.locator('[data-e2e="comment-level-1"]').count() != 1:
        raise ValueError("页面上无法唯一核对原评论")
    check_page(page, item)
    return cell


def matches_request(request, item):
    url = urlsplit(request.url)
    if url.hostname != "www.tiktok.com" or url.scheme != "https" or request.method != "POST":
        return False
    fields = parse_qs(url.query + "&" + (request.post_data or ""), keep_blank_values=True)
    vid, cid = item["history"]["vid"], item["cid"]
    if item["action"] == "delete":
        return (url.path == "/api/comment/delete/" and fields.get("cid") == [cid]
                and fields.get("aweme_id", [vid]) == [vid])
    return (url.path == "/api/comment/publish/" and fields.get("aweme_id") == [vid]
            and fields.get("reply_id") == [cid] and fields.get("text") == [item["reply"]]
            and fields.get("reply_to_reply_id", ["0"]) in (["0"], [cid]))


def execute(page, item, delete_label, mark_submitting):
    cell = locate(page, item)
    dialog = page.locator('[role="dialog"]:visible, [role="alertdialog"]:visible')
    if dialog.count():
        raise ValueError("原视频页面有其他弹窗")
    if item["action"] == "reply":
        cell.locator('[data-e2e="comment-reply-1"]').click()
        field = page.locator('[data-e2e="comment-input"] [contenteditable="true"]:visible')
        field.click()
        page.keyboard.insert_text(item["reply"])
        button = page.locator('[data-e2e="comment-post"]:visible')
        if field.inner_text() != item["reply"] or not button.is_enabled():
            raise ValueError("回复框里的文字不一致或发送按钮不可用")
    else:
        if page.get_by_text(delete_label).filter(visible=True).count():
            raise ValueError("已有其他删除操作，无法确认目标")
        cell.hover()
        more = cell.locator('[data-e2e="comment-more"], [data-key-interaction="comment_more"], '
                            '[aria-haspopup="menu"], [aria-haspopup="dialog"]:has(svg)')
        more.hover()
        if more.get_attribute("aria-expanded") != "true" and not dialog.count():
            more.click()
        dialog.wait_for(state="visible")
        if more.get_attribute("aria-expanded") != "true":
            raise ValueError("无法确认当前评论的操作菜单")
        button = dialog.get_by_text(delete_label)
    button.wait_for(state="visible")
    check_page(page, item)
    if dialog.count() != (1 if item["action"] == "delete" else 0):
        raise ValueError("原视频页面有其他弹窗")

    # Only allow one native UI submission to the approved parent. In particular,
    # do not let a reply become a top-level comment if the editor loses focus.
    sent = []

    def guard(route):
        if urlsplit(route.request.url).path in (history_collection.TOP, history_collection.REPLIES):
            route.fallback()
            return
        if sent or not matches_request(route.request, item):
            route.abort()
            return
        sent.append(route.request)
        route.fallback()

    page.route(re.compile(r"/api/comment/"), guard)
    mark_submitting()
    with page.expect_response(lambda r: r.request in sent, timeout=12000) as receipt:
        button.click()
        if item["action"] == "delete":
            dialog.get_by_role("button", name=delete_label).click()
    response = receipt.value
    data = response.json()
    if not response.ok or data.get("status_code") != 0:
        return False
    if item["action"] == "delete":
        cell.wait_for(state="detached")
        return True
    comment = data.get("comment") or {}
    return (bool(comment.get("cid")) and str(comment["cid"]) != item["cid"]
            and str(comment.get("reply_id")) == item["cid"] and comment.get("text") == item["reply"]
            and str(comment.get("aweme_id")) == item["history"]["vid"]
            and str((comment.get("user") or {}).get("uid")) == item["owner"])
