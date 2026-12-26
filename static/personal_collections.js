// Collection names, selection and titles live only for the current account and privacy view.
let personalCollections = null;
let personalPlaybackReturn = null;
const quickLaterRequests = new Map();

function dismissPersonalStep() {
  const view = personalCollections;
  if (!view || view.busy || !currentCollectionScope(view)) return false;
  if (view.form) {
    const trigger = view.form === 'rename' ? '#pcRename' : '#pcNew';
    editPersonalCollectionName(null);
    $(trigger).focus({preventScroll:true});
    return true;
  }
  if (!view.picked.size) return false;
  selectPersonalCollectionPage(false);
  $('#pcSelectAll').focus({preventScroll:true});
  return true;
}

async function restorePersonalPlayback() {
  const back = personalPlaybackReturn;
  personalPlaybackReturn = null;
  if (!back || personalCollections || !currentCollectionScope(back) || back.url !== location.href) return;
  await openPersonalCollections([], back.active, back);
}

function personalCollectionScope() {
  return {owner: storageOwner, epoch: privateViewEpoch, private: !!privacyToken && !!state.privacy?.revealed,
    controller: new AbortController()};
}

function currentCollectionScope(scope) {
  return !scope.controller.signal.aborted && scope.owner === storageOwner && scope.epoch === privateViewEpoch
    && scope.private === (!!privacyToken && !!state.privacy?.revealed);
}

function closePersonalCollections() {
  personalCollections?.controller.abort();
  personalCollections = null;
  $('#personalCollectionsSheet').hidden = true;
  for (const id of ['pcMembers', 'pcCollection', 'pcTarget', 'pcError', 'pcStatus', 'pcSelected']) {
    $('#' + id).textContent = '';
  }
  $('#pcName').value = '';
  $('#pcForm').hidden = true;
}

function resetPersonalCollections() {
  personalPlaybackReturn = null;
  closePersonalCollections();
  for (const scope of quickLaterRequests.values()) scope.controller.abort();
  quickLaterRequests.clear();
}

async function personalCollectionApi(scope, path, body) {
  const headers = {'X-Storage-Owner': encodeURI(scope.owner), 'X-Expected-Private': scope.private ? '1' : '0'};
  if (body !== undefined) headers['Content-Type'] = 'application/json';
  const response = await fetch('/api/collections' + path, {signal: scope.controller.signal, headers, cache: 'no-store',
    ...(body === undefined ? {} : {method: 'POST', body: JSON.stringify(body)})});
  const data = await response.json();
  if (!currentCollectionScope(scope)) throw new DOMException('视图已变化', 'AbortError');
  if ([401, 403, 409].includes(response.status) || data.storage_owner && data.storage_owner !== scope.owner) {
    resetPersonalCollections();
    toast('账号或隐私视图已变化，请重新打开合集');
    throw new DOMException('视图已变化', 'AbortError');
  }
  if (!response.ok) throw Error(data.error || '暂时无法读取合集，请重试');
  if (data.storage_owner !== scope.owner) throw Error('无法确认账号，请刷新后重试');
  return data;
}

async function saveForLater(id) {
  if (!Number.isSafeInteger(id) || id < 1 || quickLaterRequests.has(id)) return;
  const scope = personalCollectionScope();
  quickLaterRequests.set(id, scope);
  try {
    await personalCollectionApi(scope, '/later/items', {action: 'add', job_ids: [id]});
    if (currentCollectionScope(scope)) toast('已存入稍后看');
  } catch (error) {
    if (currentCollectionScope(scope)) toast(error.message || '保存失败，请重试');
  } finally {
    if (quickLaterRequests.get(id) === scope) quickLaterRequests.delete(id);
  }
}

async function openPersonalCollections(ids = [], preferred = null, back = null) {
  const addIds = [...new Set(ids)];
  if (addIds.length > 200) { toast('每次可整理 200 个视频，请减少选择后重试'); return; }
  closePersonalCollections();
  if (!addIds.length) personalPlaybackReturn = null;
  const view = personalCollections = {...personalCollectionScope(), addIds, lists: [], active: Number.isSafeInteger(preferred) ? preferred : null, members: [],
    more: false, picked: new Set(), form: null, busy: false, error: ''};
  $('#personalCollectionsSheet').hidden = false;
  await withPersonalCollection(v => readPersonalCollections(v, v.active, back?.pages || 1));
  if (view !== personalCollections || !currentCollectionScope(view)) return;
  const panel = $('#personalCollectionsSheet').querySelector?.('.personal-collections-sheet');
  if (panel) panel.scrollTop = 0;
  if (back && back.active === view.active) {
    view.picked = new Set(view.members.filter(item=>back.picked.has(item.id)).map(item=>item.id));
    renderPersonalCollections();
    if (panel) panel.scrollTop = back.top;
    $('#pcMembers').querySelector?.('[data-member="'+back.id+'"] .pc-title')?.focus({preventScroll:true});
  }
}

