import unittest
from unittest.mock import MagicMock, patch

from finished_video_manager import web


class TikTokFirstUseDialogsTest(unittest.TestCase):
    def test_editor_tour_uses_only_its_own_hit_tested_backdrop(self) -> None:
        page = MagicMock()
        guide, trigger, overlay = MagicMock(), MagicMock(), MagicMock()
        page.locator.side_effect = [guide, overlay, trigger]
        guide.count.return_value = trigger.count.return_value = overlay.count.return_value = 1
        overlay.evaluate.return_value = {"x": 8, "y": 8}
        with patch.object(web, "cancel_tiktok_automatic_checks", return_value=True):
            self.assertTrue(web.dismiss_tiktok_upload_preview_dialog(page))
        overlay.click.assert_called_once_with(position={"x": 8, "y": 8}, timeout=3000)
        guide.wait_for.assert_any_call(state="hidden", timeout=3000)
        overlay.wait_for.assert_called_once_with(state="hidden", timeout=3000)
        page.mouse.click.assert_not_called()

    def test_missing_upload_preview_dialog_does_nothing(self) -> None:
        page = MagicMock()
        page.locator.return_value.count.return_value = 0
        with patch.object(web, "cancel_tiktok_automatic_checks", return_value=False):
            self.assertFalse(web.dismiss_tiktok_upload_preview_dialog(page))
        page.locator.return_value.click.assert_not_called()
        page.mouse.click.assert_not_called()

    def test_ai_disclosure_dialog_clicks_primary_button(self) -> None:
        page = MagicMock()
        page.evaluate.return_value = True

        with patch.object(web, "dismiss_tiktok_upload_preview_dialog", return_value=False):
            self.assertTrue(web.confirm_tiktok_ai_disclosure_dialog(page))

        page.wait_for_timeout.assert_called_once_with(800)

    def test_ai_label_confirms_first_use_dialog_after_enabling(self) -> None:
        page = MagicMock()
        advanced = MagicMock()
        advanced.count.return_value = 0
        switch = MagicMock()
        switch.is_checked.return_value = True
        page.locator.side_effect = lambda selector: (
            advanced if selector == '[data-e2e="advanced_settings_container"]' else switch
        )
        page.evaluate.side_effect = [
            {"checked": False, "disabled": False},
            True,
        ]

        with patch.object(web, "confirm_tiktok_ai_disclosure_dialog", return_value=True) as confirm:
            self.assertTrue(web.set_tiktok_ai_label(page, True))

        confirm.assert_called_once_with(page)


if __name__ == "__main__":
    unittest.main()
