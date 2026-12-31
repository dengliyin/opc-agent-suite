import threading
import unittest
from contextlib import nullcontext
from unittest.mock import Mock, patch

import test_tiktok_editor_onboarding_browser as browser_fixture
from finished_video_manager import post_verification as verify, web


TASK = dict(id=1, platform="tiktok", status="published", content_type="video", post_id="", video_path="old.mp4",
            profile_id="a", profile_name="MY-示例-1店-渠道1号-shop", caption="Example #video",
            started_at="2026-12-22 13:17:16 +0800", completed_at="2026-12-22 13:18:03 +0800")
POST = dict(post_id="7777777777777777777", timestamp=1797916679, caption=TASK["caption"], duration=27,
            post_url="https://www.tiktok.com/@shop/video/7777777777777777777")


class StudioTest(browser_fixture.OfflineChromiumTestCase):
    def studio(self, first, next_page):
        page = self.page
        page.route(verify.STUDIO, lambda route: route.fulfill(content_type="text/html", body=f"""
            <div data-tt="components_PostTable_Container" style="height:36px"></div>
            <div data-tt="components_PostTable_Container" style="overflow:auto;height:50px"
                 onscroll="this.onscroll=null;fetch('{verify.FEED}?next')"><div style="height:200px"></div></div>
            <script>fetch('{verify.USER}');fetch('{verify.FEED}');</script>"""))
        page.route("**" + verify.USER, lambda route: route.fulfill(json={
            "userBaseInfo": {"UserProfile": {"UserBase": {"UniqId": "shop"}}}
        }))
        page.route("**" + verify.FEED, lambda route: route.fulfill(json={
            "has_more": True, "item_list": first
        }))
        page.route("**" + verify.FEED + "?next", lambda route: route.fulfill(json=next_page))

    def test_pinned_and_virtualized_pages_use_post_time_and_deduplicate(self):
        row = dict(item_type=1, item_id=POST["post_id"], create_time="100", post_time=str(POST["timestamp"]),
                   desc=POST["caption"], duration=27000)
        self.studio([dict(row, post_time="100", is_pinned=True)],
                    {"has_more": False, "item_list": [row, row, dict(row, item_type=2, item_id="123")]})
        self.assertEqual(verify.read_studio(self.page, 1797916500, lambda: False), verify.StudioScan("shop", [POST]))

    def test_stop_when_every_requested_video_is_present(self):
        row = dict(item_type=1, item_id=POST["post_id"], post_time=POST["timestamp"])
        self.studio([row], {"is_limited": True})
        scan = verify.read_studio(self.page, 1, lambda: False, target_ids={POST["post_id"]})
        self.assertFalse(scan.error)
        self.assertEqual(len(scan.posts), 1)

    def test_failed_next_page_only_blocks_uncovered_tasks(self):
        older = dict(TASK, id=2, started_at="2026-12-22 12:17:16 +0800", completed_at="2026-12-22 12:18:03 +0800")
        row = dict(item_type=1, item_id=POST["post_id"], post_time=POST["timestamp"], desc=POST["caption"])
        self.studio([dict(row, post_time=100, is_pinned=True), row,
                     dict(row, item_id="222", post_time=1797916400)], {"is_limited": True})
        tasks = [TASK, older]
        results = verify.verify_window(tasks, tasks, lambda _: nullcontext(self.page), lambda _: 27, lambda: False)
        self.assertEqual(results[1]["post_id"], POST["post_id"])
        self.assertEqual(results[2]["verification_status"], "error")
        self.assertIn("受限", results[2]["verification_message"])


class StudioTimeoutTest(unittest.TestCase):
    def test_repeated_first_page_does_not_extend_timeout_or_cover_boundary(self):
        page = Mock()
        user = Mock(url="https://www.tiktok.com" + verify.USER)
        user.request.resource_type = "fetch"
        user.json.return_value = {"userBaseInfo": {"UserProfile": {"UserBase": {"UniqId": "shop"}}}}
        feed = Mock(url="https://www.tiktok.com" + verify.FEED)
        feed.request.resource_type = "xhr"
        feed.json.return_value = {"has_more": True, "item_list": [
            dict(item_type=1, item_id=POST["post_id"], post_time=POST["timestamp"], desc=TASK["caption"]),
            dict(item_type=1, item_id="222", post_time=verify.earliest_time([TASK])),
        ]}
        with patch.object(verify, "time") as clock:
            clock.monotonic.return_value = 0

            def refresh(_):
                clock.monotonic.return_value += 5
                receive = page.on.call_args.args[1]
                receive(user)
                receive(feed)

            page.wait_for_timeout.side_effect = refresh
            results = verify.verify_window([TASK], [TASK], lambda _: nullcontext(page), lambda _: 27, lambda: False)
        self.assertLess(clock.monotonic.return_value, 60)
        self.assertEqual(results[1]["verification_status"], "error")
        self.assertIn("超时", results[1]["verification_message"])