async function withPersonalCollection(work) {
  const view = personalCollections;
  if (!view || view.busy || !currentCollectionScope(view)) return;
  view.busy = true; view.error = ''; renderPersonalCollections();
  try { await work(view); if (typeof invalidateShellCollections === 'function') invalidateShellCollections(); }
  catch (error) {
    if (personalCollections === view && currentCollectionScope(view)) view.error = error.message || '操作失败，请重试';
  } finally {
    if (personalCollections === view && currentCollectionScope(view)) { view.busy = false; renderPersonalCollections(); }
  }
}

function resetPersonalMembers(view) {
  view.members = []; view.more = false; view.picked.clear();
}

async function readPersonalMembers(view, append = false) {
  const offset = append ? view.members.length : 0;
  const data = await personalCollectionApi(view, '/' + view.active + '?limit=50&offset=' + offset);
  const existing = append ? view.members : [];
  view.members = [...new Map([...existing, ...data.items].map(item => [item.id, item])).values()];
  view.more = data.more;
  const index = view.lists.findIndex(list => list.id === view.active);
  if (index >= 0) view.lists[index] = data.collection;
}

async function readPersonalCollections(view, requested = view.active, pages = 1) {
  const data = await personalCollectionApi(view, '');
  view.lists = data.items;
  view.active = view.lists.find(list => list.id === requested)?.id ?? view.lists[0]?.id;
  resetPersonalMembers(view);
  if (!view.addIds.length && view.active) {
    await readPersonalMembers(view);
    for (let page = 1; page < pages && view.more; page++) await readPersonalMembers(view, true);
  }
}

async function reloadPersonalMembers(view) {
  const picked = new Set(view.picked), active = view.active;
  await readPersonalCollections(view, active, Math.ceil(view.members.length / 50));
  if (active === view.active) view.picked = new Set(view.members.filter(item=>picked.has(item.id)).map(item=>item.id));
}

function refreshPersonalCollections() {
  return withPersonalCollection(reloadPersonalMembers);
}

function choosePersonalCollection(id) {
  return withPersonalCollection(async view => {
    const next = Number(id);
    if (!view.lists.some(list => list.id === next)) return;
    view.active = next; view.form = null; $('#pcName').value = ''; resetPersonalMembers(view);
    renderPersonalCollections();
    if (!view.addIds.length) await readPersonalMembers(view);
  });
}

function loadMorePersonalMembers() {
  return withPersonalCollection(view => view.more ? readPersonalMembers(view, true) : undefined);
}

async function savePersonalItems(view) {
  if (!view.active || !view.addIds.length || view.form) return;
  await personalCollectionApi(view, '/' + view.active + '/items', {action: 'add', job_ids: view.addIds});
  closePersonalCollections(); toast('已保存到所选合集');
}

function addToPersonalCollection() {
  return withPersonalCollection(savePersonalItems);
}

function editPersonalCollectionName(kind) {
  const view = personalCollections;
  if (!view || view.busy) return;
  const list = view.lists.find(list => list.id === view.active);
  if (kind === 'rename' && (!list || list.watch_later)) return;
  view.form = kind; view.error = '';
  $('#pcName').value = kind === 'rename' ? list.name : '';
  renderPersonalCollections();
  if (kind) $('#pcName').focus();
}

function savePersonalCollectionName(event) {
  event.preventDefault();
  return withPersonalCollection(async view => {
    const name = $('#pcName').value.trim();
    if (!view.form || !name) return;
    const rename = view.form === 'rename';
    const data = await personalCollectionApi(view, rename ? '/' + view.active + '/rename' : '', {name});
    view.form = null; $('#pcName').value = '';
    if (!rename && view.addIds.length) {
      // Keep the new destination selected if only the second request needs a retry.
      view.active = data.item.id;
      if (!view.lists.some(list => list.id === view.active)) view.lists.push(data.item);
      try { await savePersonalItems(view); }
      catch (error) {
        if (error.name === 'AbortError') throw error;
        throw Error('合集已创建，视频加入结果未确认。请重试「加入所选合集」。');
      }
      return;
    }
    toast('合集名称已保存');
    if (rename) await reloadPersonalMembers(view);
    else await readPersonalCollections(view, data.item.id);
  });
}

