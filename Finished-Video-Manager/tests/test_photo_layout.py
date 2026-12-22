from html.parser import HTMLParser
import re
import unittest

from finished_video_manager.photo_page import PHOTO_PAGE_HTML


class PhotoPanelParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.panels: list[dict] = []
        self.ids: list[str] = []
        self.current: dict | None = None
        self.in_heading = False
        self.option_rows: list[dict] = []
        self.divs: list[dict | None] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "section":
            self.current = {"ids": set(), "heading": "", "label": attributes.get("aria-labelledby")}
            self.panels.append(self.current)
        if tag == "div":
            row = None
            if "photoOptionsRow" in (attributes.get("class") or "").split():
                row = {"ids": set(), "text": ""}
                self.option_rows.append(row)
            self.divs.append(row)
        element_id = attributes.get("id")
        if element_id:
            self.ids.append(element_id)
            if self.current is not None:
                self.current["ids"].add(element_id)
            for row in self.divs:
                if row is not None:
                    row["ids"].add(element_id)
        if tag == "h2" and self.current is not None:
            self.in_heading = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "h2":
            self.in_heading = False
        if tag == "section":
            self.current = None
        if tag == "div":
            self.divs.pop()

    def handle_data(self, data: str) -> None:
        if self.in_heading and self.current is not None:
            self.current["heading"] += data
        for row in self.divs:
            if row is not None:
                row["text"] += data


class PhotoLayoutTest(unittest.TestCase):
    def setUp(self) -> None:
        self.page = PhotoPanelParser()
        self.page.feed(PHOTO_PAGE_HTML)

    @staticmethod
    def css_for(selector: str) -> dict[str, str]:
        styles = PHOTO_PAGE_HTML.split("<style>", 1)[1].split("</style>", 1)[0]
        declarations: dict[str, str] = {}
        for selectors, body in re.findall(r"([^{}]+)\{([^{}]*)\}", styles):
            if selector in {item.strip() for item in selectors.split(",")}:
                declarations.update(part.strip().split(":", 1) for part in body.split(";") if ":" in part)
        return {key.strip(): value.strip() for key, value in declarations.items()}

    def test_three_panels_follow_the_desktop_and_mobile_reading_order(self) -> None:
        self.assertEqual(
            [panel["heading"] for panel in self.page.panels],
            ["图文筛选", "图片预览", "文案与账号"],
        )
        for panel in self.page.panels:
            self.assertIn(panel["label"], panel["ids"])

    def test_filter_and_preview_keep_their_existing_controls(self) -> None:
        filters, preview, *_ = self.page.panels
        self.assertTrue({
            "photoProduct", "photoCountry", "photoSource", "photoGroupList",
            "selectAllPhotos", "clearPhotoSelection", "deleteSelectedPhotos",
        }.issubset(filters["ids"]))
        self.assertTrue({
            "photoGrid", "photoName", "photoMeta", "photoIssues",
            "photoImageDeleteHint", "photoImageDeleteStatus",
        }.issubset(preview["ids"]))

    def test_copy_editing_and_publishing_share_the_third_panel(self) -> None:
        self.assertEqual(len(self.page.panels), 3)
        combined = self.page.panels[2]
        copy_ids = {"photoCopy", "photoTitle", "photoBody", "photoTags",
                    "copyPhotoCaption", "resetPhotoCaption", "photoFeedback"}
        publish_ids = {"photoProfile", "photoAttachProduct", "photoAiGenerated",
                       "refreshPhotoAccounts", "enqueuePhoto", "photoMapping",
                       "photoAccountStatus", "photoQueueStatus", "photoQueueLink"}
        self.assertTrue((copy_ids | publish_ids).issubset(combined["ids"]))
        for panel in self.page.panels[:2]:
            self.assertFalse((copy_ids | publish_ids).intersection(panel["ids"]))

    def test_publish_options_share_a_wrapping_horizontal_container(self) -> None:
        self.assertEqual(len(self.page.option_rows), 1)
        options = self.page.option_rows[0]
        self.assertTrue({"photoAttachProduct", "photoMapping", "photoAiGenerated"}.issubset(options["ids"]))
        self.assertIn("可见性", options["text"])
        self.assertIn("所有人", options["text"])
        self.assertFalse({"photoProfile", "refreshPhotoAccounts", "enqueuePhoto"}.intersection(options["ids"]))
        style = re.search(r"\.photoOptionsRow\s*\{([^{}]*)\}", PHOTO_PAGE_HTML)
        self.assertIsNotNone(style)
        self.assertRegex(style[1], r"display\s*:\s*flex\s*[;}]?")
        self.assertRegex(style[1], r"flex-wrap\s*:\s*wrap\s*[;}]?")

    def test_javascript_control_ids_are_not_duplicated(self) -> None:
        self.assertEqual(len(self.page.ids), len(set(self.page.ids)))

    def test_library_buttons_share_one_fixed_size_wrapping_toolbar(self) -> None:
        toolbar = re.search(r'<div class="photoLibraryToolbar"[^>]*>(.*?)</div>', PHOTO_PAGE_HTML, re.S)
        self.assertIsNotNone(toolbar)
        self.assertEqual(toolbar[1].count("<button "), 6)
        style = self.css_for(".photoLibraryToolbar")
        self.assertEqual(style.get("display"), "flex")
        self.assertEqual(style.get("flex-wrap"), "wrap")
        button = self.css_for(".photoLibraryToolbar button")
        self.assertEqual(button.get("width"), "79px")
        self.assertEqual(button.get("height"), "32px")
        self.assertEqual(button.get("flex"), "0 0 79px")

    def test_caption_fields_use_compact_readable_sizes(self) -> None:
        for selector in ("#photoTitle", "#photoBody", "#photoTags"):
            with self.subTest(field=selector):
                self.assertEqual(self.css_for(selector).get("font-size"), "12px")
        for selector, height in (("#photoBody", 120), ("#photoTags", 35)):
            with self.subTest(field=selector):
                style = self.css_for(selector)
                self.assertEqual(style.get("height"), f"{height}px")
                self.assertLessEqual(int(style.get("min-height", "0px").removesuffix("px")), height)

    def test_preview_uses_small_fixed_thumbnail_tracks(self) -> None:
        tracks = self.css_for(".photoGrid").get("grid-template-columns", "")
        self.assertIn("124px", tracks)
        self.assertNotIn("1fr", tracks)
        image = self.css_for(".photoTile img")
        self.assertEqual(image.get("height"), "162px")
        self.assertEqual(image.get("object-fit"), "contain")

    def test_top_status_drops_the_normal_total_but_keeps_feedback(self) -> None:
        loading = PHOTO_PAGE_HTML.split("async function loadPhotos()", 1)[1].split("function checkedPhotoGroups()", 1)[0]
        self.assertNotIn("`共 ${photoGroups.length} 组图文`", loading)
        self.assertRegex(loading, r"status\.hidden\s*=\s*!\s*status\.textContent")
        self.assertGreaterEqual(len(re.findall(r"status\.hidden\s*=\s*false", loading)), 2)
        for feedback in ("正在读取成品图文", "图文读取失败", "data.warnings"):
            self.assertIn(feedback, loading)


if __name__ == "__main__":
    unittest.main()
