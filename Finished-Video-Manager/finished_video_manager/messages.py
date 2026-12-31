"""Private inbox storage and confirmed batches, sharing the Studio SQLite file."""
from __future__ import annotations

from collections import Counter
from contextlib import ExitStack, closing, contextmanager
from itertools import groupby
import json
import os
import random
import secrets
import threading
import time

from . import comments, message_browser


APP_NOTICES = {
    "This message type isn't supported. Download TikTok app to view this message.",
    "Loại tin nhắn này không được hỗ trợ. Hãy tải về ứng dụng TikTok để xem tin nhắn này.",
    "Hindi sinusuportahan ang ganitong uri ng mensahe. I-download ang TikTok app para tingnan ang mensaheng ito.",
    "Jenis pesan ini tidak didukung. Unduh aplikasi TikTok untuk melihat pesan ini.",
}


def is_app_notice(message):
    # Unsupported also includes live shares and unknown media. Only match the full TikTok notice.
    if message["sender"] != "peer" or message["msg_type"] != "unsupported":
        return False
    text = " ".join(message["content_text"].split()).replace("’", "'")
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1].strip()
    return text in APP_NOTICES


IGNORED_MEDIA = {
    ("image", "[图片]"): "[图片]",
    ("shared_video", "Shared a video"): "[分享视频]",
    ("unsupported", "[分享直播]"): "[分享直播]",
}


def auto_ignore_label(message):
    if message["sender"] != "peer":
        return None
    if is_app_notice(message):
        return "网页版不支持此消息类型，请在 TikTok App 中查看。"
    return IGNORED_MEDIA.get((message["msg_type"], message["content_text"]))


@contextmanager
def database(path):
    with closing(comments.database(path)) as db, db:
        db.executescript("""
        PRAGMA foreign_keys=ON;
        CREATE TABLE IF NOT EXISTS dm_accounts(
          owner TEXT PRIMARY KEY, handle TEXT, profile_id TEXT, seq INTEGER, name TEXT,
          synced_at INTEGER DEFAULT 0, complete INTEGER DEFAULT 0, checkpoint INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS dm_threads(
          id INTEGER PRIMARY KEY, account_id TEXT REFERENCES dm_accounts(owner), account_name TEXT,
          peer_name TEXT, peer_handle TEXT, conv_id TEXT, last_msg_at INTEGER, last_msg_sender TEXT,
          last_msg_type TEXT, last_msg_preview TEXT, snapshot TEXT, status TEXT, intent TEXT DEFAULT '',
          suggested_action TEXT DEFAULT '', draft_reply TEXT DEFAULT '', draft_reply_zh TEXT DEFAULT '',
          replied_at INTEGER DEFAULT 0, last_error TEXT DEFAULT '', updated_at INTEGER,
          revision INTEGER DEFAULT 1, needs_sync INTEGER DEFAULT 0, UNIQUE(account_id,peer_handle));
        CREATE TABLE IF NOT EXISTS dm_messages(
          id INTEGER PRIMARY KEY, thread_id INTEGER REFERENCES dm_threads(id), sender TEXT, msg_type TEXT,
          content_text TEXT, content_zh TEXT DEFAULT '', media_ref TEXT, sent_at INTEGER, msg_hash TEXT,
          UNIQUE(thread_id,msg_hash));
        CREATE TABLE IF NOT EXISTS dm_batches(id INTEGER PRIMARY KEY, updated_at INTEGER, status TEXT);
        """)
        yield db


def now():
    return int(time.time())


def bind(path, profile, owner, handle):
    with database(path) as db:
        db.execute("""INSERT INTO dm_accounts(owner,handle,profile_id,seq,name,synced_at)
            VALUES(?,?,?,?,?,?) ON CONFLICT(owner) DO UPDATE SET handle=excluded.handle,
            profile_id=excluded.profile_id,seq=excluded.seq,name=excluded.name,complete=0,
            synced_at=excluded.synced_at""", (owner, handle, profile["id"], profile["seq"], profile["name"], now()))
        db.execute("""UPDATE dm_threads SET account_name=?,revision=revision+1
                      WHERE account_id=? AND account_name<>?""", (handle, owner, handle))
        return db.execute("SELECT checkpoint FROM dm_accounts WHERE owner=?", (owner,)).fetchone()[0]


