// Personal processing state; opening this panel never starts a scan or a model call.
let stewardEpoch = 0, stewardTimer = null;
let stewardSummary = {at:0, epoch:0, controller:null};
let stewardView = {data: null, offset: 0, busy: false, error: '', notice: '', controller: null, draft: null};
function resetSteward() {
  partsAudit?.controller?.abort();
  partsAudit = null;
  stewardSummary.controller?.abort();
  stewardSummary = {at:0, epoch:stewardSummary.epoch + 1, controller:null};
  const summary = $('#stewardSummary'); if (summary) {summary.hidden = true; summary.innerHTML = '';}
  ++stewardEpoch; clearTimeout(stewardTimer); stewardView.controller?.abort();
  stewardView = {data: null, offset: 0, busy: false, error: '', notice: '', controller: null, draft: null};
  $('#stewardBody').innerHTML = ''; $('#stewardSheet').hidden = true;
}
async function openSteward() {
  resetSteward(); $('#stewardSheet').hidden = false;
  await loadSteward();
}
function stewardCurrent(epoch, owner, privacy) {
  return epoch === stewardEpoch && owner === storageOwner && privacy === privateViewEpoch && !$('#stewardSheet').hidden;
}
async function stewardRequest(path, body) {
  if (stewardView.busy || $('#stewardSheet').hidden) return;
  const epoch = stewardEpoch, owner = storageOwner, privacy = privateViewEpoch;
  const controller = new AbortController(); stewardView.controller = controller;
  clearTimeout(stewardTimer); stewardView.busy = true; stewardView.error = ''; renderSteward();
  try {
    const response = await fetch(path, {signal: controller.signal, ...(body === undefined ? {} : {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)})});
    const data = await response.json();
    if (!stewardCurrent(epoch, owner, privacy)) return;
    if (data.storage_owner !== owner || response.status === 403 || response.status === 401) {
      resetSteward(); toast(data.error || '账号或隐私状态已变化，请重新打开。'); return;
    }
    if (!response.ok) throw Error(data.error || '媒体管家暂时不可用');
    if (body === undefined) stewardView.data = data;
    else if (path.endsWith('/policy')) {
      stewardView.data.policy = data.policy; stewardView.draft = null; stewardView.notice = '处理规则已保存。';
    } else stewardView.notice = path.endsWith('/action') && body.action === 'keep_layout' ? '已记住：保留这条媒体的现有归档。' : '任务已安排，处理结果会自动刷新。';
  } catch (error) {
    if (stewardCurrent(epoch, owner, privacy) && error.name !== 'AbortError') {
      stewardView.error = error.message; stewardView.data = null;
    }
  } finally {
    if (stewardCurrent(epoch, owner, privacy)) {
      stewardView.busy = false; stewardView.controller = null; renderSteward();
      if (body !== undefined || stewardView.data?.busy || stewardView.data?.policy.automatic) {
        stewardTimer = setTimeout(loadSteward, stewardView.data?.busy || body !== undefined ? 3000 : 10000);
      }
    }
  }
}
async function loadSteward(offset = stewardView.offset) {
  if (stewardView.busy) return;
  stewardView.offset = Math.max(0, Number(offset) || 0);
  await stewardRequest('/api/steward?offset=' + stewardView.offset);
}
async function scanSteward(apply = false) {
  await stewardRequest('/api/steward/scan', {apply});
}
async function careAction(job, action) {
  const item = stewardView.data?.care?.items.find(item => item.job_id === job);
  if (!item) return;
  await stewardRequest('/api/steward/care/action', {job_id:job, action, revision:item.revision});
}
async function undoCare(operation) {
  await stewardRequest('/api/steward/care/undo', {operation_id:operation});
}
async function recoverUnregistered() {
  if (stewardView.busy || !stewardView.data?.can_recover_files) return;
  resetSteward(); await openTrash(); await scanTrash();
}
async function refreshStewardSummary() {
  const s = stewardSummary;
  if (!storageOwner || storageOwner === 'unidentified' || state.login_required || document.hidden || s.controller || Date.now() - s.at < 60000) return;
  const owner = storageOwner, privacy = privateViewEpoch, controller = s.controller = new AbortController();
  try {
    const response = await fetch('/api/steward', {signal:controller.signal}), data = await response.json();
    if (stewardSummary !== s || storageOwner !== owner || privateViewEpoch !== privacy) return;
    const box = $('#stewardSummary');
    if (!response.ok || data.storage_owner !== owner) {if (box) {box.hidden=true;box.innerHTML='';}return;}
    s.at = Date.now();
    const care = data.care, latest = care?.receipts?.[0];
    const pending = (Number(data.counts?.needs_work)||0) + (Number(data.counts?.blocked)||0);
    if (!box) return;
    box.hidden = false;
    const status = care?.total ? `${Number(care.total)} 项待处理` : pending ? `${pending} 项待补全`
      : care?.checked ? `已检查 ${Number(care.checked)} 条` : '正在检查…';
    box.innerHTML = `<button class="link" onclick="openSteward()">媒体管家<small>${status}</small></button>${latest ? `<span class="hint">最近：${esc(latest.outcome)}</span>` : ''}`;
  } catch (_) { if (stewardSummary === s) s.at = Date.now() - 45000; }
  finally { if (stewardSummary === s) s.controller = null; }
}
async function saveStewardPolicy() {
  await stewardRequest('/api/steward/policy', {
    profile: $('#stewardProfile').value,
    automatic: $('#stewardAutomatic').checked,
    ai_planning: $('#stewardAI').checked,
  });
}
function editStewardPolicy() {
  stewardView.draft = {profile: $('#stewardProfile').value,
    automatic: $('#stewardAutomatic').checked, ai_planning: $('#stewardAI').checked};
}
function renderSteward() {
  const v = stewardView, d = v.data;
  const settings = v.draft || d?.policy;
  const labels = {unchecked:'未盘点',ready:'已达标',needs_work:'待补全',waiting:'处理中',blocked:'需要处理',shared:'共享媒体'};
  const kinds = {steward_index:'整理已有字幕',transcribe:'补全转写',summarize:'补全总结',chapters:'补全章节'};
  const actionStates = {pending:'待安排',waiting:'处理中',backoff:'等待复查',blocked:'需要处理'};
  $('#stewardBody').innerHTML = `<div class="steward-heading"><h2 id="stewardTitle">媒体管家</h2><button type="button" class="link" onclick="resetSteward()">关闭</button></div>
    <p class="hint">后台会自动检查文件归档与下载状态。下面列出具体问题、可执行的整理方案和处理结果，只展示当前账号与隐私视图中的内容。</p>
    ${d?.care ? `<section class="steward-care"><h3>文件与下载 · ${Number(d.care.total)} 项待处理</h3><p class="hint">已检查 ${Number(d.care.checked)} 条媒体。归档会同时更新字幕、封面和记录，并保留撤销入口。</p>
      ${(d.care.items || []).map(item => `<article class="steward-item"><strong>${esc(item.title || '未命名媒体')}</strong>
        ${item.stale ? '<p class="hint">内容刚刚更新，正在复查最新文件与处理方案…</p>' : ''}
        ${item.issues.map(issue => `<p>${esc(issue)}</p>`).join('')}
        ${item.actions.map(action => `<div><p>${esc(action.detail)}</p>${action.moves ? `<details><summary>查看 ${action.moves.length} 个文件的改动</summary>${action.moves.map(move => `<p class="hint">${esc(move.from)} → ${esc(move.to)}</p>`).join('')}</details>` : ''}
          <button class="btn plain" onclick="careAction(${Number(item.job_id)},'${esc(action.id)}')"${v.busy ? ' disabled' : ''}>${esc(action.label)}</button>
          ${action.id === 'organize_files' ? `<button class="link" onclick="careAction(${Number(item.job_id)},'keep_layout')"${v.busy ? ' disabled' : ''}>保留现有归档</button>` : ''}</div>`).join('')}</article>`).join('') || '<p>已检查范围内没有待处理的文件或下载问题。</p>'}
      ${d.care.total > d.care.items.length ? '<p class="hint">处理当前事项后继续显示其余问题。</p>' : ''}
      ${d.can_recover_files ? '<button class="link" onclick="recoverUnregistered()">查找未登记文件</button><button class="link" onclick="resetSteward();openTrash()">查看找回的文件</button>' : ''}
      <h3>处理回执</h3>${(d.care.receipts || []).map(item => `<p>${esc(item.title || '媒体')} · ${esc(item.outcome)}${item.state === 'queued' || item.state === 'running' ? '（后台处理中）' : ''}</p>`).join('') || '<p class="hint">执行整理后，这里会记录实际处理结果。</p>'}
      ${(d.care.operations || []).map(op => `<p>${esc(op.title)} · ${op.state === 'undone' ? '已撤销' : op.state === 'done' ? '归档完成' : '归档中断或正在处理'} ${op.error ? esc(op.error) : ''} ${op.state !== 'undone' ? `<button class="link" onclick="undoCare(${Number(op.id)})"${v.busy ? ' disabled' : ''}>撤销归档</button>` : ''}</p>`).join('')}
      </section>` : ''}
    <section class="steward-care" id="partsAudit" aria-label="B 站分 P 检查">${partsAuditHtml()}</section>
    <h3>字幕与内容补全</h3>
    ${d?.quality ? `<p class="hint">时间轴质检已检查 ${Number(d.quality.checked)} 条媒体；${Number(d.quality.invalid_anchors)} 个失效跳转已保留文字并关闭跳转${d.quality.merged_duplicates ? `，${Number(d.quality.merged_duplicates)} 处重复章节已合并展示` : ''}${d.quality.unverified ? `，${Number(d.quality.unverified)} 条尚无可信时长` : ''}。</p>` : ''}
    <div class="steward-controls"><button type="button" class="btn plain" onclick="scanSteward(false)"${v.busy ? ' disabled' : ''}>盘点当前范围</button>
    <button type="button" class="btn" onclick="scanSteward(true)"${v.busy ? ' disabled' : ''}>补全当前范围</button>
    <button type="button" class="link" onclick="loadSteward()"${v.busy ? ' disabled' : ''}>刷新</button></div>
    <p role="status" aria-live="polite">${v.busy ? '正在读取…' : d?.busy ? '正在盘点或安排补全，完成后会自动刷新。' : esc(v.notice)}</p>
    ${v.error ? `<p class="steward-error" role="alert">${esc(v.error)}</p>` : ''}
    ${d ? `<div class="steward-counts">${Object.entries(d.counts || {}).map(([key,count]) => `<span>${esc(labels[key] || key)} ${Number(count) || 0}</span>`).join('') || '<span>当前范围没有媒体</span>'}</div>
    <form class="steward-policy" onsubmit="event.preventDefault();saveStewardPolicy()">
      <label>处理档位<select id="stewardProfile" onchange="editStewardPolicy()">${[['essential','基础：核对文件、整理已有字幕'],['standard','标准：补全需要内容分析的媒体'],['deep','深入：分析全部非音乐媒体']].map(([value,label]) => `<option value="${value}"${settings.profile === value ? ' selected' : ''}>${label}</option>`).join('')}</select></label>
      <label><input type="checkbox" id="stewardAutomatic" onchange="editStewardPolicy()"${settings.automatic ? ' checked' : ''}>按视频类型自主整理、恢复下载并补全内容</label>
      <label><input type="checkbox" id="stewardAI" onchange="editStewardPolicy()"${settings.ai_planning ? ' checked' : ''}>按需用 AI 安排补全顺序</label>
      <p class="hint">自主处理包含隐藏媒体；展示仍遵守隐私视图。归档先审查文件、引用和目标冲突，完成后可撤销；取消的下载不恢复。暂停后停止安排新任务。AI 排程每小时最多一次、每天最多 12 次。</p>
      <button type="submit" class="btn plain"${v.busy ? ' disabled' : ''}>保存处理规则</button>
    </form>
    <div>${(d.items || []).map(item => `<article class="steward-item"><div class="steward-heading"><strong>${esc(item.title || '未命名媒体')}</strong><span>${esc(labels[item.state] || item.state)}</span></div>
      ${item.checked ? `<p class="hint">上次盘点 ${esc(new Date(item.checked * 1000).toLocaleString())} · 已读取文件 ${Number(item.observation.files) || 0} · 有字幕 ${Number(item.observation.subtitles) || 0} · 有章节 ${Number(item.observation.chapters) || 0} · ${item.observation.parts?.length > 1 ? '主文件' : ''}${item.observation.summary ? '已有总结' : '尚无总结'}</p>` : '<p class="hint">尚未盘点，可安排当前范围盘点。</p>'}
      ${item.observation.workflow ? `<p>${esc(item.observation.workflow.type)} · ${esc(item.observation.workflow.reason)}</p><p class="hint">方案：${item.observation.workflow.steps.map(esc).join(' → ')} · 审查：${item.observation.review?.approved ? '通过' : '等待处理'}</p>` : ''}
      ${(item.observation.issues || []).map(text => `<p class="steward-error">${esc(text)}</p>`).join('')}
      ${(item.actions || []).length ? `<ul>${item.actions.map(action => `<li>${esc(kinds[action.kind] || action.kind)} · ${esc(actionStates[action.state] || action.state)}：${esc(action.reason)}</li>`).join('')}</ul>` : ''}</article>`).join('')}</div>
      <div class="steward-controls"><button type="button" class="btn plain" onclick="loadSteward(${Math.max(0,v.offset - 25)})"${v.offset === 0 || v.busy ? ' disabled' : ''}>上一页</button><span>第 ${Math.floor(v.offset / 25) + 1} 页</span><button type="button" class="btn plain" onclick="loadSteward(${v.offset + 25})"${!d.more || v.busy ? ' disabled' : ''}>下一页</button></div>` : ''}`;
}

