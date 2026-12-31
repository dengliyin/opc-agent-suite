from contextlib import nullcontext
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from finished_video_manager import messages as dm, message_browser as browser

PROFILE = dict(seq=325, name="MY-shop-A-main", id="p")
CID = "0:1:11:22"


class Flow(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "comments.sqlite3"
        self.batch = dm.Batch()
        self.lock = threading.Lock()
        dm.bind(self.path, PROFILE, "11", "shop")
        self.chat = dict(peer_name="A", peer_handle="@buyer", conv_id=CID,
                         messages=[dict(sender="peer", sent_at=100, msg_type="text",
                                        content_text="Harga?", msg_hash="a", media_ref="")])
        dm.save(self.path, "11", "shop", self.chat)
        dm.suggest(self.path, self.thread(), dict(intent="询价", suggested_action="reply",
                   translations=["多少钱？"], draft_reply="Hai", draft_reply_zh="您好"))

    def thread(self):
        return dm.history(self.path)["threads"][0]

    def request(self, action, body, collect=None):
        return self.batch.request(self.path, action, body, self.lock,
                                  lambda: [PROFILE, dict(PROFILE, id="q", seq=326)], collect,
                                  lambda _: nullcontext(None))

    def wait(self):
        self.assertTrue(self.lock.acquire(timeout=5))
        self.lock.release()

    def test_dedup_edit_invalidates_preview_and_ignore(self):
        self.assertFalse(dm.save(self.path, "11", "shop", self.chat))
        t = self.thread()
        self.assertEqual(t["messages"][0]["content_zh"], "多少钱？")
        key = dict(id=t["id"], revision=t["revision"])
        preview = self.request("preview", {"keys": [key]})
        self.request("edit", dict(key, draft_reply="Apa?", draft_reply_zh="什么？"))
        with self.assertRaises(ValueError):
            self.request("execute", dict(token=preview["token"], confirmed=True))
        self.request("ignore", dict(key, revision=self.thread()["revision"]))
        self.assertFalse(dm.save(self.path, "11", "shop", self.chat))
        self.assertEqual(self.thread()["status"], "ignored")
        self.chat["messages"].append(dict(self.chat["messages"][0], sent_at=110, msg_hash="b"))
        dm.save(self.path, "11", "shop", self.chat)
        self.assertEqual(self.thread()["status"], "pending")

    def test_manual_skipped_chat_can_continue_after_verified_closure(self):
        def collect(path, p, full):
            if p["seq"] == 325:
                return dict(complete=False, traversed=True, skipped=1, error="跳过 1 个会话",
                            page_closed=True, browser_closed=True)
            return dict(complete=True, page_closed=True, browser_closed=True)
        self.request("sync", {"ids": ["p", "q"]}, collect)
        self.wait()
        rows = self.batch.logs(self.path)["collections"][0]["windows"]
        self.assertIn("跳过", rows[0]["error"])
        self.assertTrue(rows[1]["browser_closed"])

    def test_full_scan_requires_explicit_manual_choice(self):
        collect = Mock(return_value=dict(complete=True, page_closed=True, browser_closed=True))
        for options, expected in [({}, False), ({"full": True}, True),
                                  ({"scheduled": True, "full": True}, False)]:
            self.request("sync", dict(ids=["p"], **options), collect)
            self.wait()
            self.assertIs(collect.call_args.args[2], expected)
            self.assertIs(self.batch.logs(self.path)["collections"][0]["full"], expected)

    def test_scheduled_collect_waits_for_close_in_window_order_and_continues_after_skips(self):
        opened, closed = threading.Event(), threading.Event()
        calls = []

        def collect(path, profile, full, *, scheduled):
            calls.append((profile["seq"], scheduled, full))
            if profile["seq"] == 325:
                opened.set()
                closed.wait(timeout=3)
                return dict(complete=False, traversed=True, skipped=1, error="跳过 1 个会话",
                            browser_closed=True, page_closed=True)
            return dict(complete=True, browser_closed=True, page_closed=True)

        self.batch.request(self.path, "sync", dict(ids=["q", "p"], scheduled=True), self.lock,
                           lambda: [dict(PROFILE, id="q", seq=326), PROFILE], collect, None)
        try:
            self.assertTrue(opened.wait(timeout=2))
            self.assertEqual(calls, [(325, True, False)])
        finally:
            closed.set()
            self.wait()
        self.assertEqual(calls, [(325, True, False), (326, True, False)])
        log = self.batch.logs(self.path)["collections"][0]
        self.assertFalse(log.get("error"))
        self.assertEqual(log["windows"][0]["skipped"], 1)
        self.assertTrue(log["windows"][1]["complete"])

    def test_scheduled_collect_stops_on_unconfirmed_cleanup_or_exception(self):
        for result in (dict(complete=True, browser_closed=True, page_closed=False),
                       dict(complete=True, browser_closed=False, page_closed=True),
                       dict(complete=False, traversed=False, skipped=2, error="未完成请求列表"),
                       ValueError("采集异常")):
            with self.subTest(result=result):
                collect = Mock(side_effect=[result])
                self.request("sync", dict(ids=["p", "q"], scheduled=True), collect)
                self.wait()
                collect.assert_called_once()
                log = self.batch.logs(self.path)["collections"][0]
                self.assertTrue(log["error"])
                self.assertEqual(log["unprocessed"], [326])
                self.assertEqual([row["seq"] for row in log["windows"]], [325])

    def test_manual_collection_stops_on_entry_or_cleanup_failure(self):
        for result in (dict(complete=True, page_closed=True, browser_closed=False, close_error="未确认关窗"),
                       dict(complete=False, page_closed=True, browser_closed=True, error="私信页已跳转"),
                       ValueError("无法确认窗口状态")):
            with self.subTest(result=result):
                collect = Mock(side_effect=[result])
                self.request("sync", {"ids": ["p", "q"]}, collect)
                self.wait()
                collect.assert_called_once()
                log = self.batch.logs(self.path)["collections"][0]
                self.assertEqual(log["unprocessed"], [326])
                self.assertIn("手动采集停在 #325", log["error"])

    def test_last_tab_can_exit_profile_but_bad_ports_never_confirm_closure(self):
        from finished_video_manager import web
        for ports in ({"success": False}, {"success": True, "data": {"p": 123}},
                      {"success": True, "data": {}}):
            with patch.object(web, "close_bitbrowser_profile", side_effect=RuntimeError("关窗失败")), \
                    patch.object(web, "bitbrowser_post", return_value=ports) as check:
                if ports.get("data") == {}:
                    web.close_comment_window("p", scheduled_inbox=True)
                else:
                    with self.assertRaisesRegex(RuntimeError, "关窗失败"):
                        web.close_comment_window("p", scheduled_inbox=True)
                check.assert_called_once_with("/browser/ports", {}, timeout=3)

    def execute(self, submit, recheck=None):
        t = self.thread()
        key = dict(id=t["id"], revision=t["revision"])
        preview = self.request("preview", {"keys": [key]})
        with self.assertRaises(ValueError):
            self.request("execute", dict(token=preview["token"]))
        payload = dict(token=preview["token"], confirmed=True)
        with patch.object(browser, "inbox", return_value=nullcontext(None)), patch.object(browser, "send", submit), \
                patch.object(browser, "recheck", side_effect=recheck, return_value=0):
            self.request("execute", payload)
            self.wait()
        with self.assertRaises(ValueError):
            self.request("execute", payload)

    def test_uncertain_never_retries(self):
        def submit(box, t, mark):
            mark()
            raise TimeoutError()
        self.execute(submit, lambda engine, group, store, active, known: store(self.chat))
        t = self.thread()
        self.assertEqual((t["status"], t["needs_sync"]), ("review", 2))
        with self.assertRaises(ValueError):
            self.request("regenerate", t)

    def test_new_self_bubble_and_next_incoming(self):
        def submit(box, t, mark):
            mark()
            self.chat["messages"].append(dict(self.chat["messages"][0], sender="self",
                sent_at=120, msg_hash="b", content_text="Hai"))
            return self.chat
        self.execute(submit)
        t = self.thread()
        self.assertEqual((t["status"], t["replied_at"]), ("replied", 120))
        self.assertEqual(t["messages"][-1]["content_zh"], "您好")
        self.assertEqual(self.batch.logs(self.path)["batches"][0]["counts"]["replied"], 1)
        self.chat["messages"].append(dict(self.chat["messages"][0], sent_at=130, msg_hash="c"))
        dm.save(self.path, "11", "shop", self.chat)
        self.assertEqual(self.thread()["status"], "pending")

    def test_stale_and_limits(self):
        def submit(box, t, mark):
            raise browser.Stale("需重新采集")
        dm.save(self.path, "11", "shop", dict(self.chat, peer_handle="@other", conv_id="0:1:11:33"))
        other = self.thread()
        dm.suggest(self.path, other, dict(intent="询价", suggested_action="reply",
                   translations=["多少钱？"], draft_reply="Hai", draft_reply_zh="您好"))
        with patch.object(dm, "limit", return_value=1), self.assertRaisesRegex(ValueError, "上限"):
            dm.plan(self.path, [dict(id=x["id"], revision=x["revision"]) for x in dm.history(self.path)["threads"]])
        self.execute(submit)
        self.assertEqual(self.thread()["needs_sync"], 1)

    def test_final_sync_saves_same_minute_reply_once_before_closing_each_profile(self):
        from contextlib import contextmanager
        events = []
        other = dict(self.chat, conv_id="0:1:12:22")
        dm.bind(self.path, dict(PROFILE, id="q", seq=326), "12", "shop2")
        dm.save(self.path, "12", "shop2", other)
        dm.suggest(self.path, self.thread(), dict(intent="询价", suggested_action="reply",
                   translations=["多少钱？"], draft_reply="Hai", draft_reply_zh="您好"))
        keys = [dict(id=t["id"], revision=t["revision"]) for t in dm.history(self.path)["threads"]]

        @contextmanager
        def window(item):
            owner = item["account_id"]
            events.append(("open", owner))
            yield owner
            events.append(("close", owner))

        def reply(owner, t, mark):
            events.append(("send", owner))
            mark()
            return transcript(owner, immediate=owner == "12")

        def transcript(owner, immediate):
            chat = self.chat if owner == "11" else other
            first = chat["messages"][0]
            rows = [first, dict(first, sender="self", msg_hash="b", content_text="Hai")]
            if immediate:
                rows.append(dict(first, msg_hash="c", content_text="Thanks"))
            return dict(chat, messages=rows)

        def recheck(owner, group, store, active, known):
            events.append(("check", owner))
            store(transcript(owner, True))
            store(transcript(owner, True))
            store(dict(transcript(owner, False), messages=self.chat["messages"]))
            return 0

        preview = self.request("preview", {"keys": keys})
        with patch.object(browser, "inbox", side_effect=lambda engine: nullcontext(engine)), \
                patch.object(browser, "send", side_effect=reply), patch.object(browser, "recheck", side_effect=recheck):
            self.batch.request(self.path, "execute", dict(token=preview["token"], confirmed=True),
                               self.lock, None, None, window)
            self.wait()
        self.assertEqual(events, [(action, owner) for owner in ("11", "12")
                                  for action in ("open", "send", "check", "close")])
        result = dm.history(self.path, pending=True)
        self.assertEqual(len(result["threads"]), 2)
        for t in result["threads"]:
            self.assertEqual((t["status"], t["draft_reply"], t["last_msg_preview"]), ("pending", "", "Thanks"))
            self.assertEqual([m["msg_hash"] for m in t["messages"]], ["a", "b", "c"])
            self.assertEqual(t["messages"][1]["content_zh"], "您好")
        self.assertTrue(all(a["checkpoint"] == 0 for a in result["accounts"]))
        log = self.batch.logs(self.path)["batches"][0]
        self.assertEqual((log["counts"]["replied"], log["processed"]), (2, 2))
        self.assertEqual(sum("同步 1 个会话" in s for s in log["windows"]), 2)

    def test_recheck_failure_does_not_undo_receipt(self):
        def submit(box, t, mark):
            mark()
            row = dict(self.chat["messages"][0], sender="self", msg_hash="b", content_text="Hai")
            return dict(self.chat, messages=self.chat["messages"] + [row])
        self.execute(submit, ValueError("登录账号不一致"))
        self.assertEqual(self.thread()["status"], "replied")
        log = self.batch.logs(self.path)["batches"][0]
        self.assertEqual(log["counts"], dict(replied=1, review=0, failed=0))
        self.assertIn("登录账号不一致", log["windows"][-1])

    def test_two_recipient_batch_spaces_out_submissions(self):
        self.check_two_recipients(in_requests=False)

    def test_batch_restores_main_list_after_request(self):
        self.check_two_recipients(in_requests=True)

    def check_two_recipients(self, in_requests):
        dm.save(self.path, "11", "shop", dict(self.chat, peer_handle="@other", conv_id="0:1:11:33"))
        dm.suggest(self.path, self.thread(), dict(intent="询价", suggested_action="reply",
                   translations=["多少钱？"], draft_reply="Hai", draft_reply_zh="您好"))
        keys = [dict(id=t["id"], revision=t["revision"]) for t in dm.history(self.path)["threads"]]
        plan = self.request("preview", dict(keys=keys))
        with patch.object(browser, "inbox", return_value=nullcontext((None, Mock(), "11", "shop"))) as inbox, \
                patch.object(browser, "request_heading") as heading, \
                patch.object(browser, "recheck", return_value=0) as recheck, \
                patch.object(browser, "send", side_effect=ValueError("输入框不可用")), \
                patch.object(dm.random, "uniform", return_value=4.5) as delay, \
                patch.object(dm.time, "sleep") as sleep:
            heading.return_value.is_visible.return_value = in_requests
            self.request("execute", dict(confirmed=True, token=plan["token"]))
            self.wait()
        self.assertEqual(inbox.call_count, 2 if in_requests else 1)
        recheck.assert_called_once()
        delay.assert_called_once_with(3, 8)
        sleep.assert_called_once_with(4.5)
        log = self.batch.logs(self.path)["batches"][0]
        self.assertEqual(log["counts"]["failed"], 2)
        self.assertEqual(len(log["windows"]), 3)
        self.assertIn("同步 0 个会话", log["windows"][-1])

    def test_expired_confirmation_cannot_execute(self):
        t = self.thread()
        plan = self.request("preview", dict(keys=[dict(id=t["id"], revision=t["revision"])]))
        with patch.object(dm.time, "monotonic", return_value=float("inf")), self.assertRaisesRegex(ValueError, "过期"):
            self.request("execute", dict(confirmed=True, token=plan["token"]))
        self.assertFalse(self.lock.locked())
        self.assertFalse(self.batch.logs(self.path)["batches"])


IDENTITY = """<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">
  {"__DEFAULT_SCOPE__":{"webapp.app-context":{"user":{"uid":"11","uniqueId":"shop"}}}}
</script>"""


HTML = """<div data-e2e="dm-new-conversation-list">
<input type="checkbox"><div><div><div data-index="0">
<div data-e2e="dm-new-conversation-item" aria-selected="true" data-conv-id="0:1:11:22">
<span data-e2e="dm-new-conversation-nickname">Buyer</span></div></div></div></div></div>
<p data-e2e="dm-new-chat-nickname">Buyer</p><p data-e2e="chat-uniqueid">@buyer</p>
<div data-e2e="dm-new-message-list"><div><div id="turns">
<div data-index="a"><div data-e2e="dm-new-time-separator">July 26, 2026 18:42</div>
<div data-e2e="dm-new-chat-item"><span data-e2e="chat-avatar">A</span>
<p data-e2e="dm-new-message-text">Harga?</p></div></div></div></div></div>
<div data-e2e="dm-new-input-editor"><div id="editor" contenteditable="true"></div></div>
<script>
editor.onkeydown=e=>{
 if(e.key!=='Enter')return;
 e.preventDefault();
 const row=turns.firstElementChild.cloneNode(true);
 row.style.textAlign='right';
 row.querySelector('p').textContent=editor.innerText;
 turns.append(row);editor.innerText='';
};
</script>"""


class LocalBrowser(unittest.TestCase):
    def test_close_only_restored_inbox_tabs_without_drafts(self):
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            engine = pw.chromium.launch()
            context = engine.new_context(service_workers="block")
            context.route("**/*", lambda route: route.fulfill(content_type="text/html", body=(
                '<iframe src="/messages"></iframe>' if route.request.url == browser.URL else HTML)))
            unrelated = ["https://example.invalid/messages", "https://www.tiktok.com/messages/other"]
            for url in unrelated + [browser.DIRECT_URL, browser.URL]:
                context.new_page().goto(url)
            browser.close_restored_inboxes(engine)
            self.assertEqual([page.url for page in context.pages], unrelated)
            for url in (browser.DIRECT_URL, browser.URL):
                page = context.new_page()
                page.goto(url)
                editor = page.frames[-1].locator(browser.EDITOR)
                editor.fill("Unsent")
                with self.assertRaises(ValueError):
                    browser.close_restored_inboxes(engine)
                self.assertFalse(page.is_closed())
                self.assertEqual(editor.inner_text(), "Unsent")
                page.close()
            engine.close()

    def request_doc(self):
        return '<html lang="vi-VN"><meta charset="utf-8">' + IDENTITY + HTML + """<script>
          const row=document.querySelector('[data-index="0"]');
          row.insertAdjacentHTML('beforebegin','<div data-index="requests"><div role="button" id="folder">'+
            '<p>Yêu cầu tin nhắn</p><p>Bạn nhận được 1 yêu cầu</p></div></div>');
          folder.onclick=()=>{
            row.querySelector('[data-conv-id]').dataset.convId='0:1:11:33';
            folder.parentElement.replaceWith(row);
            row.insertAdjacentHTML('beforebegin','<p data-e2e="message-title">Yêu cầu tin nhắn</p>');
            document.querySelector('[data-e2e=chat-uniqueid]').innerText='@guest';
            document.querySelector('[data-e2e=dm-new-time-separator]').innerText='14 tháng Mười Một 2026 10:58';
            editor.parentElement.innerHTML='<button onclick="changed(1)">Chấp nhận</button><button onclick="changed(2)">Xóa</button>';
          };
        </script>"""

    def test_vietnamese_requests_are_read_without_accepting_or_deleting(self):
        from datetime import datetime
        from playwright.sync_api import sync_playwright
        doc = self.request_doc()
        with sync_playwright() as pw, tempfile.TemporaryDirectory() as tmp:
            engine = pw.chromium.launch()
            context = engine.new_context(timezone_id="Asia/Ho_Chi_Minh", service_workers="block")
            changes = []
            context.expose_function("changed", lambda button: changes.append(button))
            context.route("**/*", lambda route: route.fulfill(content_type="text/html", body=(
                '<iframe src="/messages"></iframe>' if route.request.url == browser.URL else inbox)))
            for n in (2, 1):
                inbox = doc + "<script>row.remove()</script>"
                if n == 2:
                    inbox += "<script>setTimeout(()=>folder.parentElement.after(row),800)</script>"
                    inbox = inbox.replace(
                        "row.insertAdjacentHTML('beforebegin','<p data-e2e=\"message-title\">Yêu cầu tin nhắn</p>')",
                        "document.body.insertAdjacentHTML('afterbegin','<h2>Yêu cầu tin nhắn</h2>')")
                db = Path(tmp) / f"{n}.sqlite3"
                result = browser.collect(engine, db, PROFILE, full=True)
                self.assertTrue(result["complete"], result)
                self.assertEqual((result["received"], result["requests"]), (n, 1))
                threads = {t["peer_handle"]: t for t in dm.history(db)["threads"]}
                self.assertEqual(set(threads), {"@buyer", "@guest"} if n == 2 else {"@guest"})
                self.assertEqual(threads["@guest"]["last_msg_at"],
                                 datetime.fromisoformat("2026-11-14T10:58+07:00").timestamp())
                self.assertFalse(changes)
            # A request is discoverable for a reply, but its consent controls are not an editor.
            inbox = doc + "<script>row.onclick=()=>changed(row.querySelector('[data-conv-id]').dataset.convId)</script>"
            with browser.inbox(engine) as box, self.assertRaisesRegex(ValueError, "输入框|未接受|尚未接受"):
                browser.send(box, dict(threads["@guest"], draft_reply="Chào bạn"), self.fail)
            self.assertEqual(changes, ["0:1:11:33"])
            # Some request threads mount an editable field well after the first bubble.
            inbox = doc + """<script>
                const input = editor, container = editor.parentElement;
                row.onclick=()=>setTimeout(()=>container.replaceChildren(input),1600);
            </script>"""
            marks = []
            with browser.inbox(engine) as box:
                sent = browser.send(box, dict(threads["@guest"], draft_reply="Chào bạn"), lambda: marks.append(1))
            self.assertEqual(marks, [1])
            self.assertEqual(sent["messages"][-1]["content_text"], "Chào bạn")
            engine.close()

    def test_scheduled_recheck_one_window_then_close_tabs_before_profile_and_verify_port(self):
        from playwright.sync_api import sync_playwright
        from finished_video_manager import web
        events = []
        doc = self.request_doc()
        stale = doc.replace("được 1 yêu cầu", "được 2 yêu cầu")
        stale += """<script>
            const missing=row.cloneNode(true);
            missing.querySelector('[data-conv-id]').dataset.convId='';
            row.before(missing);
            folder.addEventListener('click',()=>missing.remove(),true);
        </script>"""
        documents = iter([stale, doc])

        def respond(route):
            if route.request.url == browser.URL:
                events.append("inbox")
                html = '<iframe src="/messages"></iframe>'
            else:
                html = next(documents)
            route.fulfill(content_type="text/html", body=html)

        def bitbrowser(path, body, **kwargs):
            events.append(path)
            if path == "/browser/close":
                self.assertEqual(body, {"id": "p"})
                self.assertEqual(context.pages, [studio])
            return {"success": True, "data": {}}

        with sync_playwright() as pw, tempfile.TemporaryDirectory() as tmp:
            engine = pw.chromium.launch()
            context = engine.new_context(service_workers="block")
            studio = context.new_page()
            restored = context.new_page()
            restored.route("**/*", lambda route: route.fulfill(content_type="text/html", body=HTML))
            restored.goto(browser.DIRECT_URL + "?lang=en")
            restored.on("close", lambda _: events.append("restored closed"))
            context.route("**/*", respond)
            context.on("page", lambda page: page.on("close", lambda _: events.append("temporary closed")))
            db = Path(tmp) / "test.db"
            with patch("playwright.sync_api.sync_playwright", return_value=nullcontext(pw)), \
                    patch.object(web, "publish_task_is_running", return_value=False), \
                    patch.object(web, "comment_browser", return_value=engine) as opened, \
                    patch.object(web, "bitbrowser_post", side_effect=bitbrowser):
                result = web.collect_messages(db, PROFILE, full=True, scheduled=True)
            opened.assert_called_once_with(pw, "p", {})
            self.assertEqual(events, ["/browser/ports", "inbox", "temporary closed", "inbox", "temporary closed",
                                      "restored closed", "/browser/close", "/browser/ports"])
            self.assertIn("列表显示 2", result["retry_reason"])
            self.assertTrue(result["traversed"] and result["page_closed"] and result["browser_closed"])
            self.assertFalse(result["complete"])
            self.assertEqual((result["received"], result["added"], result["requests"], result["skipped"]), (2, 2, 1, 1))
            self.assertEqual({t["peer_handle"] for t in dm.history(db)["threads"]}, {"@buyer", "@guest"})
            self.assertEqual(dm.history(db)["accounts"][0]["checkpoint"], 0)
            engine.close()

    def test_request_folder_disappearing_on_retry_does_not_advance_checkpoint(self):
        from playwright.sync_api import sync_playwright
        first = self.request_doc().replace("được 1 yêu cầu", "được 2 yêu cầu")
        documents = iter([first, IDENTITY + HTML])
        with sync_playwright() as pw, tempfile.TemporaryDirectory() as tmp:
            engine = pw.chromium.launch()
            context = engine.new_context(service_workers="block")
            context.route("**/*", lambda route: route.fulfill(content_type="text/html", body=(
                '<iframe src="/messages"></iframe>' if route.request.url == browser.URL else next(documents))))
            db = Path(tmp) / "test.db"
            result = browser.collect(engine, db, PROFILE, full=True, scheduled=True)
            self.assertFalse(result["traversed"] or result["complete"] or result["browser_closed"])
            self.assertIn("未找到消息请求入口", result["error"])
            self.assertEqual(result["requests"], 1)
            self.assertEqual(dm.history(db)["accounts"][0]["checkpoint"], 0)
            self.assertFalse(context.pages)
            engine.close()

    def test_indonesian_welcome_and_local_time(self):
        from playwright.sync_api import sync_playwright
        welcome = """<div role="dialog">
          <div>Naikkan level akun Anda</div>
          <div>Akun TikTok Anda kini memiliki akses alat lanjutan.</div>
          <button onclick="location.href='/business-suite/business-registration'">Mulai</button>
        </div>"""
        doc = '<html lang="id-ID">' + IDENTITY + HTML.replace("July 26, 2026 18:42", "13 Desember 2026 19:50")
        with sync_playwright() as pw:
            engine = pw.chromium.launch()
            context = engine.new_context(timezone_id="Asia/Jakarta", service_workers="block")
            visits = []
            def respond(route):
                visits.append(route.request.url)
                body = doc if route.request.url == browser.DIRECT_URL else ""
                if route.request.url == browser.URL:
                    body = welcome if len(visits) == 1 else '<iframe src="/messages"></iframe>'
                route.fulfill(content_type="text/html", body=body)
            context.route("**/*", respond)
            with browser.inbox(engine, allow_direct=True) as box:
                self.assertEqual(visits.count(browser.URL), 2)
                frame = box[1]
                row, = browser.read_chat(frame, CID)["messages"]
                self.assertEqual(row["sent_at"], frame.evaluate("Date.parse('2026-12-13T19:50:00+07:00') / 1000"))
                frame.get_by_text("13 Desember 2026 19:50").evaluate("el=>el.innerText='13 Unknown 2026 19:50'")
                with self.assertRaises(ValueError):
                    browser.read_chat(frame, CID)
            page = context.new_page()
            page.set_content(welcome.replace("Mulai</button>", "Mulai</button><button>Batal</button>"))
            self.assertFalse(browser.dismiss_welcome(page))
            self.assertTrue(page.get_by_role("dialog").is_visible())
            page.set_content("""<div role="dialog"><button onclick="this.parentNode.remove()">Nanti</button>
                              <button onclick="window.changed=true">Terima</button></div>""")
            browser.dismiss_overlay(page)
            self.assertFalse(page.get_by_role("dialog").count())
            self.assertFalse(page.evaluate("!!window.changed"))
            page.set_content("""<div class="_TUXModal-backdrop" onclick="this.remove()"
                              style="position:fixed;inset:0"></div>""")
            browser.dismiss_overlay(page)
            self.assertFalse(page.locator("div").count())
            engine.close()

    def test_direct_inbox_redirect_is_for_collection_only(self):
        from playwright.sync_api import sync_playwright

        target = "/messages"

        def respond(route):
            if route.request.url == browser.URL:
                doc = f"<script>onload=()=>location.replace('{target}')</script>"
            else:
                doc = IDENTITY + HTML.replace('<input type="checkbox">', '')
            route.fulfill(content_type="text/html", body=doc)

        with sync_playwright() as pw, tempfile.TemporaryDirectory() as tmp:
            engine = pw.chromium.launch()
            context = engine.new_context(service_workers="block")
            context.route("**/*", respond)
            with browser.inbox(engine, allow_direct=True) as box:
                self.assertEqual(box[0].url, "https://www.tiktok.com/messages")
                self.assertEqual(box[2:], ("11", "shop"))
                self.assertEqual(list(browser.conversations(box)), [CID])
                with self.assertRaisesRegex(ValueError, "跳转"):
                    browser.send(box, {}, self.fail)
            with self.assertRaisesRegex(ValueError, "跳转"), browser.inbox(engine):
                self.fail("发送流程不得使用普通私信入口")
            db = Path(tmp) / "comments.sqlite3"
            with self.assertRaisesRegex(ValueError, "不符"):
                browser.collect(engine, db, dict(PROFILE, name="MY-shop-A-main-other"), False)
            self.assertFalse(db.exists())
            result = browser.collect(engine, db, dict(PROFILE, name="MY-shop-A-main-shop"), False)
            self.assertTrue(result["complete"])
            self.assertEqual(result["entry"], "direct")
            self.assertEqual(dm.history(db)["threads"][0]["peer_handle"], "@buyer")
            for target in ("/login", "/messages/other"):
                with self.subTest(target=target), self.assertRaisesRegex(ValueError, "跳转"), \
                        browser.inbox(engine, allow_direct=True):
                    self.fail("其他跳转不得读取会话")
            self.assertFalse(context.pages)
            engine.close()

    def test_business_frame_identity_and_empty_unread_filter(self):
        from playwright.sync_api import sync_playwright
        doc = IDENTITY + HTML + """<script>
          document.querySelector('input').onchange=()=>{
            document.querySelector('[data-conv-id]').remove();
            document.querySelector('[data-e2e=dm-new-conversation-list]').insertAdjacentHTML(
              'beforeend','<p>No chats found</p>');
          }
        </script>"""
        with sync_playwright() as pw, tempfile.TemporaryDirectory() as tmp:
            engine = pw.chromium.launch()
            context = engine.new_context()
            context.route("**/*", lambda route: route.fulfill(content_type="text/html", body=(
                '<iframe src="/messages"></iframe>' if route.request.url == browser.URL else doc)))
            db = Path(tmp) / "comments.sqlite3"
            first = browser.collect(engine, db, PROFILE, False)
            self.assertEqual((first["complete"], first["received"]), (True, 1))
            result = browser.collect(engine, db, PROFILE, False)
            self.assertTrue(result["complete"])
            self.assertEqual(result["received"], 0)
            self.assertEqual(dm.history(db)["accounts"][0]["handle"], "shop")
            self.assertFalse(context.pages)
            engine.close()

    def test_slow_main_inbox_editor_sends_once_after_mount(self):
        from playwright.sync_api import sync_playwright
        doc = HTML + """<script>
          const field=editor, container=editor.parentElement;
          field.remove();
          document.querySelector('[data-conv-id]').onclick=()=>{
            setTimeout(()=>container.append(field),9500);
          };
        </script>"""
        with sync_playwright() as pw:
            engine = pw.chromium.launch()
            page = engine.new_page()
            page.route("**/*", lambda route: route.fulfill(content_type="text/html", body=doc))
            page.goto(browser.URL)
            box = (page, page.main_frame, "11", "shop")
            item = dict(account_id="11", handle="shop", conv_id=CID, peer_handle="@buyer",
                        draft_reply="OK", snapshot=dm.snapshot(browser.read_chat(box[1], CID)["messages"]))
            mark = Mock()
            receipt = browser.send(box, item, mark)
            mark.assert_called_once_with()
            self.assertEqual([m["content_text"] for m in receipt["messages"]], ["Harga?", "OK"])
            engine.close()

    def test_three_checks_and_new_right_bubble(self):
        from playwright.sync_api import sync_playwright
        doc = HTML + """<script>
          const row=document.querySelector('[data-conv-id]');
          const group=row.cloneNode(true);
          group.dataset.convId='1234567890123456789';
          group.setAttribute('aria-selected','false');
          row.before(group);
        </script>"""
        with sync_playwright() as pw:
            engine = pw.chromium.launch()
            page = engine.new_page()
            page.route("**/*", lambda route: route.fulfill(content_type="text/html", body=doc))
            page.goto(browser.URL)
            box = (page, page.main_frame, "11", "shop")
            skipped = {}
            # The overall scan exceeds 600s, but the first row was just processed.
            with patch.object(browser, "time") as clock:
                clock.monotonic.side_effect = [0, 595, 595, 601, 601]
                self.assertEqual(next(browser.conversations(box, skipped=skipped)), CID)
            self.assertEqual(skipped, {"1234567890123456789": "非一对一会话编号"})
            page.locator('[data-conv-id]').first.evaluate("e=>e.dataset.convId='0:1:33:44'")
            with self.assertRaisesRegex(ValueError, "当前登录账号不符"):
                next(browser.conversations(box, skipped=skipped))
            item = dict(account_id="11", handle="shop", conv_id=CID, peer_handle="@buyer",
                        draft_reply="Hai", snapshot=dm.snapshot(browser.read_chat(box[1], CID)["messages"]))
            with self.assertRaisesRegex(ValueError, "当前登录账号不符"):
                browser.send(box, item, self.fail)
            page.reload()
            marks = []
            for script, error in [
                ("document.querySelector('[data-e2e=chat-uniqueid]').innerText='@Buyer'", "handle"),
                ("editor.contentEditable='false'", "输入框"),
                ("editor.innerText='unsent draft'", "已有内容"),
                ("""row.onclick=()=>{
                    editor.contentEditable='false';
                    setTimeout(()=>{turns.querySelector('p').innerText='changed';editor.contentEditable='true'},1600)
                }""", "等待输入框期间"),
                ("turns.querySelector('p').innerText='new'", "重新采集"),
            ]:
                page.evaluate(script)
                with self.assertRaisesRegex(ValueError, error):
                    browser.send(box, item, lambda: marks.append(1))
                self.assertFalse(marks)
                page.reload()
            result = browser.send(box, item, lambda: marks.append(1))
            self.assertEqual(marks, [1])
            self.assertEqual(result["messages"][-1]["sender"], "self")
            self.assertEqual(result["messages"][-1]["content_text"], "Hai")
            # A customer can reply between the two receipt checks.
            page.reload()
            page.evaluate("""()=>editor.addEventListener('keydown', e=>{
              if(e.key==='Enter')setTimeout(()=>{
                const reply=turns.firstElementChild.cloneNode(true);
                reply.querySelector('p').textContent='Thanks';
                turns.append(reply);
              },650);
            })""")
            fast = browser.send(box, item, lambda: marks.append(1))
            self.assertEqual(marks, [1, 1])
            self.assertEqual([m["content_text"] for m in fast["messages"]], ["Harga?", "Hai", "Thanks"])
            page.reload()
            page.evaluate("""()=>{
              const pane=turns.parentElement;
              pane.style.cssText='height:200px;overflow:auto';
              for(let i=1;i<=11;i++){
                const row=turns.firstElementChild.cloneNode(true);
                row.dataset.index=String(i);
                row.querySelector('p').textContent=String(i);
                turns.append(row);
              }
              pane.scrollTop=pane.scrollHeight;
            }""")
            turns = browser.read_chat(box[1], CID, history=True)["messages"]
            self.assertEqual([m["content_text"] for m in turns], [str(i) for i in range(2, 12)])
            self.assertEqual(len({m["msg_hash"] for m in turns}), 10)
            page.evaluate("()=>{while(turns.children.length>4)turns.firstChild.remove();}")
            self.assertEqual(len(browser.read_chat(box[1], CID, history=True)["messages"]), 4)
            engine.close()
