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
        (config / "SKILL.md").write_text("Sample review rules")
        for mock in (patch.object(daily, "SKILL", config),
                     patch.object(app, "ENV_FILE", config / ".env"),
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
        with patch.object(daily, "skill", side_effect=[json.dumps(row), "product", json.dumps(row), "saved", ""]) as skill, \
                patch.object(daily.subprocess, "run", side_effect=generate):
            self.assertEqual(daily.review_pending(), 1)
            self.assertEqual(skill.call_args_list[3].args, ("save", "--pending"))

    def test_reply_suggestions_require_an_active_product_for_this_account(self):
        cases = [("SIMC03", "reply"), ("SIMC04", "reply"), ("SIMC01", "reply"),
                 ("", "reply"), ("SIMC04", "reply"), ("SIMC01", "delete"), ("", "review")]
        rows = [dict(ref=str(i), products=["SIMC01", "SIMC03", "SIMC04"]) for i in range(len(cases))]
        rows[4].update(products=["SIMC01"], previous_reply="old")
        items = [dict(ref=str(i), product=p, action=a, translation="原文", reason="理由",
                      reply="Hi" if a == "reply" else "", reply_zh="你好" if a == "reply" else "")
                 for i, (p, a) in enumerate(cases)]
        with patch.object(daily, "skill", return_value=""), \
                patch.object(daily, "codex_items", return_value=items[::-1]):
            result = {item["ref"]: item for item in daily.generate(rows)}
        for i in (0, 1, 5, 6):
            self.assertEqual(result[str(i)]["action"], cases[i][1])
        for i in (2, 3, 4):
            row = result[str(i)]
            self.assertEqual((row["action"], row["reply"], row["reply_zh"]), ("review", "", ""))
            self.assertEqual(row["translation"], "原文")

    def test_scheduled_save_excludes_comments_already_handled_on_the_page(self):
        first, second = {"ref": "a"}, {"ref": "b"}
        rows = "\n".join(map(json.dumps, (first, second)))
        with patch.object(daily, "skill", side_effect=[rows, json.dumps(second), "saved", ""]) as skill, \
                patch.object(daily, "generate", return_value=[first, second]):
            self.assertEqual(daily.review_pending(), 1)
            self.assertEqual(json.loads(skill.call_args_list[2].kwargs["data"]), [second])

    def test_manual_generation_only_reviews_explicit_requests_without_collection(self):
        row = {"ref": "a", "products": [], "previous_reply": "Hello!"}
        result = type("Result", (), {"stdout": '{"saved":1,"failed":0}'})
        with patch.object(daily, "request", side_effect=[{"rows": []}, {"rows": [row]}]) as api, \
                patch.object(daily, "codex_items", return_value=[{"ref": "a"}]) as generate, \
                patch.object(daily.subprocess, "run", return_value=result) as save:
            self.assertEqual(daily.review_requested(), 0)
            generate.assert_not_called()
            save.assert_not_called()
            self.assertEqual(daily.review_requested(), 0)
            api.assert_called_with("/pending")
            self.assertIn("Hello!", generate.call_args.args[0])
            self.assertTrue(generate.call_args.kwargs["disable_shell"])
            self.assertEqual(json.loads(save.call_args.kwargs["input"]), [{"ref": "a"}])
            self.assertEqual(save.call_args.args[0][-1], "finished_video_manager.comment_drafts")

    def test_wrong_references_and_model_errors_only_fail_requested_rows(self):
        row = {"ref": "a", "products": []}
        result = type("Result", (), {"stdout": '{"saved":0,"failed":1}'})
        with patch.object(daily, "request", return_value={"rows": [row]}), \
                patch.object(daily, "codex_items", side_effect=[[{"ref": "b"}], RuntimeError()]), \
                patch.object(daily.subprocess, "run", return_value=result) as save:
            for _ in range(2):
                self.assertEqual(daily.review_requested(), 1)
                self.assertEqual(json.loads(save.call_args.kwargs["input"]), [{"ref": "a"}])