def collected_threads(path, owner):
    """Only this account's confirmed snapshots can be skipped by an incremental scan."""
    with database(path) as db:
        return {r["conv_id"]: dict(r) for r in db.execute("""
            SELECT conv_id,last_msg_at,last_msg_type,last_msg_preview,needs_sync,
                   MAX(t.updated_at,a.checkpoint) AS checked_at
            FROM dm_threads t JOIN dm_accounts a ON a.owner=t.account_id
            WHERE t.account_id=?""", (owner,))}


def snapshot(rows):
    return json.dumps([m["msg_hash"] for m in rows])


def _store_messages(db, tid, rows):
    db.executemany("""INSERT OR IGNORE INTO dm_messages(thread_id,sender,msg_type,content_text,
        media_ref,sent_at,msg_hash) VALUES(?,?,?,?,?,?,?)""",
        [(tid, m["sender"], m["msg_type"], m["content_text"], m["media_ref"], m["sent_at"],
          m["msg_hash"]) for m in rows])


def save(path, owner, account, chat, *, incoming_only=False):
    """Count newly created threads, or changed incoming threads during a pre-close check."""
    rows = chat["messages"]
    last = rows[-1]
    outgoing = last["sender"] == "self"
    if incoming_only and outgoing:
        return False
    stamp = last["sent_at"]
    with database(path) as db:
        db.execute("BEGIN IMMEDIATE")
        old = db.execute("SELECT * FROM dm_threads WHERE account_id=? AND peer_handle=?",
                         (owner, chat["peer_handle"])).fetchone()
        prior = json.loads(old["snapshot"]) if old and old["conv_id"] == chat["conv_id"] else []
        ids = [m["msg_hash"] for m in rows]
        if incoming_only:
            if (old and not prior) or db.execute(
                    "SELECT 1 FROM dm_threads WHERE account_id=? AND conv_id=? AND peer_handle<>?",
                    (owner, chat["conv_id"], chat["peer_handle"])).fetchone():
                raise ValueError("复查时会话编号与已存账号不一致")
            # A refreshed tab may lag behind the just-confirmed receipt. Never
            # revert it or unlock an unconfirmed submission on a repeated snapshot.
            if old and (stamp < old["last_msg_at"] or db.execute(
                    "SELECT 1 FROM dm_messages WHERE thread_id=? AND msg_hash=?",
                    (old["id"], ids[-1])).fetchone()):
                return False
        # The inbox groups multiple bubbles under one timestamp.
        self_times = [m["sent_at"] for m in rows if m["sender"] == "self"]
        replied = max([old["replied_at"] if old else 0] + self_times)
        # Older bubbles may enter or leave the virtual view without a new customer message.
        if prior and prior[-1] == ids[-1]:
            changes = {}
            if old["peer_name"] != chat["peer_name"]:
                changes["peer_name"] = chat["peer_name"]
            if old["needs_sync"] == 2:
                changes.update(status="review", suggested_action="review", needs_sync=0,
                               last_error="上次提交结果未确认，请人工核对，勿重复发送")
            elif old["needs_sync"]:
                changes.update(status="pending", suggested_action="", needs_sync=0,
                               draft_reply="", draft_reply_zh="", last_error="")
            if prior != ids:
                _store_messages(db, old["id"], rows)
                changes.update(snapshot=snapshot(rows), replied_at=replied)
            if changes:
                update(db, old, **changes)
            return False

        status = "replied" if outgoing else "pending"
        error = ""
        if not outgoing:
            if old and (stamp < old["last_msg_at"] or ids[-1] in prior):
                status, error = "review", "最新消息可能已撤回，请人工核对"
            elif replied and (stamp < replied or stamp == replied and stamp not in self_times):
                status, error = "review", "无法确认消息晚于上次回复，请核对"
            if old and old["needs_sync"] == 2:
                if prior and prior[-1] in ids:
                    after = rows[ids.index(prior[-1]) + 1:]
                else:
                    after = [m for m in rows if m["sent_at"] > old["last_msg_at"]]
                if not any(m["sender"] == "self" for m in after):
                    status, error = "review", "上次提交结果未确认，请人工核对"
        label = auto_ignore_label(last) if status == "pending" else None
        if label:
            status = "ignored"
        tid = db.execute("""INSERT INTO dm_threads(account_id,account_name,peer_name,peer_handle,conv_id,
            last_msg_at,last_msg_sender,last_msg_type,last_msg_preview,snapshot,status,replied_at,
            last_error,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(account_id,peer_handle) DO UPDATE SET account_name=excluded.account_name,
            peer_name=excluded.peer_name,conv_id=excluded.conv_id,last_msg_at=excluded.last_msg_at,
            last_msg_sender=excluded.last_msg_sender,last_msg_type=excluded.last_msg_type,
            last_msg_preview=excluded.last_msg_preview,snapshot=excluded.snapshot,status=excluded.status,
            replied_at=excluded.replied_at,last_error=excluded.last_error,updated_at=excluded.updated_at,
            revision=revision+1,needs_sync=0,
            intent='',suggested_action='',draft_reply='',draft_reply_zh='' RETURNING id""",
            (owner, account, chat["peer_name"], chat["peer_handle"], chat["conv_id"], stamp,
             last["sender"], last["msg_type"], last["content_text"], snapshot(rows), status, replied,
             error, now())).fetchone()[0]
        _store_messages(db, tid, rows)
        if label:
            db.execute("UPDATE dm_threads SET intent='其他',suggested_action='ignore' WHERE id=?", (tid,))
            db.execute("""UPDATE dm_messages SET content_zh=? WHERE thread_id=? AND msg_hash=? AND content_zh=''""",
                       (label, tid, last["msg_hash"]))
        if outgoing and old and old["draft_reply"] and old["draft_reply"] == last["content_text"]:
            db.execute("UPDATE dm_threads SET intent=? WHERE id=?", (old["intent"] or "其他", tid))
            db.execute("UPDATE dm_messages SET content_zh=? WHERE thread_id=? AND msg_hash=?",
                       (old["draft_reply_zh"], tid, last["msg_hash"]))
        return incoming_only or old is None


