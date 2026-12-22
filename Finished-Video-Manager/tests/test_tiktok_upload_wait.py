import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

from finished_video_manager import web


class FakeClock:
    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def wait(self, milliseconds: int) -> None:
        self.now += milliseconds / 1000


class TikTokUploadWaitTest(unittest.TestCase):
    @contextmanager
    def prepare_page(self, upload_complete: bool):
        runtime = MagicMock()
        browser = MagicMock()
        context = MagicMock()
        page = MagicMock()
        browser.contexts = [context]
        context.new_page.return_value = page
        video_path = MagicMock(spec=Path)
        video_path.exists.return_value = True
        video_path.is_file.return_value = True

        with (
            patch("playwright.sync_api.sync_playwright") as start,
            patch.object(web, "safe_video_path", return_value=video_path),
            patch.object(web, "connect_bitbrowser_cdp", return_value=browser),
            patch.object(web, "wait_for_tiktok_upload_ready", return_value="video input"),
            patch.object(web, "discard_tiktok_local_draft", return_value=False),
            patch.object(web, "select_tiktok_video", return_value="input:video"),
            patch.object(web, "wait_for_tiktok_upload_state", return_value=True),
            patch.object(web, "disable_tiktok_content_quick_check", return_value=True),
            patch.object(web, "disable_tiktok_music_copyright_check", return_value=True),
            patch.object(web, "wait_for_tiktok_upload_complete", return_value=upload_complete),
            patch.object(web, "dismiss_tiktok_upload_preview_dialog", return_value=False),
            patch.object(web, "replace_caption_text") as prefill,
            patch.object(web, "fill_tiktok_caption") as fill,
        ):
            start.return_value.start.return_value = runtime
            yield page, runtime, prefill, fill

    def test_upload_can_finish_after_old_three_minute_limit(self) -> None:
        clock = FakeClock()
        page = MagicMock()
        page.get_by_text.return_value.filter.return_value.count.return_value = 0
        page.evaluate.side_effect = lambda _script: clock.now >= 240
        page.wait_for_timeout.side_effect = clock.wait

        with (
            patch.object(web.time, "monotonic", side_effect=clock.monotonic),
            patch.object(web, "dismiss_tiktok_upload_preview_dialog", return_value=False),
        ):
            self.assertTrue(web.wait_for_tiktok_upload_complete(page))

        self.assertEqual(clock.now, 240)

    def test_onboarding_can_arrive_while_video_is_uploading(self) -> None:
        clock = FakeClock()
        page = MagicMock()
        page.wait_for_timeout.side_effect = clock.wait
        handled = []

        def handle(_page):
            if clock.now >= 3:
                handled.append(clock.now)

        page.evaluate.side_effect = lambda _script: bool(handled)
        with (
            patch.object(web.time, "monotonic", side_effect=clock.monotonic),
            patch.object(web, "raise_for_tiktok_upload_error"),
            patch.object(web, "dismiss_tiktok_upload_preview_dialog", side_effect=handle),
        ):
            self.assertTrue(web.wait_for_tiktok_upload_complete(page, timeout_seconds=10))
        self.assertEqual(handled, [4])

    def test_localized_upload_errors_stop_waiting_and_keep_tiktok_message(self) -> None:
        for heading in ("Hindi ma-upload", "Couldn't upload", "Couldn’t upload", "Tidak dapat mengunggah", "Tidak dapat memuat naik"):
            with self.subTest(heading=heading):
                page = MagicMock()
                titles = page.get_by_text.return_value.filter.return_value
                titles.count.return_value = 1
                dialog = titles.first.locator.return_value
                dialog.count.return_value = 1
                dialog.inner_text.return_value = heading + "\nPlease try again or replace the video."
                with self.assertRaisesRegex(RuntimeError, "TikTok 视频上传失败，未发布") as caught:
                    web.wait_for_tiktok_upload_complete(page)
                self.assertIn(heading, str(caught.exception))
                self.assertIn("Please try again", str(caught.exception))
                pattern = page.get_by_text.call_args.args[0]
                self.assertIsNotNone(pattern.fullmatch(heading))
                self.assertIsNone(pattern.fullmatch("Upload complete"))
                self.assertIsNone(pattern.fullmatch("Copyright violation"))
                page.evaluate.assert_not_called()
                page.wait_for_timeout.assert_not_called()
                page.get_by_role.assert_not_called()

    def test_upload_error_without_dialog_keeps_the_visible_heading(self) -> None:
        page = MagicMock()
        titles = page.get_by_text.return_value.filter.return_value
        titles.count.return_value = 1
        titles.first.locator.return_value.count.return_value = 0
        titles.first.inner_text.return_value = "Hindi ma-upload"
        with self.assertRaisesRegex(RuntimeError, "Hindi ma-upload"):
            web.raise_for_tiktok_upload_error(page)

    def test_failed_upload_never_reaches_caption_or_post(self) -> None:
        with self.prepare_page(upload_complete=False) as (_page, runtime, prefill, fill):
            with patch.object(web, "wait_for_tiktok_upload_complete", side_effect=RuntimeError("TikTok 视频上传失败，未发布：Hindi ma-upload")):
                with self.assertRaisesRegex(RuntimeError, "Hindi ma-upload"):
                    web.prepare_tiktok_upload("profile-1", "/finished/video.mp4", "Caption")
            prefill.assert_not_called()
            fill.assert_not_called()
            runtime.stop.assert_called_once_with()

    def test_upload_timeout_does_not_attempt_caption_and_reports_upload_reason(self) -> None:
        with self.prepare_page(upload_complete=False) as (_page, runtime, prefill, fill):
            with self.assertRaisesRegex(RuntimeError, "上传完成已超过 15 分钟，尚未填写文案"):
                web.prepare_tiktok_upload("profile-1", "/finished/video.mp4", "Caption #fyp")

            prefill.assert_not_called()
            fill.assert_not_called()
            runtime.stop.assert_called_once_with()

    def test_completed_upload_reports_skipped_tags_without_caption_retry(self) -> None:
        caption = "Caption #simc #hairmask #haircare #hairroutine #fyp"
        with self.prepare_page(upload_complete=True) as (_page, runtime, prefill, fill):
            fill.return_value = {
                "caption": "Caption #simc #hairmask #haircare #hairroutine",
                "skipped_hashtags": ["#fyp"],
            }

            result = web.prepare_tiktok_upload("profile-1", "/finished/video.mp4", caption)

            self.assertTrue(result["caption_filled"])
            self.assertEqual(result["caption"], fill.return_value["caption"])
            self.assertEqual(result["skipped_hashtags"], ["#fyp"])
            prefill.assert_not_called()
            fill.assert_called_once_with(_page, caption)
            runtime.stop.assert_called_once_with()

    def test_completed_upload_stops_when_editor_text_cannot_be_verified(self) -> None:
        with self.prepare_page(upload_complete=True) as (_page, runtime, prefill, fill):
            fill.return_value = None

            with self.assertRaisesRegex(RuntimeError, "无法核对描述框正文"):
                web.prepare_tiktok_upload("profile-1", "/finished/video.mp4", "Caption #fyp")

            prefill.assert_not_called()
            self.assertEqual(fill.call_count, 2)
            runtime.stop.assert_called_once_with()

    def test_hashtag_suggestion_arriving_after_five_seconds_is_selected(self) -> None:
        clock = FakeClock()
        page = MagicMock()
        caption = MagicMock()
        mentions = MagicMock()
        options = MagicMock()
        option = MagicMock()
        topic = MagicMock()
        selected = False

        def choose(**_kwargs) -> None:
            nonlocal selected
            selected = True

        caption.locator.return_value = mentions
        mentions.count.side_effect = lambda: int(selected)
        page.locator.return_value = options
        options.count.side_effect = lambda: int(clock.now >= 7)
        options.nth.return_value = option
        option.is_visible.return_value = True
        option.locator.return_value = topic
        topic.count.return_value = 1
        topic.first.inner_text.return_value = "#fyp"
        option.click.side_effect = choose
        page.wait_for_timeout.side_effect = clock.wait

        with patch.object(web.time, "monotonic", side_effect=clock.monotonic):
            self.assertTrue(web.select_tiktok_hashtag_suggestion(page, caption, "#fyp"))

        self.assertGreater(clock.now, 5)
        self.assertLess(clock.now, 15)
        option.click.assert_called_once_with(force=True, timeout=5000)

    def test_missing_suggestion_finishes_after_one_wait_without_retyping(self) -> None:
        clock = FakeClock()
        page = MagicMock()
        caption = MagicMock()
        caption.locator.return_value.count.return_value = 0
        page.locator.return_value.count.return_value = 0
        page.wait_for_timeout.side_effect = clock.wait

        with (
            patch.object(web.time, "monotonic", side_effect=clock.monotonic),
            patch.object(web, "type_tiktok_hashtag") as retype,
        ):
            self.assertFalse(web.select_tiktok_hashtag_suggestion(page, caption, "#rambutkering"))

        self.assertEqual(clock.now, web.TIKTOK_HASHTAG_SUGGESTION_TIMEOUT_SECONDS)
        retype.assert_not_called()

    def test_suggestion_that_times_out_during_click_can_be_skipped(self) -> None:
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

        clock = FakeClock()
        page = MagicMock()
        caption = MagicMock()
        caption.locator.return_value.count.return_value = 0
        options = page.locator.return_value
        options.count.return_value = 1
        option = options.nth.return_value
        topic = option.locator.return_value
        topic.count.return_value = 1
        topic.first.inner_text.return_value = "#fyp"

        def click(**kwargs) -> None:
            clock.wait(kwargs["timeout"])
            raise PlaywrightTimeoutError("suggestion disappeared")

        option.click.side_effect = click
        page.wait_for_timeout.side_effect = clock.wait

        with patch.object(web.time, "monotonic", side_effect=clock.monotonic):
            self.assertFalse(web.select_tiktok_hashtag_suggestion(page, caption, "#fyp"))

        self.assertLessEqual(clock.now, web.TIKTOK_HASHTAG_SUGGESTION_TIMEOUT_SECONDS + 0.25)


if __name__ == "__main__":
    unittest.main()
