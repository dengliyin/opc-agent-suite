from datetime import datetime
import importlib.util
import json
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
collector = load(console.parent / "scripts/collect_tiktok_comments.py")
with patch.dict(sys.modules, collect_tiktok_comments=collector):
    daily = load(console.parent / "scripts/daily_tiktok_comments.py")


class ScheduleTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        config = Path(folder.name)
        for mock in (patch.object(app, "ENV_FILE", config / ".env"),
                     patch.object(collector, "log_directory", return_value=config / "comment-collections"),
                     patch.object(collector, "request", side_effect=lambda path: app.comment_schedule())):
            mock.start()
            self.addCleanup(mock.stop)

    def test_edit_time_and_claim_only_once_per_beijing_day(self):
        with patch.object(app, "datetime") as clock:
            clock.now.return_value = datetime(2026, 12, 24, 5, 59)
            app.comment_schedule({"time": "06:00"})
            app.comment_schedule({"time": "07:35"})
            clock.now.return_value = datetime(2026, 12, 24, 6)
            self.assertFalse(collector.claim_daily_run())
            clock.now.return_value = datetime(2026, 12, 24, 7, 35)
            self.assertTrue(collector.claim_daily_run())
            self.assertFalse(collector.claim_daily_run())
            app.comment_schedule({"time": "08:00"})
            clock.now.return_value = datetime(2026, 12, 24, 8)
            self.assertFalse(collector.claim_daily_run())
            clock.now.return_value = datetime(2026, 12, 25, 8, 1)
            self.assertTrue(collector.claim_daily_run())

    def test_past_time_waits_until_tomorrow_and_bad_inputs_do_not_change_schedule(self):
        with patch.object(app, "datetime") as clock:
            clock.now.return_value = datetime(2026, 12, 31, 15)
            app.comment_schedule({"time": "00:00"})
            self.assertFalse(collector.claim_daily_run())
            for invalid in ["24:00", "03:60", "6:00", "12:00:05", None, 600]:
                with self.assertRaises(ValueError):
                    app.comment_schedule({"time": invalid})
            self.assertEqual(app.comment_schedule()["time"], "00:00")
            clock.now.return_value = datetime(2027, 1, 1, 0)
            self.assertTrue(collector.claim_daily_run())

    def test_no_ai_for_empty_or_duplicate_run(self):
        with patch.object(daily, "request", return_value={"due": False}), \
                patch.object(daily, "skill", return_value=""), patch.object(daily.subprocess, "run") as cmd:
            self.assertEqual(daily.run_due(), 0)
            self.assertEqual(daily.review_pending(), 0)
            cmd.assert_not_called()

    def test_only_save_pending_refs(self):
        row = {"ref": "abc", "products": ["SIMC04"]}
        def generate(*args, **kwargs):
            result = Path(kwargs["cwd"]) / "result.json"
            result.write_text(json.dumps({"items": [row]}))
            return type("Result", (), {"returncode": 0})
        with patch.object(daily, "skill", side_effect=[json.dumps(row), "product", "saved", ""]) as skill, \
                patch.object(daily.subprocess, "run", side_effect=generate):
            self.assertEqual(daily.review_pending(), 1)
            self.assertEqual(skill.call_args_list[2].args, ("save", "--pending"))
