"""One-use previews and a durable per-comment submission record."""
from __future__ import annotations

import json
import re
import secrets
import threading
import time
from contextlib import closing
from itertools import groupby
from urllib.parse import unquote_plus, urlsplit

from . import comment_drafts, comments, history_execution


def build_plan(path, keys, revisions=None):
    if (not keys or not isinstance(keys, list) or not all(isinstance(k, str) for k in keys)
            or len(set(keys)) != len(keys)):
        raise ValueError("请重新选择待执行的评论")
    if revisions is not None and (not isinstance(revisions, list) or len(revisions) != len(keys)):
        raise ValueError("请重新勾选评论")
    expected = dict(zip(keys, revisions)) if revisions is not None else {}
    data = comments.history(path)
    accounts = {a["owner"]: a for a in data["accounts"]}
    wanted = set(keys)
    items = []
    for row in data["comments"]:
        key = row["owner"] + ":" + row["cid"]
        if key not in wanted:
            continue
        if key in expected and expected[key] != row["revision"]:
            raise ValueError("评论或草稿已变化，请刷新后重新勾选")
        previous = row["execution"]
        if previous and previous["state"] != "skipped":
            raise ValueError("包含已提交的评论，请刷新后重新预览")
        s = row.get("suggestion") or {}
        if s.get("regenerating"):
            raise ValueError("正在生成建议，请完成后重新勾选")
        action, reply = s.get("action"), s.get("reply", "")
        if action not in ("reply", "delete") or (action == "reply") != bool(reply.strip()):
            raise ValueError("建议不完整，请重新生成")
        if len(reply.encode("utf-16-le")) > 300:
            raise ValueError("回复超过 Studio 的 150 字符限制，请先精简文案")
        a = accounts[row["owner"]]
        item = {**row, "seq": a["seq"], "handle": a["handle"], "name": a["name"],
                "profile_id": a["profile_id"], "action": action, "reply": reply}
        if item.get("history") is not None:
            history_execution.validate(item)
        items.append(item)
    if len(items) != len(keys):
        raise ValueError("部分评论已变化，请重新预览")
    return sorted(items, key=lambda x: (x["seq"], x["owner"]))


def record(path, item, state, detail):
    with closing(comments.database(path)) as db, db:
        result = db.execute("""INSERT INTO comment_actions VALUES (?,?,?,?,?,?,?)
            ON CONFLICT(owner,cid) DO UPDATE SET action=excluded.action, reply=excluded.reply,
            state=excluded.state, detail=excluded.detail, updated_at=excluded.updated_at
            WHERE comment_actions.state='skipped' OR
                (comment_actions.state='uncertain' AND excluded.state='done'
                 AND comment_actions.action=excluded.action AND comment_actions.reply=excluded.reply)""",
                   (item["owner"], item["cid"], item["action"], item["reply"], state, detail, int(time.time())))
        if state == "uncertain" and not result.rowcount:
            raise ValueError("该评论已进入过提交步骤")


def locate_cell(page, item, feed):
    owner, handle, rows, complete = feed
    if owner != item["owner"] or handle != item["handle"]:
        raise ValueError("当前登录账号与采集账号不符")
    if not complete:
        raise ValueError("评论列表未加载完整")
    saved = tuple(item[k] for k in ("author", "body", "caption", "created_at", "replies"))
    if rows.get(item["cid"]) != saved:
        raise ValueError("原评论已变化、已有新回复或不在列表中")
    if item["replies"]:
        raise ValueError("已有回复，请人工核对上下文")
    if sum(v[:2] == saved[:2] for v in rows.values()) != 1:
        raise ValueError("同一用户有多条相同留言，无法准确定位")
    author = item["author"]
    if not re.fullmatch(r"[\w.-]+", author):
        raise ValueError("无法核对留言人")
    link = page.locator(f'a[data-tt="components_MessageCell_a"][href="/@{author}"]')
    body = page.locator('[data-tt="components_MessageCell_FlexRow_3"] '
                        '[data-tt="components_MessageCell_TruncateText"]').filter(
        has_text=re.compile(r"^\s*" + re.escape(item["body"].strip()) + r"\s*$"))
    cell = page.locator('[data-tt="components_CommentCell_FlexColumn"]').filter(has=link).filter(has=body)
    cell.first.wait_for(state="visible", timeout=6500)
    if cell.count() != 1 or cell.locator('[data-tt="components_MessageCell_FlexRow_3"]').count() != 1:
        raise ValueError("页面上无法唯一核对评论原文")
    return cell


