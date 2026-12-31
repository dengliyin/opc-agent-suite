import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from finished_video_manager import comment_drafts as drafts, comment_execution as ce, comments, web


class CommentDraftsTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "comments.sqlite3"
        self.file = self.path.with_name("comment_suggestions.json")
        self.batch = ce.Batch()
        self.keys = ["a:1"]
        self.profile = dict(id="win", seq=325, name="MY-brand-store-channel-shop")
        for owner in ("a", "b"):
            comments.save(self.path, self.profile, owner, "shop", {"1": ("guest", "question", "title", 5, 0)}, True)
        self.orig = dict(action="reply", reply="Hello", reply_zh="你好", translation="问题", product="P",
                         product_name="Test", reason="reason")
        self.file.write_text(json.dumps({comments.review_key(self.row()): self.orig}))

    def row(self, owner="a"):
        return next(r for r in comments.history(self.path)["comments"] if r["owner"] == owner)

    def change(self, op, row=None, **extra):
        current = row or self.row()
        body = {k: current[k] for k in ("owner", "cid", "revision")}
        return self.batch.change(self.path, op, {**body, **extra})

    def test_local_edits_change_only_one_account_and_expire_old_selection_and_token(self):
        old = self.row()
        token = self.batch.prepare(self.path, self.keys, [old["revision"]])["token"]
        self.change("edit", action="reply", reply=" Hello again ")
        new = self.row()
        self.assertIsNone(new["execution"])
        s = new["suggestion"]
        self.assertEqual((s["reply"], s["reply_zh"], s["translation"], s["product"]), ("Hello again", "", "问题", "P"))
        self.assertIsNone(self.row("b")["suggestion"])
        with self.assertRaisesRegex(ValueError, "变化"):
            self.change("ignore", old)
        with self.assertRaisesRegex(ValueError, "变化"):
            self.batch.prepare(self.path, self.keys, [old["revision"]])
        with self.assertRaisesRegex(ValueError, "变化"):
            self.batch.start(self.path, dict(token=token, confirmed=True), threading.Lock(), None)
        self.change("edit", action="delete", reason="spam")
        item, = self.batch.prepare(self.path, self.keys)["items"]
        self.assertEqual((item["action"], item["reply"], item["suggestion"]["reason"]), ("delete", "", "spam"))
        self.assertIsNone(self.row()["execution"])

    def test_manual_draft_and_ignore_are_available_without_generated_suggestions(self):
        self.file.unlink()
        self.change("ignore")
        self.assertEqual(self.row()["execution"]["state"], "ignored")
        self.assertFalse(self.file.exists())
        self.assertIsNone(self.row("b")["execution"])
        with self.assertRaises(ValueError):
            self.batch.prepare(self.path, self.keys)
        self.change("edit", action="reply", reply="😊"*75)
        self.assertIsNone(self.row()["execution"])
        self.assertEqual(ce.build_plan(self.path, self.keys)[0]["reply"], "😊"*75)

    def test_invalid_draft_or_damaged_file_cannot_overwrite_data(self):
        for fields in [dict(action="reply", reply="  "), dict(action="reply", reply="😊"*76),
                       dict(action="reply", reply=5), dict(action="delete", reply="text", reason="spam"),
                       dict(action="delete", reason=""), dict(action="send")]:
            with self.assertRaises(ValueError):
                self.change("edit", **fields)
        self.assertEqual(self.row()["suggestion"], self.orig)
        self.file.write_text("{")
        with self.assertRaises(ValueError):
            self.change("edit", action="reply", reply="Hello")
        self.assertEqual(self.file.read_text(), "{")

    def test_queued_requests_are_scoped_and_late_results_cannot_override_user(self):
        self.change("regenerate")
        with patch.object(web, "PRODUCT_MAPPINGS_PATH", self.path.with_name("products.json")):
            web.PRODUCT_MAPPINGS_PATH.write_text(json.dumps({"product_links": {"P": {"MY": {"win": "x"}}}}))
            job, = drafts.pending(self.path)
        self.assertEqual((job["products"], job["previous_reply"]), (["P"], "Hello"))
        with self.assertRaises(ValueError):
            self.batch.prepare(self.path, self.keys)
        self.change("edit", action="reply", reply="Manual")
        self.change("regenerate")
        late = dict(self.orig, ref=job["ref"], reply="Late")
        self.assertEqual(drafts.finish(self.path, [late], {"P": "Test"})["saved"], 0)
        self.assertEqual(self.row()["suggestion"]["reply"], "Manual")
        ref = self.row()["suggestion"]["regenerating"]
        self.change("ignore")
        self.assertEqual(drafts.pending(self.path), [])
        self.assertEqual(drafts.finish(self.path, [dict(late, ref=ref)], {"P": "Test"})["saved"], 0)
        self.assertEqual(self.row()["execution"]["state"], "ignored")

    def test_generation_failure_keeps_draft_and_success_needs_confirmation(self):
        self.change("regenerate")
        ref = self.row()["suggestion"]["regenerating"]
        self.assertEqual(drafts.finish(self.path, [{"ref": ref}], {})["failed"], 1)
        self.assertFalse(drafts.pending(self.path))
        self.assertTrue(self.row()["suggestion"]["generation_error"])
        self.assertEqual(self.row()["suggestion"]["reply"], "Hello")
        self.change("regenerate")
        item = dict(self.orig, ref=self.row()["suggestion"]["regenerating"], reply="New")
        self.assertEqual(drafts.finish(self.path, [item], {"P": "Test"})["saved"], 1)
        self.assertEqual(self.row()["suggestion"]["reply"], "New")
        self.assertNotIn("generation_error", self.row()["suggestion"])
        self.assertIsNone(self.row()["execution"])
        self.assertEqual(self.batch.prepare(self.path, self.keys)["items"][0]["reply"], "New")

    def test_cannot_change_while_running_or_after_submission_or_owner_reply(self):
        self.batch.status["running"] = True
        with self.assertRaises(ValueError):
            self.change("ignore")
        self.batch.status["running"] = False
        def mark_replied(path, rows):
            for row in rows:
                row["history"] = {"replied": True}

        with patch("finished_video_manager.history_store.attach", side_effect=mark_replied):
            with self.assertRaises(ValueError):
                self.change("ignore")
        item, = ce.build_plan(self.path, self.keys)
        for state in ("uncertain", "done"):
            ce.record(self.path, item, state, "submitted")
            for op in ("edit", "ignore", "regenerate"):
                with self.assertRaises(ValueError):
                    self.change(op, action="reply", reply="Second")
            self.assertEqual(self.row()["execution"]["state"], state)