def history(path, pending=False):
    with database(path) as db:
        db.execute("BEGIN")
        accounts = [dict(a) for a in db.execute("SELECT *,owner AS account_id,handle AS account_name FROM dm_accounts")]
        query = """SELECT t.*,a.seq,a.profile_id,a.name,a.handle FROM dm_threads t
                   JOIN dm_accounts a ON a.owner=t.account_id"""
        if pending:
            query += " WHERE t.status='pending' OR (t.status='replied' AND t.intent='')"
        threads = [dict(t) for t in db.execute(query + " ORDER BY last_msg_at DESC,id DESC")]
        for t in threads:
            keys = json.loads(t["snapshot"])
            rows = db.execute("SELECT * FROM dm_messages WHERE thread_id=? AND msg_hash IN ("
                              + ",".join("?" * len(keys)) + ")", (t["id"], *keys))
            by_hash = {m["msg_hash"]: dict(m) for m in rows}
            t["messages"] = [by_hash[k] for k in keys]
    return {"accounts": accounts, "threads": threads}


def update(db, item, **changes):
    changes.update(updated_at=now())
    sql = ",".join(k + "=?" for k in changes)
    if not db.execute("UPDATE dm_threads SET revision=revision+1," + sql + " WHERE id=? AND revision=?",
                      (*changes.values(), item["id"], item["revision"])).rowcount:
        raise ValueError("会话已变化，请刷新")


def edit(path, item):
    with database(path) as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM dm_threads WHERE id=?", (item.get("id"),)).fetchone()
        if not row or row["needs_sync"] or row["last_msg_sender"] != "peer":
            raise ValueError("请先重新采集或人工核对")
        action = item.get("action")
        if action == "ignore":
            update(db, item, status="ignored", last_error="")
        elif action == "regenerate":
            update(db, item, status="pending", suggested_action="", last_error="",
                   draft_reply="", draft_reply_zh="")
        elif action == "save" and all(isinstance(item.get(k), str) and item[k].strip()
                                      for k in ("draft_reply", "draft_reply_zh")):
            update(db, item, status="unhandled", suggested_action="reply", last_error="",
                   draft_reply=item["draft_reply"].strip(), draft_reply_zh=item["draft_reply_zh"].strip())
        else:
            raise ValueError("请填写回复和中文译文")
    return {"ok": True}