// This view survives the steward's own refreshes but never survives a scope change.
let partsAudit = null;
const PARTS_BATCH = 8;
function partsAuditHtml() {
  const s = partsAudit;
  const heading = '<h3>B 站分 P 检查</h3>';
  if (!s) return heading + '<button class="link" onclick="startPartsAudit()">查看本地视频</button>';
  const disabled = s.controller ? ' disabled' : '';
  const items = s.items.slice(s.offset, s.offset + PARTS_BATCH);
  const rows = items.map(item => {
    const id = Number(item.id), result = s.results.get(id);
    const label = result?.status === 'checked' ?
      `原站 ${result.total} P · 已入库 ${result.present} · 下载中或等待 ${result.pending} · 缺 ${result.missing.length} P`
      : result?.message || '本地记录 ' + item.local + ' P';
    const missing = result?.missing || [];
    return `<article class="steward-item"><strong>${esc(item.title)}</strong> <small>${esc(item.video)}</small>
      <p>${esc(label)}</p>
      ${result?.offline?.length ? `<p class="steward-error">已登记但文件不可读：${result.offline.map(n=>'P'+Number(n)).join('、')}。请先检查存储或文件归档，这些分 P 未列入补下载。</p>` : ''}
      <button class="link" onclick="inspectParts(${id})"${disabled}>${result ? '重新检查' : '检查分 P'}</button>
      ${missing.length ? `<details data-parts="${id}" ${s.expanded === id ? 'open' : ''}>
        <summary>选择缺集（${missing.length}）</summary>
        <div class="parts-checklist">${missing.map(part => `<label><input type="checkbox" value="${Number(part.page)}" onchange="selectMissingPart(${id},this)" ${result.selected.has(part.page) ? 'checked' : ''}${disabled}>P${Number(part.page)} · ${esc(part.name || '未命名')}</label>`).join('')}</div>
        <button class="link" onclick="selectMissingBatch(${id})"${disabled}>${missing.length<=50 ? '全选缺集' : '选中前 50 个缺集'}</button>
        <button class="btn plain" data-queue-parts onclick="queueMissingParts(${id})"${disabled || !result.selected.size ? ' disabled' : ''}>补下载所选（${result.selected.size}）</button>
      </details>` : ''}
    </article>`;
  }).join('');
  return heading + `<p class="hint">只检查当前账号的公开片库。检查时读取原站目录，确认后才会加入下载队列。</p>
    <div class="steward-controls">
      <button class="link" onclick="startPartsAudit()"${disabled}>刷新列表</button>
      ${items.length ? `<button class="btn plain" onclick="inspectParts()"${disabled}>检查本页 ${items.length} 条</button>` : ''}
      ${s.controller && !s.submitting ? '<button class="link" onclick="stopPartsAudit()">停止检查</button>' : ''}
    </div>
    <p role="status">${esc(s.message)}</p>${rows}
    ${s.items.length > PARTS_BATCH ? `<div class="steward-controls">
      <button class="link" onclick="pagePartsAudit(-1)"${s.offset === 0 || disabled ? ' disabled' : ''}>上一页</button>
      <span>${s.offset+1}–${s.offset+items.length} / ${s.items.length}</span>
      <button class="link" onclick="pagePartsAudit(1)"${s.offset+items.length >= s.items.length || disabled ? ' disabled' : ''}>下一页</button>
    </div>` : ''}`;
}
function showPartsAudit(s) {
  if (s !== partsAudit || !stewardCurrent(s.epoch,s.owner,s.privacy)) return;
  const box = $('#partsAudit');
  if (box) box.innerHTML = partsAuditHtml();
}
function pagePartsAudit(direction) {
  const s = partsAudit;
  if (!s || s.controller) return;
  s.offset += direction * PARTS_BATCH;
  s.expanded = null;
  s.message = '';
  showPartsAudit(s);
  $('#partsAudit').scrollIntoView({block:'start'});
}
function stopPartsAudit() {
  const s = partsAudit;
  if (!s || s.submitting) return;
  s.controller?.abort();
}
async function openVideoParts(id) {
  const owner = storageOwner, privacy = privateViewEpoch;
  await openSteward();
  if (owner !== storageOwner || privacy !== privateViewEpoch || $('#stewardSheet').hidden) return;
  await startPartsAudit(id);
}
async function startPartsAudit(target = null) {
  if (partsAudit?.controller) return;
  const s = partsAudit = {epoch:stewardEpoch, owner:storageOwner, privacy:privateViewEpoch, offset:0,
    items:[], results:new Map(), message:'正在读取本地片库…'};
  await partsRequest(s, async send => {
    const data = await send('/api/steward/parts' + (target ? '?job_id='+target : ''));
    s.items = data.items;
    s.message = s.items.length ? `共 ${s.items.length} 条 B 站投稿，可单独检查或逐页检查。` : '片库里没有可检查的 B 站投稿。';
  });
  if (s === partsAudit && stewardCurrent(s.epoch,s.owner,s.privacy)) {
    $('#partsAudit').scrollIntoView({block:'start'});
    if (target && s.items.some(item => item.id === target)) await inspectParts(target);
  }
}
async function partsRequest(s, run) {
  if (s.controller || !stewardCurrent(s.epoch,s.owner,s.privacy)) return;
  const controller = s.controller = new AbortController();
  showPartsAudit(s);
  async function send(path, body) {
    if (controller.signal.aborted || !stewardCurrent(s.epoch,s.owner,s.privacy)) throw Error('已停止检查');
    const response = await fetch(path,{signal:controller.signal,...(body ? {
      method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)} : {})});
    const data = await response.json();
    if (s !== partsAudit || !stewardCurrent(s.epoch,s.owner,s.privacy) || controller.signal.aborted) throw Error('已停止检查');
    if (data.storage_owner !== s.owner || [403,404].includes(response.status)) {
      resetSteward(); toast('账号或片库权限已变化，请重新打开。'); throw Error('已停止检查');
    }
    if (!response.ok) throw Error(data.error || '检查失败，请重试');
    return data;
  }
  try { await run(send); }
  catch (error) { s.message = controller.signal.aborted ? '已停止检查' : error.message; }
  finally { s.controller = null; s.submitting = false; showPartsAudit(s); }
}
async function inspectParts(id) {
  const s = partsAudit;
  if (!s) return;
  const items = id ? s.items.filter(item=>item.id===id) : s.items.slice(s.offset,s.offset+PARTS_BATCH);
  await partsRequest(s, async send => {
    let gaps = 0, unknown = 0;
    for (const [index,item] of items.entries()) {
      s.message = `正在检查 ${index+1}/${items.length} · ${item.title}`;
      s.results.delete(item.id); showPartsAudit(s);
      const result = await send('/api/steward/parts/'+item.id,{action:'inspect'});
      result.selected = new Set();
      s.results.set(item.id,result);
      if (result.status === 'unknown') unknown++;
      if (result.missing?.length) { gaps++; if (id) s.expanded = id; }
    }
    s.message = `已检查 ${items.length} 条 · ${gaps} 条缺集 · ${unknown} 条待确认`;
  });
}
function selectMissingPart(id, input) {
  const s = partsAudit, selected = s.results.get(id).selected;
  if (input.checked && selected.size >= 50) { input.checked = false; toast('每次最多补下载 50 个分 P'); return; }
  if (input.checked) selected.add(Number(input.value)); else selected.delete(Number(input.value));
  s.expanded = id;
  const button = input.closest('details').querySelector('[data-queue-parts]');
  button.disabled = !selected.size;
  button.textContent = `补下载所选（${selected.size}）`;
}
function selectMissingBatch(id) {
  const s = partsAudit, result = s.results.get(id);
  result.selected = new Set(result.missing.slice(0,50).map(item=>item.page));
  s.expanded = id; showPartsAudit(s);
}
async function queueMissingParts(id) {
  const s = partsAudit, result = s?.results.get(id);
  if (!result?.selected.size || s.controller) return;
  const pages = [...result.selected].sort((a,b)=>a-b);
  if (!confirm(`确认补下载 ${pages.length} 个分 P？\n${pages.map(n=>'P'+n).join('、')}`)) return;
  s.submitting = true;
  s.message = '正在复核原站目录并加入下载队列…';
  await partsRequest(s,async send => {
    const reply = await send('/api/steward/parts/'+id,{action:'queue',preview:result.preview,pages});
    s.results.set(id,{message:reply.status==='queued' ? `已加入 ${reply.added} 个，跳过 ${reply.skipped} 个已有任务。` : reply.message});
    s.message = reply.status === 'queued' ? '可在传输中心查看进度。' : '目录待确认，本次未下载。';
  });
}
