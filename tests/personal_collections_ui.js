// node tests/personal_collections_ui.js
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const read = file => fs.readFileSync(path.join(__dirname, '..', file), 'utf8');
const html = read('index.html'), script = read('static/personal_collections.js');
const later = {id:1, name:'稍后看', watch_later:true, count:2};
const named = {id:2, name:'<专题>', watch_later:false, count:0};
const books = [{id:31,title:'<视频>',playable:true}, {id:70,title:'下集',playable:false}];

function harness() {
  const calls = [], notices = [], plays = [], elements = new Map(), replies = [];
  function $(id) {
    if (!elements.has(id)) {
      elements.set(id, {hidden:false, value:'', _html:'', _text:'',
        set innerHTML(value) { this._html = value; this._text = ''; }, get innerHTML() { return this._html; },
        set textContent(value) { this._text = value; this._html = ''; }, get textContent() { return this._text; },
        focus() {}});
    }
    return elements.get(id);
  }
  const context = vm.createContext({$, AbortController, DOMException, storageOwner:'user:a', privateViewEpoch:0,
    state:{privacy:{revealed:false}, jobs:[]}, privacyToken:null, confirm:()=>true,
    esc:s=>String(s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;'),
    toast:text=>notices.push(text), openWatch:id=>plays.push(id),
    fetch:async(url, opts)=>{
      calls.push({url, opts, body:opts.body && JSON.parse(opts.body)});
      assert.ok(replies.length, 'unexpected request ' + url);
      const result = await replies.shift();
      return {ok:!result.error, status:result.status || 200, json:async()=>({storage_owner:'user:a',...result})};
    }});
  vm.runInContext(script, context);
  const page = (items = books, collection = later, more = false) => ({items, collection, more, total:collection.count});
  const lists = () => ({items:[later,named]});
  return {context, $, calls, notices, plays, replies, page, lists, val:x=>vm.runInContext(x,context)};
}

(async () => {
  // One click on a library card saves without loading or mutating the inbox, downloads or watch history.
  {
    const h = harness(), c = h.context;
    assert.match(html, /event.stopPropagation\(\); saveForLater\(\$\{Number\(j.id\)\}\)/);
    assert.match(read('static/library_updates.js'), /saveForLater\(\$\{Number\(item.job_id\)\}\)/);
    assert.match(read('static/sources.js'), /openPersonalCollections\(\[\$\{Number\(item.job_id\)\}\]\)/);
    let done;
    h.replies.push(new Promise(resolve => {done=resolve;}));
    const saving = c.saveForLater(31);
    await c.saveForLater(31);
    assert.equal(h.calls.length,1); assert.equal(h.calls[0].url,'/api/collections/later/items');
    assert.deepEqual(h.calls[0].body,{action:'add',job_ids:[31]});
    assert.equal(h.calls[0].opts.headers['X-Storage-Owner'],'user:a');
    done({ok:true}); await saving; assert.match(h.notices[0],/稍后看/);
  }
  {
    const h = harness(), c = h.context;
    h.replies.push(h.lists(),h.page());
    await c.openPersonalCollections();
    assert.match(h.$('#pcCollection').innerHTML,/&lt;专题&gt;/);
    assert.match(h.$('#pcMembers').innerHTML,/&lt;视频&gt;/);
    assert.doesNotMatch(h.$('#pcMembers').innerHTML,/openPersonalMember\(70\)/);
    assert.ok(h.$('#pcDelete').hidden);
    c.pickPersonalMember(31,true); c.pickPersonalMember(70,true);
    h.replies.push({ok:true}, h.lists(), h.page([]));
    await c.editPersonalCollectionItems('move');
    assert.deepEqual(h.calls[2].body,{action:'move',target_id:2,job_ids:[31,70]});
    assert.equal(h.val('personalCollections.picked.size'),0);
    h.replies.push(h.page(books, named,true));
    await c.choosePersonalCollection(2); assert.ok(!h.$('#pcMore').hidden);
    h.replies.push(h.page([{id:83,title:'第3集',playable:true}],named));
    await c.loadMorePersonalMembers();
    assert.match(h.calls.at(-1).url,/offset=2$/);
    c.pickPersonalMember(31, true);
    h.replies.push({ok:true},h.lists(),h.page(books,named));
    await c.reorderPersonalMember(70,1); assert.deepEqual(h.calls.at(-3).body,{action:'reorder',job_ids:[83],before_id:70});
    assert.equal(h.val('personalCollections.picked.has(31)'), true);
    c.selectPersonalCollectionPage(true); h.replies.push({ok:true},h.lists(),h.page([],named));
    await c.editPersonalCollectionItems('remove'); assert.deepEqual(h.calls.at(-3).body,{action:'remove',job_ids:[31,70]});
  }
  {
    const h = harness(), c = h.context;
    h.replies.push(h.lists());
    await c.openPersonalCollections([4,7,4]); assert.equal(h.calls.length,1);
    c.editPersonalCollectionName('create'); h.$('#pcName').value = '旅途';
    const newList = {id:3,name:'旅途',count:0};
    assert.ok(h.$('#pcAdd').hidden);
    assert.equal(h.$('#pcSaveName').textContent,'创建并加入');
    h.replies.push({item:newList},{ok:true});
    await c.savePersonalCollectionName({preventDefault(){}});
    assert.deepEqual(h.calls[1].body,{name:'旅途'});
    assert.equal(h.calls.at(-1).url,'/api/collections/3/items');
    assert.deepEqual(h.calls.at(-1).body,{action:'add',job_ids:[4,7]});
    assert.ok(h.$('#personalCollectionsSheet').hidden); assert.equal(h.$('#pcName').value,'');
  }
  {
    const h = harness(), c = h.context;
    h.replies.push(h.lists());
    await c.openPersonalCollections([4]);
    c.editPersonalCollectionName('create'); h.$('#pcName').value = '电影';
    h.replies.push({item:{id:3,name:'电影',count:0}},{error:'请求超时',status:503});
    await c.savePersonalCollectionName({preventDefault(){}});
    assert.equal(h.val('personalCollections.active'),3);
    assert.match(h.$('#pcError').textContent,/合集已创建/);
    assert.equal(h.$('#pcAdd').hidden,false);
    h.replies.push({ok:true}); await c.addToPersonalCollection();
    assert.deepEqual(h.calls.map(call=>call.url),['/api/collections','/api/collections','/api/collections/3/items','/api/collections/3/items']);
    assert.ok(h.$('#personalCollectionsSheet').hidden);
  }
  {
    const h = harness(), c = h.context;
    c.privacyToken='token'; c.state.privacy.revealed=true;
    let done;
    h.replies.push(new Promise(resolve=>{done=resolve;}));
    const opening=c.openPersonalCollections(); c.storageOwner='user:b'; c.resetPersonalCollections();
    done({items:[{id:1,name:'old private name'}]}); await opening;
    assert.ok(h.calls[0].opts.signal.aborted); assert.equal(h.$('#pcCollection').innerHTML,'');
    assert.equal(h.val('personalCollections'),null);
    c.storageOwner='user:a'; h.replies.push(h.lists()); await c.openPersonalCollections([5]);
    c.editPersonalCollectionName('create'); h.$('#pcName').value='私密标题';
    h.replies.push({error:'隐私已锁定',status:403}); await c.savePersonalCollectionName({preventDefault(){}});
    assert.equal(h.calls.at(-1).opts.headers['X-Expected-Private'],'1');
    assert.ok(h.$('#personalCollectionsSheet').hidden); assert.equal(h.$('#pcName').value,'');
    assert.equal(h.$('#pcCollection').innerHTML,'');
    assert.equal((html.match(/if \(typeof resetPersonalCollections === 'function'\) resetPersonalCollections\(\);/g)||[]).length,2);
  }
  {
    const h=harness(), c=h.context;
    h.replies.push(h.lists(),h.page()); await c.openPersonalCollections();
    h.replies.push({jobs:[]}); await c.openPersonalMember(31); assert.deepEqual(h.plays,[]);
    h.replies.push(h.lists(),h.page()); await c.openPersonalCollections();
    h.replies.push({jobs:[{id:31,title:'current',media:[{src:'/play/31/0'}]}]}); await c.openPersonalMember(31);
    assert.deepEqual(h.plays,[31]); assert.equal(c.state.jobs[0].title,'current');
  }
  console.log('PASS library/inbox quick save, collection picker, creation, bulk edits, ordering, paging, fresh playback and privacy lifecycle');
})().catch(error=>{console.error(error);process.exitCode=1;});