function deletePersonalCollection() {
  const view = personalCollections;
  const list = view?.lists.find(list => list.id === view.active);
  if (!list || view.busy || list.watch_later || !confirm('删除这个个人合集？里面的视频仍保留在片库。')) return;
  return withPersonalCollection(async view => {
    await personalCollectionApi(view, '/' + list.id + '/delete', {});
    view.form = null; $('#pcName').value = '';
    toast('合集已删除');
    await readPersonalCollections(view, null);
  });
}

function selectPersonalCollectionPage(checked) {
  const view = personalCollections;
  if (!view || view.busy) return;
  view.picked = new Set(checked ? view.members.map(item => item.id) : []);
  for (const input of $('#pcMembers').querySelectorAll?.('input[type=checkbox]') || []) input.checked = checked;
  renderPersonalSelection(view);
}

function pickPersonalMember(id, checked) {
  const view = personalCollections;
  if (!view || view.busy || !view.members.some(item => item.id === id)) return;
  if (checked) view.picked.add(id); else view.picked.delete(id);
  renderPersonalSelection(view);
}

function editPersonalCollectionItems(action) {
  return withPersonalCollection(async view => {
    const ids = view.members.filter(item => view.picked.has(item.id)).map(item => item.id);
    if (!ids.length || ids.length > 200) return;
    const body = {action, job_ids: ids};
    if (action === 'move') {
      body.target_id = Number($('#pcTarget').value);
      if (body.target_id === view.active || !view.lists.some(list => list.id === body.target_id)) return;
    }
    await personalCollectionApi(view, '/' + view.active + '/items', body);
    toast(action === 'move' ? '所选视频已移入目标合集' : '所选视频已从合集移出');
    await readPersonalCollections(view, view.active, Math.ceil(view.members.length / 50));
  });
}

function reorderPersonalMember(id, direction) {
  return withPersonalCollection(async view => {
    const i = view.members.findIndex(item => item.id === id);
    const other = view.members[i + direction];
    if (i < 0 || !other) return;
    // Move one visible neighbor before the other, including the last pair on a page.
    const moving = direction < 0 ? id : other.id, before = direction < 0 ? other.id : id;
    await personalCollectionApi(view, '/' + view.active + '/items', {action: 'reorder', job_ids: [moving], before_id: before});
    await reloadPersonalMembers(view);
  });
}

function openPersonalMember(id) {
  const top = $('#personalCollectionsSheet').querySelector?.('.personal-collections-sheet')?.scrollTop || 0;
  return withPersonalCollection(async view => {
    if (!view.members.some(item => item.id === id && item.playable)) return;
    const response = await fetch('/api/jobs?mode=exact&only=1&ids=' + id,
      {signal: view.controller.signal, cache: 'no-store'});
    const data = await response.json();
    if (!currentCollectionScope(view)) return;
    const job = data.jobs?.find(item => item.id === id);
    if (!response.ok || data.storage_owner !== view.owner || !job?.media?.length || !!job.hidden !== view.private) {
      closePersonalCollections(); toast('视频或权限已变化，请重新打开合集'); return;
    }
    const index = state.jobs.findIndex(item => item.id === id);
    if (index < 0) state.jobs.push({...job, page_item:false, resume_only:true});
    else {
      const previous = state.jobs[index];
      for (const field of ['page_item','resume_only','series_summary','hits','match','match_where']) {
        if (field in previous) job[field] = previous[field];
      }
      state.jobs[index] = job;
    }
    if (typeof location !== 'undefined') personalPlaybackReturn = {
      ...personalCollectionScope(), url: location.href, active: view.active, id, top,
      pages: Math.ceil(view.members.length / 50), picked: new Set(view.picked)
    };
    closePersonalCollections();
    await openWatch(id);
  });
}

