import unittest
from datetime import datetime

from finished_video_manager.post_match import TIME_FORMAT, earliest_time, match_posts


TASK = {
    "id": 41, "started_at": "2026-12-22 13:17:16 +0800", "completed_at": "2026-12-22 13:18:03 +0800",
    "caption": "Café 🤎 #simc #lost #color", "skipped_hashtags": ["#lost"],
}
POST = {
    "post_id": "7712345678901234567", "post_url": "https://www.tiktok.com/@test/video/7712345678901234567",
    "caption": "Cafe\u0301 🤎 #SIMC  #color", "timestamp": 1797916679, "duration": 27.009,
}


class PostMatchTest(unittest.TestCase):
    def test_seconds_timezone_full_caption_and_skipped_tags(self):
        old = {**POST, "timestamp": POST["timestamp"] - 86400, "post_id": "1"}
        task = {**TASK, "duration": 27}
        result = match_posts([task], [task], [old, POST])[41]
        self.assertEqual(result["verification_status"], "matched")
        self.assertEqual(result["post_id"], POST["post_id"])
        self.assertEqual(result["post_url"], POST["post_url"])
        self.assertIn("13:17:59", result["verification_message"])
        utc = dict(TASK, started_at="2026-12-22 05:17:16 +0000", completed_at="2026-12-22 05:18:03 +0000")
        self.assertEqual(match_posts([utc], [utc], [POST])[41]["post_id"], POST["post_id"])

    def test_five_second_margin_is_inclusive_at_both_ends(self):
        for field, direction in (("started_at", -1), ("completed_at", 1)):
            edge = int(datetime.strptime(TASK[field], TIME_FORMAT).timestamp())
            for delta in (1, 5, 6):
                with self.subTest(field=field, delta=delta):
                    post = dict(POST, timestamp=edge + direction * delta)
                    result = match_posts([TASK], [TASK], [post])[41]
                    self.assertEqual(result["verification_status"], "matched" if delta <= 5 else "ambiguous")

    def test_margin_does_not_resolve_conflicting_tags_or_candidates(self):
        edge = int(datetime.strptime(TASK["completed_at"], TIME_FORMAT).timestamp())
        post = dict(POST, timestamp=edge + 5)
        for history, posts in (
            ([TASK], [dict(post, caption="Café 🤎 #simc #other")]),
            ([TASK], [post, dict(post, post_id="2", timestamp=edge + 30)]),
            ([TASK, dict(TASK, id=42)], [post]),
        ):
            result = match_posts([TASK], history, posts)[41]
            self.assertEqual(result["verification_status"], "ambiguous")
            self.assertNotIn("post_id", result)

    def test_nearby_or_conflicting_evidence_needs_manual_confirmation(self):
        for change in ({"caption": "Café 🤎 #simc #other"}, {"timestamp": POST["timestamp"] + 25},
                       {"duration": 34}):
            with self.subTest(change=change):
                task = {**TASK, "duration": 27}
                result = match_posts([task], [task], [{**POST, **change}])[41]
                self.assertEqual(result["verification_status"], "ambiguous")
                self.assertNotIn("post_id", result)
                candidate, = result["verification_candidates"]
                self.assertEqual(candidate["post_id"], POST["post_id"])
                self.assertIn("+0800", candidate["created_at"])

    def test_multiple_posts_or_unselected_competing_task_block_auto_match(self):
        other = dict(POST, post_id="2", post_url="https://www.tiktok.com/@test/video/2")
        result = match_posts([TASK], [TASK], [POST, other])[41]
        self.assertEqual(result["verification_status"], "ambiguous")
        self.assertEqual(len(result["verification_candidates"]), 2)
        history = [TASK, dict(TASK, id=42)]
        for selected in ([TASK], history):
            for result in match_posts(selected, history, [POST]).values():
                self.assertEqual(result["verification_status"], "ambiguous")

    def test_repeated_caption_pairs_by_time_not_task_or_post_order(self):
        tasks = [dict(TASK, id=i, started_at=f"2026-11-19 {start} +0800", completed_at=f"2026-11-19 {end} +0800")
                 for i, start, end in [(527, "11:10:37", "11:12:18"), (528, "11:12:28", "11:15:01"),
                                       (529, "11:15:11", "11:16:33")]]
        posts = [dict(POST, post_id=pid,
                      timestamp=int(datetime.strptime(f"2026-11-19 {when} +0800", TIME_FORMAT).timestamp()))
                 for pid, when in [("9", "11:12:16"), ("1", "11:14:58"), ("4", "11:16:29")]]
        results = match_posts(tasks[::-1], tasks, [posts[1], posts[2], posts[0]])
        self.assertEqual([results[i]["post_id"] for i in (527, 528, 529)], ["9", "1", "4"])
        history = [*tasks, dict(tasks[0], id=530)]
        self.assertTrue(all("post_id" not in r for r in match_posts(tasks, history, posts).values()))
        for selected, candidates in (
            (tasks[1:], posts),
            (tasks, posts[:2]),
            (tasks, [*posts, dict(posts[1], post_id="5")]),
            (tasks, [*posts[:2], dict(posts[2], timestamp=posts[2]["timestamp"] + 10)]),
            (tasks, [*posts[:2], dict(posts[2], caption="Café 🤎 #simc #different")]),
        ):
            for result in match_posts(selected, tasks, candidates).values():
                self.assertNotIn("post_id", result)

    def test_order_requires_same_window_distinct_times_and_compatible_duration(self):
        second = dict(TASK, id=42, started_at="2026-12-22 13:18:05 +0800", completed_at="2026-12-22 13:18:40 +0800")
        other = dict(POST, post_id="2", timestamp=POST["timestamp"] + 6)
        for task, post in (
            (dict(second, profile_id="another"), other),
            (dict(second, started_at=TASK["started_at"]), other),
            (dict(second, started_at="2026-12-22 13:18:04 +0800"), dict(other, timestamp=POST["timestamp"])),
            (dict(second, duration=45), other),
        ):
            tasks = [TASK, task]
            for result in match_posts(tasks, tasks, [POST, post]).values():
                self.assertEqual(result["verification_status"], "ambiguous")

    def test_order_never_groups_across_local_midnight(self):
        tasks = [dict(TASK, started_at="2026-12-22 23:59:00 +0800", completed_at="2026-12-22 23:59:59 +0800"),
                 dict(TASK, id=42, started_at="2026-12-23 00:00:10 +0800", completed_at="2026-12-23 00:01:00 +0800")]
        midnight = int(datetime.strptime("2026-12-23 00:00:00 +0800", TIME_FORMAT).timestamp())
        posts = [dict(POST, timestamp=midnight - 2), dict(POST, post_id="2", timestamp=midnight + 58)]
        for result in match_posts(tasks, tasks, posts).values():
            self.assertEqual(result["verification_status"], "ambiguous")

    def test_excludes_occupied_id_other_caption_and_distant_time(self):
        history = [TASK, dict(TASK, id=42, post_id=POST["post_id"])]
        self.assertEqual(match_posts([TASK], history, [POST])[41]["verification_status"], "not_found")
        for post in (dict(POST, caption="Different #simc #color"), dict(POST, timestamp=POST["timestamp"] - 600)):
            self.assertEqual(match_posts([TASK], [TASK], [post])[41]["verification_status"], "not_found")

    def test_missing_or_reversed_times_cannot_match_or_extend_scan(self):
        for start in ("", "not a time", TASK["completed_at"].replace("18:03", "20:00")):
            invalid = dict(TASK, started_at=start)
            self.assertEqual(earliest_time([invalid]), 0)
            self.assertEqual(earliest_time([TASK, invalid]), POST["timestamp"] - 43 - 90)
            self.assertEqual(match_posts([invalid], [invalid], [POST])[41]["verification_status"], "error")
