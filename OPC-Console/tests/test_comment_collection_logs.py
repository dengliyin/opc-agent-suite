import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, call


def load(path):
    spec = importlib.util.spec_from_file_location(path.stem, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


console = Path(__file__).resolve().parents[1]
app = load(console / "kesai_app.py")
collector = load(console.parent / "scripts/collect_tiktok_comments.py")


class CollectionLogsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.logs = Path(tmp.name) / "comment-collections"
        for mock in (patch.object(collector, "log_directory", return_value=self.logs),
                     patch.object(app, "ENV_FILE", Path(tmp.name) / ".env")):
            mock.start()
            self.addCleanup(mock.stop)

    def test_zero_new_and_partial_windows_preserve_execution_history(self):
        profiles = {"profiles": [{"seq": 2, "id": "b"}, {"seq": 1, "id": "a"}]}
        ok = dict(complete=True, browser_closed=True, received=4, added=0, handle="private")
        for result, code in [(ok, 0), (TimeoutError("timeout"), 1)]:
            with patch.object(collector, "request", side_effect=[
                    {"batch": {"running": False}}, profiles, result, ok]) as req:
                self.assertEqual(collector.collect(), code)
                self.assertEqual(req.call_args_list, [call(""), call("/profiles"),
                    call("/sync", {"profile_id": "a"}), call("/sync", {"profile_id": "b"})])
        (self.logs / "bad.json").write_text("{")
        with patch.object(app, "comments_request", return_value=(200, {"batches": [{"id": 1}]})):
            data = app.comment_logs()
        self.assertEqual(data["batches"], [{"id": 1}])
        self.assertIn("warning", data)
        self.assertEqual(len(data["collections"]), 2)
        self.assertNotIn("private", json.dumps(data))
        self.assertEqual(sum("error" in run["windows"][0] for run in data["collections"]), 1)
        for run in data["collections"]:
            self.assertFalse(run["running"])
            self.assertEqual(run["windows"][1]["added"], 0)

    def test_busy_batch_is_logged_without_opening_windows(self):
        with patch.object(collector, "request", return_value={"batch": {"running": True}}) as req:
            with self.assertRaises(ValueError):
                collector.collect()
            req.assert_called_once_with("")
        with patch.object(app, "comments_request", return_value=(503, {})):
            run, = app.comment_logs()["collections"]
        self.assertIn("未启动采集", run["error"])
        self.assertFalse(run["running"])
