from datetime import datetime
import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch


def load(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


console = Path(__file__).resolve().parents[1]
app = load(console / "kesai_app.py")
scripts = console.parent / "scripts"
collector = load(scripts / "collect_tiktok_video_stats.py")


class VideoScheduleTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.config = Path(folder.name)
        for mock in (patch.object(app, "ENV_FILE", self.config / ".env"),
                     patch.dict(sys.modules, collect_tiktok_comments=load(scripts / "collect_tiktok_comments.py")),
                     patch.object(app, "datetime")):
            mock.start()
            self.addCleanup(mock.stop)
        app.datetime.now.return_value = datetime(2026, 12, 24, 2)
        app.comment_schedule({"time": "06:00"})
        app.collection_schedule("video", {"time": "03:00"})

    def test_due_once_retries_and_logs_independently(self):
        before = dict(profile_id="a", post_id="1", collected_at=None)
        after = dict(before, collected_at="2026-12-24 03:05:00 +0800", play_delta=9, like_delta=0, comment_delta=-1)
        results = iter([{"videos": [before]}, {"profiles": [{"id": "a", "seq": 307}]},
                        dict(total=1, updated=0, warning="超时"), dict(total=1, updated=1, warning=""),
                        {"videos": [after]}])

        def request(path, *args):
            return app.collection_schedule("video") if path == "video-stats/schedule" else next(results)

        with patch.object(collector, "request", side_effect=request):
            app.collection_schedule("video", {"time": "03:05"})
            app.datetime.now.return_value = datetime(2026, 12, 24, 3)
            collector.scheduled(self.config)
            self.assertFalse(app.collection_logs("video")["collections"])
            app.datetime.now.return_value = datetime(2026, 12, 24, 3, 5)
            self.assertEqual(collector.scheduled(self.config), 0)
            app.collection_schedule("video", {"time": "04:00"})
            app.datetime.now.return_value = datetime(2026, 12, 24, 4)
            collector.scheduled(self.config)
        run, = app.collection_logs("video")["collections"]
        self.assertTrue(run["windows"][0]["retry"])
        self.assertEqual((run["play_delta"], run["comment_delta"]), (9, -1))
        self.assertFalse(run["running"])
        self.assertFalse(app.collection_logs("comment")["collections"])
        self.assertEqual(app.comment_schedule()["time"], "06:00")
        self.assertFalse(app.comment_schedule()["ran_today"])

    def test_error_is_logged(self):
        app.datetime.now.return_value = datetime(2026, 12, 24, 4)
        with patch.object(collector, "request", side_effect=[app.collection_schedule("video"), TimeoutError("超时")]):
            with self.assertRaises(TimeoutError):
                collector.scheduled(self.config)
        run, = app.collection_logs("video")["collections"]
        self.assertEqual(run["error"], "超时")
        self.assertFalse(run["running"])

    def test_only_due_videos_and_separate_inspection_growth(self):
        base = dict(profile_id="a", collected_at="2026-12-23 03:00:00 +0800")
        before = [dict(base, post_id="1", due=True, collect_tier="L1"),
                  dict(base, post_id="2", due=True, collect_tier="L2"),
                  dict(base, post_id="3", due=False, collect_tier="L3"),
                  dict(base, profile_id="b", post_id="4", due=False, collect_tier="L4")]
        stamp = "2026-12-24 03:00:00 +0800"
        after = [dict(before[0], collected_at=stamp, play_delta=2, like_delta=0, comment_delta=0),
                 dict(before[1], collected_at=stamp, collect_tier="L1", span_play=75, span_days=7), *before[2:]]
        run = {"windows": []}
        with patch.object(collector, "request", side_effect=[
            {"videos": before}, {"profiles": [{"id": "a", "seq": 307}]},
            dict(updated=2, total=2, warning=""), {"videos": after}
        ]) as req:
            self.assertEqual(collector.collect(run=run), 0)
            self.assertEqual(req.call_args_list[2].args, ("video-stats/sync", "a", True))
        self.assertEqual((run["total"], run["videos"], run["play_delta"], run["inspection_play"]), (1, 2, 2, 75))
        with patch.object(collector, "request", return_value={"videos": before[2:]}) as req:
            self.assertEqual(collector.collect(run={"windows": []}), 0)
            req.assert_called_once_with("video-stats")
