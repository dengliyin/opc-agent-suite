"""Per-video inspection cadence, aligned to the BitBrowser profile."""
from datetime import date, timedelta

from .post_verification import age_days


def next_day(profile, tier, day):
    if tier == "L4":
        return None
    period = {"L1": 1, "L2": 7, "L3": 30}[tier]
    slot = int(profile, 16) if len(profile) == 32 else int.from_bytes(profile.encode(), "big")
    wait = (slot - day.toordinal()) % period or period
    return (day + timedelta(days=wait)).isoformat()


def advance(tier, streak, age, gap, plays, likes, comments):
    if tier == "L1":
        quiet = gap == 1 and 0 <= plays < 5 and likes <= 0 and comments <= 0
        streak = streak + 1 if quiet else 0
        if age > 7 and streak >= 3:
            return "L2", 0
    elif tier in ("L2", "L3"):
        weekly = tier == "L2"
        if plays >= (50 if weekly else 300):
            return "L1", 0
        if not weekly and plays >= 100:
            return "L2", 0
        # The first aligned visit can be a short interval, not a full idle cycle.
        if plays != 0:
            streak = 0
        elif gap >= (7 if weekly else 30):
            streak += 1
        if streak >= 2 and (weekly or age >= 90):
            return ("L3" if weekly else "L4"), 0
    return tier, streak


def record(db, task, row, state=None):
    profile, post, stamp, plays, likes, comments = row[:6]
    day = date.fromisoformat(stamp[:10])
    tier, streak = "L1", 0
    if state:
        gap = (day - date.fromisoformat(state["baseline_day"])).days
        tier, streak = advance(state["collect_tier"], state["zero_growth_streak"], age_days(task, day),
                               gap, plays - state["plays"], likes - state["likes"], comments - state["comments"])
    db.execute("""INSERT OR REPLACE INTO video_tracking
        (profile_id,post_id,collect_tier,zero_growth_streak,next_collect_at,baseline_day,plays,likes,comments)
        VALUES (?,?,?,?,?,?,?,?,?)""",
        (profile, post, tier, streak, next_day(profile, tier, day), day.isoformat(), plays, likes, comments))


def initialize(db, tasks):
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='video_tracking'").fetchone():
        return
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
    db.execute("""CREATE TABLE IF NOT EXISTS video_tracking (
        profile_id TEXT, post_id TEXT, collect_tier TEXT, zero_growth_streak INTEGER, next_collect_at TEXT,
        baseline_day TEXT, plays INTEGER, likes INTEGER, comments INTEGER, PRIMARY KEY(profile_id,post_id))""")
    # Only consecutive daily snapshots count. Never infer week/month checks from old daily rows.
    for task in tasks:
        if not task["post_id"]:
            continue
        key = (task["profile_id"], task["post_id"])
        rows = db.execute("""SELECT profile_id,post_id,collected_at,play_count,like_count,comment_count
            FROM video_daily WHERE profile_id=? AND post_id=? ORDER BY day DESC LIMIT 4""", key).fetchall()
        if not rows:
            continue
        latest = rows[0]
        day = date.fromisoformat(latest[2][:10])
        streak = 0
        for a, b in zip(rows, rows[1:]):
            gap = (date.fromisoformat(a[2][:10]) - date.fromisoformat(b[2][:10])).days
            if advance("L1", 0, 0, gap, a[3]-b[3], a[4]-b[4], a[5]-b[5])[1] == 0:
                break
            streak += 1
        tier = "L2" if streak == 3 and age_days(task, day) > 7 else "L1"
        db.execute("INSERT OR IGNORE INTO video_tracking VALUES (?,?,?,?,?,?,?,?,?)",
                   (*key, tier, 0 if tier == "L2" else streak, next_day(key[0], tier, day),
                    day.isoformat(), *latest[3:]))


def due(state, day):
    return not state or (state["collect_tier"] != "L4" and state["next_collect_at"] <= day.isoformat())
