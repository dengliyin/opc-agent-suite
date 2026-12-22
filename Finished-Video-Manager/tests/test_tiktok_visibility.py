from __future__ import annotations

import unittest
from unittest.mock import MagicMock

from finished_video_manager import web


class TikTokVisibilityTest(unittest.TestCase):
    @staticmethod
    def build_page(*states: dict[str, bool] | bool | None) -> tuple[MagicMock, MagicMock]:
        page = MagicMock()
        trigger = page.locator.return_value
        trigger.count.return_value = 1
        page.evaluate.side_effect = states
        return page, trigger.first

    def test_already_public_opens_and_closes_dropdown_once(self) -> None:
        page, trigger = self.build_page({"selected": True}, True)

        self.assertTrue(web.ensure_tiktok_public_visibility(page))
        self.assertEqual(trigger.evaluate.call_count, 2)
        page.evaluate.assert_called_once()

    def test_not_public_selects_public_and_verifies_after_reopening(self) -> None:
        page, trigger = self.build_page({"selected": False}, True)

        self.assertTrue(web.ensure_tiktok_public_visibility(page))
        self.assertEqual(trigger.evaluate.call_count, 3)
        self.assertEqual(page.evaluate.call_count, 2)
        self.assertIn("publicOption.click()", page.evaluate.call_args_list[0].args[0])

    def test_cannot_succeed_if_public_is_not_confirmed(self) -> None:
        for states in ((None,), ({"selected": False}, False)):
            with self.subTest(states=states):
                page, _trigger = self.build_page(*states)

                self.assertFalse(web.ensure_tiktok_public_visibility(page))
