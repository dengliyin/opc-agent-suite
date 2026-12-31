import json
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

from finished_video_manager import comment_execution as ce, comments


REPLY = "Makasih sudah mampir, Kak! 👍"
ROW = ("pitajengyuni", "Bagus 👍👍👍", "video", 123, 0)


class CommentExecutionTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "comments.sqlite3"
        comments.save(self.path, {"id": "p", "seq": 300, "name": "test"},
                      "account", "reggibueno", {"12345": ROW}, True)
        self.keys = ["account:12345"]
        self.batch = ce.Batch()
        self.lock = threading.Lock()
        self.draft()

    def draft(self, action="reply", text=REPLY):
        key = comments.review_key(comments.history(self.path)["comments"][0])
        self.path.with_name("comment_suggestions.json").write_text(
            json.dumps({key: {"action": action, "reply": text}}))

    def test_reject_invalid_or_changed_plan(self):
        for keys in ([], ["other:12345"], self.keys * 2, [{}]):
            with self.assertRaises(ValueError):
                self.batch.prepare(self.path, keys)
        plan = self.batch.prepare(self.path, self.keys)
        for payload in ({"confirmed": True}, {"token": plan["token"]},
                        {"confirmed": "true", "token": plan["token"]}):
            with self.assertRaises(ValueError):
                self.batch.start(self.path, payload, self.lock, None)
        self.draft(text="changed")
        with self.assertRaisesRegex(ValueError, "变化"):
            self.batch.start(self.path, dict(token=plan["token"], confirmed=True), self.lock, None)
        for action, text in (("reply", "👍" * 76), ("delete", "x"), ("review", ""), ("reply", "")):
            self.draft(action, text)
            with self.assertRaises(ValueError):
                self.batch.prepare(self.path, self.keys)
        self.assertFalse(self.lock.locked())

    def test_expired_or_reused_confirmation(self):
        plan = self.batch.prepare(self.path, self.keys)
        with patch.object(ce.time, "monotonic", return_value=float("inf")), self.assertRaises(ValueError):
            self.batch.start(self.path, dict(token=plan["token"], confirmed=True), self.lock, None)
        plan = self.batch.prepare(self.path, self.keys)
        payload = dict(token=plan["token"], confirmed=True)
        window = Mock(side_effect=ValueError("unavailable"))
        self.batch.start(self.path, payload, self.lock, window)
        self.assertTrue(self.lock.acquire(timeout=3))
        self.lock.release()
        self.assertEqual(self.result()["state"], "skipped")
        with self.assertRaises(ValueError):
            self.batch.start(self.path, payload, self.lock, window)
        window.assert_called_once()

    def result(self):
        return comments.history(self.path)["comments"][0]["execution"]

    def test_log_survives_restart_and_keeps_previous_batches(self):
        self.assertEqual(self.batch.logs(self.path)["batches"], [])
        self.batch.status = dict(running=True, processed=0, total=2, windows=[])
        self.batch.save_log(self.path)
        self.assertTrue(self.batch.logs(self.path)["batches"][0]["running"])
        self.batch.status.update(running=False, processed=2, windows=["#300 窗口已关闭"])
        self.batch.save_log(self.path)
        next_batch = ce.Batch()
        next_batch.status = dict(running=True, processed=1, total=3, windows=[])
        next_batch.save_log(self.path)
        latest, first = ce.Batch().logs(self.path)["batches"]
        self.assertTrue(latest["interrupted"])
        self.assertFalse(latest["running"])
        self.assertEqual(first["windows"], ["#300 窗口已关闭"])
        self.assertEqual(first["processed"], 2)

    def test_live_mismatch_never_reaches_submit(self):
        item, = ce.build_plan(self.path, self.keys)
        rows = {"12345": ROW}
        for feed in [("other", "reggibueno", rows, True), ("account", "reggibueno", rows, False),
                     ("account", "reggibueno", {}, True), ("account", "reggibueno", dict(rows, b=ROW), True),
                     ("account", "reggibueno", {"12345": ROW[:-1] + (1,)}, True)]:
            with self.assertRaises(ValueError):
                ce.locate_cell(None, item, feed)

    def test_submission_uncertain_after_interrupt(self):
        item, = ce.build_plan(self.path, self.keys)
        def interrupt(page, row, cell, mark):
            mark()
            raise TimeoutError()
        with patch.object(comments, "read_studio"), patch.object(ce, "locate_cell"), patch.object(
                ce, "submit", side_effect=interrupt):
            ce.process(self.path, Mock(contexts=[Mock()]), item)
        ce.record(self.path, item, "skipped", "late error")
        self.assertEqual(self.result()["state"], "uncertain")
        with self.assertRaises(ValueError):
            ce.record(self.path, item, "uncertain", "again")
        with self.assertRaises(ValueError):
            ce.build_plan(self.path, self.keys)

    def test_offline_studio_reply(self):
        self.simulate("reply")

    def test_offline_studio_filipino_reply(self):
        self.simulate("reply", filipino=True)

    def test_offline_studio_delete(self):
        self.draft("delete", "")
        self.simulate("delete")

    def simulate(self, action, filipino=False):
        from playwright.sync_api import sync_playwright

        posts = []
        html = """<!doctype html><meta charset="UTF-8">
        <div id="cell" data-tt="components_CommentCell_FlexColumn">
          <div data-tt="components_MessageCell_Container">
            <a data-tt="components_MessageCell_a" href="/@pitajengyuni">pitajengyuni</a>
            <div data-tt="components_MessageCell_FlexRow_3">
              <span data-tt="components_MessageCell_TruncateText">Bagus 👍👍👍</span>
            </div>
            <span onclick="editor.hidden=false">Jawab</span>
            <span onclick="modal.showModal()">Hapus</span>
          </div>
          <div hidden id="editor" data-tt="components_CommentInputEditor_FlexRow">
            <textarea id="comment-input" maxlength="150"></textarea>
            <button data-tt="components_CommentInputEditor_TUXButton" onclick="post('reply')">↑</button>
          </div>
        </div>
        <dialog id="modal" role="dialog"><button onclick="post('delete')">Hapus</button></dialog>
        <script>
        fetch('/tiktokstudio/api/web/user');fetch('/tiktokstudio/api/web/commentsV2');
        async function post(action){
          await fetch('/tiktokstudio/api/web/comment/'+action, {method:'POST',
            body:JSON.stringify({commentId:'12345',text:document.querySelector('textarea').value})});
          if(action==='delete')cell.remove();
        }
        </script>"""
        if filipino:
            html = html.replace("Jawab", "Sumagot").replace("Hapus", "I-delete")

        def respond(route):
            req = route.request
            if req.url == comments.STUDIO:
                return route.fulfill(content_type="text/html", body=html)
            if req.url.endswith(comments.USER):
                return route.fulfill(json={"userId": "account", "userBaseInfo": {
                    "UserProfile": {"UserBase": {"UniqId": "reggibueno"}}}})
            if req.url.endswith(comments.FEED):
                return route.fulfill(json={"hasMore": False, "comments": [{
                    "commentId": "12345", "user": {"uniqueId": ROW[0]}, "text": ROW[1],
                    "item": {"desc": ROW[2]}, "createTime": ROW[3]}]})
            if req.method == "POST":
                posts.append((req.url.split("/")[-1], json.loads(req.post_data)))
                return route.fulfill(json={"statusCode": 0, "comment": {"commentId": "67890", "text": REPLY}})
            route.abort()

        @contextmanager
        def window(item):
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                context = browser.new_context(service_workers="block")
                context.route("**/*", respond)
                try:
                    yield browser
                finally:
                    browser.close()

        plan = self.batch.prepare(self.path, self.keys)
        self.assertFalse(posts)
        self.batch.start(self.path, dict(token=plan["token"], confirmed=True), self.lock, window)
        self.assertTrue(self.lock.acquire(timeout=25))
        self.lock.release()
        self.assertEqual(posts, [(action, {"commentId": "12345", "text": REPLY if action == "reply" else ""})],
                         self.batch.status)
        self.assertEqual(self.result()["state"], "done")
        self.assertEqual(self.batch.status["windows"], ["#300 窗口已关闭"])
        entry, = ce.Batch().logs(self.path)["batches"]
        self.assertEqual(entry["counts"], {"done": 1})
        self.assertEqual(entry["windows"], self.batch.status["windows"])
        self.assertFalse(entry["running"])
        with self.assertRaises(ValueError):
            ce.build_plan(self.path, self.keys)
