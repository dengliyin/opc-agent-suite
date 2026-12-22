from __future__ import annotations

import base64
import json
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from finished_video_manager import web
from finished_video_manager.publish_queue import PublishQueue


class PhotoRoutesTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.photo_root = root
        product = root / "DEMO04-DEMO泡泡染"
        product.mkdir()
        prefix = "DEMO04-DEMO泡泡染-MY-参考XHS-白发局部-XHS01"
        self.image = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aVp8AAAAASUVORK5CYII="
        )
        image_path = product / f"{prefix}-01.png"
        image_path.write_bytes(self.image)
        self.image_path = image_path.relative_to(root).as_posix()
        self.group_id = self.image_path.removesuffix("-01.png")
        (product / f"{prefix}-文案.md").write_text(
            "## 马来语标题\n\nKenali DEMO.\n\n## 正文\n\nBaca arahan.\n\n## 标签\n\n#DEMO\n",
            encoding="utf-8",
        )
        self.records = []
        self.queue = PublishQueue(root / "queue.sqlite3", web.run_tiktok_publish_locked, interval_seconds=0)
        for mock in (
            patch.object(web, "FINISHED_PHOTO_ROOT", root),
            patch.object(web, "PUBLISH_QUEUE", self.queue),
            patch.object(web, "load_publish_records", return_value=self.records),
            patch.object(web, "save_publish_records"),
            patch.object(web, "list_bitbrowser_profiles", return_value={"profiles": [
                {"id": "my-window", "name": "MY-示例-本土1店-渠道3号", "country": "MY"},
                {"id": "uk-window", "name": "UK-示例-本土1店-渠道3号", "country": "UK"},
            ]}),
        ):
            mock.start()
            self.addCleanup(mock.stop)
        server = ThreadingHTTPServer(("127.0.0.1", 0), web.Handler)
        self.addCleanup(server.server_close)
        self.server_url = f"http://127.0.0.1:{server.server_address[1]}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)

    def get(self, path: str):
        return urlopen(self.server_url + path, timeout=5)

    def enqueue_photo(self, **overrides):
        payload = {
            "content_type": "photo", "profile_id": "my-window", "attach_product": False,
        }
        if "tasks" not in overrides:
            payload.update(group_id=self.group_id, title="Updated title", body="First paragraph.\n\nSecond paragraph.",
                           hashtags="#DEMO  #pewarnarambut")
        payload.update(overrides)
        request = Request(self.server_url + "/api/queue/enqueue", data=json.dumps(payload).encode(),
                          headers={"Content-Type": "application/json"}, method="POST")
        with urlopen(request, timeout=5) as response:
            return json.load(response)

    def add_photo_group(self, name: str, country: str = "MY", product: str = "DEMO04-DEMO泡泡染") -> str:
        folder = self.photo_root / product
        folder.mkdir(exist_ok=True)
        prefix = f"{product}-{country}-原创-{name}"
        (folder / f"{prefix}-01.png").write_bytes(self.image)
        (folder / f"{prefix}-文案.md").write_text("## 标题\n\nTitle\n\n## 正文\n\nBody\n", encoding="utf-8")
        return f"{product}/{prefix}"

    @staticmethod
    def photo_item(group_id: str, title: str) -> dict:
        return {"group_id": group_id, "title": title, "body": "Edited body.", "hashtags": "#DEMO"}

    @staticmethod
    def my_product_mapping() -> dict:
        return {
            "product_links": {"DEMO04": {"MY": {"my-window": "1234"}}},
            "product_short_names": {"DEMO04": {"MY": "DEMO Hair Dye"}},
        }

    def test_batch_enqueues_in_request_order_with_one_snapshot_per_source(self) -> None:
        group_id = self.add_photo_group("额外一组")
        items = [self.photo_item(self.group_id, "First"), self.photo_item(group_id, "Second")]
        with (
            patch.object(web, "scan_photo_groups", wraps=web.scan_photo_groups) as scan,
            patch.object(web, "load_publish_config", return_value=self.my_product_mapping()) as config,
        ):
            result = self.enqueue_photo(tasks=items, attach_product=True, ai_generated=False)

        scan.assert_called_once()
        config.assert_called_once()
        web.list_bitbrowser_profiles.assert_called_once()
        web.load_publish_records.assert_called_once()
        tasks = result["queue"]["tasks"]
        self.assertTrue(result["queue"]["paused"])
        self.assertEqual(result["task_ids"], [item["id"] for item in tasks])
        self.assertEqual([item["video_path"] for item in tasks], [self.group_id, group_id])
        self.assertEqual([item["photo_title"] for item in tasks], ["First", "Second"])
        self.assertEqual([item["product_id"] for item in tasks], ["1234", "1234"])
        self.assertEqual([item["ai_generated"] for item in tasks], [False, False])

    def test_invalid_photo_batch_is_rejected_without_inserting_earlier_group(self) -> None:
        valid = self.photo_item(self.group_id, "First")
        foreign = self.photo_item(self.add_photo_group("其他国家", country="UK"), "Second")
        unmapped = self.photo_item(self.add_photo_group("没有映射", product="DEMO03-DEMO角蛋白"), "Second")
        for items, error in (
            ([valid, foreign], "账号国家与图文不一致"),
            ([valid, unmapped], "商品 ID 未配置"),
            ([valid, {}], "成品图文不存在"),
            ([valid, None], "任务格式无效"),
            ([], "至少选择一组图文"),
        ):
            with self.subTest(error=error):
                with patch.object(web, "load_publish_config", return_value=self.my_product_mapping()):
                    with self.assertRaises(HTTPError) as caught:
                        self.enqueue_photo(tasks=items, attach_product=True)
                self.assertEqual(caught.exception.code, 400)
                self.assertIn(error, json.load(caught.exception)["error"])
                self.assertEqual(self.queue.payload()["tasks"], [])

    def test_duplicate_photo_rolls_back_batch_without_starting_queue(self) -> None:
        self.enqueue_photo()
        group_id = self.add_photo_group("重复项之前")
        with self.assertRaises(HTTPError) as caught:
            self.enqueue_photo(tasks=[self.photo_item(group_id, "First"), self.photo_item(self.group_id, "Second")])
        self.assertEqual(caught.exception.code, 400)
        self.assertIn("图文已在队列中", json.load(caught.exception)["error"])
        self.assertEqual([item["video_path"] for item in self.queue.payload()["tasks"]], [self.group_id])

    def test_home_links_to_photo_page(self) -> None:
        with self.get("/") as response:
            home = response.read().decode()
        with self.get("/photos") as response:
            photos = response.read().decode()
        home_nav = home.split('<nav class="finishedContentNav" aria-label="成品类型">', 1)[1].split("</nav>", 1)[0]
        photos_nav = photos.split('<nav class="finishedContentNav" aria-label="成品类型">', 1)[1].split("</nav>", 1)[0]
        self.assertIn('href="/" aria-current="page">成品视频', home_nav)
        self.assertIn('href="/photos">成品图文', home_nav)
        self.assertIn('href="/">成品视频', photos_nav)
        self.assertIn('href="/photos" aria-current="page">成品图文', photos_nav)
        self.assertIn('id="videoBadge"', photos)
        self.assertIn("/api/photos", photos)
        for html in (home, photos):
            self.assertIn("<title>成品管理</title>", html)
            self.assertIn('<header class="finishedManagerHeader">', html)
            self.assertIn("<h1>成品管理</h1>", html)
            self.assertIn("成品视频 · 成品图文 · 本地归档", html)
        self.assertNotIn("不加入视频发布队列", photos)

    def test_enqueue_keeps_edited_copy_and_does_not_start(self) -> None:
        with patch("finished_video_manager.photo_publisher.publish_tiktok_photo") as publish:
            queue = self.enqueue_photo()["queue"]
            self.queue._execute_next()
            publish.assert_not_called()
        self.assertTrue(queue["paused"])
        task, = queue["tasks"]
        self.assertEqual((task["status"], task["content_type"], task["photo_title"]),
                         ("pending", "photo", "Updated title"))
        self.assertEqual(task["photo_paths"], [self.image_path])
        self.assertEqual(task["caption"], "First paragraph.\n\nSecond paragraph.\n\n#DEMO #pewarnarambut")
        with self.get("/api/photos") as response:
            group, = json.load(response)["groups"]
        self.assertEqual((group["queue_status"], group["title"]), ("pending", "Kenali DEMO."))
        with self.assertRaises(HTTPError) as caught:
            self.enqueue_photo()
        self.assertEqual(caught.exception.code, 400)

    def test_account_country_mismatch_does_not_enqueue(self) -> None:
        with self.assertRaises(HTTPError) as caught:
            self.enqueue_photo(profile_id="uk-window")
        self.assertIn("账号国家与图文不一致", json.load(caught.exception)["error"])
        self.assertEqual(self.queue.payload()["tasks"], [])

    def test_confirmed_photo_is_recorded_after_running(self) -> None:
        self.enqueue_photo()
        self.queue.control("resume", "visible")
        with (
            patch("finished_video_manager.photo_publisher.publish_tiktok_photo",
                  return_value={"published": True, "url": ""}) as publish,
            patch.object(self.queue, "profile_closer") as close,
        ):
            self.queue._execute_next()
        publish.assert_called_once()
        close.assert_not_called()
        record, = self.records
        self.assertEqual((record["content_type"], record["photo_group_id"]), ("photo", self.group_id))
        self.assertNotIn("video_path", record)
        self.assertEqual(self.queue.payload()["counts"], {"published": 1})
        with self.get("/api/photos") as response:
            group, = json.load(response)["groups"]
        self.assertEqual(group["status"], "已发布")

    def test_uncertain_post_is_paused_without_publish_record(self) -> None:
        self.enqueue_photo()
        self.queue.control("resume", "visible")
        with patch("finished_video_manager.photo_publisher.publish_tiktok_photo", return_value={"published": False}):
            self.queue._execute_next()
        self.assertEqual(self.records, [])
        queue = self.queue.payload()
        self.assertTrue(queue["paused"])
        self.assertEqual(queue["counts"], {"needs_review": 1})

    def test_catalogued_photo_is_served_as_an_image(self) -> None:
        with self.get("/api/photos") as response:
            catalogue = json.load(response)
        group, = catalogue["groups"]
        self.assertEqual((group["country"], group["title"]), ("MY", "Kenali DEMO."))
        photo, = group["photos"]
        self.assertEqual((photo["path"], photo["number"]), (self.image_path, 1))
        self.assertTrue(photo["revision"])
        with self.get("/api/photo?" + urlencode({"path": self.image_path})) as response:
            self.assertEqual(response.headers["Content-Type"], "image/png")
            self.assertEqual(response.read(), self.image)

    def test_photo_route_rejects_traversal(self) -> None:
        with self.assertRaises(HTTPError) as caught:
            self.get("/api/photo?" + urlencode({"path": "../" + self.image_path}))
        self.assertEqual(caught.exception.code, 400)


if __name__ == "__main__":
    unittest.main()
