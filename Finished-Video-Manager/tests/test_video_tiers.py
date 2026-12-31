from contextlib import nullcontext
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from finished_video_manager import post_verification, video_stats, video_tiers
from finished_video_manager.post_match import earliest_time


class TierTest(unittest.TestCase):
    def test_thresholds(self):
        change = video_tiers.advance
        for growth in [(5, 0, 0), (0, 1, 0), (0, 0, 1)]:
            self.assertEqual(change("L1", 2, 20, 1, *growth), ("L1", 0))
        self.assertEqual(change("L1", 2, 7, 1, 0, 0, 0)[0], "L1")
        self.assertEqual(change("L1", 2, 8, 2, 0, 0, 0), ("L1", 0))
        self.assertEqual(change("L1", 2, 8, 1, 4, 0, 0), ("L2", 0))
        self.assertEqual(change("L2", 0, 20, 4, 0, 0, 0), ("L2", 0))
        self.assertEqual(change("L2", 1, 30, 7, 0, 0, 0), ("L3", 0))
        self.assertEqual(change("L2", 1, 30, 7, 50, 0, 0), ("L1", 0))
        for plays, tier in ((99, "L3"), (100, "L2"), (300, "L1")):
            self.assertEqual(change("L3", 1, 90, 30, plays, 0, 0), (tier, 0))
        self.assertEqual(change("L3", 1, 89, 30, 0, 0, 0)[0], "L3")
        self.assertEqual(change("L3", 1, 90, 30, 0, 0, 0), ("L4", 0))
        self.assertEqual(change("L4", 0, 99, 30, 600, 0, 0), ("L4", 0))

    def test_alignment_and_missing_id(self):
        day = date(2026, 12, 31)
        for tier, period in (("L2", 7), ("L3", 30)):
            profile = "ab" * 16
            first = date.fromisoformat(video_tiers.next_day(profile, tier, day))
            self.assertEqual(first.toordinal() % period, int(profile, 16) % period)
            self.assertEqual(video_tiers.next_day(profile, tier, first), (first+timedelta(days=period)).isoformat())
        task = dict(platform="tiktok", content_type="video", status="published", profile_id="p", post_id="")
        tasks = [dict(task, id=i, completed_at=f"2026-12-{i} 10:00:00 +0800") for i in (23, 24)]
        with patch.object(post_verification, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2026, 12, 31)
            groups, _ = post_verification.select_tasks(dict(tasks=tasks), {}, scheduled=True)
        self.assertEqual(groups["p"], tasks[1:])
        groups, _ = post_verification.select_tasks(dict(tasks=tasks), {"task_ids": [23]})
        self.assertEqual(groups["p"], tasks[:1])

    def test_bootstrap_early_stop_sparse_history_manual_and_retrack(self):
        with TemporaryDirectory() as tmp, patch.object(video_stats, "datetime") as clock:
            path = Path(tmp) / "video.sqlite3"
            clock.now.return_value = datetime.fromisoformat("2026-12-29T03:00:00+08:00")
            def task(k, day):
                stamp = f"2026-12-{day} 12:00:00 +0800"
                return dict(status="published", platform="tiktok", content_type="video", profile_name="shop",
                            video_name=k, product_code="p", country="VN", profile_id="a", post_id=k,
                            started_at=stamp, completed_at=stamp, post_url=f"https://www.tiktok.com/@shop/video/{k}")
            old, new = task("1", "01"), task("2", "28")
            snapshot = dict(tasks=[old, new], counts={}, scheduled_at=0)
            with video_stats.database(path) as db:
                for day in range(25, 29):
                    row = ("a", "1", f"2026-12-{day} 03:00:00 +0800", 10, 1, 0, 0, 0)
                    db.execute("INSERT INTO video_daily VALUES(?,?,?,?,?,?,?,?)", row)
                db.execute("INSERT INTO video_stats VALUES(?,?,?,?,?,?,?,?)", row)
            def latest():
                return video_stats.report(path, snapshot)["videos"][-1]
            self.assertEqual(latest()["collect_tier"], "L2")
            with video_stats.database(path) as db:
                db.execute("UPDATE video_tracking SET next_collect_at='2027-01-04'")
            scan = post_verification.StudioScan("shop", [
                dict(post_id=k, play_count=60, like_count=1, comment_count=1) for k in ("1", "2")])
            opened = Mock(return_value=nullcontext(None))
            def sync(**opts):
                return video_stats.sync(path, snapshot, "a", opened, lambda: False, **opts)
            with patch.object(post_verification, "read_studio", return_value=scan) as read:
                self.assertEqual(sync(scheduled=True)["updated"], 1)
                self.assertEqual(read.call_args.args[1], earliest_time([new])-86400)
                self.assertEqual(read.call_args.kwargs["target_ids"], {"2"})
                self.assertEqual(sync(scheduled=True)["total"], 0)
                opened.assert_called_once()
                self.assertEqual(latest()["play_count"], 10)
                clock.now.return_value = datetime.fromisoformat("2027-01-04T03:00:00+08:00")
                self.assertEqual(sync(scheduled=True)["updated"], 2)
                result = latest()
                self.assertEqual((result["span_play"], result["span_days"], result["play_delta"]), (50, 7, None))
                self.assertEqual(result["collect_tier"], "L1")
                self.assertEqual(len(video_stats.history(path, "a", "1")["days"]), 5)
                with video_stats.database(path) as db:
                    db.execute("UPDATE video_tracking SET collect_tier='L4',next_collect_at=NULL WHERE post_id='1'")
                self.assertEqual(sync()["updated"], 2)
                self.assertEqual(latest()["collect_tier"], "L4")
                self.assertEqual(sync(post_id="1", retrack=True)["total"], 1)
                self.assertEqual(latest()["collect_tier"], "L1")
