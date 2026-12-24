from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from finished_video_manager import video_stats as stats
from finished_video_manager.post_verification import StudioScan


class VideoStatsTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "stats.sqlite3"
        self.task = dict(profile_id="p", profile_name="shop", platform="tiktok", status="published",
                         content_type="video", post_id="1000000000000000001", video_name="v", country="VN",
                         product_code="abc", completed_at="", post_url="https://www.tiktok.com/@shop/video/1000000000000000001")
        self.snapshot = dict(tasks=[self.task, dict(self.task, post_id="")], counts={}, scheduled_at="")
        self.post = dict(post_id=self.task["post_id"], play_count="123", like_count="0", comment_count="4")

    def sync(self, handle="shop"):
        scan = StudioScan(handle, [dict(self.post, post_id="123"), self.post])
        with patch.object(stats.post_verification, "read_studio", return_value=scan):
            return stats.sync(self.path, self.snapshot, "p", nullcontext, lambda: False)

    def test_exact_id_and_missing_values(self):
        self.assertEqual(self.sync()["updated"], 1)
        self.post["play_count"] = None
        with self.assertRaises(ValueError):
            self.sync()
        missing, saved = stats.report(self.path, self.snapshot)["videos"]
        self.assertNotIn("play_count", missing)
        self.assertEqual((saved["play_count"], saved["like_count"], saved["comment_count"]), (123, 0, 4))
        self.assertIsNone(saved["share_count"])

    def test_account_and_queue_guard(self):
        with self.assertRaisesRegex(ValueError, "登录账号"):
            self.sync("wrong")
        self.snapshot["counts"]["running"] = 1
        with self.assertRaisesRegex(ValueError, "发布队列"):
            self.sync()
        self.assertFalse(self.path.exists())

    def test_daily_history_migrates_and_compares_adjacent_dates_only(self):
        import sqlite3
        from datetime import datetime

        db = sqlite3.connect(self.path)
        db.execute("""CREATE TABLE video_stats (profile_id,post_id,collected_at,play_count,like_count,
                      comment_count,share_count,favorite_count,PRIMARY KEY(profile_id,post_id))""")
        db.execute("INSERT INTO video_stats VALUES (?,?,?,?,?,?,?,?)",
                   ("p", self.task["post_id"], "2026-12-31 03:00:00 +0800", 100, 2, 4, 0, 0))
        db.commit()
        db.close()

        def collect(when, plays):
            self.post["play_count"] = plays
            with patch.object(stats, "datetime") as clock:
                clock.now.return_value = datetime.fromisoformat(when + "+08:00")
                self.sync()

        collect("2027-01-01T03:00", 120)
        collect("2027-01-01T04:00", 127)
        latest = stats.report(self.path, self.snapshot)["videos"][1]
        self.assertEqual((latest["play_delta"], latest["like_delta"], latest["comment_delta"]), (27, -2, 0))
        collect("2027-01-03T03:00", 135)
        days = stats.history(self.path, "p", self.task["post_id"])["days"]
        self.assertEqual([r["play_count"] for r in days], [135, 127, 100])
        self.assertEqual([r["play_delta"] for r in days], [None, 27, None])
        self.assertEqual(stats.history(self.path, "other", self.task["post_id"])["days"], [])
        self.assertIsNone(stats.report(self.path, self.snapshot)["videos"][1]["play_delta"])