function renderPersonalSelection(view) {
  const count = view.picked.size;
  $('#pcSelectAll').checked = count > 0 && count === view.members.length;
  $('#pcSelectAll').indeterminate = count > 0 && count < view.members.length;
  $('#pcSelectAll').disabled = view.busy;
  $('#pcSelected').textContent = count ? '已选 ' + count + (count > 200 ? '（每次最多 200 个）' : ' 个') : '';
  if (count && typeof document !== 'undefined') {
    const cancel = document.createElement('button');
    cancel.className = 'link'; cancel.type = 'button'; cancel.textContent = '取消选择';
    cancel.disabled = view.busy;
    cancel.onclick = () => {
      selectPersonalCollectionPage(false);
      $('#pcSelectAll').focus({preventScroll:true});
    };
    $('#pcSelected').append(' ', cancel);
  }
  const targets = view.lists.length > 1;
  $('#pcTarget').hidden = $('#pcMove').hidden = !targets || !count;
  $('#pcRemove').hidden = !count;
  $('#pcTarget').disabled = view.busy || !targets;
  $('#pcMove').disabled = $('#pcRemove').disabled = view.busy || !count || count > 200;
}

function renderPersonalCollections() {
  const view = personalCollections;
  if (!view) return;
  const picker = view.addIds.length > 0, list = view.lists.find(row => row.id === view.active);
  $('#personalCollectionsTitle').textContent = picker ? '加入稍后看或合集' : '稍后看与个人合集';
  $('#pcStatus').textContent = picker ? '已选择 ' + view.addIds.length + ' 个视频'
    : view.busy ? '正在读取…' : list ? '当前可见 ' + list.count + ' 个视频' : '';
  if (view.private) $('#pcStatus').textContent += ' · 私密视图';
  const option = row => `<option value="${Number(row.id)}">${esc(row.name)} · ${Number(row.count)}</option>`;
  const selector = $('#pcCollection');
  selector.innerHTML = view.lists.map(option).join(''); selector.value = view.active ?? '';
  selector.disabled = view.busy || !list || !!view.form;
  selector.hidden = picker && !!view.form;
  const dest = $('#pcTarget'), oldDest = Number(dest.value);
  const targets = view.lists.filter(row => row.id !== view.active);
  dest.innerHTML = targets.map(option).join('');
  dest.value = targets.find(row => row.id === oldDest)?.id ?? targets[0]?.id ?? '';
  $('#pcAdd').hidden = !picker || !!view.form; $('#pcAdd').disabled = view.busy || !list;
  $('#pcNew').hidden = $('#pcRefresh').hidden = !!view.form;
  $('#pcNew').disabled = $('#pcRefresh').disabled = view.busy;
  $('#pcRename').hidden = $('#pcDelete').hidden = !list || list.watch_later || picker || !!view.form;
  $('#pcRename').disabled = $('#pcDelete').disabled = view.busy;
  $('#pcForm').hidden = !view.form;
  $('#pcSaveName').textContent = picker && view.form === 'create' ? '创建并加入' : '保存';
  $('#pcNameLabel').textContent = (view.private ? '私密合集' : '合集') + (view.form === 'rename' ? '的新名称' : '名称');
  $('#pcName').disabled = $('#pcSaveName').disabled = view.busy;
  $('#pcError').textContent = view.error; $('#pcError').hidden = !view.error;
  $('#pcMemberTools').hidden = picker || !view.members.length;
  renderPersonalSelection(view);
  $('#pcMore').hidden = picker || !view.more; $('#pcMore').disabled = view.busy;
  const disabled = view.busy ? ' disabled' : '';
  $('#pcMembers').innerHTML = picker ? '' : view.members.map((item, i) => {
    const id = Number(item.id), title = esc(item.title || '未命名视频');
    return `<article class="pc-member" data-member="${id}">
      <input type="checkbox" aria-label="选择 ${title}" onchange="pickPersonalMember(${id}, this.checked)"${view.picked.has(id) ? ' checked' : ''}${disabled}>
      <div>${item.playable ? `<button class="link pc-title" onclick="openPersonalMember(${id})"${disabled}>${title}</button>` : `<span>${title}</span>`}
        ${!item.playable ? '<small>暂不可播放</small>' : item.watched ? '<small>已看完</small>' : ''}</div>
      <div class="pc-order"><button class="link" aria-label="上移 ${title}" onclick="reorderPersonalMember(${id}, -1)"${i === 0 || view.busy ? ' disabled' : ''}>上移</button>
      <button class="link" aria-label="下移 ${title}" onclick="reorderPersonalMember(${id}, 1)"${i === view.members.length - 1 || view.busy ? ' disabled' : ''}>下移</button></div>
    </article>`;
  }).join('') || (list && !view.busy && !view.error ? '<p class="hint">这里还没有视频。从片库卡片点“稍后看”，或在视频详情选择合集。</p>' : '');
}
