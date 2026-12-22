from __future__ import annotations

import os
import unittest

from finished_video_manager import web

try:
    from playwright.sync_api import Error as PlaywrightError, sync_playwright
except ImportError:
    PlaywrightError, sync_playwright = RuntimeError, None


class OfflineChromiumTestCase(unittest.TestCase):
    """Offline regression against a new Chromium, never an existing account window."""

    @classmethod
    def setUpClass(cls):
        if sync_playwright is None:
            raise unittest.SkipTest("Playwright is not installed")
        cls.runtime = sync_playwright().start()
        launch = {"headless": True}
        executable = os.environ.get("OPC_TEST_CHROMIUM_EXECUTABLE")
        if executable:
            launch["executable_path"] = executable
        try:
            cls.browser = cls.runtime.chromium.launch(**launch)
        except PlaywrightError as exc:
            cls.runtime.stop()
            raise unittest.SkipTest(f"Isolated Chromium is unavailable: {exc}") from exc
        cls.addClassCleanup(cls.runtime.stop)
        cls.addClassCleanup(cls.browser.close)

    def setUp(self):
        context = self.browser.new_context(viewport={"width": 1100, "height": 800}, service_workers="block")
        self.addCleanup(context.close)
        context.route("**/*", lambda route: route.abort())
        self.page = context.new_page()
        self.page.set_default_timeout(1000)


class TikTokEditorOnboardingBrowserTest(OfflineChromiumTestCase):
    @staticmethod
    def tutorial(image="example.png"):
        return f"""
        <div id="tour">
          <div id="preview-overlay" class="react-joyride__overlay" data-test-id="overlay"
               onclick="if(event.target===this){{log.push('preview-backdrop');document.querySelector('#tour').remove()}}"></div>
          <div class="react-joyride__tooltip" role="tooltip">
            <div class="tutorial-tooltip">
              <div class="tutorial-tooltip__body">
                <img class="tutorial-tooltip__image" src="https://fixture.invalid/{image}" alt="bottom nav bar" width="300" height="110">
                <p>Edit and preview your video before posting.</p>
              </div>
            </div>
          </div>
        </div>"""

    @staticmethod
    def checks():
        return """
        <div id="checks" class="TUXModal-overlay" data-transition-status="open">
          <div class="TUXModal-content" role="dialog" aria-modal="true">
            <h2>Turn on automatic content checks?</h2>
            <p>Music copyright check</p><p>Content check lite</p>
            <button id="cancel" onclick="log.push('cancel');document.querySelector('#checks').remove()">Cancel</button>
            <button class="TUXButton--primary" onclick="log.push('turn-on')">Turn on</button>
          </div>
        </div>"""

    @staticmethod
    def settings():
        return """
        <div class="TUXModal-overlay" id="settings" data-transition-status="open">
          <div role="dialog" class="TUXModal-content" aria-modal="true">
            <h2>Settings</h2><p>Music copyright check</p><p>Content check lite</p>
            <button onclick="log.push('cancel-settings')">Cancel</button>
            <button class="TUXButton--primary" onclick="log.push('save')">Save</button>
          </div>
        </div>"""

    def load(self, content):
        self.page.set_content("""
        <style>
          html,body{margin:0;width:100%;height:100%}
          #open-new-editor{position:absolute;right:30px;top:30px}
          .react-joyride__overlay{position:fixed;inset:0;background:rgba(0,0,0,.45);z-index:10}
          .react-joyride__tooltip{position:fixed;right:30px;top:100px;width:340px;padding:15px;background:white;z-index:11}
          .TUXModal-overlay{position:fixed;inset:0;background:rgba(0,0,0,.4);z-index:20;display:grid;place-items:center}
          .TUXModal-content{padding:24px;background:white;width:410px}
          #blocker{position:fixed;inset:0;z-index:50;background:rgba(0,0,0,.25);display:grid;place-items:center}
        </style>
        <script>window.log=[];</script>
        <button id="open-new-editor" onclick="log.push('open-editor')">Edit video</button>
        """ + content)

    def log(self):
        return self.page.evaluate("window.log")

    def test_stacked_prompts_cancel_checks_then_dismiss_the_preview_overlay(self):
        self.load(self.tutorial() + self.checks())

        self.assertTrue(web.dismiss_tiktok_upload_preview_dialog(self.page))

        self.assertEqual(self.log(), ["cancel", "preview-backdrop"])
        self.assertEqual(self.page.locator('[role="dialog"]:visible').count(), 0)
        self.assertEqual(self.page.locator('.react-joyride__overlay:visible').count(), 0)
        self.assertFalse(web.dismiss_tiktok_upload_preview_dialog(self.page))
        self.assertEqual(self.log(), ["cancel", "preview-backdrop"])

    def test_generic_primary_helper_does_not_fall_through_to_the_page_post_button(self):
        post = '<button class="TUXButton--primary" onclick="log.push(\'post\')" style="position:fixed;bottom:20px;right:20px">Post</button>'
        self.load(post + self.tutorial() + self.checks())

        self.assertFalse(web.click_tiktok_dialog_primary_button(self.page))

        self.assertEqual(self.log(), ["cancel", "preview-backdrop"])

    def test_preview_tutorial_alone_is_dismissed_without_touching_editor_controls(self):
        self.load(self.tutorial())
        self.page.evaluate("""() => {
            document.body.style.height = '300vh';
            const overlay = document.querySelector('#preview-overlay');
            overlay.style.position = 'absolute';
            overlay.style.height = '300vh';
            window.scrollTo(0, 500);
        }""")
        self.assertEqual(self.page.evaluate("window.scrollY"), 500)

        self.assertTrue(web.dismiss_tiktok_upload_preview_dialog(self.page))

        self.assertEqual(self.log(), ["preview-backdrop"])
        self.assertEqual(self.page.locator('.react-joyride__overlay:visible').count(), 0)

    def test_settings_save_is_neither_confirmed_nor_dismissed(self):
        self.load(self.settings())

        self.assertFalse(web.dismiss_tiktok_upload_preview_dialog(self.page))

        self.assertEqual(self.log(), [])
        self.assertTrue(self.page.locator("#settings").is_visible())

    def test_unrelated_joyride_with_onboarding_image_is_not_clicked(self):
        self.load(self.tutorial("onboarding.intro.png"))

        self.assertFalse(web.dismiss_tiktok_upload_preview_dialog(self.page))

        self.assertEqual(self.log(), [])
        self.assertTrue(self.page.locator("#preview-overlay").is_visible())

    def test_a_different_modal_blocking_the_preview_backdrop_is_not_clicked(self):
        blocker = """
        <div id="blocker" role="dialog" aria-modal="true" onclick="log.push('blocked-background')">
          <div class="TUXModal-content"><h2>Confirm account settings?</h2>
            <button onclick="log.push('confirm-account')">Continue</button>
          </div>
        </div>"""
        self.load(self.tutorial() + blocker)

        try:
            web.dismiss_tiktok_upload_preview_dialog(self.page)
        except (RuntimeError, PlaywrightError):
            pass

        self.assertEqual(self.log(), [])
        self.assertTrue(self.page.locator("#blocker").is_visible())
        self.assertTrue(self.page.locator("#preview-overlay").is_visible())


if __name__ == "__main__":
    unittest.main()
