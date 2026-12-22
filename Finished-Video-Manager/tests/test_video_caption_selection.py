import json
import shutil
import subprocess
import unittest

from finished_video_manager.web import HTML


@unittest.skipUnless(shutil.which("node"), "Node.js is required for browser logic tests")
class VideoCaptionSelectionTest(unittest.TestCase):
    def run_js(self, checks: str) -> None:
        script = HTML.split("<script>", 1)[1].split("</script>", 1)[0]
        script = script.rsplit("    loadState().catch", 1)[0]
        fixture = r"""
const assert = require('node:assert/strict');
const elements = {};
const document = {getElementById(id) { return elements[id] ||= {value:'', checked:false, innerHTML:'', textContent:''}; }};
const window = {confirm: () => true, setTimeout, clearTimeout};
const first = 'First title #one #two #three #four #five';
const chosen = 'Chosen title #six #seven #eight #nine #ten';
const video = {id:'v1', path:'/video1.mp4', name:'video1', product_key:'p1', countries:['MY']};
const profile = {id:'profile1', name:'Account', country:'MY'};
state = {countries:[], videos:[video, {...video, id:'v2', path:'/video2.mp4'}], products:[{
  key:'p1', countries:['MY'], library:{by_country:{MY:{items:[{full_text:first}, {full_text:chosen}]}}}
}]};
selectedVideo = 'v1';
bitProfiles = [profile];
document.getElementById('bitProfile').value = 'profile1';
document.getElementById('aiGenerated').checked = true;
Math.random = () => 0;
"""
        result = subprocess.run(
            [shutil.which("node"), "-e", script + fixture +
             "\n(async () => {\n" + checks +
             "\n})().catch(error => { console.error(error); process.exitCode = 1; });"],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_default_remains_random_and_choice_can_be_cleared(self) -> None:
        self.run_js("""
assert.equal(captionForVideo(video, profile), first);
selectCaption('p1', 'MY', chosen);
assert.equal(captionForVideo(video, profile), chosen);
assert.match(document.getElementById('libraryPanel').innerHTML, /aria-pressed="true"/);
assert.match(document.getElementById('captionSelection').innerHTML, /本批视频共用/);
clearCaptionSelection();
assert.equal(captionForVideo(video, profile), first);
""")

    def test_wrong_product_country_or_removed_caption_is_rejected(self) -> None:
        for choice in [
            {"productKey": "p2", "country": "MY", "text": "chosen"},
            {"productKey": "p1", "country": "PH", "text": "chosen"},
            {"productKey": "p1", "country": "MY", "text": "removed"},
        ]:
            with self.subTest(choice=choice):
                self.run_js(f"selectedCaption = {json.dumps(choice)};\n" +
                            "assert.throws(() => captionForVideo(video, profile), /不适用/);")

    def test_switching_library_clears_an_inapplicable_choice(self) -> None:
        self.run_js("""
selectCaption('p1', 'MY', chosen);
state.products[0].library.by_country = {PH:{items:[{full_text:first}]}};
renderLibrary();
assert.equal(selectedCaption, null);
""")

    def test_enqueue_sends_the_exact_selected_caption_for_each_video(self) -> None:
        self.run_js("""
selectCaption('p1', 'MY', chosen);
selectedVideoOrder = ['v1', 'v2'];
let sent;
let confirmation;
window.confirm = text => {confirmation = text; return true;};
globalThis.fetch = async (url, options) => {
  assert.equal(url, '/api/queue/enqueue');
  sent = JSON.parse(options.body);
  return {ok:true, json:async () => ({task_ids:[1,2]})};
};
render = () => {};
loadQueueSummary = async () => {};
await enqueueSelected();
assert.deepEqual(sent.tasks, [
  {video_path:'/video1.mp4', caption:chosen},
  {video_path:'/video2.mp4', caption:chosen},
]);
assert.equal(sent.platform, 'tiktok');
assert.match(confirmation, /2 个视频 → TikTok 账号：Account/);
assert.match(confirmation, /本批共用所选文案/);
assert.ok(confirmation.includes(chosen));
""")

    def test_caption_preview_escapes_markup(self) -> None:
        self.run_js("""
selectedCaption = {productKey:'p1', country:'MY', text:'<img src=x onerror=alert(1)>'};
renderCaptionSelection();
assert.ok(!document.getElementById('captionSelection').innerHTML.includes('<img'));
""")


if __name__ == "__main__":
    unittest.main()
