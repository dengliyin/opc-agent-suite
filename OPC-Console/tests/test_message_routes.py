import importlib.util
import json
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen


class InboxRoutesTest(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("console", Path(__file__).parents[1] / "kesai_app.py")
        self.app = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.app)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.app.ENV_FILE = Path(temp.name) / ".env"
        server = ThreadingHTTPServer(("127.0.0.1", 0), self.app.Handler)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}"

    def test_page_links_and_local_only_posts(self):
        for page, link in (("/", "/messages"), ("/messages", "/messages/logs"), ("/messages/logs", "/messages")):
            with urlopen(self.url + page) as response:
                self.assertIn(f'href="{link}"', response.read().decode())
        with patch.object(self.app, "comments_request", return_value=(200, {})) as proxy:
            for action in ("sync", "ignore", "regenerate", "edit", "preview", "execute"):
                path = "/api/messages/" + action
                headers = {"Content-Type": "application/json"}
                for origin in ("", "http://example.org", "http://localhost:1111"):
                    with self.assertRaises(HTTPError):
                        urlopen(Request(self.url + path, b"{}", dict(headers, Origin=origin)))
                with urlopen(Request(self.url + path, b"{}", dict(headers, Origin=self.url))) as response:
                    self.assertEqual(response.status, 200)
                proxy.assert_called_once_with(path, {})
                proxy.reset_mock()

    def test_beijing_time_defaults_and_last_run_are_independent(self):
        with patch.object(self.app, "datetime") as clock:
            clock.now.return_value = datetime(2026, 12, 28, 6, 29)
            schedule = self.app.collection_schedule
            self.assertEqual(schedule("message")["time"], "06:30")
            self.assertFalse(schedule("message")["due"])
            clock.now.return_value = datetime(2026, 12, 28, 6, 30)
            self.assertTrue(schedule("message")["due"])
            self.assertEqual(clock.now.call_args.args[0].utcoffset(None).total_seconds(), 28800)
            schedule("message", {"time": "07:05"})
            self.assertFalse(schedule("message")["due"])
            with self.assertRaises(ValueError):
                schedule("message", {"time": "24:00"})
            self.assertEqual(schedule("message")["time"], "07:05")
            self.app.ENV_FILE.with_name("message-schedule.last").write_text("2026-12-28")
            clock.now.return_value = datetime(2026, 12, 28, 7, 6)
            self.assertFalse(schedule("message")["due"])
            self.assertFalse(self.app.ENV_FILE.with_name("comment-schedule.json").exists())
