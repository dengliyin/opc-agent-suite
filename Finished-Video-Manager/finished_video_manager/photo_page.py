PHOTO_PAGE_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>成品管理</title>
  <style>
    * { box-sizing:border-box; }
    body { margin:0; }
    h2 { margin:0 0 12px; font-size:15px; }
    h3 { margin:0 0 6px; font-size:16px; overflow-wrap:anywhere; }
    main { padding:14px; }
    .photoLayout { display:grid; grid-template-columns:repeat(3,minmax(0,1fr)); align-items:start; gap:14px; }
    .photoLayout section { min-width:0; padding:14px; border:1px solid var(--line); }
    .muted { font-size:12px; }
    .field { margin-bottom:11px; }
    label { display:block; margin-bottom:4px; font-size:12px; font-weight:700; }
    select, textarea, input:not([type="checkbox"]) { display:block; width:100%; min-width:0; border:1px solid var(--line); padding:7px 9px; font:inherit; }
    textarea { resize:vertical; }
    button { padding:7px 10px; font:inherit; cursor:pointer; }
    button:disabled { opacity:.55; cursor:default; }
    .photoLibraryToolbar { display:flex; flex-wrap:wrap; gap:6px; margin:0 0 12px; }
    .photoLibraryToolbar button { flex:0 0 79px; width:79px; height:32px; padding:0 8px; font-size:12px; white-space:nowrap; }
    .photoGroupList { display:grid; gap:5px; list-style:none; margin:0; padding:0; max-height:clamp(360px,50vh,680px); overflow-y:auto; }
    .photoGroupList li { display:flex; align-items:center; gap:6px; min-width:0; }
    .photoGroupList input { flex:none; }
    .photoGroupName { flex:1; min-width:0; text-align:left; overflow-wrap:anywhere; }
    .photoGroupName[aria-current="true"] { box-shadow:inset 0 -2px var(--blue); }
    .photoSelection { margin:10px 0; }
    #photoMeta, #photoMapping, #photoIssues, #photoDeleteStatus, #photoImageDeleteStatus { overflow-wrap:anywhere; }
    #photoIssues { padding-inline-start:20px; color:var(--amber); }
    .photoGrid { display:grid; grid-template-columns:repeat(auto-fill,min(100%,124px)); gap:10px; margin-top:12px; }
    .photoTile { min-width:0; overflow:hidden; border:1px solid var(--line); border-radius:10px; }
    .photoTile a { display:block; color:var(--text); text-decoration:none; }
    .photoTile img { display:block; width:100%; height:162px; object-fit:contain; background:#0d1116; font-size:12px; }
    .photoTile span { display:block; padding:7px 9px; font-size:12px; }
    .photoTileActions { padding:0 9px 8px; }
    .photoTileActions button { font-size:12px; padding:4px 8px; }
    .fieldHead, .photoActions { display:flex; align-items:center; justify-content:space-between; flex-wrap:wrap; gap:6px; margin-bottom:5px; }
    .fieldHead label { margin:0; }
    #photoTitle, #photoBody, #photoTags { font-size:12px; }
    #photoBody { height:120px; min-height:120px; }
    #photoTags { height:35px; min-height:35px; }
    .photoSettings { margin-top:14px; padding-top:12px; border-top:1px solid var(--line); }
    .photoOptionsRow { display:flex; align-items:center; flex-wrap:wrap; gap:8px 12px; margin:10px 0 12px; }
    .photoOptionsRow .check, .photoOptionsRow .photoVisibility { flex:none; margin:0; white-space:nowrap; }
    .photoOptionsRow #photoMapping { flex:1 1 170px; min-width:0; margin:0; }
    .check { display:flex; align-items:center; gap:6px; }
    #photoFeedback, #photoMapping, #photoAccountStatus, #photoQueueFeedback { margin:7px 0; }
    #photoQueueStatus[data-error="true"], #photoDeleteStatus[data-error="true"], #photoImageDeleteStatus[data-error="true"] { color:var(--red); }
    @media (max-width:1100px) { .photoLayout { grid-template-columns:minmax(280px,.9fr) minmax(0,1.1fr); } .photoPrepare { grid-column:1/-1; } }
    @media (max-width:720px) { .photoLayout { grid-template-columns:minmax(0,1fr); } .photoPrepare { grid-column:auto; } }
  </style>
</head>
<body>
  <header class="finishedManagerHeader">
    <div><h1>成品管理</h1><div class="sub">成品视频 · 成品图文 · 本地归档</div></div>
    <!-- APP_HEADER_ACTIONS -->
  </header>
  <nav class="finishedContentNav" aria-label="成品类型">
    <a href="/">成品视频</a>
    <a href="/photos" aria-current="page">成品图文</a>
  </nav>
  <main>
    <p id="photoStatus" class="muted" role="status">正在读取成品图文…</p>
    <div class="photoLayout">
      <section class="panel" aria-labelledby="photoLibraryHeading">
        <h2 id="photoLibraryHeading">图文筛选</h2>
        <div class="field"><label for="photoProduct">产品</label><select id="photoProduct"></select></div>
        <div class="field"><label for="photoCountry">国家</label><select id="photoCountry"></select></div>
        <div class="field"><label for="photoSource">来源</label><select id="photoSource"></select></div>
        <div class="photoLibraryToolbar" aria-label="发布状态筛选与图文操作">
          <button type="button" data-photo-status="all" class="active" aria-pressed="true">全部</button>
          <button type="button" data-photo-status="unpublished" aria-pressed="false">未发布</button>
          <button type="button" data-photo-status="published" aria-pressed="false">已发布</button>
          <button id="selectAllPhotos" type="button" disabled>全选</button>
          <button id="clearPhotoSelection" type="button" disabled>清空选择</button>
          <button id="deleteSelectedPhotos" class="danger" type="button" disabled>批量删除</button>
        </div>
        <p id="photoSelectionCount" class="muted photoSelection" aria-live="polite">勾选图文后可加入队列或批量删除。</p>
        <p id="photoDeleteStatus" class="muted" role="status"></p>
        <ul id="photoGroupList" class="photoGroupList" aria-label="成品图文列表"></ul>
        <p id="photoCount" class="muted" aria-live="polite"></p>
      </section>
      <section class="panel" aria-labelledby="photoPreviewHeading">
        <h2 id="photoPreviewHeading">图片预览</h2>
        <h3 id="photoName"></h3>
        <div id="photoMeta" class="muted"></div>
        <ul id="photoIssues" hidden></ul>
        <p id="photoImageDeleteHint" class="muted" hidden></p>
        <p id="photoImageDeleteStatus" class="muted" role="status" hidden></p>
        <div id="photoGrid" class="photoGrid"></div>
      </section>
      <section class="panel photoPrepare" aria-labelledby="photoPrepareHeading">
        <h2 id="photoPrepareHeading">文案与账号</h2>
        <p class="muted">编辑仅在当前页面临时保留，不会写回原始 Markdown。</p>
        <fieldset id="photoCopy" style="margin:0;padding:0;border:0;min-width:0" disabled>
          <div class="field">
            <div class="fieldHead"><label for="photoTitle">标题</label><button type="button" data-copy="photoTitle">复制标题</button></div>
            <input id="photoTitle" type="text" />
          </div>
          <div class="field">
            <div class="fieldHead"><label for="photoBody">正文</label><button type="button" data-copy="photoBody">复制正文</button></div>
            <textarea id="photoBody" rows="5"></textarea>
          </div>
          <div class="field">
            <div class="fieldHead"><label for="photoTags">标签</label><button type="button" data-copy="photoTags">复制标签</button></div>
            <textarea id="photoTags" rows="2"></textarea>
          </div>
          <div class="photoActions">
            <button id="copyPhotoCaption" class="primary" type="button">复制整套文案</button>
            <button id="resetPhotoCaption" type="button">恢复原文案</button>
          </div>
          <div id="photoFeedback" class="muted" role="status"></div>
        </fieldset>
        <div class="photoSettings">
          <label for="photoProfile">比特浏览器窗口</label>
          <select id="photoProfile" disabled></select>
          <div id="photoAccountStatus" class="muted" role="status"></div>
          <div class="photoOptionsRow">
            <label class="check"><input id="photoAttachProduct" type="checkbox" checked /> 挂载商品链接</label>
            <p id="photoMapping" class="muted" aria-live="polite"></p>
            <label class="check"><input id="photoAiGenerated" type="checkbox" checked /> 标注为 AI 生成内容</label>
            <div class="muted photoVisibility"><strong>可见性</strong>：所有人</div>
          </div>
          <div class="photoActions">
            <button id="refreshPhotoAccounts" type="button">刷新窗口</button>
            <button id="enqueuePhoto" class="primary" type="button" disabled>加入队列</button>
          </div>
          <p id="photoQueueFeedback" class="muted" role="status"><span id="photoQueueStatus"></span> <a id="photoQueueLink" href="/queue" hidden>前往发布队列</a></p>
        </div>
      </section>
    </div>
  </main>
  <script>
    const photoEl = id => document.getElementById(id);
    const photoFields = ['photoTitle', 'photoBody', 'photoTags'];
    const photoFilters = {photoProduct:['product','全部产品'], photoCountry:['country','全部国家'], photoSource:['source','全部来源']};
    const photoDrafts = new Map();
    const checkedPhotoIds = new Set();
    const protectedPhotoStatuses = new Set(['pending', 'running', 'needs_review']);
    let photoGroups = [], photoProfiles = [], photoMappings = null, selectedPhoto = null;
    let visiblePhotoGroups = [], photoStatusFilter = 'all', photoMutation = '';

    async function photoJson(path, options = {}) {
      const res = await fetch(path, {cache:'no-store', ...options});
      const data = await res.json();
      if (!res.ok || data.error) throw new Error(data.error || `请求失败 (${res.status})`);
      return data;
    }

    async function loadPhotos() {
      const status = photoEl('photoStatus');
      status.textContent = '正在读取成品图文…';
      status.hidden = false;
      try {
        const data = await photoJson('/api/photos');
        photoGroups = data.groups || [];
        Object.entries(photoFilters).forEach(([id, [key, label]]) => {
          const field = photoEl(id), current = field.value;
          const values = [...new Set(photoGroups.map(group => group[key]).filter(Boolean))].sort((a,b) => a.localeCompare(b,'zh-CN'));
          field.replaceChildren(new Option(label, ''), ...values.map(value => new Option(value, value)));
          field.value = values.includes(current) ? current : '';
        });
        status.textContent = (data.warnings || []).join(' · ');
        status.hidden = !status.textContent;
        filterPhotos();
        return true;
      } catch (error) {
        status.textContent = `图文读取失败：${error.message}`;
        status.hidden = false;
        return false;
      }
    }

    function checkedPhotoGroups() {
      const byId = new Map(visiblePhotoGroups.map(group => [group.id, group]));
      return [...checkedPhotoIds].map(id => byId.get(id)).filter(Boolean);
    }

    function filterPhotos() {
      visiblePhotoGroups = photoGroups.filter(group => {
        const published = group.queue_status === 'published';
        if ((photoStatusFilter === 'published' && !published) || (photoStatusFilter === 'unpublished' && published)) return false;
        return Object.entries(photoFilters).every(([id, [key]]) => !photoEl(id).value || group[key] === photoEl(id).value);
      });
      const visibleIds = new Set(visiblePhotoGroups.map(group => group.id));
      for (const id of checkedPhotoIds) if (!visibleIds.has(id)) checkedPhotoIds.delete(id);
      selectedPhoto = visiblePhotoGroups.find(group => group.id === selectedPhoto?.id) || visiblePhotoGroups[0] || null;
      photoEl('photoGroupList').replaceChildren(...visiblePhotoGroups.map(group => {
        const row = document.createElement('li');
        const check = document.createElement('input'), name = document.createElement('button');
        check.type = 'checkbox';
        check.dataset.groupId = group.id;
        check.setAttribute('aria-label', `勾选 ${group.name || group.product}`);
        check.addEventListener('change', () => {
          if (check.checked) checkedPhotoIds.add(group.id);
          else checkedPhotoIds.delete(group.id);
          renderPhotoSelection();
        });
        name.type = 'button';
        name.className = 'photoGroupName';
        name.dataset.groupId = group.id;
        name.textContent = group.name || group.product;
        name.addEventListener('click', () => { selectedPhoto = group; renderPhotoPreview(); });
        row.append(check, name);
        return row;
      }));
      document.querySelectorAll('[data-photo-status]').forEach(button => {
        const active = button.dataset.photoStatus === photoStatusFilter;
        button.classList.toggle('active', active);
        button.setAttribute('aria-pressed', String(active));
      });
      photoEl('photoCount').textContent = `当前筛选 ${visiblePhotoGroups.length} 组`;
      renderPhotoPreview();
    }

    function renderPhotoPreview() {
      photoEl('photoGroupList').querySelectorAll('.photoGroupName').forEach(name => {
        name.setAttribute('aria-current', String(name.dataset.groupId === selectedPhoto?.id));
      });
      photoEl('photoName').textContent = selectedPhoto?.name || '';
      photoEl('photoMeta').textContent = selectedPhoto
        ? [selectedPhoto.product, selectedPhoto.country, selectedPhoto.source, selectedPhoto.status].filter(Boolean).join(' · ')
        : '没有符合条件的图文。';
      const issues = photoEl('photoIssues');
      issues.replaceChildren(...(selectedPhoto?.issues || []).map(issue => {
        const row = document.createElement('li');
        row.textContent = issue;
        return row;
      }));
      issues.hidden = !issues.childElementCount;
      setPhotoImageDeleteStatus('');
      photoEl('photoGrid').replaceChildren(...[...(selectedPhoto?.photos || [])]
        .sort((a,b) => a.number - b.number).map(photo => {
          const tile = document.createElement('div'), link = document.createElement('a');
          const image = document.createElement('img'), label = document.createElement('span');
          const actions = document.createElement('div'), remove = document.createElement('button');
          tile.className = 'photoTile';
          link.href = `/api/photo?path=${encodeURIComponent(photo.path)}&revision=${encodeURIComponent(photo.revision || '')}`;
          link.target = '_blank';
          link.rel = 'noopener';
          image.src = link.href;
          image.loading = 'lazy';
          image.alt = `第 ${photo.number} 张图`;
          label.textContent = photo.number === 1 ? '第 1 张图 · 首图 · 查看原图' : `${image.alt} · 查看原图`;
          link.append(image, label);
          actions.className = 'photoTileActions';
          remove.type = 'button';
          remove.className = 'danger';
          remove.textContent = '删除';
          remove.dataset.photoRevision = photo.revision || '';
          remove.setAttribute('aria-label', `删除${image.alt}`);
          remove.addEventListener('click', () => deletePhotoImage(photo));
          actions.append(remove);
          tile.append(link, actions);
          return tile;
        }));
      renderPhotoDraft();
      renderPhotoSelection();
    }

    function photoDraftFor(group) {
      return photoDrafts.get(group.id) || [group.title || '', group.body || '', (group.hashtags || []).join(' ')];
    }

    function renderPhotoDraft() {
      const values = selectedPhoto ? photoDraftFor(selectedPhoto) : [];
      photoEl('photoCopy').disabled = !selectedPhoto;
      photoFields.forEach((id,i) => { photoEl(id).value = values[i] || ''; });
      photoEl('photoFeedback').textContent = '';
    }

    async function copyPhotoText(value, field) {
      const feedback = photoEl('photoFeedback');
      if (!value.trim()) { feedback.textContent = '没有可复制的文案。'; return; }
      try {
        await navigator.clipboard.writeText(value);
        feedback.textContent = '已复制。';
      } catch {
        if (field) { field.focus(); field.select(); }
        feedback.textContent = field ? '已选中文案，请手动复制。' : '无法自动复制，请分别复制标题、正文和标签。';
      }
    }

    async function loadPhotoAccounts() {
      const refresh = photoEl('refreshPhotoAccounts'), status = photoEl('photoAccountStatus');
      refresh.disabled = true;
      status.textContent = '正在读取窗口与商品映射…';
      const [profiles, mappings] = await Promise.allSettled([photoJson('/api/bitbrowser/profiles'), photoJson('/api/product-ids')]);
      photoProfiles = profiles.status === 'fulfilled' ? profiles.value.profiles || [] : [];
      photoMappings = mappings.status === 'fulfilled' ? mappings.value.rows || [] : null;
      const profileMessage = profiles.status === 'fulfilled' ? `已读取 ${photoProfiles.length} 个窗口` : `窗口读取失败：${profiles.reason.message}`;
      status.textContent = photoMappings ? profileMessage : `${profileMessage} · 商品映射读取失败：${mappings.reason.message}`;
      refresh.disabled = false;
      renderPhotoProfiles();
    }

    function renderPhotoSelection() {
      const groups = checkedPhotoGroups();
      photoEl('photoGroupList').querySelectorAll('input[type="checkbox"]').forEach(check => {
        check.checked = checkedPhotoIds.has(check.dataset.groupId);
      });
      photoEl('selectAllPhotos').disabled = !!photoMutation || !visiblePhotoGroups.length || groups.length === visiblePhotoGroups.length;
      photoEl('clearPhotoSelection').disabled = !groups.length;
      const protectedCount = groups.filter(group => protectedPhotoStatuses.has(group.queue_status)).length;
      photoEl('deleteSelectedPhotos').disabled = !!photoMutation || !groups.length || !!protectedCount;
      photoEl('photoSelectionCount').textContent = groups.length
        ? `已勾选 ${groups.length} 组。按勾选顺序入队，可在队列中选择执行顺序。` : '勾选图文后可加入队列或批量删除。';
      if (photoMutation === 'delete') setPhotoDeleteStatus('正在移至图文回收站…');
      else setPhotoDeleteStatus(protectedCount ? `有 ${protectedCount} 组正在排队、发布或待核对，不能删除。` : '', !!protectedCount);
      renderPhotoImageDeleteControls();
      renderPhotoProfiles();
    }

    function renderPhotoImageDeleteControls() {
      const reason = {
        pending: '这组图文已入队等待执行，暂不能删除图片。',
        running: '这组图文正在发布，暂不能删除图片。',
        needs_review: '这组图文待核对发布结果，暂不能删除图片。',
      }[selectedPhoto?.queue_status];
      const hint = photoEl('photoImageDeleteHint');
      hint.textContent = reason || (selectedPhoto?.photos === null ? '图片预览暂未刷新，请重新扫描资料库。'
        : selectedPhoto && !selectedPhoto.photos.length ? '这组图文没有图片，可保留文案或整组删除，不能加入队列。' : '');
      hint.hidden = !hint.textContent;
      photoEl('photoGrid').querySelectorAll('[data-photo-revision]').forEach(button => {
        button.disabled = !!photoMutation || !!reason || !button.dataset.photoRevision;
        button.title = reason || (!button.dataset.photoRevision ? '请先扫描资料库，获取图片的最新版本。' : '');
      });
    }

    function photoBatchCountry(groups) {
      const country = groups[0]?.country;
      return country && groups.every(group => group.country === country) ? country : '';
    }

    function renderPhotoProfiles() {
      const select = photoEl('photoProfile'), previous = select.value;
      const groups = checkedPhotoGroups();
      const country = groups.length ? photoBatchCountry(groups) : selectedPhoto?.country;
      const matching = country ? photoProfiles.filter(profile => profile.country === country) : [];
      const placeholder = !selectedPhoto ? '请先选择图文'
        : groups.length > 1 && !country ? '所选图文国家不一致或缺失'
        : !country ? '图文缺少国家' : !matching.length ? '没有可选的同国家窗口' : '选择一个 TikTok 账号窗口';
      select.replaceChildren(new Option(placeholder, ''), ...matching.map(profile =>
        new Option([profile.seq ? `#${profile.seq}` : '', profile.name || profile.id].filter(Boolean).join(' '), profile.id)));
      if (matching.some(profile => profile.id === previous)) select.value = previous;
      select.disabled = !matching.length;
      renderPhotoMapping();
      renderPhotoQueue();
    }

    function renderPhotoMapping() {
      const output = photoEl('photoMapping');
      if (!photoEl('photoAttachProduct').checked) { output.textContent = '不挂商品链接。'; return; }
      const profile = photoProfiles.find(item => item.id === photoEl('photoProfile').value);
      const groups = checkedPhotoGroups(), group = groups[0] || selectedPhoto;
      if (!group || !profile) { output.textContent = '请选择图文和窗口以查看商品映射。'; return; }
      if (!photoMappings) { output.textContent = '商品映射未读取。'; return; }
      if (groups.length > 1) { output.textContent = '入队时会逐组校验商品 ID 和简称。'; return; }
      const rows = photoMappings.filter(row => row.product_code === group.product_code && row.country === group.country);
      const storeRows = rows.filter(row => row.store_name === profile.store_name && row.product_id);
      const mapped = storeRows.find(row => profile.account_type && row.account_type === profile.account_type)
        || storeRows.find(row => row.account_type === '*')
        || rows.find(row => row.profile_id === profile.id && row.product_id);
      const alias = mapped?.product_short_name || rows.find(row => row.product_short_name)?.product_short_name;
      output.textContent = mapped ? `商品 ID：${mapped.product_id} · 简称：${alias || '未配置'}` : '该产品、国家和窗口没有商品映射。';
    }

    function setPhotoQueueStatus(message, showLink = false, error = false) {
      const status = photoEl('photoQueueStatus');
      status.textContent = message;
      status.dataset.error = error;
      photoEl('photoQueueLink').hidden = !showLink;
    }

    function renderPhotoQueue() {
      const groups = checkedPhotoGroups();
      const status = (groups[0] || selectedPhoto)?.queue_status;
      const messages = {
        pending: '已加入队列，等待执行。',
        running: '这组图文正在发布。',
        published: '这组图文已发布。',
        needs_review: '这组图文待核对，请先确认发布结果。',
        failed: '上次发布失败。可修改文案、勾选并重新入队，或前往队列重试原任务。',
      };
      const blocked = groups.filter(group => group.queue_status === 'published' || protectedPhotoStatuses.has(group.queue_status)).length;
      const empty = groups.filter(group => !group.photos?.length).length;
      const wrongCountry = groups.length > 1 && !photoBatchCountry(groups);
      photoEl('enqueuePhoto').disabled = !!photoMutation || !groups.length || !photoEl('photoProfile').value || !!blocked || !!empty || wrongCountry;
      if (photoMutation === 'enqueue') setPhotoQueueStatus('正在加入队列…');
      else if (blocked) setPhotoQueueStatus(`有 ${blocked} 组已入队、已发布或待核对，请取消这些勾选后再入队。`, true, true);
      else if (empty) setPhotoQueueStatus(`有 ${empty} 组没有可用图片，请取消这些勾选后再入队。`, false, true);
      else if (wrongCountry) setPhotoQueueStatus('所选图文国家不一致或缺失，请按国家分别入队。', false, true);
      else if (groups.length <= 1 && messages[status]) setPhotoQueueStatus(messages[status], true);
      else setPhotoQueueStatus(groups.length ? '' : '请先勾选要加入队列的图文。');
    }

    function photoSelectionPreview(groups) {
      const names = groups.slice(0, 8).map((group, index) => `${index + 1}. ${group.name || group.product}`).join('\n');
      return groups.length > 8 ? `${names}\n…另有 ${groups.length - 8} 组` : names;
    }

    async function enqueueSelectedPhotos() {
      const groups = checkedPhotoGroups();
      const profile = photoProfiles.find(item => item.id === photoEl('photoProfile').value);
      if (photoEl('enqueuePhoto').disabled || !groups.length || !profile) return;
      const tasks = groups.map(group => {
        const values = group.id === selectedPhoto?.id ? photoFields.map(id => photoEl(id).value) : photoDraftFor(group);
        const [title, body, hashtags] = values.map(value => value.trim());
        return {group_id:group.id, title, body, hashtags};
      });
      const incomplete = tasks.findIndex(task => !task.title || !task.body);
      if (incomplete >= 0) { setPhotoQueueStatus(`请填写「${groups[incomplete].name || groups[incomplete].product}」的标题和正文。`, false, true); return; }
      const attachProduct = photoEl('photoAttachProduct').checked;
      const aiGenerated = photoEl('photoAiGenerated').checked;
      if (!window.confirm(`确认按勾选顺序将 ${groups.length} 组图文加入发布队列？\n\n${photoSelectionPreview(groups)}\n\n账号：${profile.name || profile.id}\n商品链接：${attachProduct ? '挂载' : '不挂载'}\n\n加入后处于待执行状态，不会立即发布。`)) return;
      photoMutation = 'enqueue';
      renderPhotoSelection();
      let error = '';
      try {
        const result = await photoJson('/api/queue/enqueue', {
          method:'POST',
          headers:{'Content-Type':'application/json'},
          body:JSON.stringify({content_type:'photo', profile_id:profile.id,
            attach_product:attachProduct, ai_generated:aiGenerated, tasks}),
        });
        if (!result.ok) throw new Error('服务未确认入队，请查看发布队列。');
        const ids = new Set(tasks.map(task => task.group_id));
        photoGroups.forEach(group => {
          if (ids.has(group.id)) Object.assign(group, {queue_status:'pending', status:'待执行'});
        });
        for (const id of ids) checkedPhotoIds.delete(id);
        window.loadAppHeader?.().catch(() => {});
      } catch (err) {
        error = err.message;
      } finally {
        photoMutation = '';
        if (error) renderPhotoSelection();
        else filterPhotos();
        setPhotoQueueStatus(error ? `加入队列失败：${error}` : `已将 ${tasks.length} 组图文加入队列，等待执行。`, !error, !!error);
      }
    }

    function setPhotoDeleteStatus(message, error = false) {
      const output = photoEl('photoDeleteStatus');
      output.textContent = message;
      output.dataset.error = error;
    }

    function setPhotoImageDeleteStatus(message, error = false) {
      const output = photoEl('photoImageDeleteStatus');
      output.textContent = message;
      output.dataset.error = error;
      output.hidden = !message;
    }

    async function deletePhotoImage(photo) {
      const group = selectedPhoto;
      if (!group || photoMutation || !photo.revision || protectedPhotoStatuses.has(group.queue_status)) return;
      const label = `「${group.name || group.product}」第 ${photo.number} 张图`;
      if (!window.confirm(`确认删除${label}？\n\n图片将移至「图文回收站」，同组剩余图片按原顺序自动补号。删除最后一张时会保留原文案（如有），但该组不能加入队列。`)) return;
      photoMutation = 'delete-image';
      renderPhotoSelection();
      setPhotoImageDeleteStatus(`正在删除${label}…`);
      let message = '', error = false;
      try {
        const result = await photoJson('/api/photos/image/delete', {
          method:'POST',
          headers:{'Content-Type':'application/json'},
          body:JSON.stringify({photo_path:photo.path, revision:photo.revision}),
        });
        if (!result.ok) throw new Error('服务未确认删除，请重新扫描资料库。');
        message = `${label}已移至：${result.trash_path}。`;
        if (!(await loadPhotos())) {
          const staleGroup = photoGroups.find(item => item.id === group.id);
          if (staleGroup) staleGroup.photos = null;
          filterPhotos();
          message += '预览暂未刷新，请重新扫描资料库。';
        }
      } catch (err) {
        error = true;
        message = `删除失败：${err.message}`;
      } finally {
        photoMutation = '';
        renderPhotoSelection();
        setPhotoImageDeleteStatus(message, error);
      }
    }

    async function deleteCheckedPhotos() {
      const groups = checkedPhotoGroups();
      if (photoEl('deleteSelectedPhotos').disabled || !groups.length) return;
      if (!window.confirm(`确认批量删除 ${groups.length} 组图文？\n\n${photoSelectionPreview(groups)}\n\n整组图片及关联文案将移至「图文回收站」，历史发布记录保留。`)) return;
      photoMutation = 'delete';
      renderPhotoSelection();
      let count = 0, trashPath = '', error = '';
      try {
        const result = await photoJson('/api/photos/delete', {
          method:'POST',
          headers:{'Content-Type':'application/json'},
          body:JSON.stringify({group_ids:groups.map(group => group.id)}),
        });
        if (!result.ok) throw new Error('服务未确认删除，请重新扫描资料库。');
        const deleted = new Set(result.deleted_group_ids);
        count = deleted.size;
        trashPath = result.trash_path || '图文回收站';
        photoGroups = photoGroups.filter(group => !deleted.has(group.id));
        for (const id of deleted) { checkedPhotoIds.delete(id); photoDrafts.delete(id); }
        filterPhotos();
        await loadPhotos();
      } catch (err) {
        error = err.message;
      } finally {
        photoMutation = '';
        renderPhotoSelection();
        setPhotoDeleteStatus(error ? `批量删除失败：${error}` : `已将 ${count} 组图文移至：${trashPath}。`, !!error);
      }
    }

    Object.keys(photoFilters).forEach(id => photoEl(id).addEventListener('change', filterPhotos));
    document.querySelectorAll('[data-photo-status]').forEach(button => button.addEventListener('click', () => {
      photoStatusFilter = button.dataset.photoStatus;
      filterPhotos();
    }));
    photoEl('selectAllPhotos').addEventListener('click', () => {
      visiblePhotoGroups.forEach(group => checkedPhotoIds.add(group.id));
      renderPhotoSelection();
    });
    photoEl('clearPhotoSelection').addEventListener('click', () => { checkedPhotoIds.clear(); renderPhotoSelection(); });
    photoEl('deleteSelectedPhotos').addEventListener('click', deleteCheckedPhotos);
    photoFields.forEach(id => photoEl(id).addEventListener('input', () => {
      if (selectedPhoto) photoDrafts.set(selectedPhoto.id, photoFields.map(field => photoEl(field).value));
    }));
    document.querySelectorAll('[data-copy]').forEach(button => button.addEventListener('click', () => {
      const field = photoEl(button.dataset.copy);
      copyPhotoText(field.value, field);
    }));
    photoEl('copyPhotoCaption').addEventListener('click', () => copyPhotoText(photoFields.map(id => photoEl(id).value.trim()).filter(Boolean).join('\n\n')));
    photoEl('resetPhotoCaption').addEventListener('click', () => {
      if (selectedPhoto) photoDrafts.delete(selectedPhoto.id);
      renderPhotoDraft();
    });
    photoEl('photoProfile').addEventListener('change', () => { renderPhotoMapping(); renderPhotoQueue(); });
    photoEl('photoAttachProduct').addEventListener('change', renderPhotoMapping);
    photoEl('refreshPhotoAccounts').addEventListener('click', loadPhotoAccounts);
    photoEl('enqueuePhoto').addEventListener('click', enqueueSelectedPhotos);
    loadPhotos();
    loadPhotoAccounts();
  </script>
</body>
</html>"""
