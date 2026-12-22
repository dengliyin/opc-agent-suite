"""Instagram desktop flow with all requests isolated from real accounts."""
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import test_tiktok_editor_onboarding_browser as fixture
from finished_video_manager import instagram_publisher as ig


CAPTION = "A new bag 👜 #one #two #three #four #five"
TASK = dict(platform="instagram", profile_id="offline", visibility="public", caption=CAPTION)
HTML = """
<main><div role="group" aria-label="Create new" onclick="menu.hidden=false">Create
  <a id="menu" href="#" aria-label="Post Post" hidden onclick="show('picker')">Post</a>
</div><button onclick="log('wrong-share')">Share</button></main>
<div role="dialog" id="picker" hidden><h1>Create new post</h1>
 <button onclick="file.click()">Select from computer</button></div>
<input type="file" id="file" accept="video/mp4,image/jpeg" hidden
 onchange="log(this.files[0].name);show('crop')">
<div role="dialog" id="crop" hidden><h1>Crop</h1><video></video>
 <div role="button" aria-label="Select crop"><button aria-label="Select crop" onclick="ratio.hidden=false"></button></div>
 <div id="ratio" hidden><button onclick="log('original')">Original</button><button onclick="log('9:16')">9:16</button></div>
 <button onclick="show('edit')">Next</button></div>
<div role="dialog" id="edit" hidden><h1>Edit</h1><button onclick="show('ready')">Next</button></div>
<div role="dialog" id="ready" hidden><h1>New reel</h1>
 <img src="data:," alt="nelukibags's profile picture"><span>nelukibags</span>
 <textarea aria-label="Add a caption..." oninput="localStorage.caption=this.value"></textarea>
 <button role="switch" aria-label="Add AI label" aria-checked="true"></button>
 <section><img src="data:," alt="Share to Facebook"><button role="switch" aria-checked="false"></button></section>
 <button onclick="log('share');show('receipt')">Share</button></div>
<div role="dialog" id="receipt" hidden><h1>Shared reel</h1><p>Your reel has been shared.</p></div>
<script>
 function log(a){localStorage.actions=(localStorage.actions||'')+a+';'}
 function show(id){for(const d of document.querySelectorAll('[role=dialog]'))d.hidden=d.id!==id;}
 Object.defineProperties(document.querySelector('video'),{videoWidth:{value:720},videoHeight:{value:1280}});
</script>
"""


class InstagramPublisherTest(fixture.OfflineChromiumTestCase):
    def setUp(self):
        super().setUp()
        self.html = HTML
        ctx = self.page.context
        ctx.route(ig._HOME, lambda route: route.fulfill(content_type="text/html; charset=utf-8", body=self.html))
        self.profile = self.enterContext(patch.object(ig, "_profile", return_value=nullcontext(ctx)))
        self.page.goto(ig._HOME)
        self.file = Path(self.enterContext(TemporaryDirectory())) / "example.mp4"
        self.file.write_bytes(b"offline")

    def actions(self):
        return self.page.evaluate("localStorage.actions || ''")

    def test_no_submit_by_default_and_crop_is_original_for_other_sizes(self):
        self.html = HTML.replace("value:1280", "value:720")
        result = ig.publish_instagram_reel({**TASK, "execution_mode": "headless"}, self.file)
        self.profile.assert_called_once_with("offline", "headless")
        self.assertEqual(result, dict(profile_id="offline", instagram_username="nelukibags", ready=True, published=False))
        self.assertEqual(self.actions(), "example.mp4;original;")
        self.assertEqual(self.page.evaluate("localStorage.caption"), CAPTION)
        original, editor = self.page.context.pages
        self.assertIs(original, self.page)
        self.assertTrue(editor.locator("#ready").is_visible())

    def test_single_click_with_confirmed_receipt_closes_only_publish_tab(self):
        result = ig.publish_instagram_reel(TASK, self.file, submit=True)
        self.assertTrue(result["published"])
        self.assertEqual(self.actions(), "example.mp4;9:16;share;")
        self.assertEqual(self.page.context.pages, [self.page])

    def test_close_error_after_receipt_does_not_fail_or_retry_share(self):
        with patch.object(type(self.page), "close", autospec=True, side_effect=fixture.PlaywrightError("close failed")) as close:
            result = ig.publish_instagram_reel(TASK, self.file, submit=True)
        original, editor = self.page.context.pages
        self.assertIs(original, self.page)
        close.assert_called_once_with(editor)
        self.assertTrue(result["published"])
        self.assertEqual(self.actions(), "example.mp4;9:16;share;")

    def test_uncertain_submission_preserves_tab_and_does_not_retry(self):
        self.html = HTML.replace("Your reel has been shared.", "Sharing…")
        with patch.object(ig, "_RECEIPT_TIMEOUT", 100), self.assertRaisesRegex(RuntimeError, "发布后没有返回成功状态"):
            ig.publish_instagram_reel(TASK, self.file, submit=True)
        self.assertEqual(self.actions(), "example.mp4;9:16;share;")
        original, editor = self.page.context.pages
        self.assertIs(original, self.page)
        self.assertTrue(editor.get_by_text("Sharing…", exact=True).is_visible())

    def test_facebook_sync_and_unrecognized_account_block_share(self):
        for change, failure in ((('aria-checked="false"', 'aria-checked="true"'), "同步分享到 Facebook"),
                                (("nelukibags's profile picture", "user photo"), "发布账号")):
            with self.subTest(change=change):
                self.html = HTML.replace(*change)
                with self.assertRaisesRegex(RuntimeError, failure):
                    ig.publish_instagram_reel(TASK, self.file, submit=True)
                self.assertNotIn("share;", self.actions())

    def test_changed_caption_blocks_share(self):
        self.html = HTML.replace('<textarea aria-label', '<textarea onblur="this.value+=123" aria-label')
        with self.assertRaisesRegex(RuntimeError, "文案或标签"):
            ig.publish_instagram_reel(TASK, self.file, submit=True)
        self.assertNotIn("share;", self.actions())

    def test_invalid_task_is_rejected_before_opening_window(self):
        for attr in ({"profile_id": ""}, {"caption": ""}, {"platform": "tiktok"}, {"attach_product": True},
                     {"content_type": "photo"}, {"visibility": "private"}):
            with self.subTest(attr=attr), self.assertRaises(ValueError):
                ig.publish_instagram_reel({**TASK, **attr}, self.file, submit=True)
        self.profile.assert_not_called()

    def test_large_video_is_selected_using_the_browser_host_path(self):
        large = Mock(spec=Path)
        large.stat.return_value.st_size = 50 * 1024 * 1024
        with self.page.expect_file_chooser() as ev:
            self.page.locator("#file").evaluate("(e)=>e.click()")
        with patch.object(ig, "bitbrowser_video_path", return_value=str(self.file)) as resolve:
            ig._select_file(self.page, ev.value, large)
        resolve.assert_called_once_with(large)
        self.assertEqual(self.actions(), "example.mp4;")
