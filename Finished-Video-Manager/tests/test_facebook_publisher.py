"""Synthetic Reel composer only; the browser fixture aborts all unmatched requests."""
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import test_tiktok_editor_onboarding_browser as browser_fixture
from finished_video_manager import facebook_publisher as fb


HOME = "https://www.facebook.com/"
CAPTION = "A bag for every day 👜 #a #b #c #d #e"
TASK = {"profile_id": "offline", "platform": "facebook", "visibility": "public", "caption": CAPTION}
COMPOSER = """
<html lang="zh-Hant"><head><meta charset="utf-8"></head><body>
  <main>
    <section role="region" aria-label="建立貼文">
      <button onclick="log('photo')">相片/影片</button>
      <button onclick="log('reel'); document.querySelector('input').click()">Reel</button>
    </section>
    <button onclick="log('wrong-post')">發佈</button>
  </main>
  <input type="file" accept="video/*" hidden
         onchange="log(this.files[0].name); document.querySelector('[role=dialog]').hidden=false">
  <div role="dialog" aria-label="建立 Reel" hidden>
    <h2>建立 Reel</h2>
    <button onclick="log('next'); this.hidden=true; document.querySelector('#details').hidden=false">下一步</button>
    <div id="details" hidden>
      <div role="textbox" contenteditable="true" aria-label="描述你的 Reel"
           oninput="localStorage.caption=this.innerText"></div>
      <button>公開</button>
      <button onclick="publish()">發佈</button>
    </div>
  </div>
  <script>
    function log(value) { localStorage.actions = (localStorage.actions || '') + value + ';'; }
    function publish() {
      log('post');
      document.querySelector('[role=dialog]').remove();
    }
  </script>
</body></html>
"""


