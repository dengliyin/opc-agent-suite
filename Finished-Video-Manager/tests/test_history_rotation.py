import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import Mock, patch

from finished_video_manager import comments, history_collection as h


class HistoryRotationTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "comments.sqlite3"
        for seq, pid in enumerate(("p", "q", "r"), 404):
            comments.save(self.path, dict(id=pid, seq=seq, name=f"MY-{pid}"), str(seq), pid, {}, True)
        self.batch = h.Batch()
        self.lock = threading.Lock()
        self.now = 1000
        self.visits = []

    def start(self, collect):
        @contextmanager
        def window(profile, *, keep_open=False):
            self.visits.append((profile["id"], self.now))
            yield Mock(contexts=[Mock()])

        def sleep(seconds):
            self.assertTrue(self.lock.locked())
            self.now += seconds

        def run_now(*, target, args, daemon):
            return Mock(start=lambda: target(*args))

        with patch.object(h, "collect", side_effect=collect), patch.object(h.threading, "Thread", run_now), \
                patch.object(h.time, "monotonic", lambda: self.now), patch.object(h.time, "sleep", sleep):
            self.batch.start(self.path, dict(profile_ids=["p", "q", "r"], limit=20), self.lock, window)
        self.assertFalse(self.lock.locked())
        return {pid: self.batch.status(self.path, pid) for pid in ("p", "q", "r")}

    def test_each_window_gets_a_turn_before_another_maintenance_retry(self):
        def collect(page, path, profile, limit, update, **kwargs):
            pid = profile["id"]
            if pid == "r":
                update(processed=1, added=1)
                return
            raise h.SiteMaintenance([dict(id=pid)])

        results = self.start(collect)
        self.assertEqual([pid for pid, _ in self.visits], ["p", "q", "r", "p", "q", "p", "q"])
        self.assertEqual([when for _, when in self.visits[:3]], [1000, 1000, 1000])
        for pid in ("p", "q"):
            times = [when for name, when in self.visits if name == pid]
            self.assertTrue(all(b - a >= 120 for a, b in zip(times, times[1:])))
            self.assertIn("维护", results[pid]["message"])
        self.assertEqual(results["r"]["added"], 1)
        self.assertFalse(any(status["running"] for status in results.values()))

    def test_resume_uses_each_windows_queue_and_counters(self):
        calls = []

        def collect(page, path, profile, limit, update, *, queue=None, processed=0, added=0, **kwargs):
            pid = profile["id"]
            calls.append((pid, queue, processed, added))
            if pid == "p" and not queue:
                update(processed=limit, added=7)
                return [dict(id="21")]
            if pid == "q" and not queue:
                update(processed=3, added=2)
                raise h.SiteMaintenance([dict(id="54")])
            update(processed=processed + 1, added=added + 1)

        results = self.start(collect)
        self.assertEqual(calls, [("p", None, 0, 0), ("q", None, 0, 0), ("r", None, 0, 0),
                                 ("p", [dict(id="21")], 20, 7), ("q", [dict(id="54")], 3, 2)])
        self.assertEqual([(s["processed"], s["added"]) for s in results.values()], [(21, 8), (4, 3), (1, 1)])

    def test_rate_limited_window_waits_for_both_round_and_retry_after(self):
        def collect(page, path, profile, limit, update, **kwargs):
            if profile["id"] == "p":
                raise h.RateLimited(300, [dict(id="21")])
            update(processed=1)

        results = self.start(collect)
        self.assertEqual(self.visits, [("p", 1000), ("q", 1000), ("r", 1000), ("p", 1300)])
        self.assertIn("429", results["p"]["message"])
        self.assertFalse(any(s["running"] for s in results.values()))

    def test_invalid_window_ids_do_not_start_a_partial_batch(self):
        with patch.object(h.threading, "Thread") as thread:
            for ids in ([], "p", ["p", "p"], ["p", None], ["p", "missing"]):
                with self.subTest(ids=ids), self.assertRaises(ValueError):
                    self.batch.start(self.path, dict(profile_ids=ids, limit=20), self.lock, Mock())
                self.assertFalse(self.lock.locked())
            thread.assert_not_called()
