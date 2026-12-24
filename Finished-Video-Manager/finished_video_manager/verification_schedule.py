"""One Beijing-time Studio verification batch per day, independent of open UI tabs."""
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
import json
import logging
import re
import sqlite3
from zoneinfo import ZoneInfo

from .post_verification import VerificationBusy


def now():
    return datetime.now(ZoneInfo("Asia/Shanghai"))


def first_day(at, clock):
    return (at.date() + timedelta(days=int(clock <= at.strftime("%H:%M")))).isoformat()


class VerificationSchedule:
    def __init__(self, path):
        self.path = path
        with self.database() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS schedule (
                id INTEGER PRIMARY KEY, clock TEXT NOT NULL, effective_on TEXT NOT NULL)""")
            db.execute("INSERT OR IGNORE INTO schedule VALUES (1, '01:00', ?)", (first_day(now(), "01:00"),))
            db.execute("""CREATE TABLE IF NOT EXISTS runs (
                day TEXT PRIMARY KEY, started_at TEXT, finished_at TEXT, status TEXT, result TEXT)""")
            db.execute("UPDATE runs SET status='interrupted', result=? WHERE status='running'",
                       (json.dumps({"message": "服务中断，请检查未核对作品"}),))

    @contextmanager
    def database(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.row_factory = sqlite3.Row
            yield db

    def settings(self, *, update=None):
        with self.database() as db:
            db.execute("BEGIN IMMEDIATE")
            at = now()
            today = at.date().isoformat()
            if update is not None:
                clock = update.get("time") if isinstance(update, dict) else None
                if not isinstance(clock, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", clock):
                    raise ValueError("请填写有效的 24 小时制时间")
                db.execute("UPDATE schedule SET clock=?, effective_on=? WHERE id=1", (clock, first_day(at, clock)))
                db.execute("DELETE FROM runs WHERE day=? AND status='waiting'", (today,))
            clock, effective = db.execute("SELECT clock, effective_on FROM schedule WHERE id=1").fetchone()
            ran = db.execute("SELECT 1 FROM runs WHERE day=? AND status!='waiting'", (today,)).fetchone()
            day = max(effective, (at.date() + timedelta(days=int(bool(ran)))).isoformat())
            return {"time": clock, "ran_today": bool(ran), "next_run": f"{day} {clock}"}

    def logs(self):
        with self.database() as db:
            rows = db.execute("SELECT * FROM runs ORDER BY day DESC LIMIT 90")
            return {"runs": [dict(json.loads(row["result"]), day=row["day"], started_at=row["started_at"],
                                  finished_at=row["finished_at"], status=row["status"]) for row in rows]}

    def run_due(self, verify):
        # Commit the date claim before opening a browser. Only a busy resource can defer it.
        with self.database() as db:
            db.execute("BEGIN IMMEDIATE")
            at = now()
            day = at.date().isoformat()
            db.execute("UPDATE runs SET status='interrupted', result=? WHERE day<? AND status='waiting'",
                       (json.dumps({"message": "当日未等到空闲，未启动核对"}), day))
            clock, effective = db.execute("SELECT clock, effective_on FROM schedule WHERE id=1").fetchone()
            if day < effective or at.strftime("%H:%M") < clock:
                return
            claimed = db.execute("""
                INSERT INTO runs VALUES (?, ?, '', 'running', '{}')
                ON CONFLICT(day) DO UPDATE SET status='running', started_at=excluded.started_at, result='{}'
                WHERE runs.status='waiting'""", (day, at.strftime("%Y-%m-%d %H:%M:%S")))
            if not claimed.rowcount:
                return
        try:
            result = verify()
            status = "finished" if result["done"] == result["total"] else "interrupted"
        except VerificationBusy as exc:
            status, result = "waiting", {"message": f"{exc}，空闲后自动重试"}
        except Exception:
            logging.exception("每日作品核对失败")
            status, result = "error", {"message": "核对中断，请检查服务日志和未核对作品"}
        finished = "" if status == "waiting" else now().strftime("%Y-%m-%d %H:%M:%S")
        with self.database() as db:
            db.execute("UPDATE runs SET status=?, finished_at=?, result=? WHERE day=?",
                       (status, finished, json.dumps(result, ensure_ascii=False), day))

    def run(self, stop, verify):
        while not stop.is_set():
            try:
                self.run_due(verify)
            except sqlite3.Error:
                logging.exception("无法读写每日核对计划")
            stop.wait(60 - now().second)