class FacebookPublisherTest(browser_fixture.OfflineChromiumTestCase):
    def setUp(self):
        super().setUp()
        self.html = COMPOSER
        context = self.page.context
        context.route(HOME, lambda route: route.fulfill(content_type="text/html", body=self.html))
        self.profile = self.enterContext(patch.object(fb, "_profile", return_value=nullcontext(context)))
        self.enterContext(patch.object(fb, "connect_bitbrowser_cdp", side_effect=AssertionError("unexpected real browser")))
        # Read the local-only event log from a separate tab.
        self.page.goto(HOME)
        self.video = Path(self.enterContext(TemporaryDirectory())) / "example.mp4"
        self.video.write_bytes(b"not a real video")

    def actions(self):
        return self.page.evaluate("localStorage.actions || ''")

    def test_no_window_rejected_before_browser_connection(self):
        for missing in (None, "", "   "):
            with self.assertRaisesRegex(ValueError, "比特浏览器窗口"):
                fb.publish_facebook_reel({**TASK, "profile_id": missing}, self.video, submit=True)
        self.profile.assert_not_called()
        self.assertEqual(self.actions(), "")

    def test_mixed_media_or_multiple_picker_is_not_given_any_file(self):
        for accept in ('accept="image/*,video/*"', 'accept="video/*" multiple'):
            self.page.set_content(COMPOSER.replace('accept="video/*"', accept))
            with self.assertRaisesRegex(RuntimeError, "单视频"):
                fb._upload(self.page, self.video)
        self.assertEqual(self.actions(), "reel;reel;")

    def test_large_file_uses_host_path_for_the_exact_reel_input(self):
        large = Mock(spec=Path)
        large.stat.return_value.st_size = 50 * 1024 * 1024
        with patch.object(fb, "bitbrowser_video_path", return_value=str(self.video)) as resolve:
            fb._upload(self.page, large)
        resolve.assert_called_once_with(large)
        self.assertEqual(self.actions(), "reel;example.mp4;")

    def test_default_dry_run_fills_caption_but_never_publishes(self):
        result = fb.publish_facebook_reel(TASK, self.video)
        self.assertIs(result["published"], False)
        self.assertIs(result["ready"], True)
        self.assertEqual(result["profile_id"], "offline")
        self.profile.assert_called_once_with("offline", "visible")
        self.assertEqual(self.page.evaluate("localStorage.caption"), CAPTION)
        self.assertEqual(self.actions(), "reel;example.mp4;next;")

    def test_desktop_edit_step_has_caption_before_continue_not_on_settings(self):
        self.page.evaluate("history.pushState({}, '', '/reels/create/')")
        self.page.set_content("""
            <main>
              <nav aria-label="Reel 建立步驟">編輯 › 設定</nav>
              <form aria-label="貼文">
                <div role="textbox" contenteditable="true" aria-label="介紹你的 Reel ……"></div>
              </form>
              <button onclick="window.entered=document.querySelector('[role=textbox]').innerText;
                               this.parentElement.innerHTML='<button>貼文分享對象 所有人</button><button>分享到限時動態 已關閉</button><button>發佈</button>'">繼續</button>
            </main>""")
        editor = fb._prepare_editor(self.page, CAPTION)
        post = fb._verify_ready(self.page, editor, CAPTION)
        self.assertEqual(self.page.evaluate("window.entered"), CAPTION)
        self.assertEqual(post.inner_text(), "發佈")

    def test_unrecognized_caption_field_cannot_be_skipped_on_continue(self):
        self.html = COMPOSER.replace("</h2>", '</h2><textarea aria-label="Unrecognized field"></textarea>')
        with self.assertRaisesRegex(RuntimeError, "文案"):
            fb.publish_facebook_reel(TASK, self.video, submit=True)
        self.assertEqual(self.actions(), "reel;example.mp4;")

    def test_story_destination_button_must_be_off(self):
        for label in ("分享到限時動態 已開啟", "分享到限時動態"):
            with self.subTest(label=label):
                self.html = COMPOSER.replace("<button>公開", f"<button>{label}</button><button>公開")
                with self.assertRaisesRegex(RuntimeError, "同步分享"):
                    fb.publish_facebook_reel(TASK, self.video, submit=True)
                self.assertNotIn("post;", self.actions())

    def test_unselected_public_option_and_unrelated_public_text_do_not_prove_audience(self):
        self.html = COMPOSER.replace("<button>公開</button>",
            '<button>好友</button><span>公開</span><input type="radio" aria-label="公開">')
        with self.assertRaisesRegex(RuntimeError, "公开可见"):
            fb.publish_facebook_reel(TASK, self.video, submit=True)
        self.assertNotIn("post;", self.actions())

    def test_click_without_receipt_or_permalink_is_published_and_keeps_tab_open(self):
        result = fb.publish_facebook_reel(TASK, self.video, submit=True)
        self.assertEqual(result, {"published": True, "url": ""})
        self.assertEqual(self.page.evaluate("localStorage.caption"), CAPTION)
        self.assertEqual(self.actions(), "reel;example.mp4;next;post;")
        self.assertEqual(len(self.page.context.pages), 2)

    def test_old_receipt_does_not_replace_or_block_the_click(self):
        self.html = COMPOSER.replace("<main>", '<main><div aria-live="polite">已成功與EVERYONE分享你的貼文</div>')
        self.assertTrue(fb.publish_facebook_reel(TASK, self.video, submit=True)["published"])
        self.assertEqual(self.actions(), "reel;example.mp4;next;post;")

    def test_legacy_page_metadata_does_not_override_window(self):
        result = fb.publish_facebook_reel(
            {**TASK, "facebook_page_key": "999", "facebook_page_name": "Previous Page"}, self.video
        )
        self.assertEqual(result, {"published": False, "ready": True, "profile_id": "offline"})
        self.profile.assert_called_once_with("offline", "visible")

    def test_upload_error_stops_before_advancing_even_if_next_is_present(self):
        self.html = COMPOSER.replace("</h2>", "</h2><p>上傳失敗</p>")
        with self.assertRaisesRegex(RuntimeError, "上传失败"):
            fb.publish_facebook_reel(TASK, self.video, submit=True)
        self.assertEqual(self.actions(), "reel;example.mp4;")

    def test_verified_caption_is_rechecked_after_focus_leaves_the_editor(self):
        self.html = COMPOSER.replace('oninput=', '''onblur="this.innerText = 'changed'" oninput=''')
        with self.assertRaisesRegex(RuntimeError, "文案"):
            fb.publish_facebook_reel(TASK, self.video, submit=True)
        self.assertEqual(self.actions(), "reel;example.mp4;next;")

    def test_enabled_instagram_cross_post_prevents_submit(self):
        self.html = COMPOSER.replace('<button>公開', '<label><input type="checkbox" checked>Instagram</label><button>公開')
        with self.assertRaisesRegex(RuntimeError, "同步分享"):
            fb.publish_facebook_reel(TASK, self.video, submit=True)
        self.assertEqual(self.actions(), "reel;example.mp4;next;")

    def test_click_exception_is_not_published_or_retried(self):
        post = Mock()
        post.click.side_effect = RuntimeError("page closed during click")
        with self.assertRaisesRegex(RuntimeError, "发布后没有返回成功状态"):
            fb._submit_once(post)
        post.click.assert_called_once_with(timeout=10000, no_wait_after=True)
