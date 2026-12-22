from __future__ import annotations

import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from finished_video_manager import photo_library, web
from finished_video_manager.publish_queue import PublishQueue


class SinglePhotoDeletionTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.data = Path(temporary.name)
        self.root = self.data / "成品图文"
        self.root.mkdir()

    def make_group(self, name: str, extensions: tuple[str, ...] = (".png", ".jpg", ".webp")):
        product = "DEMO04-DEMO泡泡染"
        directory = self.root / product
        directory.mkdir(exist_ok=True)
        base = directory / f"{product}-MY-原创-{name}"
        photos = [base.with_name(f"{base.name}-{n:02}{ext}") for n, ext in enumerate(extensions, 1)]
        for n, photo in enumerate(photos, 1):
            photo.write_bytes(f"photo {n}".encode())
        caption = base.with_name(f"{base.name}-文案.md")
        caption.write_text("## 标题\nKenali DEMO.\n\n## 正文\nBaca arahan.\n\n## 标签\n#DEMO\n", encoding="utf-8")
        return self.relative(base), photos, caption

    def relative(self, path: Path) -> str:
        return path.relative_to(self.root).as_posix()

    def archive_snapshot(self) -> dict[str, bytes]:
        return {
            self.relative(file): file.read_bytes()
            for folder in self.root.iterdir() if folder.name != "图文回收站" and folder.is_dir()
            for file in folder.iterdir() if file.is_file() and not file.is_symlink()
        }

    def trash(self, photo: Path) -> Path:
        return photo_library.trash_single_photo(self.root, self.relative(photo), photo_library.photo_file_revision(photo))

    def start_test_server(self) -> None:
        self.executor = Mock(side_effect=AssertionError("Single-image deletion must not execute the publish worker"))
        self.queue = PublishQueue(self.data / "queue.sqlite3", self.executor)
        for mock in (
            patch.object(web, "FINISHED_PHOTO_ROOT", self.root),
            patch.object(web, "PUBLISH_QUEUE", self.queue),
            patch.object(web, "PHOTO_LIBRARY_LOCK", threading.Lock()),
            patch.object(web, "DATA_ROOT", self.data),
            patch.object(web, "PUBLISH_RECORDS_PATH", self.data / "publish_records.json"),
            patch.object(web, "PUBLISH_CONFIG_PATH", self.data / "publish_config.json"),
        ):
            mock.start()
            self.addCleanup(mock.stop)
        server = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
        self.addCleanup(server.server_close)
        self.url = f"http://127.0.0.1:{server.server_address[1]}"
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)

    def post_delete(self, photo_path: str, revision: str) -> dict:
        request = Request(
            self.url + "/api/photos/image/delete", data=json.dumps({"photo_path": photo_path, "revision": revision}).encode(),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with urlopen(request, timeout=4) as response:
            return json.load(response)

    def test_delete_middle_preserves_survivor_order_extension_and_unrelated_group(self) -> None:
        group_id, photos, caption = self.make_group("选中")
        _, other_photos, other_caption = self.make_group("选中-类似组")
        undeleted = {file: file.read_bytes() for file in [caption, *other_photos, other_caption]}
        old = photos[1].read_bytes()

        trash = self.trash(photos[1])

        self.assertEqual(trash.parent.resolve(), (self.root / "图文回收站").resolve())
        self.assertEqual((trash / self.relative(photos[1])).read_bytes(), old)
        self.assertEqual([path.name for path in trash.rglob("*") if path.is_file()], [photos[1].name])
        self.assertEqual(photos[0].read_bytes(), b"photo 1")
        self.assertEqual((self.root / f"{group_id}-02.webp").read_bytes(), b"photo 3")
        self.assertFalse(photos[1].exists())
        self.assertFalse(photos[2].exists())
        self.assertEqual({file: file.read_bytes() for file in undeleted}, undeleted)

    def test_delete_first_renumbers_remaining_images_from_one(self) -> None:
        group, photos, caption = self.make_group("封面")
        expected_caption = caption.read_bytes()

        self.trash(photos[0])

        self.assertEqual((self.root / f"{group}-01.jpg").read_bytes(), b"photo 2")
        self.assertEqual((self.root / f"{group}-02.webp").read_bytes(), b"photo 3")
        self.assertFalse(photos[0].exists())
        self.assertEqual(caption.read_bytes(), expected_caption)

    def test_delete_last_number_keeps_preceding_files_and_only_image_deletion_preserves_caption(self) -> None:
        _, photos, caption = self.make_group("最后")
        expected_caption = caption.read_bytes()
        self.trash(photos[2])
        self.assertEqual([photo.read_bytes() for photo in photos[:2]], [b"photo 1", b"photo 2"])
        self.assertFalse(photos[2].exists())

        _, only_photos, only_caption = self.make_group("单张", (".png",))
        expected_only_caption = only_caption.read_bytes()
        trash = self.trash(only_photos[0])
        self.assertFalse(only_photos[0].exists())
        self.assertEqual((trash / self.relative(only_photos[0])).read_bytes(), b"photo 1")
        self.assertEqual(only_caption.read_bytes(), expected_only_caption)
        self.assertEqual(caption.read_bytes(), expected_caption)

    def test_old_revision_cannot_delete_renumbered_file_with_same_filename(self) -> None:
        _, photos, _ = self.make_group("同名", (".png", ".png", ".png"))
        old_revision = photo_library.photo_file_revision(photos[1])
        self.trash(photos[1])
        after_first_delete = self.archive_snapshot()
        batches = set((self.root / "图文回收站").iterdir())
        self.assertEqual(photos[1].read_bytes(), b"photo 3")
        self.assertNotEqual(photo_library.photo_file_revision(photos[1]), old_revision)

        with self.assertRaises(ValueError):
            photo_library.trash_single_photo(self.root, self.relative(photos[1]), old_revision)

        self.assertEqual(self.archive_snapshot(), after_first_delete)
        self.assertEqual(set((self.root / "图文回收站").iterdir()), batches)

    def test_rejects_traversal_and_in_group_symlink_before_moving_anything(self) -> None:
        _, photos, _ = self.make_group("安全")
        revision = photo_library.photo_file_revision(photos[0])
        outside = self.data / "outside.png"
        outside.write_bytes(b"outside")
        photos[1].unlink()
        photos[1].symlink_to(outside)
        initial = self.archive_snapshot()
        for bad in ("../outside.png", str(photos[0]), self.relative(photos[1]), self.relative(photos[0])):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                photo_library.trash_single_photo(self.root, bad, revision)
        self.assertEqual(self.archive_snapshot(), initial)
        self.assertTrue(photos[1].is_symlink())
        self.assertEqual(outside.read_bytes(), b"outside")
        trash = self.root / "图文回收站"
        self.assertFalse(trash.exists())

    def test_failed_numbering_restores_original_paths_and_contents(self) -> None:
        group, photos, _ = self.make_group("回滚")
        initial = self.archive_snapshot()
        final_target = self.root.resolve() / f"{group}-02.webp"
        link = photo_library.os.link
        attempted = False

        def fail_final_number(source: Path, target: Path, **kwargs) -> None:
            nonlocal attempted
            if target == final_target and not attempted:
                attempted = True
                raise OSError("simulated failure while numbering last retained image")
            link(source, target, **kwargs)

        with patch.object(photo_library.os, "link", fail_final_number), self.assertRaises(RuntimeError):
            self.trash(photos[0])

        self.assertTrue(attempted)
        self.assertEqual(self.archive_snapshot(), initial)
        self.assertFalse(any(file.is_file() for file in (self.root / "图文回收站").rglob("*")))

    def test_api_supplies_revision_and_blocks_active_or_uncertain_queue_states(self) -> None:
        self.start_test_server()
        group_id, photos, _ = self.make_group("排队")
        photo_path = self.relative(photos[0])
        with urlopen(self.url + "/api/photos", timeout=4) as response:
            group, = json.load(response)["groups"]
        revision = group["photos"][0]["revision"]
        self.assertEqual(revision, photo_library.photo_file_revision(photos[0]))
        task_id, = self.queue.enqueue([{"content_type": "photo", "video_path": group_id}])
        initial = self.archive_snapshot()

        for status in ("pending", "running", "needs_review"):
            with self.subTest(status=status):
                with self.queue._connect() as connection:
                    connection.execute("UPDATE queue_tasks SET status=? WHERE id=?", (status, task_id))
                with self.assertRaises(HTTPError) as caught:
                    self.post_delete(photo_path, revision)
                self.assertEqual(caught.exception.code, 400)
                self.assertEqual(self.archive_snapshot(), initial)
                self.assertEqual(self.queue.payload()["tasks"][0]["status"], status)

        other_group, other_photos, _ = self.make_group("未排队")
        other_path = self.relative(other_photos[1])
        response = self.post_delete(other_path, photo_library.photo_file_revision(other_photos[1]))
        self.assertTrue(response["ok"])
        self.assertFalse(Path(response["trash_path"]).is_absolute())
        self.assertTrue((self.root / response["trash_path"] / other_path).is_file())
        self.assertEqual((self.root / f"{other_group}-02.webp").read_bytes(), b"photo 3")
        self.assertTrue(all(photo.is_file() for photo in photos))
        self.executor.assert_not_called()
