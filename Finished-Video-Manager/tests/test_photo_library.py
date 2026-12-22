import tempfile
import unittest
from pathlib import Path

from finished_video_manager.photo_library import safe_photo_path, scan_photo_groups


class PhotoLibraryTest(unittest.TestCase):
    PRODUCT = "Demo04-DEMO泡泡染"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name) / "成品图文"
        self.product = self.root / self.PRODUCT
        self.product.mkdir(parents=True)

    def write_member(self, filename, markdown=None):
        path = self.product / f"{self.PRODUCT}-{filename}"
        if markdown is None:
            path.write_bytes(b"image")
        else:
            path.write_text(markdown, encoding="utf-8")
        return path.relative_to(self.root).as_posix()

    def test_groups_photos_and_reads_only_public_fields(self):
        name = "MY-参考XHS-发根细节-XHS04"
        second = self.write_member(f"{name}-02.jpg")
        first = self.write_member(f"{name}-01.png")
        self.write_member(
            f"{name}-文案.md",
            "# 内部标题\n## 马来语标题\nUban lebih jelas?\n\n"
            "## 马来语正文\nBaca arahan pada produk.\n\nKenali DEMO.\n\n"
            "## 标签\n#rambutuban #DEMO\n## 说明\n不应发布。\n"
            "## 归档\n- 状态：待发布（图片已确认，尚未发布）\n- 市场：马来西亚\n",
        )

        result = scan_photo_groups(self.root)

        self.assertEqual(result, {"groups": [{
            "id": f"{self.PRODUCT}/{self.PRODUCT}-{name}", "product": self.PRODUCT,
            "product_code": "DEMO04", "country": "MY", "source": "参考XHS", "name": "发根细节-XHS04",
            "title": "Uban lebih jelas?", "body": "Baca arahan pada produk.\n\nKenali DEMO.",
            "hashtags": ["#rambutuban", "#DEMO"], "status": "待发布",
            "photos": [{"path": first, "number": 1}, {"path": second, "number": 2}], "issues": [],
        }], "warnings": []})

    def test_reads_inline_caption_without_reference_notes_or_translation(self):
        name = "MY-参考XHS-白发困扰-XHS03"
        self.write_member(f"{name}-01.png")
        self.write_member(
            f"{name}-文案.md",
            "# 内部稿\n参考：内部链接。\n\n## 马来语文案草稿\n\n"
            "**标题**：Uban makin nampak? 🫧\n\nKenali DEMO.\n\nBaca arahan.\n\n"
            "#rambutuban #tutupuban\n#DEMO\n\n## 中文对照\n**标题**：中文\n## 归档\n- 状态：待发布\n",
        )

        group = scan_photo_groups(self.root)["groups"][0]

        self.assertEqual(group["title"], "Uban makin nampak? 🫧")
        self.assertEqual(group["body"], "Kenali DEMO.\n\nBaca arahan.")
        self.assertEqual(group["hashtags"], ["#rambutuban", "#tutupuban", "#DEMO"])
        self.assertEqual(group["issues"], [])

    def test_reports_missing_pair_duplicate_and_gapped_sequence(self):
        name = "MY-原创-产品展示"
        self.write_member(f"{name}-01.png")
        self.write_member(f"{name}-01.jpeg")
        self.write_member(f"{name}-03.webp")
        self.write_member("MY-参考FB-另一个主题-文案.md", "## 标题\nCaption only\n")
        self.write_member("MY-参考XHS-产品展示-00.png")
        self.write_member("MY-随意前缀-产品展示-01.png")
        nested = self.product / "MY"
        nested.mkdir()
        (nested / f"{self.PRODUCT}-MY-参考TK-不扫描-01.png").write_bytes(b"image")

        result = scan_photo_groups(self.root)
        groups = {group["name"]: group for group in result["groups"]}

        self.assertEqual(set(groups), {"产品展示", "另一个主题"})
        self.assertEqual([item["number"] for item in groups["产品展示"]["photos"]], [1, 1, 3])
        self.assertIn("图片序号有重复", groups["产品展示"]["issues"])
        self.assertIn("图片序号未从 01 连续排列", groups["产品展示"]["issues"])
        self.assertIn("缺少文案文件", groups["产品展示"]["issues"])
        self.assertIn("缺少图片", groups["另一个主题"]["issues"])
        self.assertEqual(len(result["warnings"]), 2)

    def test_missing_archive_returns_warning_and_no_groups(self):
        result = scan_photo_groups(self.root / "不存在")
        self.assertEqual(result["groups"], [])
        self.assertTrue(result["warnings"])

    def test_validates_photo_filename_relative_path_and_symlinks(self):
        name = "MY-参考TK-图片组"
        valid = self.write_member(f"{name}-01.png")
        caption = self.write_member(f"{name}-文案.md", "## 标题\nA caption\n")
        ordinary_png = self.product / "other.png"
        ordinary_png.write_bytes(b"image")
        linked_image = self.product / f"{self.PRODUCT}-{name}-02.png"
        linked_image.symlink_to(self.root / valid)
        outside = self.root.parent / "outside"
        outside.mkdir()
        outside_file = outside / f"XP101-按摩器-{name}-01.png"
        outside_file.write_bytes(b"outside")
        linked_product = self.root / "XP101-按摩器"
        linked_product.symlink_to(outside, target_is_directory=True)

        self.assertEqual(safe_photo_path(self.root, valid), (self.root / valid).resolve())
        for invalid in (
            caption, str(self.root / valid), f"../{valid}", f"./{valid}",
            valid.replace("/", "//"), valid.replace("/", "\\"),
            f"{self.PRODUCT}/{ordinary_png.name}", linked_image.relative_to(self.root).as_posix(),
            f"{linked_product.name}/{outside_file.name}", valid.replace("-01.", "-03."),
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                safe_photo_path(self.root, invalid)

        result = scan_photo_groups(self.root)
        self.assertEqual(len(result["groups"]), 1)
        self.assertEqual(result["groups"][0]["photos"], [{"path": valid, "number": 1}])
