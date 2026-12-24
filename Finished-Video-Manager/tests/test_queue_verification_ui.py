import re
import shutil
import subprocess
import unittest

from finished_video_manager.web import QUEUE_HTML


class QueueVerificationUiTest(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js is required to exercise queue UI")
    def test_verify_published_tiktok_videos(self):
        page_select = re.search(r'<select[^>]*id="pageSelect"[^>]*onchange="([^"]+)"', QUEUE_HTML)
        self.assertIsNotNone(page_select)
        script = QUEUE_HTML.split("<script>", 1)[1].split("    loadQueue().catch(", 1)[0]
        checks = r"""
const assert = require('node:assert/strict');
const elements = {};
const document = {
  getElementById: id => elements[id] ||= {value:'',dataset:{},style:{},showModal(){this.open=true},close(){this.open=false}},
  querySelectorAll: () => [], querySelector: () => ({scrollTo(){},getBoundingClientRect:()=>({top:0})})
};
let confirmed = true, confirmation, copied, failure = '';
const confirm = message => { confirmation = message; return confirmed; };
const navigator = {clipboard:{writeText: async text => copied = text}};
const calls = [];
async function fetch(url, options) {
  if (url === '/api/queue/verify/schedule' && !failure) {
    const time = options.method === 'POST' ? JSON.parse(options.body).time : '01:00';
    if (options.method) calls.push([url,options.method,JSON.parse(options.body)]);
    return {ok:true,json:async () => ({time,ran_today:false,next_run:'2026-12-25 '+time})};
  }
  if (url === '/api/queue/verify/logs') {
    return {ok:true,json:async () => ({runs:[{day:'2026-12-25',status:'finished',message:'<img>',
      windows:[{profile_name:'<script>',total:4,done:4,matched:3,errors:1}]}]})};
  }
  if (!options) {
    assert.equal(url, '/api/queue');
    return {ok:true,json:async () => queue};
  }
  calls.push([url,options.method,JSON.parse(options.body)]);
  if (['/api/queue/delete-canceled','/api/queue/delete-published'].includes(url) && !failure) {
    const ids = JSON.parse(options.body).task_ids;
    return {ok:true,json:async () => ({ok:true,deleted:ids.length,queue:{tasks:queue.tasks.filter(t=>!ids.includes(t.id))}})};
  }
  return {ok:!failure,json:async () => failure ? {error:failure} : {ok:true,verification:{}}};
}
(async () => {
  const videos = Array.from({length:21}, (_,i) => ({id:101+i, position:i+1, status:'published',profile_id:'p'+i%2}));
  const post_id = '1000000000000000002';
  const post = {post_id,post_url:'https://www.tiktok.com/@example/video/'+post_id};
  const matched = {...videos[0], id:122, ...post, verification_status:'matched'};
  const ambiguous = {...videos[0], id:123, verification_status:'ambiguous', verification_message:'同名 <作品>',
    verification_candidates:[{...post,caption:'<img>',duration:27,created_at:'13:17'}]};
  const other = [{platform:'facebook'},{platform:'instagram'},{content_type:'photo'},{status:'pending'}]
    .map((fields,i) => ({...videos[0],id:124+i,...fields}));
  queue = {tasks:[...videos,matched,ambiguous,...other]};
  selectTaskFilter('published');
  assert.equal(elements.verificationTools.hidden,false);
  assert.equal(elements.dailyVerification.hidden,false);
  await loadVerifyTime(true);
  assert.ok(elements.verifyTimeDialog.open);
  assert.match(elements.verifyTimeLabel.textContent,/每日 01:00 自动核对（北京时间）/);
  assert.match(elements.verifyNextRun.textContent,/2026-12-25 01:00/);
  elements.verifyTime.value = '01:30';
  await loadQueue();
  assert.equal(elements.verifyTime.value,'01:30');
  failure = '时间无效';
  await saveVerifyTime();
  assert.ok(elements.verifyTimeDialog.open);
  assert.equal(elements.verifyTimeError.textContent,failure);
  calls.pop();
  failure = '';
  await saveVerifyTime();
  assert.deepEqual(calls.pop(),['/api/queue/verify/schedule','POST',{time:'01:30'}]);
  assert.match(elements.verifyTimeLabel.textContent,/每日 01:30/);
  assert.ok(!elements.verifyTimeDialog.open);
  await showVerifyLogs();
  assert.ok(elements.verifyLogsDialog.open);
  assert.match(elements.verifyRuns.innerHTML,/已完成[\s\S]*&lt;img&gt;[\s\S]*&lt;script&gt;.*匹配 3.*出错 1/);
  elements.verifyLogsDialog.close();
  assert.match(elements.verifyAll.textContent,/22/);
  for (const item of other.slice(0,3)) {
    assert.doesNotMatch(rowHtml(item),/核对|copyPostId/);
    assert.match(rowHtml(item),/checkbox[\s\S]+deleteRecords/);
  }
  assert.doesNotMatch(rowHtml(other[3]),/checkbox|deleteRecords|核对|copyPostId/);
  assert.match(rowHtml(videos[0]),/task_ids:\[101\]/);
  await verificationRequest('',{task_ids:[101]});
  assert.deepEqual(calls.pop(),['/api/queue/verify','POST',{task_ids:[101]}]);
  toggleTaskSelection(true);
  changePage(1);
  assert.match(elements.verifySelected.textContent,/20/);
  selectTask(121,true);
  renderTaskList();
  await verifyBatch(false);
  assert.deepEqual(calls.pop(),['/api/queue/verify','POST',{task_ids:videos.map(t=>t.id)}]);
  assert.equal(taskSelection.size,0);
  toggleTaskSelection(true);
  assert.deepEqual([...taskSelection],[121,122,123,124,125,126]);
  assert.equal(elements.deleteSelected.textContent,'删除选中 (6)');
  assert.equal(elements.verifySelected.textContent,'核对选中 (2)');
  await verifyBatch(false);
  assert.deepEqual(calls.pop(),['/api/queue/verify','POST',{task_ids:[121,123]}]);
  assert.equal(taskSelection.size,0);
  selectTask(122,true);
  selectTaskFilter('pending');
  assert.equal(taskSelection.size,0);
  assert.ok(elements.verificationTools.hidden);
  assert.ok(elements.dailyVerification.hidden);
  selectTaskFilter('published');
  confirmed = false;
  await verifyBatch(true);
  assert.match(confirmation,/所有页面.*22 条.*\n.*2 个比特浏览器窗口/);
  assert.equal(calls.length,0);
  confirmed = true;
  failure = '数量发生变化';
  await verifyBatch(true);
  assert.deepEqual(calls.pop(),['/api/queue/verify','POST',{all_unverified:true,expected_count:22}]);
  assert.equal(elements.verificationError.textContent,failure);
  failure = '';
  queue.verification = {running:true,done:3,total:22,profile_name:'example'};
  renderTaskList();
  assert.match(elements.verificationSummary.textContent,/3\/22.*example/);
  assert.ok(elements.verifyAll.disabled);
  assert.ok(elements.selectAllTasks.disabled);
  await deleteRecords(101);
  assert.equal(calls.length,0);
  assert.ok(!elements.stopVerification.hidden);
  await verificationRequest('/stop',{});
  assert.deepEqual(calls.pop(),['/api/queue/verify/stop','POST',{}]);
  assert.ok(rowHtml(matched).includes(post.post_url));
  assert.doesNotMatch(rowHtml(matched),/重新核对/);
  assert.match(rowHtml(matched),/checkbox[\s\S]+复制 ID.*删除/);
  assert.doesNotMatch(postLink({...post,post_url:'javascript:alert(1)'}),/href/);
  await copyPostId(matched.id,{});
  assert.equal(copied,post_id);
  assert.match(rowHtml(ambiguous),/同名 &lt;作品&gt;.*重新核对.*人工确认/);
  showCandidates(ambiguous.id);
  assert.ok(elements.candidateDialog.open);
  assert.match(elements.candidateList.innerHTML,/13:17.*27 秒/);
  assert.match(elements.candidateList.innerHTML,/&lt;img&gt;/);
  await confirmCandidate(ambiguous.id,post_id);
  assert.deepEqual(calls.pop(),['/api/queue/verify/confirm','POST',{task_id:123,post_id}]);
  elements.queuePlatform.value = 'instagram';
  selectTaskFilter('published');
  assert.ok(elements.verificationTools.hidden);

  const dated = videos.map((v,i) => ({...v,completed_at:'2026-12-22 09:00:'+String(i).padStart(2,'0')+' +0800'}));
  const newest = {...dated[3],completed_at:'2026-12-23 01:00:00 +0800'};
  dated[4].completed_at = '2026-12-22 01:00:04 +0000';
  dated[3] = newest;
  elements.queuePlatform.value = '';
  queue = {tasks:[matched,...dated,ambiguous,...dated.map(v=>({...v,status:'pending'}))]};
  selectTaskFilter('published');
  assert.deepEqual(filteredTasks().map(t=>t.id), [newest.id,...dated.filter(t=>t!==newest).reverse().map(t=>t.id),122,123]);
  assert.equal(elements.pageSelect.value,'1');
  selectTask(newest.id,true);
  elements.pageSelect.value = '2';
  (function(){ /* PAGE_ONCHANGE */ }).call(elements.pageSelect);
  await loadQueue();
  assert.equal(currentPage,2);
  assert.equal(elements.pageSelect.value,'2');
  assert.match(elements.rows.innerHTML,/task_ids:\[101\]/);
  assert.ok(taskSelection.has(newest.id));
  elements.queuePlatform.value = 'tiktok';
  selectTaskFilter(activeStatus);
  assert.equal(elements.pageSelect.value,'1');
  assert.equal(taskSelection.size,0);
  selectTaskFilter('pending');
  assert.deepEqual(filteredTasks().map(t=>t.id),videos.map(t=>t.id));

  const group = videos.map(v=>({...v,profile_name:'MY-Shop-Alice',product_code:'SIMC04'}));
  queue = {tasks:[...group, {...group[0],id:201,profile_name:'MY-Shop-Bob'},
    {...group[0],id:202,product_code:'SIMC041'}, {...group[0],id:203,platform:'facebook'},
    {...group[0],id:204,status:'pending'}]};
  selectTaskFilter('published');
  for (const [profile,product,extra] of [['aLiCe','',[202]],['','SIMC04',[201]],['aLiCe','SIMC04',[]]]) {
    goToPage(2);
    selectTask(121,true);
    elements.queueProfile.value = profile;
    elements.queueProduct.value = product;
    selectTaskFilter(activeStatus);
    assert.equal(currentPage,1);
    assert.equal(taskSelection.size,0);
    await loadQueue();
    const ids = [...group.map(t=>t.id),...extra];
    assert.deepEqual(filteredTasks().map(t=>t.id),ids);
    await verifyBatch(true);
    assert.deepEqual(calls.pop(),['/api/queue/verify','POST',{task_ids:ids}]);
  }
  clearQueueFilters();
  assert.equal(activeStatus,'published');
  assert.equal(filteredTasks().length,24);
  assert.equal(elements.queueProfile.value + elements.queueProduct.value + elements.queuePlatform.value,'');

  const canceled = group.map(t=>({...t,status:'canceled'}));
  queue = {tasks:[...canceled,{...canceled[0],id:303,platform:'facebook'},matched]};
  selectTaskFilter('pending');
  assert.ok(elements.selectionTools.hidden);
  selectTaskFilter('canceled');
  assert.ok(!elements.selectionTools.hidden && elements.verificationTools.hidden);
  assert.ok(elements.deleteSelected.disabled);
  toggleTaskSelection();
  assert.equal(taskSelection.size,22);
  toggleTaskSelection();
  assert.equal(taskSelection.size,0);
  selectTask(101,true);
  elements.queuePlatform.value = 'tiktok';
  selectTaskFilter(activeStatus);
  assert.equal(taskSelection.size,0);
  toggleTaskSelection();
  goToPage(2);
  await loadQueue();
  assert.match(elements.rows.innerHTML,/selectTask\(121,.*checked/);
  assert.equal(taskSelection.size,21);
  confirmed = false;
  await deleteRecords();
  assert.match(confirmation,/21 条已取消记录/);
  assert.equal(calls.length,0);
  confirmed = true;
  failure = '已取消任务发生变化';
  await deleteRecords();
  assert.equal(elements.deleteMessage.textContent,failure);
  assert.equal(taskSelection.size,21);
  calls.pop();
  failure = '';
  await deleteRecords();
  assert.deepEqual(calls.pop(),['/api/queue/delete-canceled','POST',{task_ids:canceled.map(t=>t.id)}]);
  assert.equal(currentPage,1);
  assert.equal(taskSelection.size,0);
  assert.ok(elements.deleteSelected.disabled);
  clearQueueFilters();
  assert.deepEqual(filteredTasks().map(t=>t.id),[303]);
  await deleteRecords(303);
  assert.deepEqual(calls.pop(),['/api/queue/delete-canceled','POST',{task_ids:[303]}]);
  assert.deepEqual(queue.tasks,[matched]);
  queue = {tasks:[...group,matched,...other,{...canceled[0],id:404}]};
  selectTaskFilter('published');
  assert.ok(!elements.selectionTools.hidden);
  assert.ok(elements.deleteSelected.disabled);
  toggleTaskSelection();
  assert.equal(taskSelection.size,25);
  assert.equal(elements.verifySelected.textContent,'核对选中 (21)');
  goToPage(2);
  await loadQueue();
  assert.equal(elements.deleteSelected.textContent,'删除选中 (25)');
  confirmed = false;
  await deleteRecords();
  assert.match(confirmation,/25 条已发布记录.*\n.*作品 ID.*\n.*不会删除本地素材或平台作品/);
  assert.equal(calls.length,0);
  confirmed = true;
  await deleteRecords(122);
  assert.deepEqual(calls.pop(),['/api/queue/delete-published','POST',{task_ids:[122]}]);
  assert.equal(taskSelection.size,24);
  elements.queuePlatform.value = 'instagram';
  selectTaskFilter('published');
  assert.ok(elements.verificationTools.hidden && !elements.selectionTools.hidden);
  assert.equal(taskSelection.size,0);
  toggleTaskSelection();
  await deleteRecords();
  assert.deepEqual(calls.pop(),['/api/queue/delete-published','POST',{task_ids:[125]}]);
  clearQueueFilters();
  toggleTaskSelection();
  await deleteRecords();
  assert.deepEqual(calls.pop(),['/api/queue/delete-published','POST',{task_ids:[...group.map(t=>t.id),124,126]}]);
  assert.deepEqual(queue.tasks.map(t=>t.id),[127,404]);
  assert.equal(taskSelection.size,0);
  assert.ok(elements.deleteSelected.disabled);
})().catch(error => { console.error(error); process.exitCode = 1; });
"""
        result = subprocess.run(
            [shutil.which("node"), "-e", script + checks.replace("/* PAGE_ONCHANGE */", page_select[1])],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