def suggest(path, t, result):
    action, intent = result["suggested_action"], result["intent"]
    if action not in ("reply", "ignore", "review") or intent not in (
            "询价", "用法", "物流售后", "达人合作", "垃圾广告", "其他"):
        raise ValueError("分类无效")
    translations = result["translations"]
    if len(translations) != len(t["messages"]) or not all(s.strip() for s in translations):
        raise ValueError("译文不完整")
    outgoing = t["last_msg_sender"] == "self"
    draft = action == "reply" and not outgoing
    if draft and not all(result[k].strip() for k in ("draft_reply", "draft_reply_zh")):
        raise ValueError("回复不完整")
    with database(path) as db:
        update(db, t, intent=intent, suggested_action="" if outgoing else action,
               status="replied" if outgoing else "review" if action == "review" else "unhandled",
               draft_reply=result["draft_reply"].strip() if draft else "",
               draft_reply_zh=result["draft_reply_zh"].strip() if draft else "", last_error="")
        db.executemany("UPDATE dm_messages SET content_zh=? WHERE id=? AND thread_id=?",
                       [(s, m["id"], t["id"]) for s, m in zip(translations, t["messages"])])


def limit():
    return max(1, int(os.environ.get("OPC_DM_BATCH_LIMIT", "25")))


def plan(path, keys):
    if not isinstance(keys, list) or not keys or not all(isinstance(k, dict) and type(k.get("id")) is int for k in keys):
        raise ValueError("请选择待回复会话")
    items = [t for t in history(path)["threads"] if {"id": t["id"], "revision": t["revision"]} in keys and t["status"] == "unhandled"
             and t["suggested_action"] == "reply" and t["last_msg_sender"] == "peer"
             and not t["needs_sync"] and t["draft_reply"] and t["draft_reply_zh"]]
    if len(items) != len(keys) or max(Counter(t["account_id"] for t in items).values()) > limit():
        raise ValueError(f"清单已变化或超过每账号 {limit()} 条上限")
    return sorted(items, key=lambda t: (t["seq"], t["account_id"]))


