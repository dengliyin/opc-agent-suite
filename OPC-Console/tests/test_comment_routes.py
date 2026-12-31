import importlib.util
import json
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen


class CommentRoutesTest(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("console", Path(__file__).parents[1] / "kesai_app.py")
        app = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(app)
        server = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}"
        self.app = app

    def test_only_reviewed_actions_from_local_console(self):
        app, url = self.app, self.url
        self.assertIn('href="/comments"', app.INDEX_HTML)
        main = urlopen(url + "/comments").read().decode()
        self.assertIn('href="/comments/logs"', main)
        self.assertIn('id="sync"', main)
        self.assertIn('id="schedule"', main)
        self.assertNotIn('历史评论', main)
        self.assertNotIn('/history', main)
        self.assertNotIn("累计已完成", main)
        self.assertNotIn("batch.windows", main)
        logs = urlopen(url + "/comments/logs").read().decode()
        self.assertIn('href="/comments"', logs)
        self.assertIn("/api/comments/logs", logs)
        with patch.object(app, "comments_request", return_value=(200, {"ok": True})) as proxy:
            for path in ("/api/comments", "/api/comments/profiles", "/api/comments/logs", "/api/comments/pending"):
                self.assertTrue(json.load(urlopen(url + path))["ok"])
                proxy.assert_called_with(path)
            request = Request(url + "/api/comments/sync", b'{"profile_id":"p","action":"delete"}',
                              {"Content-Type": "application/json"})
            self.assertEqual(urlopen(request).status, 200)
            proxy.assert_called_with("/api/comments/sync", {"profile_id": "p"})
            for action in ("reply", "delete"):
                with self.assertRaises(HTTPError) as error:
                    urlopen(url + "/api/comments/" + action, b"{}")
                self.assertEqual(error.exception.code, 404)
            for action in ("ignore", "regenerate", "edit", "preview", "execute"):
                path = "/api/comments/" + action
                for origin in ("https://example.org", "http://localhost:1000", ""):
                    with self.assertRaises(HTTPError):
                        urlopen(Request(url + path, b"{}", {"Content-Type": "application/json", "Origin": origin}))
                headers = {"Content-Type": "application/json", "Origin": url}
                self.assertEqual(urlopen(Request(url + path, b"{}", headers)).status, 200)
                proxy.assert_called_with(path, {})
            self.assertEqual(proxy.call_count, 10)

    def test_history_progress_and_local_batch(self):
        url = self.url
        headers = {"Content-Type": "application/json", "Origin": url}
        with patch.object(self.app, "comments_request", return_value=(200, {"ok": True})) as proxy:
            status = "/api/comments/history?profile_id=p"
            self.assertTrue(json.load(urlopen(url + status))["ok"])
            proxy.assert_called_with(status)
            path = "/api/comments/history"
            with self.assertRaises(HTTPError):
                urlopen(Request(url + path, b'{"profile_id":"p"}', {"Content-Type": "application/json"}))
            invalid = [{"profile_id": "p", "limit": limit} for limit in (0, 21, 3.5, True)]
            for payload in invalid + [{}, {"profile_id": ["p"]}, {"profile_id": " "}, []]:
                body = json.dumps(payload).encode()
                with self.assertRaises(HTTPError) as error:
                    urlopen(Request(url + path, body, headers))
                self.assertEqual(error.exception.code, 400)
            for limit in (None, 1, 20):
                payload = {"profile_id": "p", "action": "delete"}
                if limit is not None:
                    payload["limit"] = limit
                self.assertEqual(urlopen(Request(url + path, json.dumps(payload).encode(), headers)).status, 200)
                proxy.assert_called_with(path, {"profile_id": "p", "limit": limit or 10})
            self.assertEqual(proxy.call_count, 4)
