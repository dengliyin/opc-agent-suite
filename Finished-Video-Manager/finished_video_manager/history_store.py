"""Per-video checkpoints for historical comment collection."""
from __future__ import annotations

import json
import os
import sqlite3
from collections import defaultdict
from contextlib import closing

from . import comments


MIN_VIEWS = 1000
_POPULAR = """owner=? AND coalesce(json_extract(item, '$.indexed'),1)=1
              AND json_type(item, '$.views')='integer' AND json_extract(item, '$.views')>?"""
_EMPTY = """status='done' AND json_type(raw, '$.confirmed_empty')='true'
            AND json_extract(raw, '$.complete')=1 AND json_extract(raw, '$.total')=0
            AND json_extract(raw, '$.rows')='{}'"""


def _owner(db, profile):
    if not db.execute("""SELECT 1 FROM accounts WHERE owner=:owner AND handle=:handle
                         AND profile_id=:id AND seq=:seq""", profile).fetchone():
        raise ValueError("历史采集账号与本地窗口记录不一致")
    return str(profile["owner"])


def _register(db, owner, items, *, restore=False):
    if any(str(item["id"]) != str(vid) for vid, item in items.items()):
        raise ValueError("历史作品编号不一致")
    # Preserve pilot records and refresh posts that have fallen below the threshold.
    known = {r[0] for r in db.execute("SELECT vid FROM history_videos WHERE owner=?", (owner,))}
    db.executemany("""
        INSERT INTO history_videos(owner,vid,item) VALUES (?,?,?)
        ON CONFLICT(owner,vid) DO UPDATE SET item=excluded.item
    """, ((owner, vid, json.dumps(item, ensure_ascii=False))
          for vid, item in items.items() if restore or str(vid) in known
          or (type(item.get("views")) is int and item["views"] > MIN_VIEWS)))


def _checkpoint(db, owner, vid, out, status, refs=None):
    video = db.execute("SELECT * FROM history_videos WHERE owner=? AND vid=?", (owner, vid)).fetchone()
    if not video or status not in ("done", "partial", "failed"):
        raise ValueError("未知历史作品或采集状态")
    if video["status"] == "done":
        return 0
    item = json.loads(video["item"])
    saved = json.loads(video["raw"])
    rows = saved.get("rows", {})
    confirmed_empty = (status == "done" and out.get("confirmed_empty") is True
                       and out["complete"] and out.get("total") == 0 and out["rows"] == {})
    if confirmed_empty and rows:
        # Keep past observations without mixing them into the latest empty snapshot.
        saved["archived_rows"] = rows
        rows = {}
    for cid, row in out["rows"].items():
        if rows.get(cid, {}).get("replied"):
            row = dict(row, replied=True)
        rows[cid] = row
    if status != "failed" or not saved or out["rows"]:
        saved.update(out, rows=rows)
    threads = defaultdict(list)
    for row in rows.values():
        threads[row["parent"]].append(row)
    expected = max(item.get("count") or 0, out.get("total") or 0)
    if status == "done" and not confirmed_empty and (not out["complete"] or not rows or len(rows) < expected):
        status = "partial"
    if status == "failed" and rows:
        status = "partial"
    added = 0
    for top in threads["0"]:
        if top["own"]:
            continue
        cid = top["cid"]
        thread = threads[cid]
        replied = bool(top.get("replied")) or any(r["own"] for r in thread)
        replies = max(top["n"], len(thread))
        missing = replies - len(thread)
        if missing:
            status = "partial"
        linked = db.execute("""
            INSERT INTO history_sources VALUES (?,?,?,?,?,?)
            ON CONFLICT(owner,cid) DO UPDATE SET
                missing=excluded.missing, media=excluded.media, replied=excluded.replied
            WHERE history_sources.vid=excluded.vid
        """, (owner, cid, vid, missing, top["media"], replied))
        if not linked.rowcount:
            raise ValueError("历史评论与已登记的原作品不一致")
        if replied:
            continue
        # Keep the exact fields of existing Studio rows: they bind saved recommendations.
        row = dict(owner=owner, cid=cid, author=top["author"], body=top["text"],
                   caption=item["desc"], created_at=top["created"], replies=replies)
        inserted = db.execute("""
            INSERT INTO comments(owner,cid,author,body,caption,created_at,replies)
            VALUES (:owner,:cid,:author,:body,:caption,:created_at,:replies)
            ON CONFLICT(owner,cid) DO NOTHING
        """, row).rowcount
        added += inserted
        if inserted or top["media"]:
            comments.apply_auto_ignore(db, owner, cid, row["body"], new=bool(inserted), media=top["media"])
        if refs is not None:
            refs[comments.review_key(row)[:12]] = (vid, cid)
    db.execute("""UPDATE history_videos SET status=?, raw=?, attempts=attempts+1
                  WHERE owner=? AND vid=?""",
               (status, json.dumps(saved, ensure_ascii=False), owner, vid))
    return added


