"""Read cumulative Studio counters for verified queue entries."""
from contextlib import closing, contextmanager
from datetime import datetime
import sqlite3
from zoneinfo import ZoneInfo

from . import post_verification
from .post_match import earliest_time


FIELDS = ("play_count", "like_count", "comment_count", "share_count", "favorite_count")


def published(snapshot):
    return [t for t in snapshot["tasks"] if t["platform"] == "tiktok"
            and t["status"] == "published" and t["content_type"] == "video"]


@contextmanager
def database(path):
    with closing(sqlite3.connect(path)) as db, db:
        db.row_factory = sqlite3.Row
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='video_daily'").fetchone():
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS video_stats (
                profile_id TEXT, post_id TEXT, collected_at TEXT, play_count INTEGER, like_count INTEGER,
                comment_count INTEGER, share_count INTEGER, favorite_count INTEGER, PRIMARY KEY(profile_id,post_id))""")
            db.execute("""CREATE TABLE IF NOT EXISTS video_daily (
                profile_id TEXT, post_id TEXT, collected_at TEXT, play_count INTEGER, like_count INTEGER,
                comment_count INTEGER, share_count INTEGER, favorite_count INTEGER,
                day TEXT GENERATED ALWAYS AS (substr(collected_at,1,10)) STORED,
                UNIQUE(profile_id,post_id,day))""")
            db.execute("INSERT OR IGNORE INTO video_daily SELECT * FROM video_stats")
        yield db


# Match calendar neighbours only. A missed collection must not inflate the next day.
DELTAS = """
    SELECT v.*, v.play_count - prev.play_count AS play_delta,
           v.like_count - prev.like_count AS like_delta,
           v.comment_count - prev.comment_count AS comment_delta
    FROM {} v LEFT JOIN video_daily prev
      ON prev.profile_id=v.profile_id AND prev.post_id=v.post_id
     AND prev.day=date(substr(v.collected_at,1,10), '-1 day')
"""


def history(path, profile_id, post_id):
    if not profile_id or not post_id:
        raise ValueError("缺少账号或作品 ID")
    with database(path) as db:
        query = DELTAS.format("video_daily") + " WHERE v.profile_id=? AND v.post_id=? ORDER BY v.day DESC"
        return {"days": [dict(row) for row in db.execute(query, (profile_id, post_id))]}


def report(path, snapshot):
    stats = {}
    if path.exists():
        with database(path) as db:
            for row in db.execute(DELTAS.format("video_stats")):
                stats[row["profile_id"], row["post_id"]] = dict(row)
    keys = ("profile_id", "profile_name", "post_id", "video_name", "product_code", "country", "completed_at")
    return {"videos": [{**{k: t[k] for k in keys}, **stats.get((t["profile_id"], t["post_id"]), {})}
                       for t in reversed(published(snapshot))]}


def sync(path, snapshot, profile_id, open_page, stopped):
    counts = snapshot["counts"]
    if stopped() or counts.get("running") or snapshot["scheduled_at"] or (counts.get("pending") and not snapshot["paused"]):
        raise ValueError("发布队列正在执行或已预约，请稍后采集")
    tasks = [t for t in published(snapshot) if t["profile_id"] == profile_id and t["post_id"]]
    if not tasks:
        raise ValueError("该窗口没有已核对的作品 ID")
    with open_page(profile_id) as page:
        scan = post_verification.read_studio(page, earliest_time(tasks), stopped, counters=FIELDS)
        if stopped() or not scan.handle:
            raise ValueError("采集已中断，请稍后重试")
        expected = {t["post_id"] for t in tasks if t["post_url"].lower() ==
                    f"https://www.tiktok.com/@{scan.handle}/video/{t['post_id']}".lower()}
        if not expected:
            raise ValueError("Studio 登录账号与作品链接不一致，未保存")
        now = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y-%m-%d %H:%M:%S %z")
        rows = []
        for post in scan.posts:
            if post["post_id"] not in expected:
                continue
            values = [str(post.get(k)) for k in FIELDS]
            if all(v.isdecimal() for v in values[:3]):
                rows.append((profile_id, post["post_id"], now, *(int(v) if v.isdecimal() else None for v in values)))
        if not rows:
            raise ValueError(scan.error or "没有匹配到含播放、点赞和评论数据的作品，保留原记录")
    with database(path) as db:
        db.executemany("INSERT OR REPLACE INTO video_stats VALUES (?,?,?,?,?,?,?,?)", rows)
        db.executemany("INSERT OR REPLACE INTO video_daily VALUES (?,?,?,?,?,?,?,?)", rows)
    return dict(updated=len(rows), total=len(tasks), warning=scan.error)
