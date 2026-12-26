function newTrashView() {
  return {items: [], total: 0, hasMore: false, canScan: false, loading: false, busy: false, error: '',
    selected: new Set(), confirm: [], preview: '', receipt: '', progress: ''};
}
function dismissTrashStep() {
  if (trashView.busy || trashView.loading) return false;
  if (trashView.confirm.length) { cancelDeleteTrash(); return true; }
  if (!trashView.selected.size) return false;
  const first = $('#trashList').querySelector?.('[data-select]:checked');
  trashView.selected.clear();
  for (const input of $('#trashList').querySelectorAll?.('[data-select]') || []) input.checked = false;
  updateTrashSelection();
  first?.focus({preventScroll:true});
  return true;
}
let trashView = newTrashView(), trashEpoch = 0, trashLoadEpoch = 0;
const trashRequests = new Set();
function trashToken() { return {epoch: trashEpoch, owner: storageOwner}; }
function currentTrash(token) { return token.epoch === trashEpoch && token.owner === storageOwner; }
function discardTrashPermission() {
  resetTrash();
  toast('账号或隐私权限已变化，请刷新后重新打开回收站');
  throw new DOMException('回收站权限已变化', 'AbortError');
}
async function trashApi(path = '', body, relevant = () => true) {
  const token = trashToken();
  if (!token.owner || token.owner === 'unidentified' || token.owner.startsWith('signed-out-')) discardTrashPermission();
  const controller = new AbortController(); trashRequests.add(controller);
  const checkRequest = () => {
    if (!currentTrash(token) || !relevant()) throw new DOMException('账号或窗口已切换', 'AbortError');
  };
  try {
    const response = await fetch('/api/trash' + path, {signal: controller.signal,
      ...(body === undefined ? {} : {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)})});
    checkRequest();
    const ownerHeader = response.headers.get('X-Storage-Owner');
    const owner = ownerHeader && decodeURIComponent(ownerHeader);
    if (response.status === 401 || response.status === 403 || owner && owner !== token.owner) discardTrashPermission();
    const data = await response.json();
    checkRequest();
    if ((data.storage_owner ?? owner) !== token.owner) discardTrashPermission();
    if (!response.ok || data.error) throw Error(data.error || '操作失败，请稍后重试');
    return data;
  } finally { trashRequests.delete(controller); }
}
function suspendTrash() {
  ++trashEpoch; ++trashLoadEpoch; trashRequests.forEach(controller => controller.abort()); trashRequests.clear();
  trashView.loading = trashView.busy = false;
  trashView.confirm = []; trashView.selected.clear(); trashView.preview = trashView.receipt = trashView.progress = '';
}
function resetTrash() { suspendTrash(); trashView = newTrashView(); $('#trashSheet').hidden = true; renderTrash(); }
async function openTrash() {
  hide($('#accountSheet')); suspendTrash(); trashView = newTrashView();
  revealLayer($('#trashSheet'));
  const panel = $('#trashSheet').querySelector?.('.trash-sheet');
  if (panel) panel.scrollTop = 0;
  await loadTrash();
}
async function loadTrash() {
  if (trashView.busy) return;
  trashView.confirm = []; trashView.preview = '';
  const token = trashToken(), request = ++trashLoadEpoch; trashView.loading = true; trashView.error = ''; renderTrash();
  try {
    const data = await trashApi('', undefined, () => request === trashLoadEpoch);
    if (!currentTrash(token) || request !== trashLoadEpoch) return;
    trashView.items = data.items || []; trashView.total = Number(data.total) || trashView.items.length;
    trashView.selected = new Set(trashView.items.filter(item => trashView.selected.has(item.id)).map(item => item.id));
    trashView.hasMore = data.has_more === true; trashView.canScan = data.can_scan === true;
  } catch (e) { if (currentTrash(token) && request === trashLoadEpoch && e.name !== 'AbortError') trashView.error = e.message; }
  finally { if (currentTrash(token) && request === trashLoadEpoch) { trashView.loading = false; renderTrash(); } }
}
function trashDate(value) {
  if (!value) return '';
  const date = new Date(typeof value === 'number' ? value * 1000 : value);
  return Number.isFinite(date.getTime()) ? date.toLocaleDateString('zh-CN') : '';
}
function trashExpiry(items) {
  const dates = items.map(item => item.expires_at).filter(Number.isFinite);
  const parts = [];
  if (dates.length) {
    const first = trashDate(Math.min(...dates)), last = trashDate(Math.max(...dates));
    parts.push('预计自动清理：' + first + (first === last ? '' : ' 至 ' + last));
  }
  if (items.some(item => item.orphan && !item.expires_at)) parts.push('历史遗留文件需手动清理');
  return parts.join('。');
}
async function previewTrash(ids) {
  const token = trashToken();
  const items = trashView.items.filter(item => ids.includes(item.id));
  trashView.preview = '正在估算所选文件的空间…'; renderTrash();
  try {
    const data = await trashApi('/preview', {ids}, () => ids === trashView.confirm);
    if (!currentTrash(token) || ids !== trashView.confirm) return;
    const parts = [`已知文件大小 ${bytes(data.file_bytes)}，预计可释放 ${bytes(data.reclaimable_bytes)}`];
    if (data.shared_paths) parts.push(`${data.shared_paths} 处路径仍被其他记录使用，将保留`);
    if (data.hardlinked_files) parts.push(`${data.hardlinked_files} 个文件仍有其他硬链接，占用会保留`);
    if (data.unknown_paths) parts.push(`${data.unknown_paths} 处大小未知，未计入估算`);
    trashView.preview = parts.join('。') + '。' + trashExpiry(items);
  } catch (e) {
    if (!currentTrash(token) || ids !== trashView.confirm || e.name === 'AbortError') return;
    trashView.preview = '空间估算暂不可用。' + e.message;
  }
  $('#trashPreview').textContent = trashView.preview;
}
function askDeleteTrash(id) {
  if (trashView.busy || trashView.loading) return;
  if (id === 'all' && trashView.selected.size) return;
  const items = trashView.items.filter(item => id === 'all' ||
    (id === 'selected' ? trashView.selected.has(item.id) : String(item.id) === String(id)));
  if (!items.length) return;
  trashView.returnTo = id;
  trashView.returnTop = $('#trashSheet').querySelector?.('.trash-sheet')?.scrollTop || 0;
  trashView.confirm = items.map(item => item.id);
  const pending = previewTrash(trashView.confirm);
  $('#trashConfirm').scrollIntoView({block: 'nearest'}); $('#trashCancel').focus();
  return pending;
}
function cancelDeleteTrash() {
  if (trashView.busy) return;
  const id = trashView.returnTo;
  trashView.confirm = []; trashView.preview = ''; renderTrash();
  const panel = $('#trashSheet').querySelector?.('.trash-sheet');
  if (panel) panel.scrollTop = trashView.returnTop || 0;
  const target = id === 'selected' ? $('#trashSelected') : id === 'all' ? $('#trashEmpty')
    : $('#trashList').querySelector?.('[data-delete="'+ Number(id) +'"]');
  target?.focus({preventScroll:true});
}
async function restoreTrash(id) {
  if (trashView.busy || trashView.loading) return;
  const token = trashToken(); trashView.busy = true; trashView.error = ''; renderTrash();
  try {
    await trashApi('/' + encodeURIComponent(id) + '/restore', {}); if (!currentTrash(token)) return;
    trashView.items = trashView.items.filter(item => String(item.id) !== String(id)); trashView.total = Math.max(0, trashView.total - 1); trashView.confirm = [];
    trashView.selected.delete(Number(id));
    toast('已恢复到片库'); if (typeof refresh === 'function') Promise.resolve(refresh()).catch(() => {});
  } catch (e) { if (currentTrash(token) && e.name !== 'AbortError') trashView.error = e.message; }
  finally { if (currentTrash(token)) { trashView.busy = false; renderTrash(); } }
}
async function deleteTrash() {
  if (trashView.busy || !trashView.confirm.length) return;
  const token = trashToken(), ids = [...trashView.confirm]; let deleted = 0, shared = 0, files = 0, caches = 0;
  trashView.busy = true; trashView.error = ''; trashView.receipt = ''; renderTrash();
  try {
    for (const id of ids) {
      if (!currentTrash(token)) return;
      trashView.progress = `正在永久删除 ${deleted + 1} / ${ids.length}`; renderTrash();
      const data = await trashApi('/' + encodeURIComponent(id) + '/delete', {}); if (!currentTrash(token)) return;
      deleted++; files += data.files || 0; caches += data.cache_files || 0;
      if (data.kept_shared) shared++;
      trashView.selected.delete(id);
      trashView.items = trashView.items.filter(item => String(item.id) !== String(id)); trashView.total = Math.max(0, trashView.total - 1);
      trashView.confirm = trashView.confirm.filter(value => String(value) !== String(id));
    }
  } catch (e) {
    if (currentTrash(token) && e.name !== 'AbortError') trashView.error = (deleted ? `已删除 ${deleted} 个；` : '') + e.message;
  } finally {
    if (currentTrash(token)) {
      trashView.busy = false; trashView.progress = '';
      if (deleted) {
        trashView.receipt = `已永久删除 ${deleted} 条记录，移除 ${files} 个文件。`
          + (caches ? `另清理了 ${caches} 个播放缓存。` : '')
          + (shared ? `其中 ${shared} 条记录含受保护的共享路径。` : '');
        toast(trashView.receipt);
      }
      renderTrash();
      if (deleted && trashView.confirm.length) previewTrash(trashView.confirm);
    }
  }
}
async function scanTrash() {
  if (trashView.busy || trashView.loading || !trashView.canScan) return;
  const token = trashToken(); trashView.busy = true; trashView.error = ''; trashView.progress = '正在查找遗留文件…'; renderTrash();
  try {
    const data = await trashApi('/scan', {}); if (!currentTrash(token)) return;
    toast(`找回 ${Number(data.found) || 0} 个遗留文件`); trashView.busy = false; await loadTrash();
  } catch (e) { if (currentTrash(token) && e.name !== 'AbortError') trashView.error = e.message; }
  finally { if (currentTrash(token)) { trashView.busy = false; trashView.progress = ''; renderTrash(); } }
}
function updateTrashSelection() {
  const button = $('#trashSelected');
  const confirming = !!trashView.confirm.length;
  $('#trashEmpty').hidden = !!trashView.selected.size || confirming;
  button.hidden = !trashView.selected.size || confirming;
  button.disabled = trashView.busy || trashView.loading;
  button.textContent = `删除所选（${trashView.selected.size}）…`;
  if (typeof document !== 'undefined') {
    let cancel = $('#trashClearSelection');
    if (!cancel) {
      cancel = document.createElement('button');
      cancel.id = 'trashClearSelection'; cancel.type = 'button'; cancel.className = 'link';
      cancel.textContent = '取消选择'; cancel.onclick = dismissTrashStep;
      button.after(cancel);
    }
    cancel.hidden = button.hidden || !!trashView.confirm.length;
    cancel.disabled = button.disabled;
  }
}
function renderTrash() {
  const v = trashView, busy = v.busy || v.loading;
  $('#trashError').textContent = v.error; $('#trashError').hidden = !v.error;
  $('#trashCount').textContent = v.progress || (v.loading ? '正在加载…' : v.hasMore ? `显示 ${v.items.length} / ${v.total} 个，处理后刷新查看余下内容` : `共 ${v.items.length} 个内容`);
  $('#trashRefresh').disabled = busy; $('#trashScan').disabled = busy; $('#trashScan').hidden = !v.canScan; $('#trashScanHint').hidden = !v.canScan;
  $('#trashEmpty').disabled = busy || !v.items.length; $('#trashCancel').disabled = v.busy; $('#trashDeleteGo').disabled = v.busy;
  $('#trashConfirm').hidden = !v.confirm.length;
  $('#trashPreview').textContent = v.confirm.length ? v.preview : '';
  $('#trashReceipt').textContent = v.receipt; $('#trashReceipt').hidden = !v.receipt;
  updateTrashSelection();
  const single = v.confirm.length === 1 ? v.items.find(item => item.id === v.confirm[0]) : null;
  $('#trashConfirmText').textContent = single ? `永久删除「${single.title || '未命名内容'}」及可删除的文件？` : `永久删除这 ${v.confirm.length} 个内容及可删除的文件？`;
  $('#trashList').innerHTML = v.items.map(item => `<article class="trash-row"><div class="trash-info"><h3>${esc(item.title || item.url || '未命名内容')}</h3>
    <p>${item.orphan && !item.expires_at ? '历史遗留 · 待确认' : '移入时间：' + esc(trashDate(item.deleted_at)) + ' · 自动清理：' + esc(trashDate(item.expires_at))}</p>
    <p>${Math.max(0, Number(item.files_count) || 0)} 个文件${item.orphan ? ' · 从硬盘找回' : ''}</p></div>
    <div class="trash-row-actions"><label><input type="checkbox" data-select="${esc(item.id)}" aria-label="选择${esc(item.title || '未命名内容')}"${v.selected.has(item.id) ? ' checked' : ''}${busy ? ' disabled' : ''}> 选择</label><button type="button" class="btn plain" data-restore="${esc(item.id)}"${busy ? ' disabled' : ''}>恢复</button><button type="button" class="link" data-delete="${esc(item.id)}"${busy ? ' disabled' : ''}>永久删除</button></div></article>`).join('') || `<p class="trash-empty">${v.loading ? '正在加载回收站…' : v.hasMore && v.total ? '当前列表已处理，点击刷新查看余下内容。' : '回收站是空的。移除的视频会在这里保留 30 天。'}</p>`;
}
$('#trashList').addEventListener('change', event => {
  const input = event.target.closest('[data-select]');
  if (!input || trashView.busy || trashView.loading) return;
  const id = Number(input.dataset.select);
  if (input.checked) trashView.selected.add(id); else trashView.selected.delete(id);
  trashView.confirm = []; $('#trashConfirm').hidden = true;
  updateTrashSelection();
});
$('#trashList').addEventListener('click', event => {
  const restore = event.target.closest('[data-restore]'), remove = event.target.closest('[data-delete]');
  if (restore) restoreTrash(restore.dataset.restore); if (remove) askDeleteTrash(remove.dataset.delete);
});
