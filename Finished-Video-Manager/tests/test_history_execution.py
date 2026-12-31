import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import urlencode

from finished_video_manager import comment_execution as ce, comments, history_collection as hc, history_execution as he


def draft():
    return dict(owner="101", handle="shop", author="buyer", cid="123", body="How much?", created_at=10000,
                replies=0, action="reply", reply="See our store 😊", caption="Video",
                history=dict(cid="123", vid="456", url=he.HOST + "/@shop/video/456", missing=0, private=False))


def root():
    return dict(cid="123", user=dict(unique_id="buyer", uid="202"), text="How much?", create_time=10000,
                reply_comment_total=0, aweme_id="456", reply_id="0")


class HistoricalExecution(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "comments.sqlite3"
        self.item = draft()

    def test_preview_binds_source_and_does_not_authorize_submission(self):
        batch = ce.Batch()
        row = dict(**self.item, execution=None, suggestion=dict(action="reply", reply=self.item["reply"]))
        data = dict(comments=[row], accounts=[dict(owner="101", seq=10, handle="shop", name="Test", profile_id="p")])
        with patch.object(comments, "history", return_value=data):
            token = batch.prepare(self.path, ["101:123"])["token"]
            with self.assertRaises(ValueError):
                batch.start(self.path, dict(token=token), None, None)
            row["history"] = dict(row["history"], vid="457", url=he.HOST + "/@shop/video/457")
            with self.assertRaisesRegex(ValueError, "变化"):
                batch.start(self.path, dict(token=token, confirmed=True), None, None)
        for bad in [dict(cid="124"), dict(url=he.HOST + "/@other/video/456"),
                    dict(media=True), dict(private=True), dict(missing=1), dict(replied=True)]:
            with self.assertRaises(ValueError):
                he.validate(dict(self.item, history={**self.item["history"], **bad}))

    def test_refuse_stale_ambiguous_or_answered(self):
        live = dict(author="buyer", parent="0", text="How much?", created=10000, n=0, own=False, media=False)
        he.verify_thread(self.item, {"123": live})
        for bad in [{}, {"123": live, "124": live}, {"123": dict(live, text="changed")},
                    {"123": dict(live, created=9999)}, {"123": dict(live, replied=True)},
                    {"123": dict(live, n=1)}, {"123": dict(live, own=True)}, {"123": dict(live, author="other")}]:
            with self.assertRaises(ValueError):
                he.verify_thread(self.item, bad)
        self.item["replies"] = 1
        top = dict(live, n=1)
        he.verify_thread(self.item, {"123": top, "124": dict(parent="123", own=False)})
        for rows in [{"123": top}, {"123": top, "124": dict(parent="123", own=True)}]:
            with self.assertRaises(ValueError):
                he.verify_thread(self.item, rows)

    def test_only_bound_requests_match(self):
        post = Mock(method="POST", url=he.HOST + "/api/comment/publish/")
        intended = dict(aweme_id="456", reply_id="123", text=self.item["reply"])
        post.post_data = urlencode(intended)
        self.assertTrue(he.matches_request(post, self.item))
        for override in [dict(reply_id="0"), dict(aweme_id="457"), dict(text="changed"), dict(reply_to_reply_id="999")]:
            post.post_data = urlencode({**intended, **override})
            self.assertFalse(he.matches_request(post, self.item))
        post.url = he.HOST + "/api/comment/delete/"
        self.item.update(action="delete", reply="")
        post.post_data = "cid=123"
        self.assertTrue(he.matches_request(post, self.item))
        post.post_data += "&cid=124"
        self.assertFalse(he.matches_request(post, self.item))

    def test_no_studio_fallback_on_lookup_failure(self):
        browser = Mock(contexts=[Mock()])
        with patch.object(he, "locate", side_effect=ValueError("账号不符")), patch.object(comments, "read_studio") as studio:
            ce.process(self.path, browser, self.item)
            studio.assert_not_called()
        browser.contexts[0].new_page.return_value.close.assert_called_once()
        self.assertEqual(self.state(), "skipped")

    def test_partial_last_page_cannot_submit(self):
        page = Mock(url=self.item["history"]["url"])
        def incomplete(page, item, video, responses, out):
            out.update(complete=True, total=3)
            return "partial"
        with patch.object(hc, "verify"), patch.object(hc, "open_video"), \
                patch.object(hc, "_read", side_effect=incomplete), patch.object(he, "locate_cell") as cell:
            with self.assertRaisesRegex(ValueError, "完整核对"):
                he.locate(page, self.item)
            cell.assert_not_called()

    def test_unrelated_delete_stops_before_menu(self):
        page, cell, mark = Mock(), Mock(), Mock()
        page.locator.return_value.count.return_value = 0
        page.get_by_text.return_value.filter.return_value.count.return_value = 1
        self.item.update(action="delete", reply="")
        with patch.object(he, "locate", return_value=cell), self.assertRaisesRegex(ValueError, "其他删除"):
            he.execute(page, self.item, ce.LABELS["delete"], mark)
        cell.hover.assert_not_called()
        mark.assert_not_called()

    def test_challenge_stops_the_window_and_closes_the_tab(self):
        browser = Mock(contexts=[Mock()])
        with patch.object(hc, "verify"), patch.object(hc, "open_video", side_effect=RuntimeError("要求验证")):
            with self.assertRaisesRegex(ValueError, "要求验证"):
                ce.process(self.path, browser, self.item)
        browser.contexts[0].new_page.return_value.close.assert_called_once()

    def state(self):
        db = comments.database(self.path)
        try:
            return db.execute("SELECT state FROM comment_actions").fetchone()[0]
        finally:
            db.close()

    def test_offline_reply(self):
        self.simulate()

    def test_offline_delete(self):
        self.item.update(action="delete", reply="")
        self.simulate()

    def test_offline_wrong_receipt_blocks_retry(self):
        self.simulate(wrong=True)
        with self.assertRaises(ValueError):
            ce.record(self.path, self.item, "uncertain", "retry")

    def simulate(self, wrong=False):
        from playwright.sync_api import sync_playwright

        html = """<!doctype html><meta charset="UTF-8">
        <div data-tt-cv="comment-item">
          <div data-e2e="comment-username-1"><a href="/@other">Other</a></div>
          <span data-e2e="comment-level-1">How much?</span>
          <div data-e2e="comment-username-2"><a href="/@buyer">Buyer</a></div>
        </div>
        <div data-tt-cv="comment-item" id="main">
          <div data-e2e="comment-username-1"><a href="/@buyer">Buyer</a></div>
          <span data-e2e="comment-level-1">How much?</span>
          <p data-e2e="comment-reply-1" onclick="editor.hidden=false">Reply</p>
          <div aria-haspopup="dialog" aria-expanded="false" onmouseenter="menu.hidden=false;this.setAttribute('aria-expanded','true')"><svg width="20" height="20"></svg></div>
        </div>
        <div id="menu" hidden role="dialog"><span onclick="menu.hidden=true;modal.showModal()">Delete</span></div>
        <dialog id="modal" role="dialog"><button onclick="removeComment()">Delete</button></dialog>
        <div hidden id="editor" data-e2e="comment-input">
          <div id="field" contenteditable="true"></div>
          <button data-e2e="comment-post" onclick="submitReply()">Post</button>
        </div>
        <script>
        fetch('/api/comment/list/?aweme_id=999');
        fetch('/api/comment/list/?aweme_id=456');
        function submitReply(){
          fetch('/api/comment/publish/', {method:'POST',body:'reply_id=0'}).catch(()=>{});
          fetch('/api/comment/publish/', {method:'POST', body:new URLSearchParams({
            aweme_id:'456', reply_id:'123', text:field.innerText})});
        }
        async function removeComment(){
          await fetch('/api/comment/delete/', {method:'POST', body:'cid=123'});
          main.remove();
        }
        </script>"""
        posts = []

        def respond(route):
            req = route.request
            if req.url == self.item["history"]["url"]:
                return route.fulfill(content_type="text/html", body=html)
            if req.url == comments.STUDIO:
                return route.fulfill(content_type="text/html", body="<script>fetch('/tiktokstudio/api/web/user')</script>")
            if req.url.endswith(comments.USER):
                return route.fulfill(json={"userId": "101", "userBaseInfo": {
                    "UserProfile": {"UserBase": {"UniqId": "shop"}}}})
            if req.url == he.HOST + "/@shop":
                return route.fulfill(content_type="text/html", body="""
                    <button data-e2e="edit-profile-entrance">Edit profile</button>
                    <a href="/@shop/video/456">Video</a>
                    <script>fetch('/api/post/item_list/')</script>""")
            if req.url.endswith(hc.POSTS):
                return route.fulfill(json=dict(status_code=0, hasMore=False, itemList=[dict(
                    id="456", stats=dict(commentCount=1), author=dict(uniqueId="shop", id="101"))]))
            if hc.TOP in req.url:
                comment = root() if req.url.endswith("456") else dict(root(), aweme_id="999", cid="987")
                return route.fulfill(json=dict(status_code=0, has_more=0, total=1, comments=[comment]))
            if req.method == "POST":
                posts.append(req.url)
                return route.fulfill(json=dict(status_code=0, comment=dict(
                    cid="555", user=dict(uid="101"), aweme_id="456", text=self.item["reply"],
                    reply_id="999" if wrong else "123")))
            route.abort()

        with sync_playwright() as pw:
            browser = pw.chromium.launch(proxy={"server": "http://127.0.0.1:1"})
            context = browser.new_context(service_workers="block")
            context.route("**/*", respond)
            ce.process(self.path, browser, self.item)
            self.assertEqual(context.pages, [])
            browser.close()
        self.assertEqual(len(posts), 1)
        self.assertEqual(self.state(), "uncertain" if wrong else "done")


if __name__ == "__main__":
    unittest.main()
