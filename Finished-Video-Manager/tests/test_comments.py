import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from finished_video_manager import comments, web


def feed(*ids, more=False):
    return {"hasMore": more, "comments": [
        {"commentId": cid, "text": "same", "user": {"uniqueId": "guest"},
         "createTime": 1730000000, "item": {"desc": "product"}, "replyCount": 2}
        for cid in ids
    ]}


class CommentsTest(unittest.TestCase):
    def test_local_suggestions_are_bound_to_the_saved_comment(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "comments.sqlite3"
            reviews = db.with_name("comment_suggestions.json")
            profile = {"id": "p", "seq": 1, "name": "window"}
            rows, _ = comments.parse_page(feed("1"))
            comments.save(db, profile, "a", "first", rows, True)
            row = comments.history(db)["comments"][0]
            draft = {"action": "reply", "reply": "Hello"}
            reviews.write_text(json.dumps({comments.review_key(row): draft}))
            comments.save(db, profile, "b", "second", rows, True)
            items = {r["owner"]: r for r in comments.history(db)["comments"]}
            self.assertEqual(items["a"]["suggestion"], draft)
            self.assertIsNone(items["b"]["suggestion"])
            changed = feed("1")
            changed["comments"][0]["text"] = "changed"
            comments.save(db, profile, "a", "first", comments.parse_page(changed)[0], True)
            self.assertTrue(all(r["suggestion"] is None for r in comments.history(db)["comments"]))
            reviews.write_text("{")
            result = comments.history(db)
            self.assertTrue(result["review_error"])
            self.assertEqual(len(result["comments"]), 2)

    def test_account_scoped_history_and_refresh(self):
        profile = {"id": "p", "seq": 1, "name": "window"}
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "comments.sqlite3"
            rows, _ = comments.parse_page(feed("1", "2"))
            self.assertEqual(comments.save(db, profile, "a", "first", rows, True)["added"], 2)
            update = feed("1")
            update["comments"][0]["replyCount"] = 5
            rows, _ = comments.parse_page(update)
            self.assertEqual(comments.save(db, profile, "a", "first", rows, False)["added"], 0)
            self.assertEqual(comments.save(db, profile, "b", "second", rows, True)["added"], 1)
            comments.save(db, profile, "b", "second", {}, True)
            data = comments.history(db)
            self.assertEqual(len(data["accounts"]), 2)
            self.assertEqual(len(data["comments"]), 3)
            self.assertEqual(sum(c["replies"] for c in data["comments"]), 12)

    def test_empty_feed_distinct_from_errors(self):
        self.assertEqual(comments.parse_page(feed()), ({}, False))
        for invalid in ({}, {"statusCode": 1}, feed(""), {"comments": [], "hasMore": "false"}):
            with self.assertRaises(ValueError):
                comments.parse_page(invalid)

    def test_only_temporary_tab_is_used_and_closed(self):
        context = Mock()
        browser = Mock(contexts=[context])
        page = context.new_page.return_value
        with patch.object(comments, "read_studio", side_effect=ValueError):
            with self.assertRaises(ValueError):
                comments.collect(browser)
        page.close.assert_called_once()
        context.close.assert_not_called()
        browser.close.assert_not_called()

    def test_only_reply_mode_selects_unreplied_and_discards_initial_rows(self):
        page = Mock()
        def emit(path, data):
            response = Mock(url="https://www.tiktok.com" + path)
            response.json.return_value = data
            page.on.call_args.args[1](response)

        def initial(*args, **kwargs):
            emit(comments.USER, {"userId": "123", "userBaseInfo": {
                "UserProfile": {"UserBase": {"UniqId": "creator"}}}})
            emit(comments.FEED, feed("a", more=True))

        page.goto.side_effect = initial
        page.evaluate.side_effect = lambda script: emit(comments.FEED, feed("a", "b"))
        owner, handle, rows, complete = comments.read_studio(page)
        self.assertEqual((owner, handle, set(rows), complete), ("123", "creator", {"a", "b"}, True))
        self.assertEqual(rows["a"], ("guest", "same", "product", 1730000000, 2))
        page.locator.assert_not_called()

        control = page.locator.return_value.first
        control.inner_text.return_value = "All comments"
        option = page.locator.return_value.filter.return_value
        option.click.side_effect = lambda: emit(comments.FEED, feed("b"))
        page.evaluate.reset_mock()
        _, _, rows, complete = comments.read_studio(page, unreplied=True)
        self.assertTrue(complete)
        self.assertEqual(set(rows), {"b"})
        control.click.assert_called_once()
        option.click.assert_called_once()
        page.evaluate.assert_not_called()

    def test_only_known_tiktok_profiles(self):
        with patch.object(web, "list_bitbrowser_profiles", return_value={"profiles": [
            {"id": "ig", "platform": "https://www.instagram.com"},
            {"id": "tt", "platform": "https://www.tiktok.com/tiktokstudio/content"},
        ]}), patch.object(web, "bitbrowser_post") as post:
            self.assertEqual([x["id"] for x in web.comment_profiles()], ["tt"])
            with self.assertRaises(ValueError):
                web.sync_comments("ig")
            post.assert_not_called()

    def test_sync_closes_only_the_selected_window_after_saving(self):
        profile = {"id": "selected", "seq": 300, "name": "window"}
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(web, "DATA_ROOT", Path(tmp)), \
             patch.object(web, "comment_profiles", return_value=[profile]), \
             patch("playwright.sync_api.sync_playwright"), \
             patch.object(web, "connect_bitbrowser_cdp"), \
             patch.object(comments, "collect") as collect, \
             patch.object(web, "bitbrowser_post") as post:
            ports = {"other": 1234}

            def bitbrowser(path, payload, **kwargs):
                if path == "/browser/ports":
                    return {"success": True, "data": ports}
                self.assertEqual(path, "/browser/close")
                self.assertEqual(payload, {"id": "selected"})
                saved = comments.history(Path(tmp) / "comments.sqlite3")
                self.assertEqual(saved["accounts"][0]["profile_id"], "selected")
                ports.pop("selected", None)
                return {"success": True}

            post.side_effect = bitbrowser
            collect.return_value = ("owner", "handle", {}, True)
            for already_open in (False, True):
                if already_open:
                    ports["selected"] = 5678
                post.reset_mock()
                result = web.sync_comments("selected")
                self.assertTrue(result["browser_closed"])
                self.assertEqual(sum(c.args[0] == "/browser/close" for c in post.call_args_list), 1)
                self.assertEqual(ports, {"other": 1234})

            post.reset_mock()
            collect.return_value = ("owner", "handle", {}, False)
            self.assertFalse(web.sync_comments("selected")["browser_closed"])
            collect.side_effect = ValueError("未登录")
            with self.assertRaises(ValueError):
                web.sync_comments("selected")
            self.assertFalse(any(c.args[0] == "/browser/close" for c in post.call_args_list))

            collect.side_effect = None
            collect.return_value = ("owner", "handle", {}, True)
            with patch.object(web, "close_bitbrowser_profile", side_effect=RuntimeError("关闭失败")):
                result = web.sync_comments("selected")
            self.assertTrue(result["complete"])
            self.assertFalse(result["browser_closed"])
            self.assertTrue(result["close_error"])
