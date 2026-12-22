#!/usr/bin/env python3
"""Download and validate the local Linux/Windows Whisper model once at setup."""
from pathlib import Path
import os
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from assembly import video_assembly as core


def main() -> None:
    from faster_whisper import WhisperModel
    from faster_whisper.utils import download_model

    model = os.environ.get("VIDEO_ASSEMBLY_WHISPER_MODEL", "medium")
    model_name = "large-v3" if model == "large" else model
    model_path = core.caption_model_path()
    print(f"准备 Whisper {model_name}：{model_path}", flush=True)
    download_model(model_name, output_dir=str(model_path))
    WhisperModel(str(model_path), device="cpu", compute_type="int8", local_files_only=True)
    status = core.caption_runtime_status()
    if not status["ok"]:
        raise RuntimeError(status["detail"])
    print(status["detail"], flush=True)


if __name__ == "__main__":
    main()
