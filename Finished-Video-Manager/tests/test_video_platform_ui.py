import shutil
import subprocess
import unittest

from finished_video_manager.photo_page import PHOTO_PAGE_HTML
from finished_video_manager.web import HTML


class VideoPlatformUiTest(unittest.TestCase):
    def test_switcher_is_video_only_and_has_one_shared_window_selector(self):
        self.assertLess(HTML.index('</nav>'), HTML.index('class="platformBar"'))
        self.assertLess(HTML.index('class="platformBar"'), HTML.index('<main>'))
        self.assertNotIn('class="platformBar"', PHOTO_PAGE_HTML)
        self.assertEqual(HTML.count('id="bitProfile"'), 1)
        self.assertLess(HTML.index('id="bitProfile"'), HTML.index('id="tiktokSettings"'))
        self.assertNotIn('id="metaTarget"', HTML)
        self.assertNotIn('id="readFacebookPage"', HTML)
        self.assertNotIn('/api/facebook/page', HTML)
        self.assertNotIn('video_publish_targets', HTML)

    def run_js(self, scenario):
        node = shutil.which("node")
        if not node:
            self.skipTest("Node.js required for browser logic")
        script = HTML.split("<script>", 1)[1].split("</script>", 1)[0].rsplit("    loadState().catch", 1)[0]
        fixture = r"""
const assert = require('node:assert/strict');
const elements = {};
globalThis.document = {
  getElementById(id) {
    return elements[id] ||= {value:'', innerHTML:'', textContent:'', hidden:false,
      classList:{toggle(){}}, setAttribute(){}};
  },
  querySelectorAll() { return []; },
};
const el = id => document.getElementById(id);
const window = {confirm: () => true, setTimeout, clearTimeout};
const tick = () => new Promise(resolve => setImmediate(resolve));
const copy = 'A Malay title #one #two #three #four #five';
const products = ['p','q'].map(key => ({key, countries:['MY','PH'],
  library:{by_country:{MY:{items:[{full_text:copy}]}, PH:{items:[{full_text:'PH post'}]}}}}));
const vid = {id:'v', product_key:'p', countries:['MY'], path:'/v.mp4', modified:'2026', published:true};
state = {countries:[], videos:[vid], products};
const windows = [
  {id:'one',name:'MY-店1-渠道1',seq:42,country:'MY'},
  {id:'two',name:'MY-店1-渠道2',seq:3,country:'MY'},
  {id:'three',name:'PH-店1-渠道1',seq:1,country:'PH'},
];
let requests = [];
const json = data => ({ok:true,json:async()=>data});
let answer = url => {
  if (url === '/api/bitbrowser/profiles') return json({profiles:windows});
  if (url === '/api/queue') return json({tasks:[
    {video_path:vid.path,status:'running'},
    {video_path:vid.path,status:'pending',content_type:'photo',platform:'facebook'},
    {video_path:vid.path,status:'pending',platform:'instagram'},
  ]});
  throw Error('Unexpected network request: ' + url);
};
globalThis.fetch = async (url, opts) => {
  requests.push([url,opts?.method || 'GET']);
  return answer(url, opts);
};
"""
        result = subprocess.run(
            [node, "-e", script + fixture + "\n(async()=>{" + scenario +
             "})().catch(e=>{console.error(e);process.exitCode=1;});"],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_platform_window_selection_and_stale_refresh_do_not_leak(self):
        self.run_js(r"""
selectedProduct = 'p';
el('country').value = 'MY';
selectedVideoOrder = [vid.id];
selectedVideo = vid.id;
publishStatusFilter = 'unpublished';
assert.deepEqual(filteredVideos(), []);
await loadBitProfiles();
el('bitProfile').value = 'one';
const normalAnswer = answer;
let release;
answer = () => new Promise(resolve => {release = resolve;});
const stale = loadBitProfiles();
answer = normalAnswer;
setPublishPlatform('facebook');
assert.equal(el('bitProfile').value, '');
assert.equal(selectedVideo, null);
assert.deepEqual(selectedVideoOrder, []);
assert.equal(selectedProduct, 'p');
assert.equal(el('country').value, 'MY');
await loadBitProfiles();
el('bitProfile').value = 'two';
onBitProfileChange();
release(json({profiles:[{id:'old',name:'stale-response',seq:1}]}));
await stale;
assert.equal(el('bitProfile').value, 'two');
assert.doesNotMatch(el('bitProfile').innerHTML, /stale-response/);
assert.match(el('bitProfile').innerHTML, /#42.*渠道1.*#3.*渠道2/);
assert.equal(filteredVideos().length, 1);
assert.match(el('videoGrid').innerHTML, /Facebook 未发布/);
assert.match(el('productList').innerHTML, /class="count">1/);
assert.equal(el('tiktokSettings').hidden, true);
assert.equal(el('refreshProfiles').hidden, false);
assert.match(el('metaSummary').textContent, /发布窗口：#3/);
assert.ok(el('metaSummary').textContent.includes(windows[1].name));
assert.equal(el('enqueueButton').disabled, true);
assert.match(el('enqueueButton').textContent, /加入 Facebook 队列/);
await loadQueueSummary();
assert.doesNotMatch(el('videoGrid').innerHTML, /queueFlag/);
setPublishPlatform('instagram');
assert.equal(el('bitProfile').value, '');
await loadBitProfiles();
el('bitProfile').value = 'one';
onBitProfileChange();
assert.equal(el('refreshProfiles').hidden, false);
assert.ok(el('metaSummary').textContent.includes(windows[0].name));
assert.match(el('metaSummary').textContent, /Instagram Reel.*发布窗口：#42/);
assert.match(el('metaSummary').textContent, /不同步到 Facebook/);
assert.match(el('videoGrid').innerHTML, /Instagram 队列中/);
assert.equal(el('enqueueButton').disabled, true);
await enqueueSelected();
assert.ok(requests.every(([,method]) => method === 'GET'));
vid.published_platforms = ['facebook','tiktok'];
setPublishPlatform('facebook');
assert.deepEqual(filteredVideos(), []);
setPublishPlatform('tiktok');
assert.deepEqual(filteredVideos(), []);
setPublishStatusFilter('published');
assert.match(el('videoGrid').innerHTML, /TikTok 已发布/);
assert.match(el('videoGrid').innerHTML, /TikTok 队列中/);
assert.equal(el('tiktokSettings').hidden, false);
assert.equal(el('enqueueButton').disabled, false);
""")

    def test_reels_use_selected_window_and_shared_copy_without_page_lookup(self):
        scenario = r"""
setPublishPlatform('facebook');
await tick();
el('bitProfile').value = 'one';
onBitProfileChange();
el('attachProduct').checked = el('aiGenerated').checked = true;
selectedVideoOrder = [vid.id];
selectVideo(vid.id);
selectCaption('p','MY',copy);
const fallback = answer;
let sent, prompt;
answer = (url, opts) => {
  if (url === '/api/queue/enqueue') {
    sent = JSON.parse(opts.body);
    return json({task_ids:[1]});
  }
  return fallback(url);
};
assert.match(el('metaSummary').textContent, /发布窗口：#42/);
assert.equal(el('enqueueButton').disabled, false);
window.confirm = text => {prompt = text; return false;};
await enqueueSelected();
assert.match(prompt, /1 个视频 → Facebook Reel\n比特浏览器窗口：#42/);
assert.ok(prompt.includes(windows[0].name));
assert.ok(prompt.includes(copy));
assert.doesNotMatch(prompt, /TikTok|商品链接/);
assert.equal(sent, undefined);
window.confirm = () => true;
await enqueueSelected();
assert.deepEqual(sent, {platform:'facebook', profile_id:'one',
  attach_product:false, tasks:[{video_path:vid.path, caption:copy}]});
assert.deepEqual(requests.filter(([,method]) => method === 'POST'), [['/api/queue/enqueue','POST']]);
assert.match(el('publishStatus').textContent, /Facebook 待执行/);
assert.deepEqual(selectedVideoOrder, []);
el('bitProfile').value = 'two';
onBitProfileChange();
assert.equal(el('enqueueButton').disabled, true);
assert.match(el('metaSummary').textContent, /发布窗口：#3/);
"""
        for platform, name in (("facebook", "Facebook"), ("instagram", "Instagram")):
            with self.subTest(platform=platform):
                self.run_js(scenario.replace("Facebook", name).replace("'facebook'", repr(platform)))

    def test_facebook_requires_a_selected_window(self):
        self.run_js(r"""
setPublishPlatform('facebook');
await tick();
selectedVideoOrder = [vid.id];
selectVideo(vid.id);
assert.equal(el('enqueueButton').disabled, true);
await enqueueSelected();
assert.match(el('publishStatus').textContent, /请选择一个比特浏览器窗口/);
assert.ok(requests.every(([,method]) => method === 'GET'));
""")

    def test_enqueued_batch_response_does_not_clear_another_window_selection(self):
        self.run_js(r"""
setPublishPlatform('facebook');
await tick();
el('bitProfile').value = 'one';
onBitProfileChange();
selectedVideoOrder = [vid.id];
let release;
const fallback = answer;
answer = url => {
  if (url === '/api/queue/enqueue') return new Promise(resolve => {release = resolve;});
  return fallback(url);
};
const inFlight = enqueueSelected();
el('bitProfile').value = 'two';
onBitProfileChange();
release(json({task_ids:[1]}));
await inFlight;
assert.deepEqual(selectedVideoOrder, [vid.id]);
assert.equal(el('enqueueButton').disabled, false);
assert.doesNotMatch(el('publishStatus').textContent, /已加入/);
""")

    def test_caption_from_clicked_video_survives_switch_unless_context_changes(self):
        self.run_js(r"""
// No product selected in the left filter: the clicked video's product provided the library.
selectVideo(vid.id);
selectCaption('p','MY',copy);
el('country').value = 'MY';
for (const platform of ['facebook','instagram','tiktok']) {
  setPublishPlatform(platform);
  await tick();
  assert.equal(selectedVideo, null);
  assert.equal(selectedProduct, '');
  assert.equal(selectedCaption?.text, copy);
  assert.match(el('libraryPanel').innerHTML, /已选用/);
  assert.ok(el('captionSelection').innerHTML.includes(copy));
}
clearCaptionSelection();
assert.equal(selectedCaption, null);
selectVideo(vid.id);
selectCaption('p','MY',copy);
setPublishPlatform('facebook');
await loadBitProfiles();
el('bitProfile').value = 'three';  // PH account, incompatible with MY copy
onBitProfileChange();
assert.equal(selectedCaption, null);
el('bitProfile').value = '';
selectVideo(vid.id);
selectCaption('p','MY',copy);
el('country').value = 'PH';
onCountryFilterChange();
assert.equal(selectedCaption, null);
el('country').value = 'MY';
selectVideo(vid.id);
selectCaption('p','MY',copy);
selectProduct('q');  // Even identical caption text in a different product is not the same choice.
assert.equal(selectedCaption, null);
""")
