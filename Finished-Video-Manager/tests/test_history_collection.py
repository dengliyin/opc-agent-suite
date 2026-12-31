import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

from finished_video_manager import comments, history_collection as h, history_store


class HistoryCollectionTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "comments.sqlite3"
        comments.save(self.path, dict(id="p", seq=325, name="test"), "42", "shop", {}, True)
        self.profile = h.account(self.path, "p")
        history_store.ensure(self.path, self.profile)
        self.items = {v: dict(id=v, desc="", count=1, private=False, photo=False, time=1772000000,
                              url=f"https://www.tiktok.com/@shop/video/{v}", views=1100) for v in ("101","102","103")}
        history_store.register(self.path, self.profile, self.items)

    def profile_page(self):
        page = Mock(url="https://www.tiktok.com/@shop")
        page.title.return_value = "TikTok"
        page.locator.return_value.first.is_visible.return_value = False
        return page

    @contextmanager
    def grid(self):
        def latest(page, path, profile, size, queue, update, cooldown):
            return queue if queue is not None else history_store.queue(path, profile, size)

        def click(page, profile, vid):
            page.url = self.items[vid]["url"]

        def back(page, profile):
            page.url = "https://www.tiktok.com/@shop"
            return True

        with patch.object(h, "_latest_batch", side_effect=latest), patch.object(h, "_click", side_effect=click) as visit, \
                patch.object(h, "_back_to_grid", side_effect=back):
            yield visit

    def test_rotation_returns_only_unvisited_videos_for_next_round(self):
        page = self.profile_page()
        with self.grid() as visit, patch.object(h, "_read", return_value="partial"):
            rest = h.collect(page, self.path, self.profile, 2, Mock(), rotate=True)
            self.assertEqual(rest, [self.items["103"]])
            h.collect(page, self.path, self.profile, 2, Mock(), rotate=True, queue=rest, processed=2)
        self.assertEqual([c.args[2] for c in visit.call_args_list], ["101", "102", "103"])
        page.context.new_page.assert_not_called()
        page.goto.assert_not_called()

    def test_lost_latest_sort_rechecks_only_remaining_videos(self):
        page = self.profile_page()
        with self.grid() as visit, patch.object(h, "_read", return_value="partial"), \
                patch.object(h, "_back_to_grid", side_effect=[False, True]):
            h.collect(page, self.path, self.profile, 2, Mock())
            self.assertEqual(h._latest_batch.call_count, 2)
            self.assertEqual(h._latest_batch.call_args.args[4], [self.items["102"]])
        self.assertEqual([c.args[2] for c in visit.call_args_list], ["101", "102"])

    def test_latest_grid_losing_next_link_rechecks_only_remaining_videos(self):
        page = self.profile_page()
        page.locator.return_value.count.return_value = 0
        with self.grid() as visit, patch.object(h, "_read", return_value="partial"):
            h.collect(page, self.path, self.profile, 2, Mock())
            self.assertEqual(h._latest_batch.call_count, 2)
            self.assertEqual(h._latest_batch.call_args.args[4], [self.items["102"]])
        self.assertEqual([c.args[2] for c in visit.call_args_list], ["101", "102"])

    def test_first_stalled_player_reopens_once_without_counting_an_empty_video(self):
        page = self.profile_page()
        with self.grid() as visit, patch.object(h, "_read", return_value="failed"):
            h.collect(page, self.path, self.profile, 1, Mock())
        self.assertEqual([c.args[2] for c in visit.call_args_list], ["101", "101"])
        stats = history_store.stats(self.path, self.profile)
        self.assertEqual((stats["failed"], stats["empty"], stats["done"]), (1, 0, 0))

    def test_rotation_keeps_tail_when_current_player_is_rate_limited(self):
        page = self.profile_page()
        def read(page, profile, video, responses, out, cooldown):
            cooldown(page, 120)
        with self.grid(), patch.object(h, "_read", side_effect=read), self.assertRaises(h.RateLimited) as error:
            h.collect(page, self.path, self.profile, 1, Mock(), rotate=True, queue=list(self.items.values()))
        self.assertEqual(error.exception.remaining, list(self.items.values()))

    def test_only_explicit_zero_on_target_first_page_is_empty(self):
        page = self.profile_page()
        for query, valid in (("aweme_id=101&cursor=0", True), ("aweme_id=102", False),
                             ("aweme_id=101&cursor=50", False), ("", False)):
            response = Mock(url="https://www.tiktok.com/api/comment/list/?" + query, status=200)
            response.json.return_value = dict(status_code=0, comments=[], has_more=0, total=0)
            out = dict(rows={}, complete=False, total=0)
            state = h._read(page, self.profile, self.items["101"], [response], out)
            self.assertEqual(state, "done" if valid else "failed")
            self.assertEqual(bool(out.get("confirmed_empty")), valid)

    def test_profile_zero_can_still_contain_a_comment(self):
        page = self.profile_page()
        video = dict(self.items["101"], count=0)
        response = Mock(url="https://www.tiktok.com/api/comment/list/?aweme_id=101", status=200)
        top = dict(aweme_id="101", cid="123", create_time=1, user=dict(uid="33", unique_id="fan"), text="hello")
        response.json.return_value = dict(status_code=0, comments=[top], total=1, has_more=0)
        out = dict(rows={}, complete=False, total=0)
        self.assertEqual(h._read(page, self.profile, video, [response], out), "done")
        self.assertEqual(out["rows"]["123"]["text"], "hello")
        self.assertFalse(out.get("confirmed_empty"))

    def test_view_one_more_expands_beyond_initial_reply_count(self):
        page = self.profile_page()
        def response(path, rows, total, more):
            r = Mock(url="https://www.tiktok.com" + path, status=200)
            r.json.return_value = dict(status_code=0, comments=rows, total=total, has_more=more)
            return r
        top = dict(aweme_id="101", cid="123", create_time=1, user=dict(uid="33"), reply_comment_total=1)
        child = dict(aweme_id="101", cid="124", create_time=2, user=dict(uid="34"), reply_id="123")
        path = h.REPLIES + "?comment_id=123"
        replies = [response(path, [child], 2, 1), response(path, [dict(child, cid="125")], 2, 0)]
        responses = [response(h.TOP + "?aweme_id=101", [top], 2, 0)]
        button = Mock()
        button.first = button
        button.click.side_effect = lambda **kw: responses.append(replies.pop(0))
        def select(*, has_text):
            self.assertRegex("View 1 reply" if len(replies) == 2 else "View 1 more", has_text)
            self.assertNotRegex("Hide", has_text)
            return button
        page.locator.return_value.filter.side_effect = select
        out = dict(rows={}, complete=False, total=0)
        self.assertEqual(h._read(page, self.profile, self.items["101"], responses, out), "done")
        self.assertEqual(set(out["rows"]), {"123", "124", "125"})
        self.assertEqual(out["rows"]["123"]["n"], 2)

    def test_rejects_link_from_another_account(self):
        page = self.profile_page()
        history_store.register(self.path, self.profile, {"101":dict(self.items["101"], url="https://www.tiktok.com/@other/video/101")})
        with self.grid() as visit, self.assertRaisesRegex(ValueError, "不一致"):
            h.collect(page, self.path, self.profile, 1, Mock())
        visit.assert_not_called()

    def test_filters_prefetch_and_checks_reply_author(self):
        out = dict(rows={}, complete=False)
        response = Mock(url="https://www.tiktok.com/api/comment/list/")
        top = dict(aweme_id="102", cid="123", create_time=1, user=dict(uid="33", unique_id="fan"),
                   reply_comment_total=1, reply_comment=[dict(cid="124", create_time=2, user=dict(uid="42"))])
        response.json.return_value = dict(status_code=0, comments=[top], total=2, has_more=0)
        h._merge(out, response, "101", self.profile)
        self.assertFalse(out["rows"])
        self.assertFalse(out["complete"])
        h._merge(out, response, "102", self.profile)
        self.assertTrue(out["complete"])
        self.assertTrue(out["rows"]["124"]["own"])
        self.assertEqual(out["rows"]["124"]["parent"], "123")

    def test_latest_rejects_another_owner_even_with_the_same_handle(self):
        page = self.profile_page()
        button = page.locator.return_value.nth.return_value
        button.get_attribute.side_effect = ["false", "true"]
        response = Mock(url="https://www.tiktok.com/api/post/item_list/?cursor=0", status=200)
        response.json.return_value = dict(status_code=0, hasMore=False,
                                          itemList=[dict(id="104", author=dict(id="99", uniqueId="shop"))])
        button.click.side_effect = lambda **kw: page.on.call_args.args[1](response)
        with patch.object(h, "_click") as visit, self.assertRaisesRegex(ValueError, "账号不一致"):
            h.collect(page, self.path, self.profile, 1, Mock())
        page.locator.return_value.nth.assert_called_with(0)
        button.click.assert_called_once()
        visit.assert_not_called()

    def test_latest_feed_limit_preserves_unvisited_queue(self):
        page = self.profile_page()
        response = Mock(url="https://www.tiktok.com/api/post/item_list/?cursor=0", status=429,
                        headers={"retry-after": "240"})
        page.goto.side_effect = lambda *a, **kw: page.on.call_args.args[1](response)
        queue = list(self.items.values())
        with patch.object(h, "_click") as visit, self.assertRaises(h.RateLimited) as error:
            h.collect(page, self.path, self.profile, 1, Mock(), rotate=True, queue=queue)
        self.assertEqual(error.exception.seconds, 240)
        self.assertEqual(error.exception.remaining, queue)
        self.assertEqual(history_store.queue(self.path, self.profile, -1), queue)
        visit.assert_not_called()

    def test_partial_restart_after_limit(self):
        page = self.profile_page()
        def read(page, profile, video, responses, out, cooldown):
            if video["id"] == "102":
                h._check(page, [Mock(status=429)])
            out.update(complete=True, total=1, rows={"211":dict(cid="211", author="fan", parent="0", text="hello",
                                                               created=123, n=0, own=False, media=False)})
            return "done"
        with self.grid(), patch.object(h, "_read", side_effect=read):
            with self.assertRaisesRegex(RuntimeError, "暂停"):
                h.collect(page, self.path, self.profile, 2, Mock())
        status = h.Batch().status(self.path, "p")
        self.assertEqual((status["done"], status["failed"], status["remaining"]), (1, 1, 2))
        self.assertEqual(history_store.queue(self.path, self.profile, 1)[0]["id"], "103")
        row, = comments.history(self.path)["comments"]
        self.assertEqual(row["history"]["url"], "https://www.tiktok.com/@shop/video/101")
        self.assertIsNone(row["execution"])

    def test_failure_closes_only_temporary_page_and_releases_lock(self):
        page = Mock()
        @contextmanager
        def window(profile, *, keep_open=False):
            browser = Mock(contexts=[Mock()])
            browser.contexts[0].new_page.return_value = page
            yield browser
            self.fail("失败时不能关闭窗口")
        batch = h.Batch()
        lock = threading.Lock()
        lock.acquire()
        with patch.object(h, "_latest_batch", side_effect=ValueError("账号不符")):
            batch._run(self.path, self.profile, 2, lock, window)
        self.assertFalse(lock.locked())
        self.assertIn("账号不符", batch.current["message"])
        page.close.assert_called_once()
        self.assertEqual(batch.status(self.path, "p")["remaining"], 3)

    def test_limits_and_mutual_exclusion(self):
        lock = threading.Lock()
        for limit in (True, 0, 21, "1"):
            with self.assertRaises(ValueError):
                h.Batch().start(self.path, dict(profile_id="p", limit=limit), lock, Mock())
        lock.acquire()
        with self.assertRaisesRegex(ValueError, "运行中"):
            h.Batch().start(self.path, dict(profile_id="p", limit=5), lock, Mock())

    def test_maintenance_reopens_same_window_and_resumes_at_failed_video(self):
        from finished_video_manager import web
        events = []
        batch = h.Batch()
        batch.current = dict(running=True, processed=0, added=0)
        lock = threading.Lock()
        lock.acquire()
        def wait(seconds):
            self.assertTrue(lock.locked())
            self.assertTrue(batch.current["running"])
            self.assertEqual(history_store.stats(self.path, self.profile)["failed"], 0)
            events.append(("wait", seconds))
        def connect(pw, pid, ports):
            events.append(("open", pid))
            page = self.profile_page()
            page.close.side_effect = lambda: events.append("close profile")
            page.title.side_effect = lambda: ("Site Maintenance" if page.url.endswith("/102")
                                             and ("close", "p") not in events else "TikTok")
            browser = Mock(contexts=[Mock()])
            browser.contexts[0].new_page.return_value = page
            return browser
        def read(page, profile, video, responses, out, cooldown):
            cid = video["id"] + "7"
            out.update(complete=True, total=1, rows={cid:dict(cid=cid, author="fan", parent="0", text="hi",
                                                               created=123, n=0, own=False, media=False)})
            return "done"
        with patch("playwright.sync_api.sync_playwright"), patch.object(web, "comment_profiles", return_value=[self.profile]), \
                patch.object(web, "bitbrowser_post", side_effect=[{"data":{"p":1}}, {"data":{}}]), \
                patch.object(web, "comment_browser", side_effect=connect), \
                patch.object(web, "close_comment_window", side_effect=lambda pid: events.append(("close", pid))), \
                self.grid() as visit, \
                patch.object(h, "_read", side_effect=read), patch.object(h.time, "sleep", side_effect=wait):
            batch._run(self.path, self.profile, 3, lock, web.history_window)
        self.assertEqual(events, [("open", "p"), "close profile", ("close", "p"), ("wait", 120),
                                  ("open", "p"), "close profile"])
        self.assertEqual([c.args[2] for c in visit.call_args_list], ["101", "102", "102", "103"])
        self.assertFalse(lock.locked())
        self.assertEqual((batch.current["processed"], batch.current["added"]), (3, 3))
        self.assertEqual(history_store.stats(self.path, self.profile)["done"], 3)

    def test_unconfirmed_close_prevents_restart(self):
        from finished_video_manager import web
        batch = h.Batch()
        lock = threading.Lock()
        lock.acquire()
        browser = Mock(contexts=[Mock()])
        with patch("playwright.sync_api.sync_playwright"), patch.object(web, "comment_profiles", return_value=[self.profile]), \
                patch.object(web, "bitbrowser_post", return_value={"data":{"p":1}}), \
                patch.object(web, "comment_browser", return_value=browser) as connect, \
                patch.object(web, "close_comment_window", side_effect=RuntimeError("未确认窗口已关闭")), \
                patch.object(h, "_latest_batch", side_effect=h.SiteMaintenance()), patch.object(h.time, "sleep") as wait:
            batch._run(self.path, self.profile, 3, lock, web.history_window)
        connect.assert_called_once()
        wait.assert_not_called()
        self.assertIn("未确认窗口已关闭", batch.current["message"])
        self.assertFalse(lock.locked())

    def test_persistent_maintenance_stops_without_marking_empty(self):
        page = self.profile_page()
        page.title.return_value = "Site Maintenance"
        @contextmanager
        def window(profile, *, keep_open=False):
            browser = Mock(contexts=[Mock()])
            browser.contexts[0].new_page.return_value = page
            yield browser
        batch = h.Batch()
        lock = threading.Lock()
        lock.acquire()
        with self.grid() as visit, patch.object(h.time, "sleep") as wait, patch.object(h, "_read") as read:
            batch._run(self.path, self.profile, 3, lock, window)
        self.assertIn("维护", batch.current["message"])
        self.assertEqual([c.args for c in wait.call_args_list], [(120,), (120,)])
        self.assertEqual([c.args[2] for c in visit.call_args_list], ["101"] * 3)
        page.goto.assert_not_called()
        read.assert_not_called()
        self.assertEqual(page.close.call_count, 3)
        status = history_store.stats(self.path, self.profile)
        self.assertEqual((status["done"], status["empty"], status["remaining"]), (0, 0, 3))
        self.assertEqual(history_store.queue(self.path, self.profile, 1)[0]["id"], "101")

    def test_video_429_waits_on_the_same_video(self):
        page = self.profile_page()
        update = Mock()
        def read(page, profile, video, responses, out, cooldown):
            self.assertTrue(h._check(page, [Mock(status=429, headers={"retry-after":"13"})], cooldown))
            self.assertEqual(page.url, video["url"])
            return "partial"
        with self.grid(), patch.object(h, "_read", side_effect=read):
            h.collect(page, self.path, self.profile, 1, update)
        page.wait_for_timeout.assert_any_call(13000)
        page.reload.assert_not_called()
        self.assertTrue(any("429" in c.kwargs["message"] for c in update.call_args_list))
        page.goto.assert_not_called()
        self.assertEqual(history_store.stats(self.path, self.profile)["partial"], 1)

    def test_repeat_limit_forbidden_and_wrong_page_stop(self):
        def read(page, profile, video, responses, out, cooldown):
            h._check(page, [Mock(status=page.status, headers={"retry-after":"13"})], cooldown)
            h._check(page, [Mock(status=429, headers={"retry-after":"13"})], cooldown)
        with self.grid(), patch.object(h, "_read", side_effect=read):
            for status, waits in ((403, 0), (429, 1)):
                page = self.profile_page()
                page.status = status
                with self.assertRaisesRegex(RuntimeError, "暂停"):
                    h.collect(page, self.path, self.profile, 1, Mock())
                self.assertEqual(sum(c.args == (13000,) for c in page.wait_for_timeout.call_args_list), waits)
                page.goto.assert_not_called()
            page = self.profile_page()
            page.status = 429
            with self.assertRaisesRegex(ValueError, "页面已切换"):
                h.collect(page, self.path, self.profile, 1, lambda message: setattr(page, "url", "other") if "429" in message else None)
            page.reload.assert_not_called()
        self.assertEqual(history_store.stats(self.path, self.profile)["done"], 0)

    def test_retry_after_seconds_date_and_missing(self):
        with patch.object(h.time, "time", return_value=0):
            for value, expected in (("30", 30), ("Thu, 01 Jan 1970 00:02:00 GMT", 120), ("", 300)):
                self.assertEqual(h._retry_seconds(Mock(headers={"retry-after":value})), expected)

    def test_offline_latest_only_clicks_new_over_threshold_videos_in_place(self):
        from playwright.sync_api import sync_playwright

        home = "https://www.tiktok.com/@shop"
        content = """<!doctype html>
        <button data-e2e="edit-profile-entrance">Edit profile</button>
        <div id="user-post-sort-control" onclick="window.sortClicked = true">
          <button data-active="true">Latest</button>
          <button data-active="false">Popular</button>
          <button data-active="false">Oldest</button>
        </div>
        <div id="videos" style="height:200vh"></div>
        <script>
        async function latest(query) {
          const response = await fetch('/api/post/item_list/?' + query);
          const data = await response.json();
          videos.innerHTML += data.itemList.map(row =>
            '<a href="/@shop/video/'+row.id+'">same title</a>').join(' ');
        }
        // A stale Popular response must not terminate the Latest listing.
        fetch('/api/post/item_list/?post_item_list_request_type=1&cursor=0')
          .then(() => latest('cursor=0'));
        window.addEventListener('scroll', () => latest('post_item_list_request_type=0&cursor=2'), {once:true});
        videos.onclick = event => {
          event.preventDefault();
          history.pushState(null, '', event.target.href);
          fetch('/api/comment/list/?aweme_id=' + location.pathname.split('/').pop() + '&cursor=0');
        };
        document.onkeydown = event => {
          if (event.key === 'Escape') history.back();
        };
        </script>"""
        visits, documents = [], []
        def serve(route):
            req = route.request
            if req.resource_type == "document":
                documents.append(req.url)
            if req.url == home:
                return route.fulfill(content_type="text/html", body=content)
            if h.POSTS in req.url:
                if "post_item_list_request_type=1" in req.url:
                    return route.fulfill(json=dict(itemList=[], hasMore=False, status_code=0))
                first = "cursor=0" in req.url
                posts = [("102", 1000), ("103", 999)] if first else [
                    ("101", 2000), ("104", 1030), ("107", 400), ("105", 1001)]
                rows = [dict(id=vid, author=dict(id="42", uniqueId="shop"), createTime=1772000000,
                             desc="same title", stats=dict(playCount=views, commentCount=0)) for vid, views in posts]
                if not first:
                    rows.append(dict(rows[0], id="106", imagePost={}))
                return route.fulfill(json=dict(itemList=rows, hasMore=first, status_code=0))
            if h.TOP in req.url:
                vid = req.url.split("aweme_id=")[1].split("&")[0]
                visits.append(vid)
                rows = [] if vid == "104" else [
                    dict(cid="500", aweme_id=vid, user=dict(uid="123", unique_id="fan"), text="hi", create_time=123)]
                return route.fulfill(json=dict(status_code=0, comments=rows, total=len(rows), has_more=0))
            route.abort()

        history_store.checkpoint(self.path, self.profile, "101",
                                 dict(complete=True, total=0, rows={}, confirmed_empty=True), "done")
        with sync_playwright() as pw:
            browser = pw.chromium.launch(proxy={"server":"http://127.0.0.1:1"})
            context = browser.new_context(service_workers="block")
            context.route("**/*", serve)
            page = context.new_page()
            h.collect(page, self.path, self.profile, 5, Mock())
            self.assertEqual(context.pages, [page])
            self.assertEqual(page.url, home)
            self.assertFalse(page.evaluate("Boolean(window.sortClicked)"))
            browser.close()
        self.assertEqual(documents, [home])
        self.assertEqual(visits, ["104", "105"])
        stats = history_store.stats(self.path, self.profile)
        self.assertEqual((stats["total"], stats["done"], stats["empty"]), (3, 3, 2))
        with closing(sqlite3.connect(self.path)) as db:
            times = db.execute("SELECT json_extract(item,'$.time') FROM history_videos WHERE vid IN ('104','105')")
            self.assertEqual(times.fetchall(), [(1772000000,), (1772000000,)])
        row, = comments.history(self.path)["comments"]
        self.assertEqual(row["body"], "hi")
        self.assertIsNone(row["execution"])
