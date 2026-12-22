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


class PhotoDeletionTest(unittest.TestCase):
    PRODUCT = "DEMO04-DEMO泡泡染"

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.data = Path(temporary.name)
        self.root = self.data / "成品图文"
        self.root.mkdir()

    def make_group(self, theme: str, *, product: str = PRODUCT, root: Path | None = None) -> tuple[str, list[Path]]:
        archive = self.root if root is None else root
        directory = archive / product
        directory.mkdir(parents=True, exist_ok=True)
        stem = f"{product}-MY-参考XHS-{theme}"
        members = [directory / f"{stem}{suffix}" for suffix in ("-01.png", "-02.jpg", "-文案.md")]
        members[0].write_bytes(b"first image")
        members[1].write_bytes(b"second image")
        members[2].write_text("## 标题\nKenali DEMO.\n\n## 正文\nBaca arahan.\n\n## 标签\n#DEMO\n", encoding="utf-8")
        return f"{product}/{stem}", members

    def start_test_server(self) -> None:
        self.executor = Mock(side_effect=AssertionError("Deletion tests must not execute the publish worker"))
        self.queue = PublishQueue(self.data / "queue.sqlite3", self.executor)
        self.history_path = self.data / "publish_records.json"
        self.history_path.write_text("[]\n", encoding="utf-8")
        for mock in (
            patch.object(web, "FINISHED_PHOTO_ROOT", self.root),
            patch.object(web, "PUBLISH_QUEUE", self.queue),
            patch.object(web, "PHOTO_LIBRARY_LOCK", threading.Lock()),
            patch.object(web, "DATA_ROOT", self.data),
            patch.object(web, "PUBLISH_RECORDS_PATH", self.history_path),
            patch.object(web, "PUBLISH_CONFIG_PATH", self.data / "publish_config.json"),
        ):
            mock.start()
            self.addCleanup(mock.stop)
        server = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
        self.addCleanup(server.server_close)
        self.url = f"http://127.0.0.1:{server.server_address[1]}/api/photos/delete"
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)

    def delete(self, ids: list[str]) -> dict:
        request = Request(
            self.url, data=json.dumps({"group_ids": ids}).encode(),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with urlopen(request, timeout=4) as response:
            return json.load(response)

    def test_batch_moves_complete_groups_only_and_creates_unique_trash_paths(self) -> None:
        first, first_files = self.make_group("A")
        second, second_files = self.make_group("B", product="TR05-生发精华")
        third, third_files = self.make_group("A-延伸")
        chosen = first_files + second_files
        original_bytes = {path.relative_to(self.root): path.read_bytes() for path in chosen}

        trash = photo_library.trash_photo_groups(self.root, [first, second])

        self.assertEqual(trash.parent.resolve(), (self.root / "图文回收站").resolve())
        self.assertTrue(all(not path.exists() for path in chosen))
        self.assertTrue(all(path.is_file() for path in third_files))
        self.assertEqual({path.relative_to(trash): path.read_bytes() for path in trash.rglob("*") if path.is_file()}, original_bytes)
        self.assertEqual([group["id"] for group in photo_library.scan_photo_groups(self.root)["groups"]], [third])
        self.assertNotEqual(photo_library.trash_photo_groups(self.root, [third]), trash)

    def test_any_missing_group_keeps_entire_batch_untouched(self) -> None:
        valid, files = self.make_group("保留")
        unknown = f"{self.PRODUCT}/{self.PRODUCT}-MY-参考TK-不存在"

        with self.assertRaises(ValueError):
            photo_library.trash_photo_groups(self.root, [valid, unknown])

        self.assertTrue(all(path.is_file() for path in files))
        self.assertFalse((self.root / "图文回收站").exists())

    def test_move_error_restores_files_already_moved_in_the_batch(self) -> None:
        group, files = self.make_group("回滚")
        original = {file: file.read_bytes() for file in files}
        trash = self.root.resolve() / "图文回收站"
        rename = Path.rename
        attempts = 0

        def fail_second_move(source: Path, target: Path) -> Path:
            nonlocal attempts
            if target.is_relative_to(trash):
                attempts += 1
                if attempts == 2:
                    raise OSError("simulated move failure")
            return rename(source, target)

        with patch.object(Path, "rename", fail_second_move), self.assertRaises(RuntimeError):
            photo_library.trash_photo_groups(self.root, [group])

        self.assertEqual(attempts, 2)
        self.assertEqual({file: file.read_bytes() for file in files}, original)
        self.assertFalse(any(file.is_file() for file in trash.rglob("*")))

    def test_traversal_absolute_and_group_directory_symlink_are_rejected(self) -> None:
        valid, files = self.make_group("保留")
        outside = self.data / "outside"
        other_id, outside_files = self.make_group("外部", product="TR05-生发精华", root=outside)
        (self.root / "TR05-生发精华").symlink_to(outside / "TR05-生发精华", target_is_directory=True)
        for invalid in (f"../outside/{other_id}", (outside / other_id).as_posix(), other_id):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                photo_library.trash_photo_groups(self.root, [valid, invalid])

        self.assertTrue(all(path.is_file() for path in files + outside_files))
        self.assertFalse((self.root / "图文回收站").exists())

    def test_symlink_member_cannot_be_removed_or_partially_trash_its_group(self) -> None:
        good, good_files = self.make_group("保留")
        linked, linked_files = self.make_group("含外部链接")
        outside_file = self.data / "outside.png"
        outside_file.write_bytes(b"outside content")
        linked_files[0].unlink()
        linked_files[0].symlink_to(outside_file)

        with self.assertRaises(ValueError):
            photo_library.trash_photo_groups(self.root, [good, linked])

        self.assertTrue(linked_files[0].is_symlink())
        self.assertEqual(outside_file.read_bytes(), b"outside content")
        self.assertTrue(all(path.is_file() for path in good_files + linked_files[1:]))
        self.assertFalse((self.root / "图文回收站").exists())

    def test_symlink_trash_directory_cannot_redirect_the_batch(self) -> None:
        group, files = self.make_group("保留")
        outside = self.data / "outside-trash"
        outside.mkdir()
        (self.root / "图文回收站").symlink_to(outside, target_is_directory=True)

        with self.assertRaises(ValueError):
            photo_library.trash_photo_groups(self.root, [group])

        self.assertTrue(all(path.is_file() for path in files))
        self.assertEqual(list(outside.iterdir()), [])

    def test_delete_api_rejects_entire_batch_when_any_group_is_in_protected_queue_status(self) -> None:
        self.start_test_server()
        good, good_files = self.make_group("保留")
        blocked, blocked_files = self.make_group("有队列")
        task_id, = self.queue.enqueue([{"content_type": "photo", "video_path": blocked}])
        for status in ("pending", "running", "needs_review"):
            with self.subTest(status=status):
                with self.queue._connect() as connection:
                    connection.execute("UPDATE queue_tasks SET status=? WHERE id=?", (status, task_id))
                with self.assertRaises(HTTPError) as caught:
                    self.delete([good, blocked])
                self.assertEqual(caught.exception.code, 400)
                self.assertTrue(all(path.is_file() for path in good_files + blocked_files))
                self.assertFalse((self.root / "图文回收站").exists())
                self.assertEqual(self.queue.payload()["tasks"][0]["status"], status)
        self.executor.assert_not_called()

    def test_delete_api_returns_trash_path_and_keeps_published_history(self) -> None:
        self.start_test_server()
        published, published_files = self.make_group("已发布")
        history = [{"status": "published", "content_type": "photo", "photo_group_id": published}]
        self.history_path.write_text(json.dumps(history), encoding="utf-8")
        task_id, = self.queue.enqueue([{"content_type": "photo", "video_path": published}])
        with self.queue._connect() as connection:
            connection.execute("UPDATE queue_tasks SET status='published' WHERE id=?", (task_id,))
        previous_history = self.history_path.read_bytes()
        previous_tasks = self.queue.payload()["tasks"]

        result = self.delete([published])

        self.assertTrue(result["ok"])
        self.assertEqual(result["deleted_group_ids"], [published])
        self.assertFalse(Path(result["trash_path"]).is_absolute())
        recovered = self.root / result["trash_path"]
        self.assertTrue(all((recovered / file.relative_to(self.root)).is_file() for file in published_files))
        self.assertTrue(all(not path.exists() for path in published_files))
        self.assertEqual(self.history_path.read_bytes(), previous_history)
        self.assertEqual(self.queue.payload()["tasks"], previous_tasks)
        self.executor.assert_not_called()

    def test_deleted_failed_photo_cannot_be_requeued_from_history(self) -> None:
        self.start_test_server()
        group, files = self.make_group("失败历史")
        task_id, = self.queue.enqueue([{
            "content_type": "photo", "video_path": group,
            "photo_paths": [path.relative_to(self.root).as_posix() for path in files[:2]],
        }])
        with self.queue._connect() as connection:
            connection.execute("UPDATE queue_tasks SET status='failed' WHERE id=?", (task_id,))
        self.delete([group])
        request = Request(
            self.url.removesuffix("/api/photos/delete") + "/api/queue/task",
            data=json.dumps({"task_id": task_id, "action": "retry"}).encode(),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        with self.assertRaises(HTTPError) as caught:
            urlopen(request, timeout=4)
        self.assertEqual(caught.exception.code, 400)
        self.assertEqual(self.queue.payload()["tasks"][0]["status"], "failed")
        self.executor.assert_not_called()

    def test_delete_api_rejects_non_json_request(self) -> None:
        self.start_test_server()
        group, files = self.make_group("保留")
        request = Request(self.url, data=json.dumps({"group_ids": [group]}).encode(),
                          headers={"Content-Type": "text/plain"}, method="POST")
        with self.assertRaises(HTTPError) as caught:
            urlopen(request, timeout=4)
        self.assertEqual(caught.exception.code, 400)
        self.assertTrue(all(path.is_file() for path in files))
