const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm'),path=require('node:path');
const source=fs.readFileSync(path.join(__dirname,'../static/library_views.js'),'utf8');
function harness(pref='poster'){
  const context={storageOwner:'user:one',privateViewEpoch:0,privacyToken:null,state:{privacy:{revealed:false}},chip:'all',query:'',workspaceLoaded:true,
    lsGet:()=>pref,lsSet(){},privateKey:key=>key+':user:one',window:{addEventListener(){}},document:{addEventListener(){}},
    history:{state:{}},structuredClone,Map,Set,URLSearchParams,AbortController,
    esc:value=>String(value??'').replace(/[&<>"']/g,char=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[char])),dur:value=>value+'s'};
  vm.createContext(context);vm.runInContext(source,context);
  return {context,value:code=>vm.runInContext(code,context)};
}
for(const pref of ['poster','landscape','table'])assert.equal(harness(pref).value('libraryQueryView.view'),pref);
for(const pref of [null,'garbage','{"view":"table"}'])assert.equal(harness(pref).value('libraryQueryView.view'),'poster');
{
  const h=harness();assert.equal(h.value('currentLibraryQuery(libraryQueryView)'),true);
  h.context.storageOwner='user:two';assert.equal(h.value('currentLibraryQuery(libraryQueryView)'),false);
  h.context.storageOwner='user:one';h.context.privateViewEpoch++;assert.equal(h.value('currentLibraryQuery(libraryQueryView)'),false);
}
{
  const h=harness();h.context.privacyToken='token';h.context.state.privacy.revealed=true;
  h.value('libraryQueryView=newLibraryQuery();libraryQueryView.enabled=true;libraryQueryView.rule.filters={author:["SECRET AUTHOR"],text:"SECRET KEYWORD"};');
  const history=h.context.libraryQueryHistory({scrollY:50});
  assert.equal(history.libraryQuery.private,true);assert.equal(typeof history.libraryQuery.key,'string');
  assert.ok(!JSON.stringify(history).includes('SECRET'));assert.equal(history.scrollY,50);
  for(let index=0;index<100;index++)h.value('libraryQueryView.epoch++;libraryQueryHistory({});');
  assert.ok(h.value('privateLibraryRules.size')<=50);
}
{
  const h=harness(),item={id:1,title:'<img onerror=bad>',author:'A & B',duration:0,size:0,added:0,kind:'video',watch_state:'unwatched',subtitles:true,has_cover:false};
  const html=h.context.libraryQueryCard(item,true);assert.match(html,/0 B/);assert.match(html,/0s/);assert.match(html,/&lt;img/);assert.ok(!html.includes('<img onerror=bad>'));
  const unknown=h.context.libraryQueryCard({...item,duration:null,size:null},true);assert.equal((unknown.match(/未知/g)||[]).length,2);
  assert.match(h.context.libraryQueryCard({...item,size:20},true),/20 B/);
}
console.log('PASS three-view preferences, owner/privacy scope, private history redaction, bounded private rule cache and unknown/zero/escaping');

(async()=>{
  const h=harness(),v=h.value('libraryQueryView');
  let cleared=0;
  const item={id:7,title:'Stable'};
  Object.assign(v,{enabled:true,pages:[{next:'previous'}],firstSignature:JSON.stringify([item]),revision:1,access:'scope-a',total:1});
  Object.assign(h.context,{clearTimeout,setTimeout,renderLibraryQuery(){},renderLibraryQueryPages(){},
    scheduleLibraryQuery(){},libraryQueryHistory:()=>({}),history:{replaceState(){}},location:{href:'/'},
    document:{getElementById:()=>({replaceChildren(){cleared++;}}),querySelectorAll:()=>[]}});
  async function poll(access_scope,entry,revision){
    h.context.fetch=async()=>({ok:true,status:200,json:async()=>({items:[entry],total:1,access_scope,
      revision,storage_owner:v.owner,rule:v.rule,snapshot:'s'+revision,next_cursor:'cursor'+revision})});
    await h.context.loadLibraryQueryPage(0,{poll:true});
    assert.equal(v.error,'');
    assert.equal(v.pages[0].next,'cursor'+revision);
    assert.equal(v.snapshot,'s'+revision);
  }
  await poll('scope-a',item,2);
  assert.equal(cleared,0);
  await poll('scope-b',item,3);
  assert.equal(cleared,1);
  await poll('scope-b',{...item,title:'Changed'},4);
  assert.equal(cleared,2);
  console.log('PASS polling advances the cursor without detaching stable rows, invalidates changed scope or content');
})().catch(error=>{console.error(error);process.exitCode=1;});
