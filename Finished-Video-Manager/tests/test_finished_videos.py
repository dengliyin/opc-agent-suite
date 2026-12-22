import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from finished_video_manager import web


class FinishedVideoScanTest(unittest.TestCase):
    def test_scan_and_cached_overlay_isolate_platforms_across_path_changes(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            first = root / "P1" / "one.mp4"
            second = root / "P1" / "two.mp4"
            first.parent.mkdir()
            first.touch()
            second.touch()
            old = {"status": "published", "video_path": "/archive/P1/one.mp4"}
            facebook = {"status": "published", "video_path": str(first), "platform": "facebook"}
            instagram = {"status": "published", "video_path": str(second), "platform": "instagram"}
            records = [old, facebook, instagram, {**instagram, "status": "failed", "platform": "tiktok"}]
            with patch.object(web, "FINISHED_VIDEO_ROOT", root):
                first_video, second_video = web.scan_finished_videos({}, records)
            self.assertEqual(first_video["published_platforms"], ["facebook", "tiktok"])
            self.assertEqual(first_video["published_record"], old)
            self.assertEqual(second_video["published_platforms"], ["instagram"])
            self.assertFalse(second_video["published"])  # A legacy TikTok client may still select it.

            with patch.object(web, "load_publish_records", return_value=[old]):
                fresh = web.overlay_live_publish_state({"videos": [first_video, second_video]})
            self.assertEqual([v["published_platforms"] for v in fresh["videos"]], [["tiktok"], []])
            self.assertTrue(fresh["videos"][0]["published"])
            self.assertEqual(first_video["published_platforms"], ["facebook", "tiktok"])

    def test_unconnected_platforms_cannot_reach_tiktok_even_in_a_mixed_batch(self) -> None:
        with patch.object(web, "list_bitbrowser_profiles") as profiles, patch.object(web, "publish_tiktok_video") as publish:
            for platform in ("typo", None):
                with self.subTest(platform=platform):
                    for payload in ({"platform": platform}, {"tasks": [{"platform": "tiktok"}, {"platform": platform}]}):
                        with self.assertRaisesRegex(ValueError, "尚未接通|不支持"):
                            web.build_queue_tasks({"tasks": [{}], "profile_id": "unused", **payload})
                    with self.assertRaisesRegex(ValueError, "尚未接通|不支持"):
                        web.run_tiktok_publish_locked({"platform": platform})
            profiles.assert_not_called()
            publish.assert_not_called()

    def test_cached_video_publish_status_uses_live_records(self) -> None:
        current_path = Path("/vault/成品视频/P1/demo.mp4")
        legacy_path = Path("/old-vault/成品视频/P1/demo.mp4")
        stale_path = Path("/vault/成品视频/P1/stale.mp4")
        state = {
            "videos": [
                {"path": current_path.as_posix(), "published": False, "published_record": None},
                {"path": stale_path.as_posix(), "published": True, "published_record": {"status": "published"}},
            ],
            "publish_records": [],
        }
        live_record = {"status": "published", "video_path": legacy_path.as_posix(), "completed_at": "2026-08-26"}

        with patch.object(web, "load_publish_records", return_value=[live_record]):
            result = web.overlay_live_publish_state(state)

        self.assertTrue(result["videos"][0]["published"])
        self.assertEqual(result["videos"][0]["published_record"], live_record)
        self.assertFalse(result["videos"][1]["published"])
        self.assertIsNone(result["videos"][1]["published_record"])
        self.assertEqual(result["publish_records"], [live_record])

    def test_thumbnail_uses_first_video_frame(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            video = root / "video.mp4"
            video.write_bytes(b"video")
            cache = root / "cache"
            commands = []

            def run(command, **kwargs):
                commands.append(command)
                Path(command[-1]).write_bytes(b"png")
                return SimpleNamespace(returncode=0)

            with patch.object(web, "THUMBNAIL_ROOT", cache), patch.object(web.subprocess, "run", run):
                thumbnail = web.video_thumbnail_path(video)

        self.assertEqual(thumbnail.name, "first-frame.png")
        self.assertIn("-frames:v", commands[0])
        self.assertEqual(commands[0][commands[0].index("-frames:v") + 1], "1")

    def test_new_layout_uses_modified_date_and_hides_legacy_duplicate(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            product = "EX05-示例产品"
            filename = f"omni-裂变-{product}-TH_008.mp4"
            new_path = root / product / filename
            legacy_path = root / "omni" / "2026-07-13" / product / filename
            new_path.parent.mkdir(parents=True)
            new_path.write_bytes(b"new")
            timestamp = datetime(2026, 7, 15, 9, 30).timestamp()
            os.utime(new_path, (timestamp, timestamp))
            record = {"status": "published", "video_path": legacy_path.as_posix()}

            with patch.object(web, "FINISHED_VIDEO_ROOT", root):
                videos = web.scan_finished_videos({}, [record])

        self.assertEqual(len(videos), 1)
        self.assertEqual(videos[0]["path"], new_path.as_posix())
        self.assertEqual(videos[0]["date"], "2026-07-15")
        self.assertEqual(videos[0]["workflow"], "")
        self.assertIn("/api/video/thumbnail?path=", videos[0]["thumbnail_url"])
        self.assertIn("&v=first-frame-v1", videos[0]["thumbnail_url"])
        self.assertTrue(videos[0]["published"])

    def test_product_code_is_normalized_for_mapping_lookup(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            product = "NeckFan01-数显无叶挂脖风扇"
            path = root / product / f"omni-裂变-{product}-IT-demo.mp4"
            path.parent.mkdir(parents=True)
            path.write_bytes(b"video")

            with patch.object(web, "FINISHED_VIDEO_ROOT", root):
                videos = web.scan_finished_videos({}, [])

        self.assertEqual(videos[0]["product_code"], "NECKFAN01")

    def test_old_path_resolves_to_new_layout(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            product = "EX05-示例产品"
            filename = "demo.mp4"
            old_path = root / "omni" / "2026-07-13" / product / filename
            new_path = root / product / filename
            new_path.parent.mkdir(parents=True)
            old_path.parent.mkdir(parents=True)
            new_path.write_bytes(b"new")
            old_path.write_bytes(b"old")

            with patch.object(web, "FINISHED_VIDEO_ROOT", root):
                resolved = web.resolve_finished_video_path(old_path.as_posix())

        self.assertEqual(resolved, new_path.resolve().as_posix())

    def test_multiple_legacy_paths_share_one_finished_video_index(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            first = root / "archive" / "P1" / "first.mp4"
            second = root / "archive" / "P2" / "second.mp4"
            first.parent.mkdir(parents=True)
            second.parent.mkdir(parents=True)
            first.write_bytes(b"first")
            second.write_bytes(b"second")
            old_first = root / "old" / "P1" / first.name
            old_second = root / "old" / "P2" / second.name

            with (
                patch.object(web, "FINISHED_VIDEO_ROOT", root),
                patch.object(web, "_FINISHED_VIDEO_INDEX_ROOT", None),
                patch.object(web, "_FINISHED_VIDEO_INDEX", {}),
                patch.object(web, "_snapshot_finished_video_index", return_value={}),
                patch.object(web, "_build_finished_video_index", wraps=web._build_finished_video_index) as build_index,
            ):
                resolved_first = web.resolve_finished_video_path(old_first.as_posix())
                resolved_second = web.resolve_finished_video_path(old_second.as_posix())

        self.assertEqual(resolved_first, first.resolve().as_posix())
        self.assertEqual(resolved_second, second.resolve().as_posix())
        build_index.assert_called_once_with(root.resolve())

    def test_legacy_paths_reuse_persistent_snapshot_without_scanning_vault(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            current = root / "P1" / "demo.mp4"
            old = root / "archive" / "P1" / current.name
            current.parent.mkdir(parents=True)
            current.write_bytes(b"video")
            snapshot_index = {web._finished_video_lookup_key(current): current}

            with (
                patch.object(web, "FINISHED_VIDEO_ROOT", root),
                patch.object(web, "_FINISHED_VIDEO_INDEX_ROOT", None),
                patch.object(web, "_FINISHED_VIDEO_INDEX", {}),
                patch.object(web, "_snapshot_finished_video_index", return_value=snapshot_index),
                patch.object(web, "_build_finished_video_index") as build_index,
            ):
                resolved = web.resolve_finished_video_path(old.as_posix())

        self.assertEqual(resolved, current.resolve().as_posix())
        build_index.assert_not_called()

    def test_index_ttl_starts_after_slow_build_finishes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            with (
                patch.object(web, "FINISHED_VIDEO_ROOT", root),
                patch.object(web, "_FINISHED_VIDEO_INDEX_ROOT", None),
                patch.object(web, "_FINISHED_VIDEO_INDEX_AT", 0.0),
                patch.object(web, "_snapshot_finished_video_index", return_value={}),
                patch.object(web, "_build_finished_video_index", return_value={}),
                patch.object(web.time, "monotonic", side_effect=[10.0, 10.0, 200.0]),
            ):
                web._finished_video_index()
                self.assertEqual(web._FINISHED_VIDEO_INDEX_AT, 200.0)

    def test_legacy_layout_keeps_path_date_when_no_new_copy_exists(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            product = "EX05-示例产品"
            path = root / "omni" / "2026-07-13" / product / "legacy.mp4"
            path.parent.mkdir(parents=True)
            path.write_bytes(b"legacy")

            with patch.object(web, "FINISHED_VIDEO_ROOT", root):
                videos = web.scan_finished_videos({}, [])

        self.assertEqual(len(videos), 1)
        self.assertEqual(videos[0]["date"], "2026-07-13")
        self.assertEqual(videos[0]["workflow"], "omni")


if __name__ == "__main__":
    unittest.main()
