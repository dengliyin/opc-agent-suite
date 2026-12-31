import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[2] / "scripts"), *sys.path]):
    import daily_tiktok_messages as daily
    import collect_tiktok_comments as collector


class DailyMessagesTest(unittest.TestCase):
    def test_dm_worker_uses_private_skill_rules_and_saves_by_ref_only(self):
        data = dict(rows=[dict(ref="12:4", products=[], dialogue=[{"text": "Minat pm"}])], products={})
        items = [dict(ref="12:4", contact_language="ms")]
        with tempfile.TemporaryDirectory() as tmp, patch.object(daily, "SKILL", Path(tmp)), \
                patch.object(daily, "manager", side_effect=[data, dict(saved=1, failed=0)]) as manager, \
                patch.object(daily, "codex_items", return_value=items) as generate:
            (Path(tmp) / "references").mkdir()
            (Path(tmp) / "references/private-messages.md").write_text("DM-only rule")
            (Path(tmp) / "SKILL.md").write_text("public comment schema")
            self.assertEqual(daily.review_pending(327), 0)
            prompt, schema = generate.call_args.args
            self.assertIn("DM-only rule", prompt)
            self.assertNotIn("public comment schema", prompt)
            self.assertIn("contact_language", schema["required"])
            self.assertTrue(generate.call_args.kwargs["disable_shell"])
            manager.assert_called_with(327, items)

    def test_local_stop_notification_once_per_batch(self):
        status = {"pending": False, "stopped": {"id": 71, "seq": 306}}
        with tempfile.TemporaryDirectory() as tmp, patch.object(Path, "home", return_value=Path(tmp)), \
                patch.object(daily, "api", side_effect=[{"due": False}, status] * 2), \
                patch.object(daily.subprocess, "run") as notify:
            (Path(tmp) / "Library/Application Support/OPC/messages").mkdir(parents=True)
            self.assertEqual(daily.main([]), 0)
            self.assertEqual(daily.main([]), 0)
            notify.assert_called_once()
            self.assertIn("#306", notify.call_args.args[0][-1])

    def test_manual_pending_runs_even_before_daily_collection(self):
        with patch.object(daily, "api", side_effect=[{"due": False}, {"pending": 1}]), \
                patch.object(daily, "review_pending", return_value=0) as review, \
                patch.object(daily.subprocess, "call") as collect:
            self.assertEqual(daily.main([]), 0)
            collect.assert_not_called()
            review.assert_called_once_with()

    def test_one_claim_per_day_is_independent_of_comments(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(collector, "log_directory", return_value=Path(tmp) / "comment-collections"), \
                patch.object(daily, "api", side_effect=[dict(due=True, date="2026-12-28"), dict(due=False)]), \
                patch.object(daily, "collect", return_value=0) as collect:
            for _ in range(2):
                self.assertEqual(daily.main(["--scheduled"]), 0)
            collect.assert_called_once_with()
            self.assertEqual((Path(tmp) / "message-schedule.last").read_text(), "2026-12-28")
            self.assertFalse((Path(tmp) / "comment-schedule.last").exists())

    def test_busy_window_does_not_consume_daily_claim(self):
        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(collector, "log_directory", return_value=Path(tmp) / "comment-collections"), \
                patch.object(daily, "api", return_value=dict(due=True, date="2026-12-28")), \
                patch.object(daily, "collect", side_effect=[OSError("busy"), 0]):
            with self.assertRaises(OSError):
                daily.main(["--scheduled"])
            marker = Path(tmp) / "message-schedule.last"
            self.assertEqual(marker.read_text(), "")
            self.assertEqual(daily.main(["--scheduled"]), 0)
            self.assertEqual(marker.read_text(), "2026-12-28")

    def test_selected_window_only_and_review_only(self):
        profiles = {"profiles": [{"seq": 325, "id": "one"}, {"seq": 326, "id": "two"}]}
        with patch.object(daily, "api", side_effect=[profiles, {"started": True}]) as api, \
                patch.object(daily, "review_pending", return_value=0) as review:
            self.assertEqual(daily.main(["--seq", "325"]), 0)
            self.assertEqual(api.call_args.args, ("/sync", dict(ids=["one"], scheduled=False, full=False)))
            review.assert_not_called()
            self.assertEqual(daily.main(["--seq", "325", "--review-only"]), 0)
            self.assertEqual(api.call_count, 2)
            review.assert_called_with(325)

    def test_daily_collection_enqueues_one_incremental_batch_and_unknown_seq_never_expands_scope(self):
        profiles = {"profiles": [{"seq": 2, "id": "b"}, {"seq": 1, "id": "a"}]}
        with patch.object(daily, "api", side_effect=[profiles, {"started": True}]) as api:
            self.assertEqual(daily.collect(), 0)
            self.assertEqual(api.call_args.args, ("/sync", dict(ids=["a", "b"], scheduled=True, full=False)))
        with patch.object(daily, "api", return_value=profiles) as api:
            with self.assertRaises(ValueError):
                daily.collect(325)
            api.assert_called_once_with("/profiles")

    def test_bad_model_refs_or_errors_never_save_model_content(self):
        payload = dict(rows=[dict(ref="1:2", products=["P"])], products={"P": "商品资料"})
        for failure in (RuntimeError(), [{"ref": "2:2", "draft_reply": "unsafe"}]):
            with patch.object(daily, "manager", side_effect=[payload, dict(saved=0, failed=1)]) as manager, \
                    patch.object(daily, "codex_items", side_effect=[failure]) as generate:
                self.assertEqual(daily.review_pending(325), 1)
                self.assertEqual(manager.call_args.args, (325, [{"ref": "1:2"}]))
                self.assertIn("商品资料", generate.call_args.args[0])
                self.assertTrue(generate.call_args.kwargs["disable_shell"])

    def test_request_uses_same_origin_json(self):
        with patch.object(collector, "urlopen") as opener:
            opener.return_value.__enter__.return_value.read.return_value = "{}"
            daily.api("/sync", {"ids": ["abc"]})
            request = opener.call_args.args[0]
            self.assertEqual(request.get_header("Origin"), "http://127.0.0.1:8888")
            self.assertEqual(request.full_url, "http://127.0.0.1:8888/api/messages/sync")
            self.assertEqual(json.loads(request.data), {"ids": ["abc"]})
