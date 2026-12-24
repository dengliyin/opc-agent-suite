import tempfile
import threading
import unittest
from datetime import datetime
from email.message import Message
from pathlib import Path
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

from finished_video_manager import post_verification, verification_schedule, web


class DailyVerificationTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = root / "schedule.sqlite3"
        self.clock = self.enterContext(patch.object(verification_schedule, "now"))
        self.at("2026-12-24 13:00")
        self.schedule = verification_schedule.VerificationSchedule(self.path)
        self.verify = Mock(return_value={"total": 3, "done": 3, "matched": 2, "errors": 1})

    def at(self, time):
        self.clock.return_value = datetime.fromisoformat(time).replace(tzinfo=ZoneInfo("Asia/Shanghai"))

    def test_first_install_no_backfill_then_once_per_day_even_after_restart_or_edit(self):
        self.assertEqual(self.schedule.settings()["next_run"], "2026-12-25 01:00")
        self.schedule.run_due(self.verify)
        self.at("2026-12-25 00:59")
        self.schedule.run_due(self.verify)
        self.verify.assert_not_called()
        self.at("2026-12-25 01:00")
        self.schedule.run_due(self.verify)
        restarted = verification_schedule.VerificationSchedule(self.path)
        result = restarted.settings(update={"time": "02:15"})
        self.assertTrue(result["ran_today"])
        self.assertEqual(result["next_run"], "2026-12-26 02:15")
        self.at("2026-12-25 02:15")
        restarted.run_due(self.verify)
        self.verify.assert_called_once()
        self.at("2026-12-26 02:18")
        restarted.run_due(self.verify)
        self.assertEqual(self.verify.call_count, 2)
        self.assertEqual([r["day"] for r in restarted.logs()["runs"]], ["2026-12-26", "2026-12-25"])

    def test_busy_defers_then_empty_queue_finishes_without_opening_windows(self):
        queue = Mock()
        queue.payload.return_value = dict(counts={}, paused=True, scheduled_at=0, tasks=[])
        verifier = post_verification.Verification()
        lock = threading.Lock()
        open_page = Mock()

        def run():
            return verifier.request("scheduled", {}, queue, lock, threading.Lock(), open_page, Mock())

        self.at("2026-12-25 01:00")
        for counts, scheduled in [({"running": 1}, 0), ({}, 100)]:
            queue.payload.return_value.update(counts=counts, scheduled_at=scheduled)
            self.schedule.run_due(run)
            self.assertEqual(self.schedule.logs()["runs"][0]["status"], "waiting")
        queue.payload.return_value["scheduled_at"] = 0
        self.schedule.run_due(run)
        row, = self.schedule.logs()["runs"]
        self.assertEqual((row["status"], row["total"]), ("finished", 0))
        open_page.assert_not_called()

    def test_daily_run_uses_global_eligible_set_waits_for_browser_and_logs_each_window(self):
        base = dict(platform="tiktok", status="published", content_type="video",
                    profile_id="a", profile_name="A", post_id="")
        rows = [{}, {"profile_id": "b", "profile_name": "B"}, {"verification_status": "error"},
                {"post_id": "123"}, {"content_type": "photo"}, {"platform": "facebook"}, {"status": "pending"}]
        queue = Mock()
        queue.payload.return_value = dict(counts={}, paused=True, scheduled_at=0,
                                          tasks=[{**base, **r, "id": i} for i, r in enumerate(rows, 1)])
        lock = threading.Lock()
        self.schedule.settings(update={"time": "13:01"})
        self.at("2026-12-24 13:01")
        verify = lambda: web.request_verification("scheduled", {})
        with patch.multiple(web, PUBLISH_QUEUE=queue, VERIFICATION=post_verification.Verification(),
                            COMMENT_LOCK=lock, PUBLISH_LOCK=threading.Lock()), patch.object(
            post_verification, "verify_window", side_effect=[
                {1: {"verification_status": "matched"}, 3: {"verification_status": "not_found"}},
                ValueError("不可用"),
            ]
        ) as scan:
            with lock:
                self.schedule.run_due(verify)
                scan.assert_not_called()
            self.schedule.run_due(verify)
        self.assertEqual([[t["id"] for t in call.args[0]] for call in scan.call_args_list], [[1, 3], [2]])
        row, = self.schedule.logs()["runs"]
        self.assertEqual([row[k] for k in ("done", "matched", "not_found", "errors")], [3, 1, 1, 1])
        self.assertEqual([(w["profile_name"], w["done"]) for w in row["windows"]], [("A", 2), ("B", 1)])
        self.assertEqual(queue.save_verification.call_count, 3)
        queue.control.assert_not_called()

    def test_concurrent_ticks_and_stopping_do_not_repeat_a_claimed_run(self):
        self.at("2026-12-25 01:00")
        def stopped():
            self.schedule.run_due(self.verify)
            return {"total": 3, "done": 1, "message": "已停止核对"}

        self.schedule.run_due(stopped)
        self.schedule.run_due(self.verify)
        self.verify.assert_not_called()
        row, = self.schedule.logs()["runs"]
        self.assertEqual((row["status"], row["done"]), ("interrupted", 1))

    def test_schedule_route_rejects_cross_origin_and_invalid_clock(self):
        handler = Mock(path="/api/queue/verify/schedule", headers=Message())
        handler.server.verification_schedule = self.schedule
        handler.headers["Content-Type"] = "application/json"
        handler.headers["Host"] = "localhost:9996"
        handler.headers["Origin"] = "https://example.com"
        with patch.object(web, "read_json_body") as read, patch.object(web, "json_response") as send:
            read.return_value = {"time": "15:00"}
            web.Handler.do_POST(handler)
            self.assertEqual(send.call_args.args[1], 400)
            handler.headers.replace_header("Origin", "http://localhost:9996")
            for payload in [None, {}, {"time": 1}, {"time": "1:00"}, {"time": "24:00"}, {"time": "21:60"}]:
                read.return_value = payload
                web.Handler.do_POST(handler)
                self.assertEqual(send.call_args.args[1], 400)
            self.assertEqual(self.schedule.settings()["time"], "01:00")
            read.return_value = {"time": "00:30"}
            web.Handler.do_POST(handler)
            self.assertEqual(send.call_args.args[1], 200)
            web.Handler.do_GET(handler)
            self.assertEqual(send.call_args.args[2]["next_run"], "2026-12-25 00:30")
            handler.path = "/api/queue/verify/logs"
            web.Handler.do_GET(handler)
            self.assertEqual(send.call_args.args[2], {"runs": []})
