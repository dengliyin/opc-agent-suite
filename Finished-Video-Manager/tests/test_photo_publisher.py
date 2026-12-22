import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from finished_video_manager import photo_publisher, web


class PhotoPublisherTest(unittest.TestCase):
    PRODUCT = "DEMO04-DEMO泡泡染"
    EDITOR_URL = "https://www.tiktok.com/tiktokstudio/upload/post/photo"

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        product = self.root / self.PRODUCT
        product.mkdir()
        paths = [product / f"{self.PRODUCT}-MY-原创-主题-{number:02}.png" for number in (1, 2)]
        for path in paths:
            path.write_bytes(b"test image")
        self.paths = [path.resolve() for path in paths]
        self.task = {
            "photo_paths": [path.relative_to(self.root).as_posix() for path in paths],
            "photo_title": "Kenali DEMO", "caption": "Baca arahan. #demo", "profile_id": "327",
            "ai_generated": True, "execution_mode": "visible", "visibility": "public",
        }

    def test_file_chooser_keeps_order_and_requires_photo_editor(self):
        page = MagicMock(url=photo_publisher.PHOTO_UPLOAD_URL)
        status = page.get_by_text.return_value.filter.return_value
        status.count.return_value = 0
        status.inner_text.return_value = "2 photos uploaded. Drag and drop to reorder."
        page.locator.return_value.count.return_value = 0
        page.get_by_role.return_value.count.return_value = 0
        chooser = page.expect_file_chooser.return_value.__enter__.return_value.value

        photo_publisher._upload_photos(page, self.paths)

        chooser.set_files.assert_called_once_with([path.as_posix() for path in self.paths], timeout=60000)
        matches_editor = page.wait_for_url.call_args.args[0]
        self.assertTrue(matches_editor(self.EDITOR_URL))
        self.assertFalse(matches_editor(self.EDITOR_URL.replace("www.tiktok.com", "other.example")))

    def test_upload_count_must_match_exactly(self):
        page = MagicMock()
        status = page.get_by_text.return_value.filter.return_value
        status.inner_text.return_value = "1 photo uploaded."
        photo_publisher._verify_upload(page, 1)
        with self.assertRaisesRegex(RuntimeError, "没有确认已上传全部 2 张"):
            photo_publisher._verify_upload(page, 2)

    def photo_upload_with_draft(self):
        page = MagicMock(url=photo_publisher.PHOTO_UPLOAD_URL)
        prompt, other, confirmation = MagicMock(), MagicMock(), MagicMock()
        page.confirmation = confirmation
        page.get_by_text.side_effect = lambda text, **kwargs: {
            "You have an unsaved photo post. Continue editing?": prompt,
            "Discard this post?": confirmation,
        }.get(text, other)
        confirmation.filter.return_value = confirmation
        confirmation.count.return_value = 0
        page.get_by_role.return_value.count.return_value = 0
        page.locator.return_value.count.return_value = 0
        prompt.filter.return_value = prompt
        prompt.count.return_value = 1
        other.filter.return_value = other
        other.count.return_value = 0
        other.inner_text.return_value = "2 photos uploaded."
        return page, prompt

    def test_unsaved_photo_is_discarded_before_current_files_are_selected(self):
        page, prompt = self.photo_upload_with_draft()
        order = []
        discard = prompt.locator.return_value.get_by_role.return_value
        discard.click.side_effect = lambda **kwargs: order.append("discard")
        page.confirmation.locator.return_value.get_by_role.return_value.click.side_effect = lambda **kwargs: order.append("confirm")
        prompt.wait_for.side_effect = lambda **kwargs: order.append("hidden")
        chooser = page.expect_file_chooser.return_value.__enter__.return_value.value
        chooser.set_files.side_effect = lambda *args, **kwargs: order.append("upload")

        photo_publisher._upload_photos(page, self.paths)

        self.assertEqual(order, ["discard", "confirm", "hidden", "upload"])
        prompt.locator.return_value.get_by_role.assert_called_once_with("button", name="Discard", exact=True)
        prompt.wait_for.assert_called_once_with(state="hidden", timeout=12000)
        chooser.set_files.assert_called_once_with([path.as_posix() for path in self.paths], timeout=60000)

    def test_already_open_photo_discard_confirmation_is_completed(self):
        page, prompt = self.photo_upload_with_draft()
        page.confirmation.count.return_value = 1
        photo_publisher._upload_photos(page, self.paths)
        prompt.locator.assert_not_called()
        page.confirmation.locator.return_value.get_by_role.assert_called_once_with("button", name="Discard", exact=True)
        page.expect_file_chooser.assert_called_once()

    def test_missing_confirmation_or_wrong_discard_body_prevents_upload(self):
        for missing_title in (True, False):
            page, prompt = self.photo_upload_with_draft()
            confirmation = page.confirmation.locator.return_value
            if missing_title:
                page.confirmation.wait_for.side_effect = TimeoutError("no confirmation")
            else:
                confirmation.get_by_text.return_value.wait_for.side_effect = TimeoutError("unexpected body")
            with self.assertRaises(TimeoutError):
                photo_publisher._upload_photos(page, self.paths)
            confirmation.get_by_role.return_value.click.assert_not_called()
            page.expect_file_chooser.assert_not_called()

    def test_unsaved_prompt_that_does_not_disappear_prevents_upload(self):
        page, prompt = self.photo_upload_with_draft()
        prompt.wait_for.side_effect = TimeoutError("draft still present")
        with self.assertRaises(TimeoutError):
            photo_publisher._upload_photos(page, self.paths)
        page.expect_file_chooser.assert_not_called()

    def test_unknown_dialog_is_not_discarded(self):
        page, prompt = self.photo_upload_with_draft()
        page.get_by_role.return_value.count.return_value = 1
        with self.assertRaisesRegex(RuntimeError, "其他提示"):
            photo_publisher._upload_photos(page, self.paths)
        prompt.locator.assert_not_called()
        page.expect_file_chooser.assert_not_called()

    def test_discard_on_other_page_or_without_exact_photo_prompt_is_not_clicked(self):
        page, prompt = self.photo_upload_with_draft()
        page.url = self.EDITOR_URL
        photo_publisher._discard_unsaved_photo_prompt(page)
        prompt.locator.assert_not_called()
        page.url = photo_publisher.PHOTO_UPLOAD_URL
        prompt.count.return_value = 0
        photo_publisher._discard_unsaved_photo_prompt(page)
        prompt.locator.assert_not_called()

    def test_uses_only_first_track_and_verifies_its_title_and_artist(self):
        page = MagicMock()
        for_you = page.get_by_role.return_value
        for_you.get_attribute.return_value = "true"
        dialog = page.get_by_role.return_value.filter.return_value
        first_item = dialog.get_by_role.return_value.get_by_role.return_value.first
        first_item.inner_text.return_value = "beauty finds routine\n02:17 · Adriel\nUse"
        with patch.object(photo_publisher, "_verify_sound") as verify:
            track = photo_publisher._add_sound(page)
        self.assertEqual(track, ("beauty finds routine", "02:17 · Adriel"))
        first_item.get_by_role.assert_called_once_with("button", name="Use", exact=True)
        first_item.get_by_role.return_value.click.assert_called_once()
        verify.assert_called_once_with(page, track)

    def test_without_product_rejects_unexpected_existing_link(self):
        page = MagicMock()
        page.get_by_text.return_value.filter.return_value.count.return_value = 1
        section = page.get_by_text.return_value.locator.return_value
        section.inner_text.return_value = "Add link\nAdd"
        photo_publisher._verify_no_product_link(page)
        section.inner_text.return_value = "Add link\nAdd\nUnexpected product"
        with self.assertRaisesRegex(RuntimeError, "可能已有商品链接"):
            photo_publisher._verify_no_product_link(page)

    def test_product_row_matches_only_the_exact_id_in_the_shop_dialog(self):
        page = MagicMock()
        shop, id_cell = MagicMock(), MagicMock()
        page.get_by_role.side_effect = lambda role, **kwargs: id_cell if role == "cell" else shop
        shop.get_by_placeholder.return_value.input_value.return_value = "12345"
        linked_name = shop.get_by_role.return_value
        linked_name.input_value.return_value = "DEMO Hair Dye"
        with patch.object(photo_publisher, "_verify_product_link"):
            photo_publisher._attach_product(page, "12345", "DEMO Hair Dye")
        page.get_by_role.assert_any_call("cell", name="12345", exact=True)
        linked_name.filter.assert_called_once_with(has=id_cell)

    def test_successful_post_click_does_not_wait_for_receipt_or_navigation(self):
        page = MagicMock(url=self.EDITOR_URL)
        page.get_by_role.return_value.is_enabled.return_value = True
        page.get_by_role.return_value.count.return_value = 0

        photo_publisher._post_once(page)
        page.get_by_role.return_value.click.assert_called_once_with(timeout=12000, no_wait_after=True)
        page.locator.assert_not_called()
        page.wait_for_timeout.assert_not_called()

    def test_uncertain_click_error_is_not_success_or_a_retry(self):
        page = MagicMock(url=self.EDITOR_URL)
        page.get_by_role.return_value.is_enabled.return_value = True
        page.get_by_role.return_value.count.return_value = 0
        page.get_by_role.return_value.click.side_effect = TimeoutError("click was not confirmed")
        with self.assertRaisesRegex(RuntimeError, "发布后没有返回成功状态.*Post"):
            photo_publisher._post_once(page)
        page.get_by_role.return_value.click.assert_called_once()

    def test_prompt_before_submit_prevents_click(self):
        page = MagicMock(url=self.EDITOR_URL)
        page.get_by_role.return_value.is_enabled.return_value = True
        page.get_by_role.return_value.count.return_value = 1
        with self.assertRaisesRegex(RuntimeError, "未点击发布"):
            photo_publisher._post_once(page)
        page.get_by_role.return_value.click.assert_not_called()

    def test_invalid_archive_path_never_starts_browser(self):
        task = {**self.task, "photo_paths": ["../private.png"]}
        with patch("playwright.sync_api.sync_playwright") as browser:
            with self.assertRaises(ValueError):
                photo_publisher.publish_tiktok_photo(task, self.root)
        browser.assert_not_called()

    def test_existing_photo_draft_prevents_opening_a_new_editor(self):
        context = MagicMock(pages=[SimpleNamespace(url=self.EDITOR_URL)])
        browser = MagicMock(contexts=[context])
        with (
            patch("playwright.sync_api.sync_playwright"),
            patch.object(web, "connect_bitbrowser_cdp", return_value=browser),
        ):
            with self.assertRaisesRegex(RuntimeError, "未弃用现有草稿"):
                photo_publisher.publish_tiktok_photo(self.task, self.root)
        context.new_page.assert_not_called()

    def test_post_with_skipped_hashtags_or_required_product_confirmation(self):
        page = MagicMock(url=self.EDITOR_URL)
        page.get_by_placeholder.return_value.input_value.return_value = self.task["photo_title"]
        context = MagicMock(pages=[])
        context.new_page.return_value = page
        browser = MagicMock(contexts=[context])
        filled = {"caption": "Baca arahan.", "skipped_hashtags": ["#demo"]}
        with ExitStack() as stack:
            stack.enter_context(patch("playwright.sync_api.sync_playwright"))
            stack.enter_context(patch.object(web, "connect_bitbrowser_cdp", return_value=browser))
            stack.enter_context(patch.object(web, "visible_tiktok_caption_input"))
            stack.enter_context(patch.object(web, "fill_tiktok_caption", return_value=filled))
            caption_text = stack.enter_context(patch.object(web, "caption_text", return_value=filled["caption"]))
            stack.enter_context(patch.object(web, "tiktok_hashtags_are_mentions", return_value=True))
            upload = stack.enter_context(patch.object(photo_publisher, "_upload_photos"))
            stack.enter_context(patch.object(photo_publisher, "_verify_upload"))
            stack.enter_context(patch.object(photo_publisher, "_add_sound"))
            stack.enter_context(patch.object(photo_publisher, "_verify_sound"))
            stack.enter_context(patch.object(photo_publisher, "_ensure_settings"))
            attach = stack.enter_context(patch.object(photo_publisher, "_attach_product"))
            verify_product = stack.enter_context(patch.object(photo_publisher, "_verify_product_link"))
            stack.enter_context(patch.object(photo_publisher, "_verify_no_product_link"))
            post = stack.enter_context(patch.object(photo_publisher, "_post_once", return_value=None))

            result = photo_publisher.publish_tiktok_photo(self.task, self.root)
            self.assertEqual(result, {"published": True, "url": "", "skipped_hashtags": ["#demo"]})
            page.close.assert_not_called()
            upload.assert_called_once_with(page, self.paths)
            attach.assert_not_called()

            task = {**self.task, "attach_product": True, "product_id": "123", "product_short_name": "DEMO"}
            photo_publisher.publish_tiktok_photo(task, self.root)
            attach.assert_called_once_with(page, "123", "DEMO")
            verify_product.assert_called_once_with(page, "DEMO")

            attach.side_effect = RuntimeError("没有确认选中匹配的商品")
            with self.assertRaisesRegex(RuntimeError, "没有确认选中匹配的商品"):
                photo_publisher.publish_tiktok_photo(task, self.root)
            caption_text.return_value = "Wrong caption"
            with self.assertRaisesRegex(RuntimeError, "未通过最终校验"):
                photo_publisher.publish_tiktok_photo(self.task, self.root)
            self.assertEqual(post.call_count, 2)