LABELS = {
    "reply": re.compile(r"^(Reply|Jawab|Balas|回复|回覆|ตอบกลับ|Trả lời|Tumugon|Sumagot)$", re.I),
    "delete": re.compile(r"^(Delete|Hapus|Padam|删除|刪除|ลบ|Xóa|Tanggalin|I-delete)$", re.I),
}


def submit(page, item, cell, mark_submitting):
    action = item["action"]
    button = cell.locator('[data-tt="components_MessageCell_Container"]').get_by_text(LABELS[action])
    button.wait_for(state="visible")
    if action == "reply":
        button.click()
        editor = cell.locator('[data-tt="components_CommentInputEditor_FlexRow"]')
        field = editor.locator("textarea#comment-input")
        field.fill(item["reply"])
        button = editor.locator('button[data-tt="components_CommentInputEditor_TUXButton"]')
        button.wait_for(state="visible")
        if field.input_value() != item["reply"] or not button.is_enabled():
            raise ValueError("回复框里的文字不一致或发送按钮不可用")
    dialog = page.locator('[role="dialog"]:visible, [role="alertdialog"]:visible')
    if page.url.split("?")[0] != comments.STUDIO or dialog.count():
        raise ValueError("Studio 页面已跳转或有其他弹窗")
    receipts = []

    def observe(response):
        url = urlsplit(response.url)
        request = response.request
        if url.hostname != "www.tiktok.com" or "comment" not in url.path.lower() or request.method != "POST":
            return
        sent = unquote_plus(url.query + "&" + (request.post_data or ""))
        if re.search(r"(?<!\d)" + re.escape(item["cid"]) + r"(?!\d)", sent):
            receipts.append((response, sent))

    page.on("response", observe)
    mark_submitting()
    button.click()
    if action == "delete":
        for _ in range(30):
            if receipts:
                break
            if dialog.count() == 1:
                confirm = dialog.get_by_role("button", name=LABELS["delete"])
                if confirm.count() != 1:
                    break
                confirm.click()
                break
            page.wait_for_timeout(150)
    for _ in range(50):
        if receipts:
            break
        page.wait_for_timeout(200)
    if len(receipts) != 1 or not receipts[0][0].ok:
        return False
    response, sent = receipts[0]
    data = response.json()
    code = data.get("statusCode", data.get("status_code", data.get("code")))
    if code is not None and str(code) != "0" or data.get("success") is False:
        return False
    if action == "delete":
        cell.wait_for(state="detached", timeout=5000)
        return code is not None or data.get("success") is True
    # Verify the actual reply under its parent, or the matching Studio receipt.
    result = data.get("data") or data
    comment = data.get("comment") or result.get("comment") or {}
    if comment.get("text") == item["reply"] and (comment.get("commentId") or comment.get("cid")):
        return True
    reply_id = result.get("commentId") or result.get("replyId")
    if str(code) == "0" and reply_id and str(reply_id) != item["cid"] and item["reply"] in sent:
        return True
    reply = cell.get_by_text(item["reply"], exact=True)
    for _ in range(16):
        if reply.count() and not field.is_visible() and cell.locator(
            f'a[href="/@{item["handle"]}"]').count():
            return True
        page.wait_for_timeout(250)
    return False


