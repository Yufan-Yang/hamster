// Real refresh function with controllable network and clocks.
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const html=fs.readFileSync(require('node:path').join(__dirname,'../index.html'),'utf8');
const source=html.slice(html.indexOf('async function refreshNow('),html.indexOf('\nlet wentOffline',html.indexOf('async function refreshNow(')));
function fixture(){
  const timers=new Map(), outcomes=[];let networkResolve;
  const c={refreshEpoch:0,storageOwner:'user:qa',refreshController:null,workspaceSlow:false,workspaceLoading:false,workspaceLoaded:true,workspaceError:'',wentOffline:true,
    fetchCount:0,chip:'all',query:'',selecting:false,videoSort:'added',pageLimit:100,visualSearch:false,FOLDERS:{},LIBS:{},state:{jobs:[{id:1}],privacy:{}},lastBody:'',
    AbortController,URLSearchParams,useLibraryCursor:()=>false,applyLibraryPage:next=>next,libraryTiming:()=>({id:'a'.repeat(32),mark(){},finish:outcome=>outcomes.push(outcome)}),
    resetLibraryPages(){},renderWorkspaceStatus(){},render(){},updateSearchOptions(){},setStorageOwner(owner){c.storageOwner=owner;},schedule(){},waitingDownloadRetry:()=>false,
    setTimeout:(fn,ms)=>{timers.set(ms,fn);return ms;},clearTimeout:ms=>timers.delete(ms),
    fetch:(url,options)=>new Promise((resolve,reject)=>{c.fetchCount++;networkResolve=resolve;options.signal.addEventListener('abort',()=>reject(Object.assign(new Error('aborted'),{name:'AbortError'})));})};
  vm.createContext(c);vm.runInContext(source,c);
  return {c,timers,outcomes,complete(status=200,body={jobs:[{id:1}],storage_owner:'user:qa'}){networkResolve({status,ok:status===200,json:async()=>body,text:async()=>JSON.stringify(body)});}};
}
(async()=>{
  let f=fixture(), p=f.c.refreshNow();f.timers.get(2000)();assert.equal(f.c.workspaceSlow,true);f.timers.get(10000)();await p;
  assert.equal(f.c.workspaceError,'加载超时，请重试');assert.equal(f.c.workspaceSlow,false);assert.equal(f.c.workspaceLoading,false);assert.equal(f.timers.size,0);assert.equal(f.c.state.jobs[0].id,1);
  f=fixture();p=f.c.refreshNow();f.c.refreshController.abort();await p;assert.equal(f.c.workspaceError,'');assert.ok(f.outcomes.includes('cancelled'));assert.equal(f.timers.size,0);
  f=fixture();p=f.c.refreshNow();f.complete();await p;assert.equal(f.c.workspaceError,'');assert.equal(f.c.workspaceLoaded,true);assert.equal(f.timers.size,0);
  f=fixture();p=f.c.refreshNow();f.complete(409,{refresh_required:true,error:'updated'});
  await new Promise(setImmediate);assert.ok(f.timers.has(50));const retry=f.timers.get(50);f.timers.delete(50);retry();
  await new Promise(setImmediate);f.complete();await p;assert.equal(f.c.workspaceError,'');assert.equal(f.timers.size,0);
  f=fixture();p=f.c.refreshNow();f.complete(409,{refresh_required:true,error:'updated'});await new Promise(setImmediate);
  let run=f.timers.get(50);f.timers.delete(50);run();await new Promise(setImmediate);f.complete(409,{refresh_required:true,error:'updated again'});await p;
  assert.equal(f.c.fetchCount,2);assert.equal(f.c.workspaceError,'updated again');assert.equal(f.timers.size,0);
  f=fixture();p=f.c.refreshNow();f.complete(409,{refresh_required:true,error:'updated'});await new Promise(setImmediate);
  f.c.storageOwner='user:other';f.c.refreshEpoch++;run=f.timers.get(50);f.timers.delete(50);run();await p;assert.equal(f.c.fetchCount,1);assert.ok(f.outcomes.includes('cancelled'));
  f=fixture();p=f.c.refreshNow({append:true});f.complete(409,{refresh_required:true,error:'updated'});await p;assert.equal(f.c.workspaceError,'updated');assert.equal(f.timers.has(50),false);
  console.log('PASS slow prompt, 10s deadline, intentional cancellation, preserved cards, bounded first-page resync and scope-safe cancellation');
})().catch(e=>{console.error(e);process.exitCode=1;});
