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
    def test_only_standalone_emoji_reactions_are_ignored(self):
        for text in ("❤", "♥️ ☺", "👍🏽", "👨‍👩‍👧‍👧", "🇲🇾", "[Senyum][Merayu][Terkejut]💃"):
            self.assertTrue(comments.emoji_only(text), text)
        for text in ("", "  ", "\ufe0f", "好👍", "1", "3😂", "❤️!", "@🥰", "[order]", ","):
            self.assertFalse(comments.emoji_only(text), text)

    def test_studio_ignores_empty_comments_with_or_without_media(self):
        from finished_video_manager import comment_drafts

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "comments.sqlite3"
            profile = {"id": "p", "seq": 1, "name": "window"}
            data = feed("1", "2", "3", "4")
            a, b, c, d = data["comments"]
            del a["text"]
            b.update(text="  ", imageList=["image"])
            c.update(text="Price?", imageList=["image"])
            d.update(text=",")

            def sync():
                media = set()
                rows, _ = comments.parse_page(data, media=media)
                comments.save(path, profile, "a", "first", rows, True, media)
                return {r["cid"]: r for r in comments.history(path)["comments"]}

            first = sync()
            for cid in ("1", "2"):
                self.assertEqual(first[cid]["execution"]["state"], "ignored")
                self.assertIn("非文字", first[cid]["execution"]["detail"])
            self.assertIsNone(first["3"]["execution"])
            self.assertIsNone(first["4"]["execution"])
            self.assertEqual(sync()["2"]["execution"], first["2"]["execution"])
            comment_drafts.change(path, "edit", dict(first["2"], action="reply", reply="Hi"))
            a["text"] = "Price?"
            again = sync()
            self.assertIsNone(again["1"]["execution"])
            self.assertIsNone(again["2"]["execution"])
            self.assertEqual(again["2"]["suggestion"]["reply"], "Hi")

    def test_studio_ignores_emoji_locally_and_preserves_manual_override(self):
        from finished_video_manager import comment_drafts

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "comments.sqlite3"
            profile = {"id": "p", "seq": 1, "name": "window"}
            data = feed("1", "2", "3")
            for item in data["comments"]:
                item["text"] = "🥰"
            data["comments"][1]["imageList"] = ["image"]
            media = set()
            rows, _ = comments.parse_page(data, media=media)
            def sync():
                comments.save(path, profile, "a", "first", rows, True, media)
                return {r["cid"]: r for r in comments.history(path)["comments"]}
            first = sync()
            self.assertEqual(first["1"]["execution"]["state"], "ignored")
            self.assertIsNone(first["2"]["execution"])
            comment_drafts.change(path, "edit", dict(first["1"], action="reply", reply="Hi"))
            rows["3"] = ("guest", "Price? 🥰", "product", 1730000000, 2)
            again = sync()
            self.assertIsNone(again["1"]["execution"])
            self.assertEqual(again["1"]["suggestion"]["reply"], "Hi")
            self.assertIsNone(again["3"]["execution"])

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
        page.is_closed.assert_called_once()
        context.close.assert_not_called()
        browser.close.assert_not_called()

    def test_no_window_close_when_collection_tab_still_open(self):
        page = Mock()
        page.is_closed.return_value = False
        with self.assertRaisesRegex(ValueError, "采集标签页关闭"):
            comments.close_collection_page(page)
        page.close.assert_called_once()

    def test_sync_verifies_temporary_tab_before_closing_window(self):
        original, page = Mock(), Mock()
        context = Mock(pages=[original])
        context.new_page.return_value = page
        profile = {"id": "selected", "name": "window"}
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(web, "DATA_ROOT", Path(tmp)), \
             patch.object(web, "comment_profiles", return_value=[profile]), \
             patch("playwright.sync_api.sync_playwright"), \
             patch.object(web, "comment_browser", return_value=Mock(contexts=[context])), \
             patch.object(comments, "read_studio", return_value=("owner", "handle", {}, True)) as read, \
             patch.object(web, "close_comment_window") as close_window:
            page.is_closed.return_value = False
            with self.assertRaisesRegex(ValueError, "采集标签页关闭"):
                web.sync_comments("selected")
            close_window.assert_not_called()
            page.reset_mock()
            page.is_closed.return_value = True

            def check_order(profile_id):
                read.assert_called_with(page, media=set())
                page.close.assert_called_once()
                page.is_closed.assert_called_once()

            close_window.side_effect = check_order
            self.assertTrue(web.sync_comments("selected")["browser_closed"])
            close_window.assert_called_once_with("selected")
            original.close.assert_not_called()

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
