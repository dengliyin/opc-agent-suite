"""Read cumulative Studio counters for verified queue entries."""
from contextlib import closing, contextmanager
from datetime import datetime
import sqlite3
from zoneinfo import ZoneInfo

from . import post_verification, video_tiers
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
    SELECT v.*, CAST(julianday(substr(v.collected_at,1,10))-julianday(prev.day) AS INTEGER) AS span_days,
           v.play_count - prev.play_count AS span_play, v.like_count - prev.like_count AS span_like,
           v.comment_count - prev.comment_count AS span_comment
    FROM {} v LEFT JOIN video_daily prev
      ON prev.profile_id=v.profile_id AND prev.post_id=v.post_id
     AND prev.day=(SELECT max(d.day) FROM video_daily d
         WHERE d.profile_id=v.profile_id AND d.post_id=v.post_id AND d.day<substr(v.collected_at,1,10))
"""


def counters(row):
    result = dict(row)
    for field in ("play", "like", "comment"):
        result[field + "_delta"] = row["span_" + field] if row["span_days"] == 1 else None
    return result


def history(path, profile_id, post_id):
    if not profile_id or not post_id:
        raise ValueError("缺少账号或作品 ID")
    with database(path) as db:
        query = DELTAS.format("video_daily") + " WHERE v.profile_id=? AND v.post_id=? ORDER BY v.day DESC"
        return {"days": [counters(row) for row in db.execute(query, (profile_id, post_id))]}


def report(path, snapshot):
    tasks = published(snapshot)
    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    with database(path) as db:
        video_tiers.initialize(db, tasks)
        states = {(r["profile_id"], r["post_id"]): r for r in db.execute("SELECT * FROM video_tracking")}
        stats = {(r["profile_id"], r["post_id"]): counters(r) for r in db.execute(DELTAS.format("video_stats"))}
    keys = ("profile_id", "profile_name", "post_id", "video_name", "product_code", "country", "completed_at")
    videos = []
    for t in reversed(tasks):
        key = t["profile_id"], t["post_id"]
        row = {**{k: t[k] for k in keys}, **stats.get(key, {})}
        if not t["post_id"]:
            row["collect_tier"] = "exception" if post_verification.age_days(t, today) > 7 else "pending"
        else:
            state = states.get(key)
            row.update(collect_tier=state["collect_tier"] if state else "L1",
                       zero_growth_streak=state["zero_growth_streak"] if state else 0,
                       last_collected_at=row.get("collected_at"),
                       next_collect_at=state["next_collect_at"] if state else today.isoformat(),
                       due=video_tiers.due(state, today))
        videos.append(row)
    return {"videos": videos, "date": today.isoformat()}


def sync(path, snapshot, profile_id, open_page, stopped, *, scheduled=False, post_id=None, retrack=False):
    counts = snapshot["counts"]
    if stopped() or counts.get("running") or snapshot["scheduled_at"] or (counts.get("pending") and not snapshot["paused"]):
        raise ValueError("发布队列正在执行或已预约，请稍后采集")
    all_tasks = published(snapshot)
    tasks = {t["post_id"]: t for t in all_tasks if t["profile_id"] == profile_id and t["post_id"]
             and (post_id is None or t["post_id"] == post_id)}
    if not tasks or (retrack and not post_id):
        raise ValueError("请选择已核对作品 ID 的视频")
    today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
    states = {}
    if path.exists():
        with database(path) as db:
            video_tiers.initialize(db, all_tasks)
            states = {r["post_id"]: r for r in db.execute("SELECT * FROM video_tracking WHERE profile_id=?", (profile_id,))}
    if scheduled:
        tasks = {k: t for k, t in tasks.items() if video_tiers.due(states.get(k), today)}
        if not tasks:
            return dict(updated=0, total=0, warning="")
    since = max(0, earliest_time(list(tasks.values())) - 86400)
    with open_page(profile_id) as page:
        scan = post_verification.read_studio(page, since, stopped, counters=FIELDS, target_ids=set(tasks))
        if stopped() or not scan.handle:
            raise ValueError("采集已中断，请稍后重试")
        expected = {t["post_id"] for t in tasks.values() if t["post_url"].lower() ==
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
        video_tiers.initialize(db, all_tasks)
        for row in rows:
            state = states.get(row[1])
            if scheduled or not state or retrack:
                video_tiers.record(db, tasks[row[1]], row, None if retrack else state)
        db.executemany("INSERT OR REPLACE INTO video_stats VALUES (?,?,?,?,?,?,?,?)", rows)
        db.executemany("INSERT OR REPLACE INTO video_daily VALUES (?,?,?,?,?,?,?,?)", rows)
    return dict(updated=len(rows), total=len(tasks), warning=scan.error)
