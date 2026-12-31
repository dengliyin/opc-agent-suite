from contextlib import nullcontext
import unittest
from unittest.mock import MagicMock, Mock, patch

from finished_video_manager import web


class InboxCleanup(unittest.TestCase):
    def run_window(self, outcome, *, scheduled=False, existing=False, connect_error=None,
                   page_error=None, close_error=None, connected=True):
        events = Mock()
        browser = MagicMock()
        browser.is_connected.return_value = connected
        browser.contexts = [MagicMock(pages=[])]
        events.connect.return_value = browser
        events.connect.side_effect = connect_error
        if isinstance(outcome, Exception):
            events.collect.side_effect = outcome
        else:
            events.collect.return_value = dict(outcome, browser_closed=False)
        events.pages.side_effect = page_error
        events.close.side_effect = close_error

        def ports(*args, **kwargs):
            opened = (existing or events.connect.called) and not (events.close.called and not close_error)
            return {"success": True, "data": {"p": 1234} if opened else {}}

        with (
            patch("playwright.sync_api.sync_playwright", return_value=nullcontext(MagicMock())),
            patch.object(web, "publish_task_is_running", return_value=False),
            patch.object(web, "bitbrowser_post", side_effect=ports),
            patch.object(web, "comment_browser", events.connect),
            patch.object(web.message_browser, "collect", events.collect),
            patch.object(web.message_browser, "close_restored_inboxes", events.pages),
            patch.object(web, "close_comment_window", events.close),
            patch.object(web.time, "sleep"),
        ):
            result = web.collect_messages(None, {"id": "p", "seq": 325}, False, scheduled=scheduled)
        for call in events.close.call_args_list:
            self.assertEqual(call.args[0], "p")
        return result, [call[0] for call in events.method_calls]

    def test_pages_before_profile_for_all_collection_outcomes(self):
        for scheduled in (False, True):
            for outcome in (dict(complete=True), dict(complete=False, traversed=True, skipped=1, error="skip"),
                            dict(complete=False, traversed=False, error="load"), ValueError("entry")):
                with self.subTest(scheduled=scheduled, outcome=outcome):
                    result, events = self.run_window(outcome, scheduled=scheduled)
                    self.assertLess(events.index("collect"), events.index("pages"))
                    self.assertLess(events.index("pages"), events.index("close"))
                    self.assertTrue(result["page_closed"] and result["browser_closed"])
                    error = str(outcome) if isinstance(outcome, Exception) else outcome.get("error")
                    if error:
                        self.assertIn(error, result["error"])
                        self.assertFalse(result.get("complete"))

    def test_failed_connection_only_closes_profile_started_by_this_run(self):
        for existing in (False, True):
            with self.subTest(existing=existing):
                result, events = self.run_window({}, existing=existing, connect_error=RuntimeError("CDP"))
                self.assertNotIn("collect", events)
                self.assertEqual("close" in events, not existing)
                self.assertEqual(result["browser_closed"], not existing)
                self.assertIn("CDP", result["error"])

    def test_unsent_draft_prevents_profile_closure(self):
        result, events = self.run_window(dict(complete=True), page_error=ValueError("私信页有未发送的内容"))
        self.assertIn("pages", events)
        self.assertNotIn("close", events)
        self.assertFalse(result["page_closed"])
        self.assertFalse(result["browser_closed"])

    def test_disconnected_browser_is_not_assumed_closed(self):
        result, events = self.run_window(dict(complete=True), connected=False)
        self.assertFalse(result["page_closed"] or result["browser_closed"])
        self.assertIn("断开连接", result["close_error"])
        self.assertNotIn("close", events)

    def test_redirected_tab_close_retries_once_and_stops_if_still_open(self):
        browser, context = Mock(), Mock()
        browser.contexts = [context]
        page = context.new_page.return_value
        page.url = "https://www.tiktok.com/login"
        page.is_closed.return_value = False
        for retry, expected in [(None, ValueError), (ValueError(), web.message_browser.InboxCloseError)]:
            with patch.object(web.message_browser, "close_collection_page",
                              side_effect=[ValueError(), retry]) as close:
                with self.assertRaises(expected):
                    with web.message_browser.inbox(browser):
                        self.fail("跳转后不应进入会话")
                self.assertEqual(close.call_count, 2)
        result, events = self.run_window(web.message_browser.InboxCloseError("未确认私信采集页关闭"))
        self.assertFalse(result["browser_closed"] or result["page_closed"])
        self.assertNotIn("close", events)
        self.assertIn("未确认", result["close_error"])

    def test_close_error_keeps_original_collection_error(self):
        result, events = self.run_window(dict(complete=False, error="load"), close_error=RuntimeError("close"))
        self.assertLess(events.index("pages"), events.index("close"))
        self.assertTrue(result["page_closed"])
        self.assertFalse(result["browser_closed"])
        self.assertIn("load", result["error"])
        self.assertIn("close", result["close_error"])
