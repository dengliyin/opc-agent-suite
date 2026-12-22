import re
import shutil
import subprocess
import unittest

from finished_video_manager.web import QUEUE_HTML


class QueuePlatformUiTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js is required to exercise queue UI")
    def test_platform_and_status_filters_reset_paging_and_preserve_targets(self):
        select = re.search(r'<select id="queuePlatform" onchange="([^"]+)">(.*?)</select>', QUEUE_HTML, re.S)
        self.assertIsNotNone(select)
        self.assertEqual(re.findall(r'<option value="([^"]*)"', select[2]), ["", "tiktok", "facebook", "instagram"])
        script = QUEUE_HTML.split("<script>", 1)[1].split("    loadQueue().catch(", 1)[0]
        checks = r"""
const assert = require('node:assert/strict');
const elements = {};
const document = {
  getElementById: id => elements[id] ||= {value:'', innerHTML:'', textContent:''},
  querySelectorAll: () => []
};
const items = Array.from({length:21}, (_,i) => ({id:i+1, profile_name:'历史账号', status:'failed'}));
const fb = {id:25, platform:'facebook', profile_name:'MY <Window>', facebook_page_name:'SIMC <MY>', status:'needs_review', attach_product:true, product_id:'TIKTOK_ONLY'};
const ig = {id:26, platform:'instagram', profile_name:'simc-ig', status:'published'};
queue = {tasks:[...items, fb, ig]};
selectTaskFilter('problem');
assert.equal(filteredTasks().length, 22);
currentPage = 2;
renderTaskList();
assert.match(elements.pageInfo.textContent, /第 2 \/ 2 页/);
function choose(platform) {
  document.getElementById('queuePlatform').value = platform;
  /* SELECT_ONCHANGE */
}
choose('facebook');
assert.equal(currentPage, 1);
assert.match(elements.pageInfo.textContent, /共 1 条/);
assert.match(elements.rows.innerHTML, /Facebook Reel/);
assert.doesNotMatch(elements.rows.innerHTML, /公共主页|SIMC/);
assert.match(elements.rows.innerHTML, /窗口：MY &lt;Window&gt;/);
assert.match(rowHtml({...fb,profile_name:'',profile_id:'window-1'}), /窗口：window-1/);
assert.doesNotMatch(elements.rows.innerHTML, /历史账号|retryTask|TIKTOK_ONLY|尚未接通/);
assert.match(elements.rows.innerHTML, /确认未发布并取消/);
assert.match(taskActions({...fb,status:'failed'}), /retryTask/);
assert.match(taskActions({...fb,status:'pending'}), /move_up/);
assert.match(taskActions({...ig,status:'failed'}), /retryTask/);
assert.match(taskActions({...ig,status:'pending'}), /move_up/);
assert.match(taskActions({...ig,status:'needs_review'}), /cancelUnpublishedReel\(26,'instagram'\)/);
assert.doesNotMatch(taskActions({...ig,status:'needs_review'}), /retryTask/);
choose('tiktok');
assert.equal(filteredTasks().length, 21);
assert.match(elements.rows.innerHTML, /TikTok/);
assert.match(elements.rows.innerHTML, /账号：历史账号/);
assert.match(elements.rows.innerHTML, /retryTask/);
choose('instagram');
assert.equal(filteredTasks().length, 0);
assert.ok(elements.pagination.hidden);
selectTaskFilter('published');
assert.match(elements.rows.innerHTML, /Instagram Reel/);
assert.match(elements.rows.innerHTML, /窗口：simc-ig/);
"""
        result = subprocess.run(
            [shutil.which("node"), "-e", script + checks.replace("/* SELECT_ONCHANGE */", select[1])],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