class VerificationTest(unittest.TestCase):
    def setUp(self):
        self.queue = Mock()
        self.queue.payload.return_value = {
            "counts": {}, "paused": False, "scheduled_at": 0,
            "tasks": [TASK, dict(TASK, id=2, profile_id="b"), dict(TASK, id=3, caption="Different"),
                      dict(TASK, id=4, platform="facebook"), dict(TASK, id=5, status="pending"),
                      dict(TASK, id=6, post_id="123"), dict(TASK, id=7, content_type="photo")],
        }
        self.verifier = verify.Verification()
        self.lock = threading.Lock()
        self.opened = []

    def request(self, payload, action="verify"):
        def open_page(profile):
            self.opened.append(profile)
            return nullcontext(profile)

        return self.verifier.request(action, payload, self.queue, self.lock, threading.Lock(), open_page, lambda _: 27)

    def wait(self):
        self.assertTrue(self.lock.acquire(timeout=3))
        self.lock.release()
        return self.verifier.status()

    def test_all_groups_by_profile_skips_ineligible_and_rejects_wrong_login(self):
        with patch.object(verify, "read_studio", side_effect=[verify.StudioScan("shop", [POST]),
                                                             verify.StudioScan("wrong", [POST])]):
            self.request({"all_unverified": True, "expected_count": 3})
            result = self.wait()
        self.assertEqual(self.opened, ["a", "b"])
        self.assertEqual([result[k] for k in ("total", "done", "matched", "not_found", "errors")], [3, 3, 1, 1, 1])
        saves = dict(call.args for call in self.queue.save_verification.call_args_list)
        self.assertEqual(saves[1]["post_id"], POST["post_id"])
        self.assertIn("账号", saves[2]["verification_message"])
        self.assertEqual(saves[3]["verification_status"], "not_found")

    def test_busy_and_invalid_selection_never_open_windows(self):
        for ids in [[], [1, 1], [True], [4], [5], [6], [7], [100]]:
            with self.assertRaises(ValueError):
                self.request({"task_ids": ids})
        with self.assertRaisesRegex(ValueError, "数量"):
            self.request({"all_unverified": True, "expected_count": 4})
        self.queue.payload.return_value["counts"] = {"running": 1}
        with self.assertRaisesRegex(ValueError, "发布队列"):
            self.request({"task_ids": [1]})
        self.assertFalse(self.opened)

    @patch("finished_video_manager.web.visible_bitbrowser_profile")
    @patch("finished_video_manager.web.bitbrowser_post")
    @patch("finished_video_manager.web.comment_browser")
    @patch("finished_video_manager.web.close_bitbrowser_profile")
    @patch("playwright.sync_api.sync_playwright")
    def test_only_close_owned_page_and_untouched_new_window(self, runtime, close, connect, ports, visible):
        for existing, extra, lingering in [(True, False, False), (False, True, False),
                                           (False, False, True), (False, False, False)]:
            with self.subTest(existing=existing, extra=extra, lingering=lingering):
                ports.return_value = {"success": True, "data": {"a": 1234} if existing else {}}
                context = Mock(pages=[Mock()])
                connect.return_value.contexts = [context]
                context.new_page.return_value.is_closed.return_value = False
                with web.verification_page("a") as page:
                    context.pages.append(page)
                    if not lingering:
                        page.close.side_effect = lambda: context.pages.remove(page)
                    close.side_effect = lambda task: self.assertNotIn(page, context.pages)
                    if extra:
                        context.pages.append(Mock())
                page.close.assert_called_once_with()
                context.pages[0].close.assert_not_called()
                self.assertEqual(close.called, not existing and not extra and not lingering)
                close.reset_mock()

    def test_stop_does_not_save_partial_scan_or_open_next_window(self):
        entered, resume = threading.Event(), threading.Event()

        def read(*args):
            entered.set()
            resume.wait(3)
            return verify.StudioScan("shop", [POST])

        with patch.object(verify, "read_studio", side_effect=read):
            self.request({"task_ids": [1, 2]})
            self.assertTrue(entered.wait(2))
            with self.assertRaisesRegex(ValueError, "正在执行"):
                self.request({"task_ids": [1]})
            self.assertTrue(self.request({}, "stop")["stopping"])
            resume.set()
            self.assertEqual(self.wait()["done"], 0)
        self.assertEqual(self.opened, ["a"])
        self.queue.save_verification.assert_not_called()
