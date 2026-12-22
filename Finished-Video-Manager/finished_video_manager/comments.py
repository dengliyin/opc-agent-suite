"""Read TikTok Studio's own comments feed in a temporary BitBrowser tab."""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit


STUDIO = "https://www.tiktok.com/tiktokstudio/comment"
USER = "/tiktokstudio/api/web/user"
FEED = "/tiktokstudio/api/web/commentsV2"


def parse_page(data):
    rows = data.get("comments")
    more = data.get("hasMore")
    if data.get("statusCode") or not isinstance(rows, list) or not isinstance(more, bool):
        raise ValueError("未识别到评论列表，请检查 Studio 登录状态或页面提示")
    comments = {}
    for row in rows:
        cid = str(row.get("commentId") or "")
        if not cid or not row.get("createTime"):
            raise ValueError("评论缺少编号或时间，未覆盖历史记录")
        user = row.get("user") or {}
        comments[cid] = (
            user.get("uniqueId") or user.get("nickname") or "",
            row.get("text") or "", (row.get("item") or {}).get("desc") or "",
            int(row["createTime"]), int(row.get("replyCount") or 0),
        )
    return comments, more


# Studio scrolls the comments in a separate pane on desktop.
SCROLL = """() => {
  const panes = [...document.querySelectorAll('main, section, div')].filter(el =>
    el.clientHeight > 150 && el.scrollHeight > el.clientHeight &&
    ['scroll','auto'].includes(getComputedStyle(el).overflowY));
  const pane = panes.sort((a,b) => b.clientWidth - a.clientWidth)[0] || document.scrollingElement;
  pane.scrollTop = pane.scrollHeight;
}"""


UNREPLIED = re.compile(
    r"^(Not replied|Belum dibalas|Belum dijawab|Belum membalas|未回复|未回覆|Hindi pa nasasagot|Hindi nasagot)$", re.I)


def read_studio(page, *, unreplied=False):
    responses = []

    def receive(response):
        url = urlsplit(response.url)
        if url.hostname == "www.tiktok.com" and url.path in (USER, FEED):
            responses.append((url.path, response))

    page.on("response", receive)
    page.goto(STUDIO, wait_until="domcontentloaded", timeout=35000)
    owner = handle = ""
    comments = {}
    more = None
    deadline = time.monotonic() + 35
    stop = time.monotonic() + 120
    while True:
        while responses:
            path, response = responses.pop(0)
            data = response.json()
            if path == USER:
                uid = str(data.get("userId") or "")
                if not uid or uid == "0" or (owner and owner != uid):
                    raise ValueError("无法确认登录账号，请检查该窗口的 TikTok Studio")
                owner = uid
                info = data.get("userBaseInfo", {}).get("UserProfile", {}).get("UserBase", {})
                handle = info.get("UniqId") or handle
            else:
                rows, more = parse_page(data)
                comments.update(rows)
                deadline = time.monotonic() + 15
        if unreplied and owner and handle and more is not None:
            control = page.locator('[data-tt="components_FilterButton_TUXText"]').first
            unreplied = False
            if not UNREPLIED.fullmatch(control.inner_text().strip()):
                control.click()
                option = page.locator('[data-tt="components_Select_TUXText"]').filter(has_text=UNREPLIED)
                option.wait_for(state="visible", timeout=5000)
                # Only accept rows returned after changing the filter.
                comments.clear()
                responses.clear()
                more = None
                option.click()
                page.locator('[data-tt="components_FilterButton_TUXText"]').filter(
                    has_text=UNREPLIED).wait_for(state="visible", timeout=5000)
                deadline = time.monotonic() + 20
                continue
        if owner and handle and more is False:
            return owner, handle, comments, True
        if time.monotonic() >= min(deadline, stop):
            if owner and handle and comments and more:
                return owner, handle, comments, False
            raise ValueError("未读到登录账号或评论，请在该窗口检查登录、验证提示及网络")
        if more:
            page.evaluate(SCROLL)
        page.wait_for_timeout(350)


def collect(browser):
    if len(browser.contexts) != 1:
        raise ValueError("无法确定该窗口的浏览器会话")
    page = browser.contexts[0].new_page()
    try:
        return read_studio(page)
    finally:
        page.close()


def database(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE IF NOT EXISTS accounts (
            owner TEXT PRIMARY KEY, handle TEXT, profile_id TEXT, seq INTEGER,
            name TEXT, synced_at INTEGER, complete INTEGER
        );
        CREATE TABLE IF NOT EXISTS comments (
            owner TEXT, cid TEXT, author TEXT, body TEXT, caption TEXT,
            created_at INTEGER, replies INTEGER, PRIMARY KEY (owner, cid)
        );
        CREATE TABLE IF NOT EXISTS comment_actions (
            owner TEXT, cid TEXT, action TEXT, reply TEXT, state TEXT,
            detail TEXT, updated_at INTEGER, PRIMARY KEY (owner, cid)
        );
        CREATE TABLE IF NOT EXISTS comment_batches (
            id INTEGER PRIMARY KEY, updated_at INTEGER NOT NULL, status TEXT NOT NULL
        );
    """)
    return db


def save(path, profile, owner, handle, comments, complete):
    with closing(database(path)) as db, db:
        db.execute("INSERT OR REPLACE INTO accounts VALUES (?,?,?,?,?,?,?)",
                   (owner, handle, profile["id"], profile.get("seq"), profile["name"],
                    int(time.time()), complete))
        before = db.execute("SELECT count(*) FROM comments WHERE owner=?", (owner,)).fetchone()[0]
        db.executemany("INSERT OR REPLACE INTO comments VALUES (?,?,?,?,?,?,?)",
                       ((owner, cid, *row) for cid, row in comments.items()))
        total = db.execute("SELECT count(*) FROM comments WHERE owner=?", (owner,)).fetchone()[0]
    return {"handle": handle, "received": len(comments), "added": total - before, "complete": complete}


def review_key(row):
    fields = [row[k] for k in ("owner", "cid", "author", "created_at", "body", "caption", "replies")]
    return hashlib.sha256(json.dumps(fields).encode()).hexdigest()


def history(path):
    with closing(database(path)) as db:
        accounts = db.execute("SELECT * FROM accounts ORDER BY synced_at DESC").fetchall()
        rows = db.execute("SELECT * FROM comments ORDER BY created_at DESC, cid DESC").fetchall()
        actions = {(r["owner"], r["cid"]): dict(r) for r in db.execute("SELECT * FROM comment_actions")}
    result = {"accounts": [dict(a) for a in accounts], "comments": [dict(r) for r in rows]}
    for row in result["comments"]:
        row["execution"] = actions.get((row["owner"], row["cid"]))
    reviews = path.with_name("comment_suggestions.json")
    if reviews.exists():
        try:
            suggestions = json.loads(reviews.read_text(encoding="utf-8"))
            for row in result["comments"]:
                row["suggestion"] = suggestions.get(review_key(row))
        except (OSError, ValueError, AttributeError):
            result["review_error"] = "本地建议文件读取失败，原评论仍可查看"
    return result
