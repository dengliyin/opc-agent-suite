from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from assembly import video_assembly as core


class CaptionBackendTests(unittest.TestCase):
    def test_philippines_uses_tagalog_language_code(self):
        self.assertEqual(core.caption_language(Path("seedance-复刻-产品-PH-demo.md")), "tl")

    def test_linux_readiness_requires_backend_and_complete_model(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "caption.py").touch()
            (root / "fonts").mkdir()
            (root / "fonts" / "Roboto-Black.ttf").touch()
            with (
                patch.object(core.sys, "platform", "linux"),
                patch.object(core, "CAPTION_TOOL_PATH", root / "caption.py"),
                patch.object(core, "CAPTION_TOOL_ROOT", root),
                patch.dict(os.environ, {"VIDEO_ASSEMBLY_CAPTION_CACHE_ROOT": str(root), "VIDEO_ASSEMBLY_WHISPER_MODEL": "medium"}),
                patch.object(core.importlib.util, "find_spec", return_value=object()),
            ):
                self.assertFalse(core.caption_runtime_ready())
                model = core.caption_model_path()
                model.mkdir()
                for name in ("model.bin", "config.json", "tokenizer.json", "vocabulary.txt"):
                    (model / name).write_text("data")
                self.assertTrue(core.caption_runtime_ready())
                with patch.object(core.importlib.util, "find_spec", return_value=None):
                    self.assertFalse(core.caption_runtime_ready())

    def test_linux_transcription_uses_local_model_and_keeps_word_times(self):
        path = ROOT / "assembly/vendor/tiktok-karaoke-captions/caption.py"
        spec = importlib.util.spec_from_file_location("local_caption_backend", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        segment = SimpleNamespace(start=0.1, end=0.8, text="Ciao mondo", words=[SimpleNamespace(word="Ciao", start=0.1, end=0.4)])
        whisper = Mock()
        whisper.transcribe.return_value = ([segment], SimpleNamespace(language="it"))
        constructor = Mock(return_value=whisper)
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with (
                patch.object(module.sys, "platform", "linux"),
                patch.dict(os.environ, {"VIDEO_ASSEMBLY_CAPTION_CACHE_ROOT": str(root)}),
                patch.dict(sys.modules, {"faster_whisper": SimpleNamespace(WhisperModel=constructor)}),
            ):
                result = module.transcribe_json(root / "audio.wav", root, "transcript", "medium", "it", None)
            saved = json.loads((root / "transcript.json").read_text())
        constructor.assert_called_once_with(str(root / "faster-whisper-medium"), device="cpu", compute_type="int8", local_files_only=True)
        self.assertEqual(whisper.transcribe.call_args.kwargs["language"], "it")
        self.assertTrue(whisper.transcribe.call_args.kwargs["word_timestamps"])
        self.assertEqual(saved, result)
        self.assertEqual(result["segments"][0]["words"][0], {"word": "Ciao", "start": 0.1, "end": 0.4})
