import json
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from contextlib import closing
from pathlib import Path

from finished_video_manager import comments, history_store as store


def video(vid, count=1, private=False, photo=False, views=2000):
    return dict(id=vid, desc="product", count=count, private=private, photo=photo, views=views)


def message(cid, parent="0", own=False, n=0):
    return dict(cid=cid, parent=parent, author="guest", text="hello", own=own,
                n=n, created=1234, media=False)


def post(*rows, complete=True):
    return dict(rows={r["cid"]: r for r in rows}, total=len(rows), complete=complete)


class HistoryStoreTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "comments.sqlite3"
        self.profile = dict(id="p", seq=101, owner="10", handle="example_shop", name="window")
        comments.save(self.path, self.profile, "10", "example_shop", {}, True)

    def history(self):
        rows = comments.history(self.path)["comments"]
        return {r["cid"]: r for r in rows}

    def test_history_ignores_blank_comments_and_standalone_emoji(self):
        args = self.path, self.profile
        store.ensure(*args)
        store.register(*args, {"1": video("1", count=6)})
        result = post(dict(message("11"), text="🥰👍"), dict(message("12"), text="😎", media=True),
                      dict(message("13"), text="Thanks 👍"), dict(message("14"), text=""),
                      dict(message("15"), text="", media=True), dict(message("16"), media=True))
        self.assertEqual(store.checkpoint(*args, "1", result, "done"), 6)
        rows = self.history()
        self.assertEqual(rows["11"]["execution"]["state"], "ignored")
        self.assertIsNone(rows["12"]["execution"])
        self.assertIsNone(rows["13"]["execution"])
        self.assertEqual(rows["14"]["execution"]["state"], "ignored")
        self.assertEqual(rows["15"]["execution"]["state"], "ignored")
        self.assertIsNone(rows["16"]["execution"])

    def test_all_popular_posts_rotate_by_attempts_then_views(self):
        args = self.path, self.profile
        store.ensure(*args)
        self.assertEqual(store.MIN_VIEWS, 1000)
        items = {str(i): video(str(i), views=n)
                 for i, n in enumerate([999, 1000, 1001, 5000, None, "5000", 5000.5, 9000, 4000])}
        items["7"]["count"] = 0
        items["7"]["url"] = "https://www.tiktok.com/@example_shop/video/7"
        del items["8"]["views"]
        store.register(*args, items)
        self.assertEqual(store.stats(*args)["total"], 3)
        self.assertEqual(store.stats(*args)["links"], 3)
        with closing(sqlite3.connect(self.path)) as db:
            stored = db.execute("SELECT item FROM history_videos WHERE vid='7'").fetchone()[0]
            self.assertEqual(json.loads(stored)["url"], items["7"]["url"])
        self.assertEqual([v["id"] for v in store.queue(*args, 20)], ["7", "3", "2"])
        store.checkpoint(*args, "7", dict(post(), confirmed_empty=True), "done")
        store.checkpoint(*args, "3", post(complete=False), "failed")
        self.assertEqual(store.queue(*args, 1)[0]["id"], "2")
        store.checkpoint(*args, "2", post(complete=False), "failed")
        self.assertEqual(store.queue(*args, 1)[0]["id"], "3")

    def test_refresh_rechecks_threshold_without_losing_checkpoint_or_source(self):
        args = self.path, self.profile
        store.ensure(*args)
        items = {k: video(k) for k in "123"}
        store.register(*args, items)
        store.checkpoint(*args, "1", post(message("11")), "done")
        store.checkpoint(*args, "2", post(message("21"), complete=False), "partial")
        before = self.history()
        unknown = video("3")
        del unknown["views"]
        store.register(*args, {"1": video("1", views=1000), "2": video("2", count=0), "3": unknown})
        self.assertEqual(store.stats(*args), dict(empty=0, links=1, total=1, done=0, remaining=1, partial=1, failed=0))
        self.assertEqual(store.queue(*args, 10), [video("2", count=0)])
        self.assertEqual(self.history(), before)
        store.register(*args, items)
        self.assertEqual(store.stats(*args), dict(empty=0, links=3, total=3, done=1, remaining=2, partial=1, failed=0))
        self.assertEqual([r["id"] for r in store.queue(*args, 10)], ["3", "2"])

    def test_complete_studio_index_replaces_only_one_queue_and_keeps_history(self):
        args = self.path, self.profile
        store.ensure(*args)
        old = {k: video(k) for k in "123"}
        store.register(*args, old)
        store.checkpoint(*args, "1", post(message("11")), "done")
        store.checkpoint(*args, "2", post(message("21"), complete=False), "partial")
        other = dict(id="q", seq=102, owner="20", handle="other", name="second")
        comments.save(self.path, other, "20", "other", {}, True)
        store.register(self.path, other, {"2": video("2")})
        before = self.history()

        new = dict(video("4"), url="https://www.tiktok.com/@example_shop/video/4", desc="Studio")
        store.replace_index(*args, {"1": old["1"], "4": new, "5": video("5", count=0)})
        self.assertEqual(store.stats(*args), dict(empty=0, links=3, total=3, done=1, remaining=2, partial=0, failed=0))
        self.assertEqual(store.queue(*args, 10), [new, video("5", count=0)])
        self.assertEqual(store.queue(self.path, other, 10), [video("2")])
        self.assertEqual(self.history(), before)
        with self.assertRaises(ValueError):
            store.replace_index(*args, {"1": video("2")})
        self.assertEqual(store.queue(*args, 10), [new, video("5", count=0)])
        store.replace_index(*args, {})
        self.assertEqual(store.stats(*args)["links"], 0)
        self.assertEqual(self.history(), before)
        store.replace_index(*args, old)
        self.assertEqual(store.stats(*args), dict(empty=0, links=3, total=3, done=1, remaining=2, partial=1, failed=0))
        self.assertEqual(store.queue(*args, 10), [old["3"], old["2"]])

    def test_all_studio_links_are_queued_even_if_counts_are_zero_or_unknown(self):
        args = self.path, self.profile
        store.ensure(*args)
        self.assertFalse(store.index_ready(*args))
        store.register(*args, {"1": video("1", 4), "2": video("2", 0)})
        self.assertFalse(store.index_ready(*args))
        items = {k: dict(video(k, 0), studio=True) for k in "123"}
        del items["3"]["count"]
        for _ in range(2):
            store.replace_index(*args, items)
            store.ensure(*args)
            self.assertTrue(store.index_ready(*args))
            self.assertEqual(store.stats(*args)["total"], 3)
            self.assertEqual(store.queue(*args, 10), list(items.values()))
        store.replace_index(*args, {"4": video("4")})
        self.assertFalse(store.index_ready(*args))

    def test_empty_requires_explicit_confirmation_and_preserves_earlier_history(self):
        args = self.path, self.profile
        store.ensure(*args)
        items = {"1": video("1", 4), "2": video("2", 0), "3": video("3", 0)}
        store.replace_index(*args, items)
        store.checkpoint(*args, "1", post(message("11", n=1)), "partial")
        key = comments.review_key(self.history()["11"])
        self.path.with_name("comment_suggestions.json").write_text(json.dumps({key: {"action": "review"}}))
        before = self.history()
        store.checkpoint(*args, "2", post(), "done")
        store.checkpoint(*args, "3", dict(post(complete=False), confirmed_empty=True), "done")
        self.assertEqual(store.stats(*args)["empty"], 0)
        self.assertEqual(store.stats(*args)["done"], 0)
        self.assertEqual(store.checkpoint(*args, "1", dict(post(), confirmed_empty=True), "done"), 0)
        store.checkpoint(*args, "2", post(message("21")), "done")
        store.replace_index(*args, items)
        self.assertEqual(store.stats(*args), dict(links=3, total=3, done=2, empty=1, remaining=1, partial=1, failed=0))
        self.assertEqual(store.queue(*args, 10), [items["3"]])
        self.assertEqual(self.history()["11"], before["11"])
        with closing(sqlite3.connect(self.path)) as db:
            raw = json.loads(db.execute("SELECT raw FROM history_videos WHERE vid='1'").fetchone()[0])
            self.assertEqual(raw["rows"], {})
            self.assertEqual(raw["archived_rows"]["11"], message("11", n=1))

    def test_batch_resume_keeps_done_and_rotates_retries(self):
        args = self.path, self.profile
        store.ensure(*args)
        items = {k: video(k) for k in "1234"}
        items["5"] = video("5", 0)
        store.register(*args, items)
        self.assertEqual([r["id"] for r in store.queue(*args, 2)], ["1", "2"])
        store.checkpoint(*args, "1", post(message("11")), "done")
        store.checkpoint(*args, "2", post(complete=False), "failed")
        store.checkpoint(*args, "3", post(message("31"), complete=False), "partial")
        store.ensure(*args)
        store.register(*args, items)
        self.assertEqual(store.stats(*args), dict(empty=0, links=5, total=5, done=1, remaining=4, failed=1, partial=1))
        self.assertEqual([r["id"] for r in store.queue(*args, 99999)], ["4", "5", "3", "2"])
        store.checkpoint(*args, "5", dict(post(), confirmed_empty=True), "done")
        store.checkpoint(*args, "4", post(message("41")), "done")
        store.checkpoint(*args, "3", post(complete=False), "failed")
        self.assertEqual(store.queue(*args, 1)[0]["id"], "2")
        self.assertIn("31", self.history())

    def test_archives_all_rows_and_excludes_own_or_answered_comments(self):
        args = self.path, self.profile
        store.ensure(*args)
        store.register(*args, {"1": video("1", 6, private=True, photo=True)})
        first = post(message("10", own=True), message("11", n=1), message("12", "11", own=True),
                     message("13", n=2), message("14", "13"))
        self.assertEqual(store.checkpoint(*args, "1", first, "done"), 1)
        self.assertEqual(store.stats(*args)["partial"], 1)
        rows = self.history()
        self.assertEqual(list(rows), ["13"])
        self.assertEqual(rows["13"]["history"],
                         dict(cid="13", vid="1", missing=1, private=True, media=False, replied=False,
                              url="https://www.tiktok.com/@example_shop/photo/1"))
        self.assertEqual(store.checkpoint(*args, "1", post(message("15", "13", own=True)), "done"), 0)
        row = self.history()["13"]
        self.assertTrue(row["history"]["replied"])
        self.assertEqual(row["history"]["missing"], 0)
        self.assertIsNone(row["execution"])
        self.assertEqual(store.queue(*args, 1), [])
        with closing(sqlite3.connect(self.path)) as db:
            raw = json.loads(db.execute("SELECT raw FROM history_videos").fetchone()[0])
            self.assertEqual(len(raw["rows"]), 6)

    def test_author_reply_flag_survives_retry_even_without_visible_thread(self):
        args = self.path, self.profile
        store.ensure(*args)
        store.register(*args, {"1": video("1")})
        first = dict(post(dict(message("10"), replied=True)), total=2)
        self.assertEqual(store.checkpoint(*args, "1", first, "done"), 0)
        self.assertEqual(store.stats(*args)["partial"], 1)
        self.assertEqual(store.checkpoint(*args, "1", post(message("10")), "done"), 0)
        self.assertEqual(self.history(), {})

    def test_studio_actions_and_draft_survive_rediscovery_and_wrong_video_rolls_back(self):
        args = self.path, self.profile
        comments.save(*args, "10", "example_shop", {"11": ("guest", "older", "old", 1234, 2)}, True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO comment_actions VALUES ('10','11','delete','','done','ok',77)")
        before = self.history()["11"]
        self.assertNotIn("history", before)
        suggestion = {"action": "delete"}
        self.path.with_name("comment_suggestions.json").write_text(json.dumps({
            comments.review_key(before): suggestion}))
        store.ensure(*args)
        store.register(*args, {"1": video("1"), "2": video("2")})
        self.assertEqual(store.checkpoint(*args, "1", post(message("11")), "done"), 0)
        with self.assertRaises(ValueError):
            store.checkpoint(*args, "2", post(message("22"), message("11")), "done")
        rows = self.history()
        self.assertEqual(list(rows), ["11"])
        self.assertEqual(comments.review_key(rows["11"]), comments.review_key(before))
        self.assertEqual(rows["11"]["suggestion"], suggestion)
        self.assertEqual(rows["11"]["execution"], before["execution"])
        self.assertEqual(store.stats(*args)["remaining"], 1)
        store.replace_index(*args, {"2": video("2")})
        self.assertEqual(self.history(), rows)

    @patch.dict("os.environ", {"OPC_HISTORY_PILOT": "101:example_shop"})
    def test_import_is_atomic_account_bound_and_once_only(self):
        args = self.path, self.profile
        folder = self.path.with_name("history-101")
        folder.mkdir()
        videos = dict(items={"1": video("1", 2, views=800), "2": video("2"), "3": video("3")}, complete=True)
        (folder / "videos.json").write_text(json.dumps(videos))
        (folder / "progress.json").write_text(json.dumps({"1": "done", "2": "empty"}))
        (folder / "rows.json").write_text(json.dumps({"1": post(message("11"))}))
        sources = folder / "sources.json"
        sources.write_text("{}")
        other = dict(id="q", seq=102, owner="20", handle="other", name="second")
        comments.save(self.path, other, "20", "other", {}, True)
        store.ensure(self.path, other)
        self.assertEqual(store.stats(self.path, other)["total"], 0)
        with self.assertRaises(ValueError):
            store.ensure(self.path, dict(self.profile, id="q"))
        with self.assertRaises(ValueError):
            store.ensure(*args)
        self.assertEqual(store.stats(*args)["total"], 0)
        self.assertEqual(self.history(), {})
        ref = comments.review_key(dict(owner="10", cid="11", author="guest", body="hello",
                                       created_at=1234, caption="product", replies=0))[:12]
        sources.write_text(json.dumps({ref: dict(vid="1", cid="11")}))
        store.ensure(*args)
        sources.write_text("{}")
        store.ensure(*args)
        self.assertEqual(store.stats(*args), dict(empty=0, links=2, total=2, done=0, remaining=2, partial=0, failed=1))
        self.assertEqual(self.history()["11"]["history"]["vid"], "1")
        store.register(*args, {"1": video("1", 2)})
        self.assertEqual(store.stats(*args), dict(empty=0, links=3, total=3, done=0, remaining=3, partial=1, failed=1))
        self.assertEqual(list(self.history()), ["11"])
        store.register(self.path, other, {"2": video("2")})
        store.checkpoint(self.path, other, "2", post(message("11")), "done")
        rows = comments.history(self.path)["comments"]
        self.assertEqual({r["owner"]: r["history"]["url"] for r in rows}, {
            "10": "https://www.tiktok.com/@example_shop/video/1",
            "20": "https://www.tiktok.com/@other/video/2"})