def process(path, browser, item, *, unreplied=False):
    submitted = False

    def mark_submitting():
        nonlocal submitted
        record(path, item, "uncertain", "已进入提交步骤，回执未确认，请勿重复操作")
        submitted = True

    if len(browser.contexts) != 1:
        raise ValueError("无法确定该窗口的浏览器会话")
    page = browser.contexts[0].new_page()
    historical = item.get("history") is not None
    try:
        page.set_default_timeout(6500)
        if historical:
            success = history_execution.execute(page, item, LABELS["delete"], mark_submitting)
        else:
            cell = locate_cell(page, item, comments.read_studio(page, unreplied=unreplied))
            success = submit(page, item, cell, mark_submitting)
        if success:
            record(path, item, "done", "已回复" if item["action"] == "reply" else "已删除")
    except Exception as exc:
        if historical and isinstance(exc, RuntimeError):
            # Stop this window if TikTok asks for verification or limits access.
            raise ValueError(str(exc)) from exc
        if not submitted:
            message = "无法核对原视频或定位评论，未提交" if historical else "无法读取 Studio 或定位控件，未提交"
            record(path, item, "skipped", str(exc) if isinstance(exc, ValueError) else message)
    finally:
        comments.close_collection_page(page)


class Batch:
    def __init__(self):
        self.lock = threading.Lock()
        self.preview = None
        self.status = {"running": False}

    def save_log(self, path):
        with closing(comments.database(path)) as db, db:
            counts = dict(db.execute("SELECT state, count(*) FROM comment_actions GROUP BY state"))
            snapshot = json.dumps({**self.status, "counts": counts}, ensure_ascii=False)
            row = db.execute("""INSERT INTO comment_batches (id, updated_at, status) VALUES (?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET updated_at=excluded.updated_at, status=excluded.status""",
                             (self.status.get("id"), int(time.time()), snapshot))
            if "id" not in self.status:
                self.status["id"] = row.lastrowid

    def logs(self, path):
        with closing(comments.database(path)) as db:
            batches = []
            for row in db.execute("SELECT * FROM comment_batches ORDER BY id DESC"):
                entry = json.loads(row["status"])
                if entry["running"] and row["id"] != self.status.get("id"):
                    entry.update(running=False, interrupted=True)
                batches.append({**entry, "id": row["id"], "updated_at": row["updated_at"]})
            return {"batches": batches}

    def change(self, path, operation, payload):
        with self.lock:
            if self.status["running"]:
                raise ValueError("正在执行上一批评论")
            return comment_drafts.change(path, operation, payload)

    def prepare(self, path, keys, revisions=None):
        with self.lock:
            if self.status["running"]:
                raise ValueError("正在执行上一批评论")
            items = build_plan(path, keys, revisions)
            token = secrets.token_urlsafe(32)
            self.preview = (token, time.monotonic() + 600, keys, items)
            return {"token": token, "items": items}

    def start(self, path, payload, comment_lock, window):
        with self.lock:
            if not self.preview or payload.get("confirmed") is not True or payload.get("token") != self.preview[0]:
                raise ValueError("请先预览并确认本批评论，不能重复提交")
            _, expires, keys, items = self.preview
            self.preview = None
            if time.monotonic() > expires or build_plan(path, keys) != items:
                raise ValueError("清单已变化或过期，请重新预览")
            if not comment_lock.acquire(blocking=False):
                raise ValueError("评论窗口正在使用，请稍后重试")
            self.status = {"running": True, "total": len(items), "processed": 0, "windows": []}
            try:
                self.save_log(path)
                threading.Thread(target=self.run, args=(path, items, comment_lock, window), daemon=True).start()
            except Exception:
                self.status = {"running": False}
                comment_lock.release()
                raise
            return {"started": True}

    def run(self, path, items, comment_lock, window):
        try:
            for _, group in groupby(items, key=lambda x: x["profile_id"]):
                batch = list(group)
                first = batch[0]
                finished = 0
                self.status.update(seq=first["seq"])
                self.save_log(path)
                try:
                    with window(first) as browser:
                        multiple_replies = sum(x["action"] == "reply" for x in batch) > 1
                        for item in batch:
                            process(path, browser, item, unreplied=multiple_replies and item["action"] == "reply")
                            finished += 1
                            self.status["processed"] += 1
                            self.save_log(path)
                    result = "窗口已关闭"
                except Exception as exc:
                    result = str(exc) if isinstance(exc, ValueError) else "窗口连接或关闭异常，请核对"
                    for item in batch[finished:]:
                        record(path, item, "skipped", result)
                        self.status["processed"] += 1
                self.status["windows"].append(f'#{first["seq"]} {result}')
        finally:
            self.status["running"] = False
            try:
                self.save_log(path)
            finally:
                comment_lock.release()
