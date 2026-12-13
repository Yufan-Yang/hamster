// Execute the actual incremental poller with deterministic timers and delayed requests.
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
function fixture(){
  const timers=new Map(),requests=[],nodes=[],events=[];let id=0;
  const c={workspaceLoaded:true,workspaceLoading:false,chip:'all',storageOwner:'user:alice',privateViewEpoch:0,privacyToken:'',
    state:{jobs:[{id:1,status:'downloading',stage:'video',progress:0,page_item:true}],task_counts:{active:1,failed:0,done:0}},
    document:{hidden:false,querySelectorAll:()=>nodes,querySelector:()=>null},window:{addEventListener(){}},
    setTimeout(fn,ms){timers.set(++id,{fn,ms});return id;},clearTimeout(key){timers.delete(key);},
    AbortController,URLSearchParams,Math:Object.assign(Object.create(Math),{random:()=>0}),STAGES:{video:'下载中'},esc:String,watching:null,cardHtml:[],
    downloadActive:j=>['downloading','queued'].includes(j.status),waitingDownloadRetry:()=>false,card:()=>'',
    resetLibraryMetadata(){events.push('metadata');},refresh(){events.push('refresh');},renderChips(){events.push('chips');},
    resetLibraryPages(){events.push('pages');},render(){events.push('render');},lastBody:'',schedule(){events.push('fallback');},
    fetch(url,opts){return new Promise((resolve,reject)=>{requests.push({url,resolve,reject,opts});opts.signal.addEventListener('abort',()=>reject(Object.assign(Error('abort'),{name:'AbortError'})));});}};
  vm.createContext(c);vm.runInContext(fs.readFileSync(require('node:path').join(__dirname,'../static/job_progress.js'),'utf8'),c);
  const state=()=>vm.runInContext('jobChanges',c);
  const run=async()=>{const key=state().timer,t=timers.get(key);assert.ok(t,'poll scheduled');timers.delete(key);await t.fn();};
  const answer=(data,status=200)=>requests.at(-1).resolve({status,ok:status===200,json:async()=>({storage_owner:c.storageOwner,generation:'g',version:1,cursor:'next',changes:[],removed:[],...data})});
  return {c,timers,requests,events,state,run,answer,nodes};
}
(async()=>{
  let f=fixture();let status={innerHTML:''},bar={style:{}},node={querySelector:s=>s==='.state'?status:s==='.prog > div'?bar:null};f.nodes.push(node);
  f.c.acceptJobCursor({job_stream:{cursor:'start',generation:'g',version:0}});f.c.scheduleJobChanges();
  let p=f.run();assert.equal(f.requests.length,1);await f.c.pollJobChanges();assert.equal(f.requests.length,1,'single flight');
  f.answer({changes:[{id:1,status:'downloading',stage:'video',progress:42,speed:'1 MB/s'}],task_counts:{active:1,failed:0,done:0}});await p;
  assert.match(status.innerHTML,/42%/);assert.equal(bar.style.width,'42%');assert.equal(f.events.length,0,'pure progress does not reload or render');assert.ok(f.state().timer,'poll continues after first response');
  for(let n=0;n<600;n++){p=f.run();f.answer({version:n+2,changes:[{id:1,status:'downloading',stage:'video',progress:n%100}],task_counts:{active:1,failed:0,done:0}});await p;}
  assert.equal(f.requests.length,601);assert.deepEqual(f.events,[],'600 progress updates cause zero list refreshes');
  f.c.document.hidden=true;f.c.pauseJobChanges();assert.equal(f.state().timer,null);await f.c.pollJobChanges();assert.equal(f.requests.length,601);
  f.c.document.hidden=false;f.c.resumeJobChanges();assert.equal(f.timers.get(f.state().timer).ms,0);
  p=f.run();f.c.storageOwner='user:bob';f.c.resetJobChanges();await p;assert.equal(f.state().cursor,null);assert.equal(f.c.state.jobs[0].progress,99,'revoked response cannot mutate state');
  f=fixture();f.c.scheduleJobChanges();p=f.run();f.requests[0].reject(Error('offline'));await p;assert.equal(f.state().failures,1);assert.equal(f.timers.get(f.state().timer).ms,1000);
  p=f.run();f.requests[1].reject(Error('offline'));await p;assert.equal(f.timers.get(f.state().timer).ms,2000);
  f.c.resumeJobChanges();assert.equal(f.timers.get(f.state().timer).ms,0);p=f.run();f.answer({reset:true});await p;assert.equal(f.state().failures,0);assert.ok(f.state().layoutTimer);
  f=fixture();f.c.scheduleJobChanges();p=f.run();f.answer({removed:[1],task_counts:{active:0,failed:0,done:0}});await p;assert.equal(f.c.state.jobs.length,0);assert.ok(f.events.includes('render'));assert.ok(f.state().layoutTimer);
  f=fixture();const terminalNode={querySelector:()=>null};terminalNode.parentElement={id:'grid',children:[terminalNode]};f.nodes.push(terminalNode);f.c.cardHtml=['downloading'];
  f.c.applyJobChanges({changes:[{id:1,status:'failed',retry_at:123}],structural_ids:[1]});assert.equal(f.c.cardHtml[0],null,'terminal action layout must still be painted');
  f=fixture();f.c.scheduleJobChanges();p=f.run();f.answer({},404);await p;assert.equal(f.state().fallback,true);assert.ok(f.events.includes('fallback'));assert.equal(f.state().timer,null);
  f=fixture();const revoked=[];f.c.clearMainSearchPermission=error=>{revoked.push(error);f.c.state.jobs=[];};
  f.c.scheduleJobChanges();p=f.run();f.answer({error:'revoked privacy',changes:[{id:1,title:'must not render'}]},403);await p;
  assert.deepEqual(revoked,['revoked privacy']);assert.equal(f.c.state.jobs.length,0);assert.ok(f.events.includes('refresh'));
  console.log('PASS background permission denial clears state before applying any returned changes');
  console.log('PASS continuous progress, zero list renders, single-flight, background pause, scope cancellation, recovery, removals and fallback');
})().catch(e=>{console.error(e);process.exitCode=1;});
