import unittest
from html import escape
from unittest.mock import MagicMock, patch

import test_tiktok_editor_onboarding_browser as browser_fixture
from finished_video_manager import web


LANGUAGES = (
    ("Turn on automatic content checks?", "Music copyright check", "Content check lite", "Cancel"),
    ("Aktifkan pemeriksaan konten otomatis?", "Pemeriksaan hak cipta musik", "Pemeriksaan konten Lite", "Batal"),
    ("Nyalakan pengecekan konten secara otomatis?", "Pemeriksaan hak cipta musik", "Pemeriksaan konten ringan", "Batalkan"),
    ("Hidupkan semakan kandungan automatik?", "Semakan hak cipta muzik", "Semakan Kandungan Lite", "Batal"),
    ("Dayakan pemeriksaan kandungan automatik?", "Pemeriksaan hak cipta muzik", "Semakan kandungan ringkas", "Batal"),
    ("I-on ang mga awtomatikong pag-check ng content?", "Pag-check sa copyright ng musika", "Pag-check ng content lite", "Kanselahin"),
    ("Paganahin ang awtomatikong pagsusuri ng nilalaman?", "Pagsusuri ng copyright ng musika", "Pagsusuri ng content lite", "Kanselahin"),
)


class TikTokAutomaticChecksGuardTest(unittest.TestCase):
    def test_localized_patterns_and_unrelated_titles_without_browser_dependency(self):
        page = MagicMock()
        web.tiktok_automatic_checks_dialog(page)
        title, music, content = [call.args[0] for call in page.get_by_text.call_args_list]
        for heading, music_label, content_label, _ in LANGUAGES:
            with self.subTest(heading=heading):
                self.assertIsNotNone(title.fullmatch(heading))
                self.assertIsNotNone(music.fullmatch(music_label))
                self.assertIsNotNone(content.fullmatch(content_label))
        for unrelated in ("Settings", "Save settings?", "Stop copyright check?", "Stop checking copyright?", "AI-generated content"):
            self.assertIsNone(title.fullmatch(unrelated))

    def test_multiple_dialogs_fail_before_any_button_lookup(self):
        dialog = MagicMock()
        dialog.count.return_value = 2
        with patch.object(web, "tiktok_automatic_checks_dialog", return_value=dialog):
            with self.assertRaisesRegex(RuntimeError, "不唯一"):
                web.cancel_tiktok_automatic_checks(MagicMock())
        dialog.get_by_role.assert_not_called()


class TikTokAutomaticChecksDialogTest(browser_fixture.OfflineChromiumTestCase):
    @staticmethod
    def modal(title=LANGUAGES[0][0], music=LANGUAGES[0][1], content=LANGUAGES[0][2],
              buttons=None, *, identifier="target", marker='role="dialog"', enable="Turn on"):
        if buttons is None:
            buttons = '<button id="cancel" onclick="log.push(this.id);this.parentElement.hidden=true">Cancel</button>'
        if enable:
            buttons += f'<button id="enable" onclick="log.push(this.id)">{enable}</button>'
        return (f'<section id="{identifier}" {marker}><h2>{escape(title)}</h2>'
                f'<p>{escape(music)}</p><p>{escape(content)}</p>{buttons}</section>')

    def load(self, modal):
        self.page.set_content('<script>window.log=[];</script><button id="outside" onclick="log.push(this.id)">Cancel</button>' + modal)

    def log(self):
        return self.page.evaluate("window.log")

    def test_four_languages_cancel_only_the_matched_dialog_and_wait_for_it_to_hide(self):
        for title, music, content, cancel in LANGUAGES:
            with self.subTest(title=title):
                button = f'<button id="cancel" onclick="log.push(this.id);this.parentElement.hidden=true">{cancel}</button>'
                self.load(self.modal(title, music, content, button))
                self.assertTrue(web.cancel_tiktok_automatic_checks(self.page))
                self.assertEqual(self.log(), ["cancel"])
                self.assertFalse(self.page.locator("#target").is_visible())

    def test_modal_content_without_role_is_supported(self):
        self.load(self.modal(marker='class="TUXModal-content extra"'))
        self.assertTrue(web.cancel_tiktok_automatic_checks(self.page))
        self.assertEqual(self.log(), ["cancel"])

    def test_settings_save_and_stop_confirmations_are_not_recognized(self):
        for heading in ("Settings", "Save settings?", "Stop copyright check?", "Stop checking copyright?", "AI-generated content"):
            with self.subTest(heading=heading):
                self.load(self.modal(heading))
                self.assertFalse(web.cancel_tiktok_automatic_checks(self.page))
                self.assertEqual(self.log(), [])

    def test_title_and_a_known_check_must_be_in_the_same_visible_modal(self):
        for modal in (
            self.modal(music="Unrelated setting", content="Unrelated setting"),
            self.modal(marker='role="dialog" hidden="hidden"'),
            self.modal(music="Unrelated setting", content="Unrelated setting") + self.modal(title="Settings", identifier="other"),
            self.modal(enable=""), self.modal(enable="Save"), self.modal(enable="Stop"),
        ):
            with self.subTest(modal=modal):
                self.load(modal)
                self.assertFalse(web.cancel_tiktok_automatic_checks(self.page))
                self.assertEqual(self.log(), [])

    def test_single_account_specific_check_with_real_form_structure_is_supported(self):
        for check, enable in (("Music copyright check", "Turn on"), ("Content check lite", "Aktifkan")):
            with self.subTest(check=check):
                modal = self.modal(music="Unused label", content="Unused label", enable=enable)
                modal = modal.replace('<p>Unused label</p><p>Unused label</p>',
                                      f'<div class="modal-form-item"><div class="item-label">{check}</div>'
                                      '<div class="item-switch"><input type="checkbox" checked></div></div>')
                self.load(modal)
                self.assertTrue(web.cancel_tiktok_automatic_checks(self.page))
                self.assertEqual(self.log(), ["cancel"])

    def test_ambiguous_missing_or_disabled_cancel_never_clicks_another_button(self):
        for buttons in (
            '<button id="enable" onclick="log.push(this.id)">Turn on</button>',
            '<button id="one">Cancel</button><button id="two">Cancel</button>',
            '<button id="cancel" disabled>Cancel</button>',
            '<button id="cancel" aria-disabled="true">Cancel</button>',
        ):
            with self.subTest(buttons=buttons):
                self.load(self.modal(buttons=buttons))
                with self.assertRaisesRegex(RuntimeError, "取消按钮"):
                    web.cancel_tiktok_automatic_checks(self.page)
                self.assertEqual(self.log(), [])

    def test_two_matching_modals_are_not_arbitrarily_chosen(self):
        self.load(self.modal() + self.modal(identifier="second"))
        with self.assertRaisesRegex(RuntimeError, "不唯一"):
            web.cancel_tiktok_automatic_checks(self.page)
        self.assertEqual(self.log(), [])

    def test_original_modal_must_hide_not_just_lose_its_title(self):
        for action in ("", "this.parentElement.querySelector('h2').remove()"):
            with self.subTest(action=action):
                self.load(self.modal(buttons=f'<button id="cancel" onclick="log.push(this.id);{action}">Cancel</button>'))
                with self.assertRaisesRegex(RuntimeError, "未能关闭"):
                    web.cancel_tiktok_automatic_checks(self.page)
                self.assertEqual(self.log(), ["cancel"])
                self.assertTrue(self.page.locator("#target").is_visible())


if __name__ == "__main__":
    unittest.main()
