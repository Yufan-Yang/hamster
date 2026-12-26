// node tests/trash_ui.js — permanent-deletion and owner-isolation regressions.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = fs.readFileSync(path.join(__dirname, '../static/trash.js'), 'utf8');
function deferred() { let resolve; const promise = new Promise(r => { resolve = r; }); return {promise, resolve}; }
const response = (data, status = 200, owner = 'user:one') => ({ok: status < 400, status,
  headers: {get: key => key === 'X-Storage-Owner' ? owner : null}, json: async () => data});
function harness() {
  const calls = [], messages = [], elements = new Map();
  const $ = selector => {
    if (!elements.has(selector)) elements.set(selector, {hidden: false, innerHTML: '', textContent: '',
      addEventListener(type, listener) { this[type] = listener; }, scrollIntoView() {}, focus() {}});
    return elements.get(selector);
  };
  const context = vm.createContext({$, AbortController, DOMException, bytes: n => n + ' B',
    revealLayer(el) { el.hidden = false; },
    storageOwner: 'user:one', toast: text => messages.push(text), hide: el => { el.hidden = true; },
    esc: text => String(text ?? '').replace(/[&<>"']/g, x => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[x])),
    fetch: (url, options) => { const call = {...deferred(), url, options}; calls.push(call); return call.promise; },
  });
  vm.runInContext(source, context);
  return {context, $, calls, messages, value: expr => vm.runInContext(expr, context)};
}
(async () => {
  {
    const h = harness(), late = deferred(), pending = h.context.loadTrash();
    h.calls[0].resolve({...response({}), json: () => late.promise}); await Promise.resolve(); await Promise.resolve();
    h.context.storageOwner = 'user:two'; h.context.resetTrash();
    late.resolve({items: [{id: 1, title: 'private'}], can_scan: true}); await pending;
    assert.equal(h.value('trashView.items.length'), 0); assert.equal(h.value('trashView.canScan'), false);
    assert.equal(h.calls[0].options.signal.aborted, true); assert.equal(h.$('#trashSheet').hidden, true);
    assert.ok(!h.$('#trashList').innerHTML.includes('private'));
    console.log('PASS trash account switch aborts requests and drops stale JSON bodies');
  }
  {
    const h = harness();
    h.value('trashView.items=[{id:1,title:"private old title"}];trashView.selected.add(1);');
    const pending = h.context.askDeleteTrash('selected');
    h.calls[0].resolve(response({error:'隐私权限已失效'},403));
    await pending;
    assert.equal(h.$('#trashSheet').hidden,true);
    assert.equal(h.value('trashView.items.length'),0);
    assert.equal(h.$('#trashList').innerHTML.includes('private old title'),false);
    assert.equal(h.$('#trashPreview').textContent,'');
    assert.equal(h.$('#trashConfirm').hidden,true);
    await h.context.deleteTrash(); assert.equal(h.calls.length,1);
    console.log('PASS revoked preview permission clears previous private rows, counts and deletion confirmation');
  }
  {
    const h = harness();
    const first = h.context.loadTrash(), second = h.context.loadTrash();
    h.calls[1].resolve(response({items:[{id:8,title:'current row'}]})); await second;
    h.calls[0].resolve(response({error:'expired'},403)); await first;
    assert.equal(h.value('trashView.items[0].id'),8);
    assert.equal(h.$('#trashSheet').hidden,false);
    const foreign = h.context.loadTrash();
    h.calls[2].resolve(response({items:[{id:9,title:'foreign row'}],storage_owner:'user:two'})); await foreign;
    assert.equal(h.$('#trashSheet').hidden,true); assert.equal(h.value('trashView.items.length'),0);
    console.log('PASS superseded permission failures leave the current list intact and foreign-owner replies are discarded');
  }
  {
    const h = harness(); h.context.storageOwner = 'user:山';
    const loading = h.context.loadTrash();
    h.calls[0].resolve(response({items:[{id:1,title:'可见视频'}],storage_owner:'user:山'},200,'user:%E5%B1%B1'));
    await loading;
    assert.equal(h.value('trashView.items[0].title'),'可见视频');
    console.log('PASS Unicode account names match their UTF-8 percent-encoded owner headers');
  }
  {
    const h=harness(); h.value('trashView.items=[{id:1,title:"private"}];trashView.confirm=[1];');
    const wrongOwner = h.context.deleteTrash();
    h.calls[0].resolve(response({error:'账号已切换'},409,'user:two')); await wrongOwner;
    assert.equal(h.$('#trashSheet').hidden,true); assert.equal(h.value('trashView.items.length'),0);
    h.context.storageOwner='unidentified'; await h.context.openTrash();
    assert.equal(h.calls.length,1); assert.equal(h.$('#trashSheet').hidden,true);
    console.log('PASS stale-owner write conflicts clear the dialog and unidentified scopes never dispatch requests');
  }
  {
    const h = harness(), first = h.context.loadTrash(), second = h.context.loadTrash();
    h.calls[1].resolve(response({items: [{id: 2, title: '<script>evil</script>', orphan: true, expires_at: null, files_count: 1}], can_scan: true})); await second;
    h.calls[0].resolve(response({items: [{id: 1, title: 'stale'}], can_scan: false})); await first;
    assert.equal(h.value('trashView.items[0].id'), 2); assert.match(h.$('#trashList').innerHTML, /历史遗留 · 待确认/);
    assert.ok(!h.$('#trashList').innerHTML.includes('<script>'));
    assert.equal(h.$('#trashScan').hidden, false);
    console.log('PASS trash refresh ordering, orphan retention label and escaped titles');
  }
  {
    const h = harness(); h.value('trashView.items=[{id:1,title:"one"},{id:2,title:"two"},{id:3,title:"three"}];trashView.total=3;');
    await h.context.deleteTrash(); assert.equal(h.calls.length, 0, 'permanent deletion requires a concrete selection');
    const beforeCancel = h.context.askDeleteTrash('all'); assert.equal(h.calls[0].url, '/api/trash/preview');
    h.context.cancelDeleteTrash(); await h.context.deleteTrash(); assert.equal(h.calls.length, 1);
    h.calls[0].resolve(response({file_bytes: 99, reclaimable_bytes: 99})); await beforeCancel;
    assert.equal(h.$('#trashPreview').textContent, '');
    h.context.askDeleteTrash('all'); const deleting = h.context.deleteTrash();
    assert.match(h.calls[2].url, /\/1\/delete$/); h.calls[2].resolve(response({ok: true, files: 2, cache_files: 1, kept_shared: true}));
    await new Promise(setImmediate);
    assert.match(h.calls[3].url, /\/2\/delete$/); h.calls[3].resolve(response({error: '文件暂时无法删除'}, 409)); await deleting;
    assert.deepEqual(Array.from(h.value('trashView.items.map(x=>x.id)')), [2, 3]);
    assert.deepEqual(Array.from(h.value('trashView.confirm')), [2, 3]);
    assert.equal(h.value('trashView.total'), 2); assert.match(h.value('trashView.error'), /已删除 1 个.*文件暂时无法删除/);
    assert.match(h.$('#trashReceipt').textContent, /1 条记录，移除 2 个文件.*1 个播放缓存/);
    assert.deepEqual(JSON.parse(h.calls[4].options.body).ids, [2,3], 'recalculate for the remaining items');
    console.log('PASS explicit permanent-delete confirmation and partial failure keeps remaining entries');
  }
  {
    const h = harness(); h.value('trashView.items=[{id:1},{id:2}];');
    h.context.askDeleteTrash('all'); const deleting = h.context.deleteTrash();
    h.context.suspendTrash(); h.calls[1].resolve(response({ok: true})); await deleting;
    assert.equal(h.calls.length, 2, 'closing the panel must stop the rest of a bulk deletion');
    assert.equal(h.messages.length, 0); assert.ok(h.calls.every(call => call.options.signal.aborted));
    await h.context.scanTrash(); assert.equal(h.calls.length, 2, 'non-admin state cannot request an orphan scan');
    console.log('PASS close cancels remaining deletion operations and non-admin scan is gated');
  }
  {
    const h = harness(); h.value('trashView.items=[{id:1,expires_at:1770000000},{id:2},{id:3,orphan:true}]');
    for (const id of [1,3]) h.$('#trashList').change({target: {closest: () => ({dataset:{select:id}, checked:true})}});
    assert.equal(h.calls.length, 0, 'checkbox selection does not scan disk');
    assert.equal(h.$('#trashEmpty').hidden, true);
    assert.match(h.$('#trashSelected').textContent, /删除所选（2）/);
    h.context.askDeleteTrash('all');
    assert.equal(h.calls.length, 0, 'cannot expand a subset into delete-all');
    const subset = h.context.askDeleteTrash('selected');
    assert.deepEqual(JSON.parse(h.calls[0].options.body), {ids:[1,3]});
    h.calls[0].resolve(response({file_bytes:90, reclaimable_bytes:12, shared_paths:1, hardlinked_files:2, unknown_paths:3})); await subset;
    assert.match(h.$('#trashPreview').textContent, /90 B.*12 B.*1 处路径.*2 个文件.*3 处大小未知.*自动清理.*手动清理/);
    const previous = h.context.askDeleteTrash(1), latest = h.context.askDeleteTrash(2);
    h.calls[2].resolve(response({error:'条目已变化'}, 404)); await latest;
    h.calls[1].resolve(response({file_bytes:90, reclaimable_bytes:12})); await previous;
    assert.match(h.$('#trashPreview').textContent, /估算暂不可用.*条目已变化/);
    assert.equal(h.calls.filter(call => call.url.endsWith('/delete')).length, 0);
    console.log('PASS selected preview shows deduplicated sizes, retention and protection; stale responses ignored');
  }
  {
    const h = harness(); h.value('trashView.items=[{id:1}];trashView.total=1;');
    const restore = h.context.restoreTrash(1); h.calls[0].resolve(response({error: '恢复失败'}, 409)); await restore;
    assert.equal(h.value('trashView.items.length'), 1); assert.match(h.value('trashView.error'), /恢复失败/);
    const retry = h.context.restoreTrash(1); h.calls[1].resolve(response({ok: true, job_id: 10})); await retry;
    assert.equal(h.value('trashView.items.length'), 0); assert.equal(h.value('trashView.total'), 0);
    assert.deepEqual(h.messages, ['已恢复到片库']);
    console.log('PASS failed restore remains recoverable and successful restore clears only that entry');
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
