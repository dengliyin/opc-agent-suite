from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from assembly import router as server  # noqa: E402


class CaptionStatusTests(unittest.TestCase):
    def setUp(self) -> None:
        app = FastAPI()
        app.include_router(server.router)
        self.client = TestClient(app)
        self.caption_status = {
            "ok": False,
            "backend": "faster-whisper",
            "model": "medium",
            "path": "/cache/medium",
            "detail": "逐词字幕缺少本地 Whisper 模型 medium",
        }

    def test_state_reports_optional_caption_status_without_blocking_assembly(self) -> None:
        with (
            patch.object(server, "read_report", return_value={"items": []}),
            patch.object(server, "runtime_checks", return_value=[{"ok": True}]),
            patch.object(server, "output_items", return_value=[]),
            patch.object(server.core, "caption_runtime_status", return_value=self.caption_status),
        ):
            response = self.client.get("/assembly/api/state")

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["offline_ready"])
        self.assertEqual(response.json()["caption_runtime"], self.caption_status)

    def test_missing_caption_model_explains_error_and_keeps_none_available(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            report_path = Path(temporary) / "scan.json"
            report_path.write_text(
                json.dumps({"scan_id": "current", "items": [{"script_dir": "/one", "status": "missing"}]}),
                encoding="utf-8",
            )
            with (
                patch.object(server.core, "REPORT_PATH", report_path),
                patch.object(server, "runtime_checks", return_value=[{"ok": True}]),
                patch.object(server.core, "caption_runtime_ready", return_value=False),
                patch.object(server.core, "caption_runtime_status", return_value=self.caption_status),
                patch.object(server.JOB, "start", return_value={"status": "queued"}) as start,
            ):
                request = {"confirmed": True, "scan_id": "current", "script_dirs": ["/one"]}
                response = self.client.post("/assembly/api/assemble", json={**request, "caption_mode": "karaoke"})
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.json()["detail"], self.caption_status["detail"])
                start.assert_not_called()
                response = self.client.post("/assembly/api/assemble", json={**request, "caption_mode": "none"})

        self.assertEqual(response.status_code, 202)
        start.assert_called_once()

    def test_ui_disables_unavailable_captions_and_reenables_when_ready(self) -> None:
        node = shutil.which("node")
        if not node:
            bundled = Path.home() / ".cache/codex-runtimes/codex-primary-runtime/dependencies/node/bin/node"
            node = str(bundled) if bundled.is_file() else None
        if not node:
            self.skipTest("Node.js unavailable")
        javascript = ROOT / "static/assembly/app.js"
        test = r'''
const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const elements = new Map();
const radios = {};
for (const value of ['none', 'karaoke']) {
  let checked = value === 'karaoke';
  radios[value] = { value, disabled: false,
    get checked() { return checked; },
    set checked(next) {
      checked = next;
      if (next) for (const [key, radio] of Object.entries(radios)) if (key !== value) radio.checked = false;
    },
  };
}
const document = {
  getElementById(id) {
    if (!elements.has(id)) elements.set(id, { textContent: '', classList: { toggle() {} } });
    return elements.get(id);
  },
  querySelector(selector) {
    if (selector.endsWith(':checked')) return Object.values(radios).find(radio => radio.checked);
    return radios[selector.match(/value="([^"]+)"/)[1]];
  },
};
const source = fs.readFileSync(process.argv[1], 'utf8').split("document.querySelector('.statStrip').addEventListener")[0];
vm.runInNewContext(source + `
state.caption_runtime = { ok: false, detail: '缺少本地模型 medium' };
renderCaptionRuntime();
assert.equal(radios.karaoke.disabled, true);
assert.equal(radios.none.disabled, false);
assert.equal(radios.none.checked, true);
assert.equal($('captionRuntimeState').textContent, '缺项');
assert.equal($('confirmCaptionModeLabel').textContent, '不生成字幕');
assert.match($('confirmCaptionRuntime').textContent, /缺少本地模型 medium/);
state.caption_runtime = { ok: true, detail: '本地模型已就绪' };
renderCaptionRuntime();
assert.equal(radios.karaoke.disabled, false);
assert.equal($('captionRuntimeState').textContent, '就绪');
`, { document, radios, assert });
'''
        result = subprocess.run([node, "-e", test, str(javascript)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        html = (ROOT / "static/assembly/index.html").read_text(encoding="utf-8")
        self.assertEqual(set(re.findall(r'name="captionMode" value="([^"]+)"', html)), {"none", "karaoke"})


if __name__ == "__main__":
    unittest.main()
