import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from finished_video_manager import web
from finished_video_manager.publish_queue import PublishQueue


class FacebookRoutesTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        self.video = root / "BAG" / "example.mp4"
        self.video.parent.mkdir()
        self.video.touch()
        self.profile = {"id": "window-1", "seq": 101, "name": "US-bag-跨境1店-渠道1号", "country": "US"}
        self.entry = {"video_path": str(self.video), "caption": "Caption #a #b #c #d #e"}
        self.payload = {"platform": "facebook", "profile_id": self.profile["id"], "tasks": [self.entry]}
        state = {"scan_index": {"ready": True}, "videos": [{
            "path": str(self.video), "name": self.video.name, "product_code": "BAG", "countries": ["US"],
        }]}
        self.queue = PublishQueue(root / "queue.sqlite3", web.run_tiktok_publish_locked, interval_seconds=0)
        self.enterContext(patch.multiple(
            web, FINISHED_VIDEO_ROOT=root, DATA_ROOT=root, PUBLISH_RECORDS_PATH=root / "records.json",
            PUBLISH_CONFIG_PATH=root / "config.json", PUBLISH_QUEUE=self.queue,
        ))
        self.enterContext(patch.object(web, "cached_state_for_client", side_effect=lambda: web.overlay_live_publish_state(state)))
        self.enterContext(patch.object(web, "list_bitbrowser_profiles", return_value={"profiles": [self.profile]}))
        self.tiktok = self.enterContext(patch.object(web, "publish_tiktok_video"))
        self.publish = self.enterContext(patch("finished_video_manager.facebook_publisher.publish_facebook_reel"))

    def post(self, path, payload):
        handler = Mock(path=path)
        handler.headers.get_content_type.return_value = "application/json"
        with patch.object(web, "read_json_body", return_value=payload), patch.object(web, "json_response") as response:
            web.Handler.do_POST(handler)
        _, status, body = response.call_args.args
        return status, body

    def test_retired_page_endpoint_does_not_open_a_window(self):
        self.assertEqual(self.post("/api/facebook/page", {"profile_id": self.profile["id"]})[0], 404)
        self.publish.assert_not_called()
        self.tiktok.assert_not_called()

    def test_facebook_queue_does_not_publish_on_enqueue_or_touch_tiktok(self):
        legacy = {"status": "published", "video_path": "/archive/BAG/example.mp4"}
        web.save_publish_records([legacy])
        with patch.object(web, "load_publish_config") as config:
            status, body = self.post("/api/queue/enqueue", {**self.payload, "attach_product": True, "ai_generated": True})
        self.assertEqual(status, 200, body)
        config.assert_not_called()
        task, = body["queue"]["tasks"]
        self.assertEqual(task["platform"], "facebook")
        self.assertEqual(task["profile_id"], self.profile["id"])
        self.assertEqual(task["profile_name"], "#101 " + self.profile["name"])
        self.assertEqual(task["caption"], self.entry["caption"])
        self.assertFalse(task["attach_product"] or task["ai_generated"] or task["product_id"])
        self.assertTrue(body["queue"]["paused"])
        self.publish.assert_not_called()
        self.publish.return_value = {"published": True, "url": "https://www.facebook.com/reel/123"}
        self.queue.control("resume", "visible")
        self.queue._execute_next()
        self.assertEqual(self.queue.payload()["counts"], {"published": 1})
        self.assertTrue(self.publish.call_args.kwargs["submit"])
        self.assertEqual(self.publish.call_args.args[1], self.video)
        original, record = web.load_publish_records()
        self.assertEqual(original, legacy)
        self.assertEqual(record["platform"], "facebook")
        self.assertEqual(record["profile_id"], self.profile["id"])
        self.assertEqual(record["profile_seq"], 101)
        self.assertEqual(record["account_name"], self.profile["name"])
        self.assertNotIn("facebook_page_key", record)
        self.assertNotIn("facebook_page_name", record)
        self.assertEqual(record["result_url"], self.publish.return_value["url"])
        with self.assertRaisesRegex(ValueError, "已发布"):
            web.build_queue_tasks(self.payload)
        with self.assertRaisesRegex(RuntimeError, "未重复提交"):
            web.run_tiktok_publish_locked(task)
        self.publish.assert_called_once()
        self.tiktok.assert_not_called()

    def test_invalid_target_mixed_batch_and_mismatched_country_are_rejected(self):
        for changes in (
            {"profile_id": ""}, {"profile_id": "unknown"},
            {"platform": "tiktok", "attach_product": False, "facebook_page_key": "legacy-page"},
            {"tasks": [self.entry, {**self.entry, "platform": "tiktok"}]},
            {"platform": "tiktok", "tasks": [{**self.entry, "platform": "facebook"}]},
            {"tasks": [{**self.entry, "caption": "No tags"}]}, {"content_type": "photo"},
        ):
            with self.subTest(changes=changes):
                self.assertEqual(self.post("/api/queue/enqueue", {**self.payload, **changes})[0], 400)
        self.profile["country"] = "MY"
        with self.assertRaisesRegex(ValueError, "国家"):
            web.build_queue_tasks(self.payload)
        with patch.object(web, "prepare_tiktok_upload_locked") as prepare:
            self.assertEqual(self.post("/api/tiktok/prepare-upload", self.payload)[0], 400)
            prepare.assert_not_called()
        self.assertEqual(self.queue.payload()["tasks"], [])
        self.tiktok.assert_not_called()
        self.publish.assert_not_called()

    def test_instagram_enqueues_paused_then_records_only_its_own_share(self):
        facebook_record = {"status": "published", "platform": "facebook", "video_path": str(self.video)}
        web.save_publish_records([facebook_record])
        payload = {**self.payload, "platform": "instagram", "attach_product": True}
        with patch("finished_video_manager.instagram_publisher.publish_instagram_reel") as instagram:
            status, body = self.post("/api/queue/enqueue", payload)
            self.assertEqual(status, 200, body)
            row, = body["queue"]["tasks"]
            self.assertTrue(body["queue"]["paused"])
            self.assertEqual((row["platform"], row["profile_name"]), ("instagram", "#101 " + self.profile["name"]))
            self.assertFalse(row["attach_product"] or row["product_id"])
            self.queue._execute_next()
            instagram.assert_not_called()
            self.assertEqual(self.post("/api/queue/enqueue", payload)[0], 400)
            instagram.return_value = {"published": True, "instagram_username": "nelukibags", "url": ""}
            self.queue.control("resume", "visible")
            self.queue._execute_next()
            self.assertEqual(instagram.call_count, 1)
            self.assertEqual(instagram.call_args.args[0]["profile_id"], self.profile["id"])
            self.assertEqual(instagram.call_args.args[1], self.video)
            self.assertTrue(instagram.call_args.kwargs["submit"])
            first, record = web.load_publish_records()
            self.assertEqual(first, facebook_record)
            self.assertEqual((record["platform"], record["profile_seq"], record["instagram_username"]),
                             ("instagram", 101, "nelukibags"))
            self.assertEqual(self.queue.payload()["counts"], {"published": 1})
            with self.assertRaisesRegex(ValueError, "已发布"):
                web.build_queue_tasks(payload)
            with self.assertRaisesRegex(RuntimeError, "未重复提交"):
                web.run_tiktok_publish_locked(row)
        self.publish.assert_not_called()
        self.tiktok.assert_not_called()

    def test_instagram_uncertain_share_pauses_and_requires_review(self):
        payload = {**self.payload, "platform": "instagram"}
        task, = web.build_queue_tasks(payload)
        with patch("finished_video_manager.instagram_publisher.publish_instagram_reel", return_value={"published": False}):
            task_id, = self.queue.enqueue([task])
            self.queue.control("resume", "visible")
            self.queue._execute_next()
        self.assertTrue(self.queue.payload()["paused"])
        self.assertEqual(self.queue.payload()["counts"], {"needs_review": 1})
        self.assertEqual(web.load_publish_records(), [])
        with self.assertRaisesRegex(ValueError, "不能直接重试"):
            self.queue.task_action(task_id, "retry")
        with self.assertRaisesRegex(ValueError, "不能再次入队"):
            self.queue.enqueue([task])
        self.publish.assert_not_called()
        self.tiktok.assert_not_called()

    def test_profile_must_still_be_visible_and_match_market_when_execution_starts(self):
        task, = web.build_queue_tasks(self.payload)
        self.profile["country"] = "MY"
        with self.assertRaisesRegex(ValueError, "国家"):
            web.run_tiktok_publish_locked(task)
        self.profile["id"] = "another-window"
        with self.assertRaisesRegex(ValueError, "窗口不存在"):
            web.run_tiktok_publish_locked(task)
        self.publish.assert_not_called()
        self.tiktok.assert_not_called()

    def test_uncertain_result_or_record_failure_pauses_for_review(self):
        for confirmed in (False, True):
            with self.subTest(confirmed=confirmed):
                task_id, = self.queue.enqueue(web.build_queue_tasks(self.payload))
                self.publish.return_value = {"published": confirmed}
                self.queue.control("resume", "visible")
                with patch.object(web, "save_publish_records", side_effect=OSError("disk full")) as save:
                    self.queue._execute_next()
                self.assertEqual(save.call_count, int(confirmed))
                self.assertTrue(self.queue.payload()["paused"])
                self.assertEqual(self.queue.payload()["tasks"][-1]["status"], "needs_review")
                self.assertEqual(web.load_publish_records(), [])
                with self.assertRaises(ValueError):
                    self.queue.task_action(task_id, "retry")
                self.queue.task_action(task_id, "cancel")
        self.tiktok.assert_not_called()
