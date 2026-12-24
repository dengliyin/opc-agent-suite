import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import call, patch

from finished_video_manager.publish_queue import PublishQueue


def task(name: str, profile_id: str = "profile-1") -> dict:
    return {
        "video_path": f"/tmp/{name}.mp4",
        "video_name": f"{name}.mp4",
        "product_code": "TEST",
        "country": "UK",
        "profile_id": profile_id,
        "profile_name": f"UK-shop-channel-{profile_id}",
        "caption": "Test caption #one #two #three #four #five",
        "product_id": "123",
        "product_short_name": "Test product",
        "attach_product": True,
        "ai_generated": True,
        "visibility": "public",
    }


def photo_task(name: str) -> dict:
    return {
        **task(name),
        "content_type": "photo",
        "video_path": f"TEST-商品/{name}",
        "video_name": name,
        "photo_paths": [f"TEST-商品/{name}-01.png", f"TEST-商品/{name}-02.png"],
        "photo_title": "图文标题",
    }


def facebook_task(name: str) -> dict:
    return {**task(name), "platform": "facebook"}


class PublishQueueTest(unittest.TestCase):
    def test_legacy_queue_migrates_platform_and_dispatches_as_tiktok(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "queue.sqlite3"
            calls = []
            queue = PublishQueue(path, lambda item: {})
            video_id = queue.enqueue([task("legacy-platform")])[0]
            published_id = queue.enqueue([task("legacy-published")])[0]
            with sqlite3.connect(path) as connection:
                connection.execute("UPDATE queue_tasks SET status='published' WHERE id=?", (published_id,))
                for column in ("platform", "facebook_page_key", "facebook_page_name"):
                    connection.execute(f"ALTER TABLE queue_tasks DROP COLUMN {column}")
            queue = PublishQueue(path, lambda item: calls.append(item["platform"]) or {})
            row, published = queue.payload()["tasks"]
            self.assertEqual((row["id"], row["platform"]), (video_id, "tiktok"))
            self.assertEqual((row["facebook_page_key"], row["facebook_page_name"]), ("", ""))
            self.assertEqual((published["id"], published["status"], published["platform"]), (published_id, "published", "tiktok"))
            queue.control("resume")
            queue._execute_next()
            self.assertEqual(calls, ["tiktok"])

    def test_unconnected_platforms_do_not_enqueue_retry_or_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "queue.sqlite3"
            calls = []
            queue = PublishQueue(
                path, lambda item: calls.append("executor") or {},
                profile_closer=lambda item: calls.append("closer") or {}, interval_seconds=0,
            )
            for platform in ("unrecognised", ""):
                with self.subTest(platform=platform), self.assertRaises(ValueError):
                    queue.enqueue([task("valid"), {**task("closed"), "platform": platform}])
            self.assertFalse(queue.payload()["tasks"])
            old_id = queue.enqueue([task("shared")])[0]
            with sqlite3.connect(path) as connection:
                connection.execute(
                    "UPDATE queue_tasks SET platform='unrecognised', execution_mode_override='visible' WHERE id=?",
                    (old_id,),
                )
            new_id = queue.enqueue([{**task("shared"), "platform": "tiktok"}])[0]
            with self.assertRaisesRegex(ValueError, "已在队列中"):
                queue.enqueue([{**task("shared"), "platform": "tiktok"}])
            queue.control("resume")
            queue._execute_next()
            self.assertFalse(calls)
            old, new = queue.payload()["tasks"]
            self.assertEqual((old["platform"], old["status"]), ("unrecognised", "failed"))
            self.assertIn("unrecognised", old["error"])
            self.assertEqual((new["id"], new["status"]), (new_id, "pending"))
            with self.assertRaises(ValueError):
                queue.task_action(old_id, "retry")

    def test_facebook_target_is_persisted_and_published_independently_of_tiktok(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "queue.sqlite3"
            video = facebook_task("shared")
            queue = PublishQueue(db, lambda item: {})
            queue.enqueue([video, task("shared")])
            with self.assertRaisesRegex(ValueError, "视频已在队列中"):
                queue.enqueue([video])
            calls, closed = [], []
            queue = PublishQueue(
                db, lambda item: calls.append(item) or {"published": True, "url": "/reel/42"},
                interval_seconds=0, profile_closer=lambda item: closed.append(item["platform"]) or {},
            )
            queue._execute_next()
            self.assertFalse(calls)
            queue.control("resume", "headless")
            queue._execute_next()
            row = queue.payload()["tasks"][0]
            self.assertEqual((row["status"], row["result_url"]), ("published", "/reel/42"))
            self.assertEqual(calls[0]["profile_id"], video["profile_id"])
            self.assertEqual((calls[0]["facebook_page_key"], calls[0]["facebook_page_name"]), ("", ""))
            self.assertEqual(calls[0]["execution_mode"], "headless")
            self.assertEqual([calls[0][field] for field in ("attach_product", "product_id", "product_short_name")], [False, "", ""])
            self.assertFalse(closed)
            with self.assertRaisesRegex(ValueError, "视频已发布"):
                queue.enqueue([{**video, "profile_id": "other-window"}])
            queue._execute_next()
            self.assertEqual([item["platform"] for item in calls], ["facebook", "tiktok"])
            self.assertEqual(closed, ["tiktok"])

    def test_legacy_facebook_row_keeps_its_metadata_and_runs_in_its_original_window(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "queue.sqlite3"
            calls = []
            queue = PublishQueue(db, lambda item: {})
            job, = queue.enqueue([facebook_task("legacy-fb")])
            with sqlite3.connect(db) as connection:
                connection.execute(
                    "UPDATE queue_tasks SET facebook_page_key='old-key', facebook_page_name='Old page' WHERE id=?",
                    (job,),
                )
            queue = PublishQueue(db, lambda item: calls.append(item["profile_id"]) or {"published": True})
            row, = queue.payload()["tasks"]
            self.assertEqual((row["facebook_page_key"], row["facebook_page_name"]), ("old-key", "Old page"))
            queue.control("resume")
            queue._execute_next()
            self.assertEqual(calls, ["profile-1"])

    def test_missing_facebook_target_and_facebook_photos_cannot_run(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "queue.sqlite3"
            calls = []
            queue = PublishQueue(db, lambda item: calls.append(item) or {"published": True})
            for invalid in (
                {"profile_id": ""}, {"profile_id": " "}, {"profile_id": None},
                {"content_type": "photo"},
            ):
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    queue.enqueue([{**facebook_task("invalid"), **invalid}])
            task_id = queue.enqueue([facebook_task("broken")])[0]
            with sqlite3.connect(db) as connection:
                connection.execute("UPDATE queue_tasks SET profile_id='' WHERE id=?", (task_id,))
            queue.control("resume")
            queue._execute_next()
            self.assertEqual(queue.payload()["counts"], {"failed": 1})
            self.assertFalse(calls)
            with self.assertRaisesRegex(ValueError, "比特浏览器窗口"):
                queue.task_action(task_id, "retry")

    def test_uncertain_facebook_result_pauses_and_blocks_requeue_and_retry(self) -> None:
        for result in ({}, {"published": False}, {"published": "yes"}, None):
            with self.subTest(result=result), tempfile.TemporaryDirectory() as directory:
                queue = PublishQueue(Path(directory) / "queue.sqlite3", lambda item: result, interval_seconds=0)
                video = facebook_task("ambiguous")
                review_id, _ = queue.enqueue([video, task("wait")])
                queue.control("resume")
                queue._execute_next()
                queue._execute_next()
                self.assertTrue(queue.payload()["paused"])
                self.assertEqual(queue.payload()["counts"], {"needs_review": 1, "pending": 1})
                with self.assertRaisesRegex(ValueError, "不能直接重试"):
                    queue.task_action(review_id, "retry")
                with self.assertRaisesRegex(ValueError, "视频发布结果待核对"):
                    queue.enqueue([video])

    def test_facebook_retry_needs_new_explicit_start_and_does_not_close_profile(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            calls, closed = [], []

            def execute(item):
                calls.append(item["execution_mode"])
                if len(calls) == 1:
                    raise RuntimeError("上传前失败")
                return {"published": True}

            queue = PublishQueue(
                Path(directory) / "queue.sqlite3", execute, interval_seconds=0,
                profile_closer=lambda item: closed.append(item["profile_id"]) or {},
            )
            retry_id = queue.enqueue([facebook_task("retry")])[0]
            queue.control("resume", "headless")
            queue._execute_next()
            self.assertTrue(queue.task_action(retry_id, "retry")["paused"])
            queue._execute_next()
            self.assertEqual(calls, ["headless"])
            queue.control("resume", "headless")
            queue._execute_next()
            self.assertEqual(calls, ["headless", "visible"])
            self.assertFalse(closed)

    def test_facebook_is_not_added_to_a_preexisting_schedule(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "queue.sqlite3"
            queue = PublishQueue(db, lambda item: {})
            retry_id, _ = queue.enqueue([facebook_task("failed"), task("scheduled")])
            with sqlite3.connect(db) as connection:
                connection.execute("UPDATE queue_tasks SET status='failed' WHERE id=?", (retry_id,))
            start_time = time.time() + 600
            queue.control("schedule", "visible", start_time)
            with self.assertRaisesRegex(ValueError, "预约"):
                queue.task_action(retry_id, "retry")
            with self.assertRaisesRegex(ValueError, "预约"):
                queue.enqueue([facebook_task("new")])
            self.assertEqual(queue.payload()["counts"], {"failed": 1, "pending": 1})
            self.assertEqual(queue.payload()["scheduled_at"], start_time)

    def test_tiktok_then_facebook_keep_the_shared_window_open(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            closed = []
            queue = PublishQueue(
                Path(directory) / "queue.sqlite3", lambda item: {"published": True}, interval_seconds=0,
                profile_closer=lambda item: closed.append(item["profile_id"]) or {},
            )
            queue.enqueue([task("shared"), facebook_task("shared")])
            queue.control("resume")
            queue._execute_next()
            queue._execute_next()
            self.assertEqual(queue.payload()["counts"], {"published": 2})
            self.assertFalse(closed)

    def test_facebook_retry_cannot_duplicate_another_published_or_uncertain_task(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "queue.sqlite3"
            queue = PublishQueue(db, lambda item: {})
            failed_id = queue.enqueue([facebook_task("earlier")])[0]
            with sqlite3.connect(db) as connection:
                connection.execute("UPDATE queue_tasks SET status='failed' WHERE id=?", (failed_id,))
            later_id = queue.enqueue([facebook_task("earlier")])[0]
            for status in ("published", "needs_review"):
                with sqlite3.connect(db) as connection:
                    connection.execute("UPDATE queue_tasks SET status=? WHERE id=?", (status, later_id))
                with self.subTest(status=status), self.assertRaisesRegex(ValueError, "已发布|待核对"):
                    queue.task_action(failed_id, "retry")

    def test_video_retry_rejects_only_same_platform_active_path_even_after_move(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "queue.sqlite3"
            old_path, new_path = "/old/clip.mp4", "/new/clip.mp4"
            queue = PublishQueue(path, lambda item: {})
            failed_id = queue.enqueue([{**task("clip"), "video_path": old_path}])[0]
            with sqlite3.connect(path) as connection:
                connection.execute("UPDATE queue_tasks SET status='failed' WHERE id=?", (failed_id,))
            queue = PublishQueue(path, lambda item: {}, video_path_resolver=lambda p: new_path if p == old_path else p)
            active_id = queue.enqueue([{**task("clip"), "video_path": new_path}])[0]
            for status in ("pending", "running"):
                with sqlite3.connect(path) as connection:
                    connection.execute("UPDATE queue_tasks SET status=? WHERE id=?", (status, active_id))
                with self.subTest(status=status), self.assertRaisesRegex(ValueError, "视频已在队列中"):
                    queue.task_action(failed_id, "retry")
            with sqlite3.connect(path) as connection:
                connection.execute("UPDATE queue_tasks SET platform='instagram', status='pending' WHERE id=?", (active_id,))
            retried = queue.task_action(failed_id, "retry")["tasks"][-1]
            self.assertEqual((retried["id"], retried["status"], retried["video_path"]), (failed_id, "pending", new_path))

    def test_mixed_queue_preserves_photo_order_and_does_not_resolve_photo_ids(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "queue.sqlite3"
            photo = photo_task("图文")
            video = {**task("mixed"), "video_path": photo["video_path"]}
            dispatched, resolved = [], []
            queue = PublishQueue(
                path, lambda item: dispatched.append(item) or {}, interval_seconds=0,
                video_path_resolver=lambda value: resolved.append(value) or value,
            )
            queue.enqueue([photo, video])
            self.assertEqual(resolved, [video["video_path"]])
            staged = queue.control("resume", "headless")
            self.assertEqual(resolved, [video["video_path"]] * 2)
            self.assertEqual(staged["tasks"][0]["photo_paths"], photo["photo_paths"])
            self.assertEqual(staged["tasks"][0]["photo_title"], photo["photo_title"])
            queue._execute_next()
            queue._execute_next()

            self.assertEqual(resolved, [video["video_path"]] * 3)
            self.assertEqual([item["content_type"] for item in dispatched], ["photo", "video"])
            self.assertEqual([item["execution_mode"] for item in dispatched], ["headless", "headless"])
            self.assertEqual(dispatched[0]["photo_paths"], photo["photo_paths"])
            self.assertEqual(dispatched[0]["video_path"], photo["video_path"])
            self.assertEqual(queue.payload()["counts"], {"published": 2})
            with self.assertRaisesRegex(ValueError, "图文已发布，不能重复入队"):
                queue.enqueue([photo])
            self.assertEqual(len(queue.enqueue([video])), 1)

    def test_rejects_duplicate_photo_group_independent_of_video_type(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            queue = PublishQueue(Path(directory) / "queue.sqlite3", lambda item: {})
            queue.enqueue([photo_task("重复")])

            with self.assertRaisesRegex(ValueError, "图文已在队列中"):
                queue.enqueue([photo_task("重复")])
            self.assertEqual(queue.payload()["counts"], {"pending": 1})

    def test_failed_photo_retry_cannot_duplicate_a_pending_group(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "queue.sqlite3"
            queue = PublishQueue(path, lambda item: {})
            photo = photo_task("重试")
            failed_id = queue.enqueue([photo])[0]
            with sqlite3.connect(path) as connection:
                connection.execute("UPDATE queue_tasks SET status='failed' WHERE id=?", (failed_id,))
            pending_id = queue.enqueue([photo])[0]

            with self.assertRaisesRegex(ValueError, "图文已在队列中"):
                queue.task_action(failed_id, "retry")
            queue.task_action(pending_id, "cancel")
            payload = queue.task_action(failed_id, "retry")
            self.assertEqual(payload["tasks"][-1]["status"], "pending")
            self.assertEqual(payload["tasks"][-1]["execution_mode_override"], "visible")

    def test_existing_queue_migrates_photo_fields_as_video_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "queue.sqlite3"
            queue = PublishQueue(path, lambda item: {})
            task_id = queue.enqueue([task("legacy-video")])[0]
            with sqlite3.connect(path) as connection:
                columns = {row[1] for row in connection.execute("PRAGMA table_info(queue_tasks)")}
                for column in ("content_type", "photo_paths", "photo_title"):
                    if column in columns:
                        connection.execute(f"ALTER TABLE queue_tasks DROP COLUMN {column}")

            row = PublishQueue(path, lambda item: {}).payload()["tasks"][0]

            self.assertEqual(row["id"], task_id)
            self.assertEqual((row["content_type"], row["photo_paths"], row["photo_title"]), ("video", [], ""))

    def test_uncertain_photo_pauses_queue_without_allowing_explicit_retry(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            def execute(_item):
                raise RuntimeError("图文发布后没有返回成功状态")

            queue = PublishQueue(Path(directory) / "queue.sqlite3", execute, interval_seconds=0)
            photo_id, _video_id = queue.enqueue([photo_task("待核对"), task("wait")])
            queue.control("resume")
            queue._execute_next()
            queue._execute_next()

            payload = queue.payload()
            self.assertTrue(payload["paused"])
            self.assertEqual(payload["counts"], {"needs_review": 1, "pending": 1})
            with self.assertRaisesRegex(ValueError, "不能直接重试"):
                queue.task_action(photo_id, "retry")
            with self.assertRaisesRegex(ValueError, "图文发布结果待核对，不能再次入队"):
                queue.enqueue([photo_task("待核对")])
            queue.task_action(photo_id, "cancel")
            self.assertEqual(len(queue.enqueue([photo_task("待核对")])), 1)

    def test_product_link_choice_is_saved_and_forwarded(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            calls = []
            queued = task("without-product")
            queued["attach_product"] = False
            queued["product_id"] = ""
            queued["product_short_name"] = ""
            queue = PublishQueue(
                Path(directory) / "queue.sqlite3",
                lambda item: calls.append(item) or {},
                interval_seconds=0,
            )
            queue.enqueue([queued])

            payload = queue.payload()
            self.assertFalse(payload["tasks"][0]["attach_product"])
            self.assertEqual(payload["tasks"][0]["product_id"], "")

            queue.start()
            queue.control("resume")
            deadline = time.time() + 2
            while time.time() < deadline and not calls:
                time.sleep(0.05)
            queue.stop()

            self.assertFalse(calls[0]["attach_product"])

    def test_legacy_tasks_default_to_attaching_product(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            queued = task("legacy")
            queued.pop("attach_product")
            queue = PublishQueue(Path(directory) / "queue.sqlite3", lambda item: {})
            queue.enqueue([queued])

            self.assertTrue(queue.payload()["tasks"][0]["attach_product"])

    def test_publish_persists_skipped_hashtags_without_changing_status(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "queue.sqlite3"
            skipped = ["#测试标签", "#five"]
            queue = PublishQueue(
                path,
                lambda item: {"skipped_hashtags": skipped} if item["video_name"] == "with-skips.mp4" else {},
                interval_seconds=0,
            )
            queue.enqueue([task("with-skips"), task("no-skips")])
            queue.control("resume")
            queue._execute_next()
            queue._execute_next()

            payload = PublishQueue(path, lambda item: {}).payload()

            self.assertEqual(payload["counts"].get("published"), 2)
            self.assertEqual([row["skipped_hashtags"] for row in payload["tasks"]], [skipped, []])

    def test_existing_queue_migrates_skipped_hashtags_as_empty(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "queue.sqlite3"
            queue = PublishQueue(path, lambda item: {})
            task_id = queue.enqueue([task("legacy")])[0]
            with sqlite3.connect(path) as connection:
                columns = {row[1] for row in connection.execute("PRAGMA table_info(queue_tasks)")}
                if "skipped_hashtags" in columns:
                    connection.execute("ALTER TABLE queue_tasks DROP COLUMN skipped_hashtags")

            row = PublishQueue(path, lambda item: {}).payload()["tasks"][0]

            self.assertEqual(row["id"], task_id)
            self.assertEqual(row["skipped_hashtags"], [])

    def test_retry_clears_skipped_hashtags(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "queue.sqlite3"
            queue = PublishQueue(path, lambda item: {})
            task_id = queue.enqueue([task("retry-skips")])[0]
            with sqlite3.connect(path) as connection:
                connection.execute(
                    "UPDATE queue_tasks SET status='needs_review', skipped_hashtags=? WHERE id=?",
                    ('["#stale"]', task_id),
                )

            row = queue.task_action(task_id, "retry")["tasks"][0]

            self.assertEqual(row["status"], "pending")
            self.assertEqual(row["skipped_hashtags"], [])

    def test_closes_profile_after_last_consecutive_task(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            calls = []
            closed_profiles = []
            queue = PublishQueue(
                Path(directory) / "queue.sqlite3",
                lambda item: calls.append(item["video_name"]) or {"url": "/tiktokstudio/content"},
                interval_seconds=0,
                profile_closer=lambda item: closed_profiles.append(item["profile_id"]) or {"success": True},
            )
            queue.enqueue([task("first"), task("second"), task("third")])
            queue.start()
            queue.control("resume")
            deadline = time.time() + 3
            while time.time() < deadline and queue.payload()["counts"].get("published") != 3:
                time.sleep(0.05)
            queue.stop()

            self.assertEqual(calls, ["first.mp4", "second.mp4", "third.mp4"])
            self.assertEqual(closed_profiles, ["profile-1"])

    def test_closes_profile_when_next_task_switches_account(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            closed_profiles = []
            queue = PublishQueue(
                Path(directory) / "queue.sqlite3",
                lambda item: {"url": "/tiktokstudio/content"},
                interval_seconds=0,
                profile_closer=lambda item: closed_profiles.append(item["profile_id"]) or {"success": True},
            )
            queue.enqueue([task("a1", "account-a"), task("a2", "account-a"), task("b1", "account-b")])
            queue.start()
            queue.control("resume")
            deadline = time.time() + 3
            while time.time() < deadline and queue.payload()["counts"].get("published") != 3:
                time.sleep(0.05)
            queue.stop()

            self.assertEqual(closed_profiles, ["account-a", "account-b"])

    def test_enqueue_waits_for_explicit_resume(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            calls = []
            queue = PublishQueue(
                Path(directory) / "queue.sqlite3",
                lambda item: calls.append(item["video_name"]) or {"url": "/tiktokstudio/content"},
                interval_seconds=0,
            )
            queue.enqueue([task("staged")])
            queue.start()
            time.sleep(0.2)

            payload = queue.payload()
            self.assertTrue(payload["paused"])
            self.assertEqual(payload["counts"].get("pending"), 1)
            self.assertEqual(calls, [])

            queue.control("resume")
            deadline = time.time() + 2
            while time.time() < deadline and not calls:
                time.sleep(0.05)
            queue.stop()
            self.assertEqual(calls, ["staged.mp4"])

    def test_scheduled_queue_waits_until_due_and_uses_selected_mode(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            calls = []
            queue = PublishQueue(
                Path(directory) / "queue.sqlite3",
                lambda item: calls.append(item["execution_mode"]) or {},
                interval_seconds=0,
            )
            queue.enqueue([task("scheduled")])
            queue.start()
            scheduled_at = time.time() + 0.4
            queue.control("schedule", "headless", scheduled_at)
            time.sleep(0.15)
            self.assertEqual(calls, [])
            self.assertAlmostEqual(queue.payload()["scheduled_at"], scheduled_at, places=2)

            deadline = time.time() + 2
            while time.time() < deadline and not calls:
                time.sleep(0.05)
            queue.stop()

            self.assertEqual(calls, ["headless"])
            self.assertEqual(queue.payload()["scheduled_at"], 0)

    def test_cancel_schedule_keeps_queue_paused(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            calls = []
            queue = PublishQueue(
                Path(directory) / "queue.sqlite3",
                lambda item: calls.append(item["video_name"]) or {},
                interval_seconds=0,
            )
            queue.enqueue([task("canceled-schedule")])
            queue.start()
            queue.control("schedule", "visible", time.time() + 0.2)
            queue.control("cancel_schedule")
            time.sleep(0.4)
            payload = queue.payload()
            queue.stop()

            self.assertEqual(calls, [])
            self.assertTrue(payload["paused"])
            self.assertEqual(payload["scheduled_at"], 0)

    def test_selected_execution_mode_is_forwarded_to_executor(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            modes = []
            queue = PublishQueue(
                Path(directory) / "queue.sqlite3",
                lambda item: modes.append(item["execution_mode"]) or {},
                interval_seconds=0,
            )
            queue.enqueue([task("headless")])
            queue.start()
            queue.control("resume", "headless")
            deadline = time.time() + 2
            while time.time() < deadline and not modes:
                time.sleep(0.05)
            queue.stop()

            self.assertEqual(modes, ["headless"])
            self.assertEqual(queue.payload()["execution_mode"], "headless")

    def test_retried_task_forces_visible_without_changing_other_headless_tasks(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            calls = []
            closed_profiles = []
            path = Path(directory) / "queue.sqlite3"
            queue = PublishQueue(
                path,
                lambda item: calls.append((item["video_name"], item["execution_mode"])) or {},
                interval_seconds=0,
                profile_closer=lambda item: closed_profiles.append(item["profile_id"]) or {"success": True},
            )
            retry_id, _normal_id = queue.enqueue([task("retry"), task("normal", "profile-2")])
            with sqlite3.connect(path) as connection:
                connection.execute("UPDATE queue_tasks SET status='failed' WHERE id=?", (retry_id,))
            queue.task_action(retry_id, "retry")
            queue.start()
            queue.control("resume", "headless")
            deadline = time.time() + 3
            while time.time() < deadline and queue.payload()["counts"].get("published") != 2:
                time.sleep(0.05)
            queue.stop()

            self.assertEqual(calls, [("normal.mp4", "headless"), ("retry.mp4", "visible")])
            self.assertIn("profile-1", closed_profiles)
            self.assertEqual(queue.payload()["execution_mode"], "headless")

    def test_random_order_draws_only_pending_tasks_after_each_delay(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            calls, closed = [], []
            queue = PublishQueue(
                Path(directory) / "queue.sqlite3", lambda item: calls.append(item["id"]) or {},
                profile_closer=lambda item: closed.append(item["id"]),
            )
            first, second, third, canceled = queue.enqueue([task(str(i)) for i in range(4)])
            queue.task_action(canceled, "cancel")
            queue.control("resume", execution_order="random")
            with (patch("time.time", return_value=100) as clock,
                  patch("random.choice", side_effect=lambda ids: ids[-1]) as pick,
                  patch("random.randint", side_effect=[10, 30]) as delay):
                queue._execute_next()
                self.assertEqual(queue.payload()["next_run_at"], 110)
                clock.return_value = 109
                queue._execute_next()
                self.assertEqual(calls, [third])
                clock.return_value = 110
                queue._execute_next()
                self.assertEqual(queue.payload()["next_run_at"], 140)
                queue.control("pause")
                clock.return_value = 140
                queue._execute_next()
                self.assertEqual(pick.call_args_list, [call([first, second, third]), call([first, second])])
                self.assertEqual(delay.call_args_list, [call(10, 30), call(10, 30)])
            self.assertEqual(calls, [third, second])
            self.assertEqual(closed, calls)
            self.assertEqual(queue.payload()["counts"], {"pending": 1, "published": 2, "canceled": 1})

    def test_scheduled_random_order_survives_restart(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "queue.sqlite3"
            calls = []
            queue = PublishQueue(path, lambda item: {})
            _, last = queue.enqueue([task("first"), task("last")])
            with patch("time.time", return_value=100) as clock, patch("random.choice", return_value=last) as pick:
                queue.control("schedule", "headless", 200, execution_order="random")
                queue = PublishQueue(path, lambda item: calls.append((item["id"], item["execution_mode"])) or {})
                self.assertEqual(queue.payload()["execution_order"], "random")
                queue._execute_next()
                pick.assert_not_called()
                clock.return_value = 200
                queue._execute_next()
            self.assertEqual(calls, [(last, "headless")])

    def test_missing_order_defaults_to_sequential_and_invalid_order_cannot_start(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            queue = PublishQueue(Path(directory) / "queue.sqlite3", lambda item: {})
            queue.enqueue([task("wait")])
            self.assertEqual(queue.payload()["execution_order"], "sequential")
            for action in ("resume", "schedule"):
                with self.subTest(action=action), self.assertRaises(ValueError):
                    queue.control(action, scheduled_at=time.time() + 60, execution_order="unknown")
            self.assertTrue(queue.payload()["paused"])
            self.assertEqual(queue.payload()["scheduled_at"], 0)
            self.assertEqual(queue.control("resume")["execution_order"], "sequential")

    def test_executes_in_reordered_sequence_with_interval(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            calls = []
            queue = PublishQueue(Path(directory) / "queue.sqlite3", lambda item: calls.append(item["video_name"]) or {"url": "/tiktokstudio/content"}, interval_seconds=1)
            queue.control("pause")
            ids = queue.enqueue([task("first"), task("second")])
            queue.task_action(ids[0], "move_down")
            queue.start()
            queue.control("resume")
            deadline = time.time() + 5
            while time.time() < deadline and len(calls) < 2:
                time.sleep(0.1)
            queue.stop()
            self.assertEqual(calls, ["second.mp4", "first.mp4"])
            self.assertEqual(queue.payload()["counts"].get("published"), 2)

    def test_delete_canceled_removes_only_selected_records(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            queue = PublishQueue(Path(directory) / "queue.sqlite3", lambda item: {})
            selected = queue.enqueue([task(str(i)) for i in range(1001)] + [photo_task("photo")])
            queue.enqueue([facebook_task("keep")])
            queue.control("clear_pending")
            queue.enqueue([task("pending")])
            before = queue.payload()
            self.assertEqual(queue.delete_canceled(selected), len(selected))
            after = queue.payload()
            self.assertEqual(after["tasks"], before["tasks"][-2:])
            self.assertEqual(after["counts"], {"canceled": 1, "pending": 1})

    def test_delete_canceled_rejects_invalid_or_changed_selection_atomically(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            queue = PublishQueue(Path(directory) / "queue.sqlite3", lambda item: {})
            canceled, published, pending = queue.enqueue([task("cancel"), task("publish"), task("wait")])
            queue.task_action(canceled, "cancel")
            queue.control("resume")
            queue._execute_next()
            before = queue.payload()["tasks"]
            self.assertEqual([row["status"] for row in before], ["canceled", "published", "pending"])
            for ids in (None, [], [True], [1.0], ["1"], [0], [-1], [2**63], [canceled, canceled],
                        [canceled, pending], [canceled, published], [canceled, 999]):
                with self.subTest(ids=ids), self.assertRaises(ValueError):
                    queue.delete_canceled(ids)
                self.assertEqual(queue.payload()["tasks"], before)

    def test_delete_published_removes_only_selected_records_and_verifications(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "queue.sqlite3"
            queue = PublishQueue(path, lambda item: {})
            selected = queue.enqueue([task(str(i)) for i in range(1001)] + [
                photo_task("photo"), facebook_task("fb"), {**task("ig"), "platform": "instagram"},
            ])
            keep = queue.enqueue([task("keep")])[0]
            with sqlite3.connect(path) as connection:
                connection.execute("UPDATE queue_tasks SET status='published'")
            queue.save_verification(selected[0], {"verification_status": "not_found"})
            queue.save_verification(keep, {"verification_status": "error"})
            queue.enqueue([task("pending")])
            before = queue.payload()
            self.assertEqual(queue.delete_published(selected), len(selected))
            after = queue.payload()
            self.assertEqual(after["tasks"], before["tasks"][-2:])
            self.assertEqual(after["counts"], {"published": 1, "pending": 1})
            with sqlite3.connect(path) as connection:
                self.assertEqual(connection.execute("SELECT task_id FROM queue_verifications").fetchall(), [(keep,)])

    def test_delete_published_rolls_back_tasks_and_post_ids_on_invalid_selection(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            queue = PublishQueue(Path(directory) / "queue.sqlite3", lambda item: {})
            published, canceled, pending = queue.enqueue([task("publish"), task("cancel"), task("wait")])
            queue.task_action(canceled, "cancel")
            queue.control("resume")
            queue._execute_next()
            queue.save_verification(published, {
                "verification_status": "matched", "post_id": "7777777777777777777",
                "post_url": "https://www.tiktok.com/@example/video/7777777777777777777",
            })
            before = queue.payload()["tasks"]
            for ids in (None, [], [True], [1.0], ["1"], [0], [-1], [2**63], [published, published],
                        [published, pending], [published, canceled], [published, 999]):
                with self.subTest(ids=ids), self.assertRaisesRegex(ValueError, "已发布"):
                    queue.delete_published(ids)
                self.assertEqual(queue.payload()["tasks"], before)

    def test_running_task_becomes_needs_review_after_restart(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "queue.sqlite3"
            queue = PublishQueue(path, lambda item: {})
            queue.control("pause")
            task_id = queue.enqueue([task("interrupted")])[0]
            with sqlite3.connect(path) as connection:
                connection.execute("UPDATE queue_tasks SET status='running' WHERE id=?", (task_id,))
            restarted = PublishQueue(path, lambda item: {})
            payload = restarted.payload()
            self.assertTrue(payload["paused"])
            self.assertEqual(payload["tasks"][0]["status"], "needs_review")

    def test_resolves_legacy_video_paths_for_queue_display_and_execution(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            calls = []
            old_path = "/finished/omni/2026-07-13/TEST/demo.mp4"
            new_path = "/finished/TEST/demo.mp4"
            queued = task("demo")
            queued["video_path"] = old_path
            db_path = Path(directory) / "queue.sqlite3"
            legacy_queue = PublishQueue(db_path, lambda item: {})
            legacy_queue.enqueue([queued])
            queue = PublishQueue(
                db_path,
                lambda item: calls.append(item["video_path"]) or {},
                interval_seconds=0,
                video_path_resolver=lambda value: new_path if value == old_path else value,
            )

            self.assertEqual(queue.payload()["tasks"][0]["video_path"], new_path)
            queue.start()
            queue.control("resume")
            deadline = time.time() + 2
            while time.time() < deadline and not calls:
                time.sleep(0.05)
            queue.stop()

        self.assertEqual(calls, [new_path])

    def test_completed_history_does_not_touch_vault_when_loading_queue(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            calls = []
            db_path = Path(directory) / "queue.sqlite3"
            queue = PublishQueue(db_path, lambda item: {}, video_path_resolver=lambda value: calls.append(value) or value)
            task_id = queue.enqueue([task("history")])[0]
            with sqlite3.connect(db_path) as connection:
                connection.execute("UPDATE queue_tasks SET status='published' WHERE id=?", (task_id,))

            payload = queue.payload()

        self.assertEqual(payload["counts"].get("published"), 1)
        self.assertEqual(calls, ["/tmp/history.mp4"])


if __name__ == "__main__":
    unittest.main()