def ensure(path, profile):
    with closing(comments.database(path)) as db, db:
        db.executescript("""
            BEGIN IMMEDIATE;
            CREATE TABLE IF NOT EXISTS history_videos(
                owner TEXT, vid TEXT, item TEXT, status TEXT DEFAULT 'new',
                raw TEXT DEFAULT '{}', attempts INTEGER DEFAULT 0, PRIMARY KEY(owner,vid));
            CREATE TABLE IF NOT EXISTS history_sources(
                owner TEXT, cid TEXT, vid TEXT, missing INTEGER, media INTEGER, replied INTEGER,
                PRIMARY KEY(owner,cid));
        """)
        owner = _owner(db, profile)
        seq = str(profile["seq"])
        if not seq.isdecimal() or os.getenv("OPC_HISTORY_PILOT") != f"{seq}:{profile['handle']}":
            return
        folder = path.with_name(f"history-{seq}")
        if not folder.is_dir() or db.execute(
                "SELECT 1 FROM history_videos WHERE owner=?", (owner,)).fetchone():
            return

        def load(name):
            return json.loads((folder / (name + ".json")).read_text(encoding="utf-8"))

        videos, progress, posts, sources = map(load, ("videos", "progress", "rows", "sources"))
        if not videos["complete"]:
            raise ValueError("历史试采作品索引不完整")
        _register(db, owner, videos["items"], restore=True)
        refs = {}
        for vid, state in progress.items():
            out = posts.get(vid, {"rows": {}, "complete": False})
            _checkpoint(db, owner, vid, out, "failed" if state == "empty" else state, refs)
        # The pilot keys include the account ID. Roll the entire import back on mismatch.
        if not refs or refs != {k: (v["vid"], v["cid"]) for k, v in sources.items()}:
            raise ValueError("历史试采来源与当前账号或原评论不一致")


def register(path, profile, items):
    with closing(comments.database(path)) as db, db:
        _register(db, _owner(db, profile), items)


def replace_index(path, profile, items):
    """Atomically activate one complete Studio listing, keeping earlier checkpoints."""
    with closing(comments.database(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        owner = _owner(db, profile)
        db.execute("""UPDATE history_videos SET item=json_set(item, '$.indexed', json('false'))
                      WHERE owner=? AND coalesce(json_extract(item, '$.indexed'),1)=1""", (owner,))
        _register(db, owner, items)


def index_ready(path, profile):
    with closing(comments.database(path)) as db:
        return db.execute(f"""SELECT 1 FROM history_videos WHERE {_POPULAR}
                              AND json_type(item, '$.studio')='true' LIMIT 1""",
                          (_owner(db, profile), MIN_VIEWS)).fetchone() is not None


def stats(path, profile):
    with closing(comments.database(path)) as db:
        counts = dict(db.execute(f"""SELECT CASE WHEN {_EMPTY} THEN 'empty' ELSE status END AS state,
                                            count(*) FROM history_videos WHERE {_POPULAR} GROUP BY state""",
                                 (_owner(db, profile), MIN_VIEWS)))
    total, empty = sum(counts.values()), counts.get("empty", 0)
    done = counts.get("done", 0) + empty
    return dict(links=total, total=total, done=done, empty=empty, remaining=total - done,
                partial=counts.get("partial", 0), failed=counts.get("failed", 0))


def attempted(path, profile):
    with closing(comments.database(path)) as db:
        return {row[0] for row in db.execute("SELECT vid FROM history_videos WHERE owner=? AND status!='new'",
                                             (_owner(db, profile),))}


def queue(path, profile, limit):
    with closing(comments.database(path)) as db:
        # Rotate retries by attempt count so stubborn partial videos cannot block failed ones.
        rows = db.execute(f"""SELECT item FROM history_videos WHERE {_POPULAR} AND status!='done'
                              ORDER BY attempts, json_extract(item, '$.views') DESC,
                                       status!='new', status='failed', rowid LIMIT ?""",
                          (_owner(db, profile), MIN_VIEWS, limit))
        return [json.loads(row["item"]) for row in rows]


def checkpoint(path, profile, vid, out, status):
    with closing(comments.database(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        return _checkpoint(db, _owner(db, profile), vid, out, status)


def attach(path, rows):
    if not rows or not path.exists():
        return
    with closing(sqlite3.connect(path)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='history_sources'").fetchone():
            return
        by_id = {(r["owner"], r["cid"]): r for r in rows}
        for owner, cid, vid, missing, media, replied, data, handle in db.execute("""
                SELECT s.owner,s.cid,s.vid,s.missing,s.media,s.replied,v.item,a.handle
                FROM history_sources s JOIN history_videos v USING(owner,vid)
                JOIN accounts a USING(owner)"""):
            row = by_id.get((owner, cid))
            if row is not None:
                item = json.loads(data)
                kind = "photo" if item["photo"] else "video"
                row["history"] = dict(vid=vid, cid=cid, missing=missing, private=item["private"],
                                      media=bool(media), replied=bool(replied),
                                      url=f"https://www.tiktok.com/@{handle}/{kind}/{vid}")
