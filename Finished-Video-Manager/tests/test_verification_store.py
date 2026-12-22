import sqlite3
import tempfile
import unittest
from pathlib import Path

from finished_video_manager.publish_queue import PublishQueue


POST = {"post_id": "7777777777777777777", "post_url": "https://www.tiktok.com/@example/video/7777777777777777777"}
OTHER = {"post_id": "7777777777777777778", "post_url": "https://www.tiktok.com/@example/video/7777777777777777778"}
MATCH = {"verification_status": "matched", **POST}


class VerificationStoreTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name) / "queue.sqlite3"
        self.queue = PublishQueue(self.db, lambda item: self.fail("核对不应发布视频"))
        self.first, self.second = self.queue.enqueue([{"video_path": "one.mp4"}, {"video_path": "two.mp4"}])
        with sqlite3.connect(self.db) as connection:
            connection.execute("UPDATE queue_tasks SET status='published', result_url='original', attempts=2")

    def test_legacy_queue_and_restart_preserve_tasks_and_metadata(self) -> None:
        with sqlite3.connect(self.db) as connection:
            connection.execute("DROP TABLE queue_verifications")
            tasks = connection.execute("SELECT * FROM queue_tasks").fetchall()
            meta = connection.execute("SELECT * FROM queue_meta").fetchall()
        queue = PublishQueue(self.db, lambda item: {})
        original = queue.payload()["tasks"][0]
        self.assertEqual(original["post_id"], "")
        self.assertEqual(original["verification_candidates"], [])
        queue.save_verification(self.first, {**MATCH, "verification_message": "已匹配"})
        new, unchanged = PublishQueue(self.db, lambda item: {}).payload()["tasks"]
        self.assertEqual((new["post_id"], new["post_url"]), (POST["post_id"], POST["post_url"]))
        self.assertEqual((new["verification_status"], new["verification_message"]), ("matched", "已匹配"))
        self.assertTrue(new["verified_at"])
        self.assertEqual(unchanged["verification_status"], "")
        with sqlite3.connect(self.db) as connection:
            self.assertEqual(connection.execute("SELECT * FROM queue_tasks").fetchall(), tasks)
            self.assertEqual(connection.execute("SELECT * FROM queue_meta").fetchall(), meta)

    def test_confirmation_only_uses_saved_candidates_and_prevents_conflicts(self) -> None:
        candidates = [{**post, "caption": "测试", "created_at": "2026-12-22 13:17", "duration": 27}
                      for post in (POST, OTHER)]
        self.queue.save_verification(self.first, MATCH)
        self.queue.save_verification(self.second, {"verification_status": "ambiguous", "verification_candidates": candidates})
        queue = PublishQueue(self.db, lambda item: {})
        with self.assertRaisesRegex(ValueError, "候选"):
            queue.confirm_verification(self.second, "123")
        with self.assertRaisesRegex(ValueError, "关联"):
            queue.confirm_verification(self.second, POST["post_id"])
        self.assertEqual(queue.payload()["tasks"][1]["verification_candidates"], candidates)
        queue.confirm_verification(self.second, OTHER["post_id"])
        with self.assertRaises(ValueError):
            queue.confirm_verification(self.second, POST["post_id"])
        with self.assertRaisesRegex(ValueError, "覆盖"):
            queue.save_verification(self.first, {"verification_status": "error"})
        new = queue.payload()["tasks"][1]
        self.assertEqual((new["post_id"], new["post_url"]), (OTHER["post_id"], OTHER["post_url"]))
        self.assertEqual(new["verification_candidates"], [])

    def test_unmatched_rows_can_be_rechecked_but_a_post_cannot_be_reused(self) -> None:
        self.queue.save_verification(self.first, {"verification_status": "error"})
        self.queue.save_verification(self.second, {"verification_status": "not_found"})
        self.queue.save_verification(self.first, MATCH)
        with self.assertRaisesRegex(ValueError, "关联"):
            self.queue.save_verification(self.second, MATCH)
        self.assertEqual(self.queue.payload()["tasks"][1]["verification_status"], "not_found")

    def test_only_published_tiktok_videos(self) -> None:
        for column, value in (("platform", "facebook"), ("platform", "instagram"), ("content_type", "photo"),
                              ("status", "failed"), ("status", "pending"), ("status", "running")):
            with self.subTest(column=column, value=value), sqlite3.connect(self.db) as connection:
                connection.execute("UPDATE queue_tasks SET platform='tiktok', content_type='video', status='published'")
                connection.execute(f"UPDATE queue_tasks SET {column}=?", (value,))
                connection.commit()
                with self.assertRaisesRegex(ValueError, "已发布"):
                    self.queue.save_verification(self.first, MATCH)

    def test_invalid_results_are_not_saved(self) -> None:
        invalid = [
            {}, {"verification_status": "unknown"}, {"verification_status": "matched"},
            {**MATCH, "post_id": int(POST["post_id"])}, {**MATCH, "post_id": OTHER["post_id"]},
            {**MATCH, "post_url": POST["post_url"] + "?foo=bar"},
            {**MATCH, "post_url": POST["post_url"].replace(".com/", ".com.evil/")},
            {**MATCH, "verification_status": "error"},
            {"verification_status": "ambiguous", "verification_candidates": [{**POST, "post_url": "javascript:x"}]},
        ]
        for result in invalid:
            with self.subTest(result=result), self.assertRaises(ValueError):
                self.queue.save_verification(self.first, result)
        self.assertEqual(self.queue.payload()["tasks"][0]["verification_status"], "")