class Batch:
    def __init__(self):
        self.lock = threading.Lock()
        self.status = {"running": False}
        self.preview = None

    def log(self, path):
        with database(path) as db:
            row = db.execute("""INSERT INTO dm_batches VALUES (?,?,?) ON CONFLICT(id)
                DO UPDATE SET updated_at=excluded.updated_at,status=excluded.status""",
                (self.status.get("id"), now(), json.dumps(self.status)))
            self.status.setdefault("id", row.lastrowid)

    def logs(self, path):
        result = {"collections": [], "batches": []}
        with database(path) as db:
            for r in db.execute("SELECT * FROM dm_batches ORDER BY id DESC"):
                b = dict(json.loads(r["status"]), id=r["id"], updated_at=r["updated_at"])
                if b["running"] and b["id"] != self.status.get("id"):
                    b.update(running=False, interrupted=True, error="任务中断")
                result["collections" if "started_at" in b else "batches"].append(b)
        return result

    def request(self, path, action, body, lock, profiles, collect, window):
        with self.lock:
            if self.status["running"]:
                raise ValueError("私信任务运行中")
            if action in ("edit", "ignore", "regenerate"):
                body["action"] = "save" if action == "edit" else action
                return edit(path, body)
            if action == "preview":
                items = plan(path, body.get("keys"))
                token = secrets.token_urlsafe(32)
                self.preview = token, time.monotonic()+600, body["keys"], items
                return {"token": token, "items": items}
            if action == "execute":
                if not self.preview or body.get("confirmed") is not True or body.get("token") != self.preview[0]:
                    raise ValueError("请先预览确认，禁止重复提交")
                _, expiry, keys, items = self.preview
                self.preview = None
                if time.monotonic() > expiry or items != plan(path, keys):
                    raise ValueError("清单变化或过期，请重新预览")
                groups = [list(g) for _, g in groupby(items, key=lambda t: t["account_id"])]
                status = dict(total=len(items), processed=0, counts={"replied": 0, "failed": 0, "review": 0})
            elif action == "sync":
                ids = body.get("ids")
                groups = [p for p in profiles() if isinstance(ids, list) and p["id"] in ids]
                if not groups or len(groups) != len(ids):
                    raise ValueError("请选择有效窗口")
                scheduled = body.get("scheduled") is True
                if scheduled:
                    groups.sort(key=lambda p: int(p["seq"]))
                status = dict(total=len(groups), started_at=now(), full=not scheduled and body.get("full") is True,
                              scheduled=scheduled)
            else:
                raise ValueError("操作无效")
            if not lock.acquire(False):
                raise ValueError("窗口正在使用，请稍后再试")
            self.status = dict(status, running=True, windows=[])
            try:
                self.log(path)
                threading.Thread(target=self.run, args=(path, groups, lock, collect, window), daemon=True).start()
            except Exception:
                self.status["running"] = False
                lock.release()
                raise
            return {"started": True}

    def run(self, path, groups, lock, collect, window):
        b = self.status
        try:
            for index, group in enumerate(groups):
                sync = "started_at" in b
                seq = b["seq"] = (group if sync else group[0])["seq"]
                self.log(path)
                if sync:
                    try:
                        if b["scheduled"]:
                            row = collect(path, group, b["full"], scheduled=True)
                        else:
                            row = collect(path, group, b["full"])
                    except Exception as exc:
                        row = {"error": str(exc)[:300] or "窗口采集失败"}
                    b["windows"].append(dict(row, seq=seq))
                    scanned = row.get("complete") or (row.get("traversed") and row.get("skipped"))
                    if not (scanned and row.get("page_closed") and row.get("browser_closed")):
                        reason = row.get("close_error") or row.get("error") or "未确认完成采集、关页和关窗"
                        mode = "自动" if b["scheduled"] else "手动"
                        b["error"] = f"{mode}采集停在 #{seq}，{reason}"
                        b["unprocessed"] = [p["seq"] for p in groups[index+1:]]
                        break
                else:
                    self.send_group(path, group, window)
        finally:
            try:
                with self.lock:
                    b["running"] = False
                    self.log(path)
            finally:
                lock.release()

    def send_group(self, path, group, window):
        b = self.status
        remaining = list(group)
        account = group[0]
        synced = set()

        def incoming(chat):
            if save(path, account["account_id"], account["handle"], chat, incoming_only=True):
                synced.add(chat["conv_id"])

        def recheck(browser):
            try:
                known = collected_threads(path, account["account_id"])
                skipped = message_browser.recheck(browser, group, incoming, inbox, known)
                detail = f"，{skipped} 个会话未核实" if skipped else ""
            except Exception as exc:
                error = str(exc).partition("\n")[0][:160] or "请重新采集"
                detail = f"，复查未完成，{error}"
            b["windows"].append(f'#{account["seq"]} 关窗前复查 · 已同步 {len(synced)} 个会话的新消息{detail}')
            self.log(path)

        def finish(t, error=""):
            b["processed"] += 1
            with database(path) as db:
                state = db.execute("SELECT status FROM dm_threads WHERE id=?", (t["id"],)).fetchone()[0]
            b["counts"][state if state in ("review", "replied") else "failed"] += 1
            b["windows"].append(f'#{t["seq"]} {t["peer_handle"]} · {error or "已回复"}')
            remaining.pop(0)
            self.log(path)

        try:
            with window(account) as browser, ExitStack() as cleanup:
                pages = cleanup.enter_context(ExitStack())
                inbox = pages.enter_context(message_browser.inbox(browser))
                # Run once, even if a later recipient fails. Close both tabs before the profile.
                cleanup.callback(recheck, browser)
                for index, t in enumerate(group):
                    if index:
                        time.sleep(random.uniform(3, 8))
                        # Message requests replace the main list. Recheck login on a fresh page.
                        if message_browser.request_heading(inbox[1]).is_visible():
                            pages.close()
                            inbox = pages.enter_context(message_browser.inbox(browser))
                    def mark():
                        with database(path) as db:
                            update(db, t, status="review", needs_sync=2, last_error="已进入发送步骤，结果待核实，勿重发")
                    try:
                        chat = message_browser.send(inbox, t, mark)
                        rows = chat["messages"]
                        end = max(i for i, m in enumerate(rows, 1) if m["sender"] == "self")
                        save(path, t["account_id"], t["handle"], dict(chat, messages=rows[:end]))
                    except Exception as exc:
                        error = str(exc)[:240] or "未确认发送成功"
                        with database(path) as db:
                            db.execute("""UPDATE dm_threads SET status=?,needs_sync=?,last_error=?,updated_at=?,
                                revision=revision+1 WHERE id=? AND revision=?""",
                                ("review" if isinstance(exc, message_browser.Stale) else "failed",
                                 int(isinstance(exc, message_browser.Stale)), error, now(), t["id"], t["revision"]))
                        finish(t, error)
                    else:
                        finish(t)
                        if end < len(rows):
                            incoming(chat)
        except Exception as exc:
            error = str(exc)[:240] or "窗口异常"
            if not remaining:
                b["windows"].append(f'#{group[0]["seq"]} {error}')
            for t in list(remaining):
                with database(path) as db:
                    update(db, t, status="failed", last_error=error)
                finish(t, error)
