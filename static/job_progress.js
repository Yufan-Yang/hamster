// Progress polling updates existing nodes; only structural changes reload library data.
let jobChanges = {cursor:null,generation:null,version:-1,epoch:0,flight:null,timer:null,layoutTimer:null,fallback:false,failures:0};
function jobChangesEligible() {
  return workspaceLoaded && !['books','notes','live','subs'].includes(chip)
    && !(typeof crawlVisible === 'function' && crawlVisible()) && !jobChanges.fallback;
}
function pauseJobChanges() {
  ++jobChanges.epoch;
  clearTimeout(jobChanges.timer); jobChanges.timer=null;
  clearTimeout(jobChanges.layoutTimer); jobChanges.layoutTimer=null;
  jobChanges.flight?.controller.abort(); jobChanges.flight=null;
}
function resetJobChanges() {
  pauseJobChanges();
  jobChanges.cursor=null; jobChanges.generation=null; jobChanges.version=-1;
  jobChanges.fallback=false; jobChanges.failures=0;
}
function acceptJobCursor(data) {
  if (!data?.job_stream || jobChanges.cursor) return;
  jobChanges.cursor=data.job_stream.cursor;
  jobChanges.generation=data.job_stream.generation;
  jobChanges.version=data.job_stream.version;
}
function scheduleJobChanges(immediate=false) {
  clearTimeout(jobChanges.timer); jobChanges.timer=null;
  if (!jobChangesEligible()) return false;
  if (document.hidden) return true;
  const busy=Number(state.task_counts?.active || 0)>0 || state.jobs.some(downloadActive);
  const base=jobChanges.failures ? Math.min(4000,1000*2**(jobChanges.failures-1)) : busy ? 1000 : 1250;
  jobChanges.timer=setTimeout(pollJobChanges,immediate ? 0 : base+Math.random()*50);
  return true;
}
function requestChangedLibrary() {
  if (jobChanges.layoutTimer) return;
  const epoch=jobChanges.epoch;
  const run=()=>{
    if (epoch!==jobChanges.epoch || document.hidden || !jobChangesEligible()) {jobChanges.layoutTimer=null;return;}
    if (workspaceLoading) {jobChanges.layoutTimer=setTimeout(run,100);return;}
    jobChanges.layoutTimer=null;
    resetLibraryMetadata();
    refresh({background:true});
  };
  jobChanges.layoutTimer=setTimeout(run,150);
}
function patchJobProgress(job, cacheProgress=true) {
  if (!Number.isSafeInteger(job.id)) return;
  const text=job.cancel ? '正在取消…' : job.status==='queued' ? '排队中' : STAGES[job.stage] || job.stage || '处理中';
  const progress=Number.isFinite(Number(job.progress)) ? Math.min(100,Math.max(0,Number(job.progress))) : 0;
  document.querySelectorAll('[data-job="'+job.id+'"]').forEach(node=>{
    const status=node.querySelector('.state');
    if (status) status.innerHTML=esc(text)+(progress ? ' '+progress.toFixed(0)+'%' : '')+(job.speed ? '<br>'+esc(job.speed) : '');
    const bar=node.querySelector('.prog > div');
    if (bar) bar.style.width=progress+'%';
    const retry=node.querySelector('.badge.retry');
    if (retry && waitingDownloadRetry(job)) retry.textContent=downloadRetryLabel(job,true);
    if (node.parentElement?.id==='grid') {
      const index=[...node.parentElement.children].indexOf(node);
      // A status/structure change still needs the next render to replace the
      // overlay and action buttons. Do not claim that DOM was already painted.
      if (index>=0) {
        if (!cacheProgress) cardHtml[index]=null;
        else if (cardHtml[index]!=null) cardHtml[index]=card(job);
      }
    }
  });
}
function applyJobChanges(data) {
  const byId=new Map(state.jobs.map(job=>[job.id,job]));
  const removed=new Set(data.removed || []);
  const structural=new Set(data.structural_ids || []);
  let layout=!!data.reset || removed.size>0;
  const previousCounts=JSON.stringify(state.task_counts || null);
  if (data.task_counts) {
    state.task_counts=data.task_counts;
    if (previousCounts!==JSON.stringify(data.task_counts)) layout=true;
  }
  for (const patch of data.changes || []) {
    const job=byId.get(patch.id);
    if (!job || removed.has(patch.id)) continue;
    const status=job.status;
    Object.assign(job,patch);
    if (status!==job.status || structural.has(job.id)) layout=true;
    if (job.status==='done' && status!=='done' && !job.page_item) job.resume_only=true;
    patchJobProgress(job,status===job.status && !structural.has(job.id));
    if (watching?.id===job.id) {
      if (job.status==='done' && status!=='done') openWatch(job.id);
      else if (document.querySelector('#wstatus')) updateWatchStatus();
    }
  }
  if (removed.size) {
    state.jobs=state.jobs.filter(job=>!removed.has(job.id));
    if (watching && removed.has(watching.id)) closeWatch();
    // A removed unit can change a group; do not keep its stale DOM or scope cache.
    resetLibraryPages(); lastBody=''; render();
  }
  if (previousCounts!==JSON.stringify(state.task_counts || null)) renderChips();
  for (const job of state.jobs) if (waitingDownloadRetry(job)) patchJobProgress(job);
  if (layout) requestChangedLibrary();
}
async function pollJobChanges() {
  jobChanges.timer=null;
  if (document.hidden || !jobChangesEligible() || jobChanges.flight) return;
  const owner=storageOwner, privacy=privateViewEpoch, token=privacyToken, epoch=jobChanges.epoch;
  const controller=new AbortController(), flight={controller};jobChanges.flight=flight;
  const timeout=setTimeout(()=>controller.abort(),4000);
  const current=()=>epoch===jobChanges.epoch && owner===storageOwner && privacy===privateViewEpoch && token===privacyToken && !document.hidden;
  try {
    const ordered=[...state.jobs.filter(job=>job.page_item),...state.jobs.filter(job=>!job.page_item)];
    const known=[...new Set(ordered.map(job=>job.id).filter(Number.isSafeInteger))].slice(0,1000);
    const params=new URLSearchParams({known:known.join(',')});
    if (jobChanges.cursor) params.set('cursor',jobChanges.cursor);
    const response=await fetch('/api/jobs/changes?'+params,{signal:controller.signal});
    if (!current()) return;
    if (response.status===404) {jobChanges.fallback=true;schedule();return;}
    const data=await response.json();
    if (!current()) return;
    if (response.status===403) {
      resetJobChanges();clearMainSearchPermission(data.error);refresh();return;
    }
    if (response.status===409) {
      resetJobChanges();resetLibraryPages();state.jobs=[];lastBody='';render();refresh();return;
    }
    if (!response.ok) throw Error('progress unavailable');
    if (data.storage_owner!==owner) {setStorageOwner(data.storage_owner);refresh();return;}
    if (data.disabled) {jobChanges.fallback=true;schedule();return;}
    if (!data.reset && data.generation===jobChanges.generation && data.version<=jobChanges.version) return;
    jobChanges.cursor=data.cursor;jobChanges.generation=data.generation;jobChanges.version=data.version;
    jobChanges.failures=0;
    applyJobChanges(data);
    if (data.more) {clearTimeout(jobChanges.timer);jobChanges.timer=setTimeout(pollJobChanges,50);}
  } catch (error) {
    if (current() && error.name!=='AbortError') jobChanges.failures=Math.min(3,jobChanges.failures+1);
    if (current() && error.name==='AbortError') jobChanges.failures=Math.min(3,jobChanges.failures+1);
  } finally {
    clearTimeout(timeout);
    if (jobChanges.flight===flight) jobChanges.flight=null;
    if (epoch===jobChanges.epoch && !jobChanges.timer) scheduleJobChanges();
  }
}
function resumeJobChanges() {
  pauseJobChanges();jobChanges.failures=0;
  if (!scheduleJobChanges(true)) refresh({background:true});
}
window.addEventListener('online',resumeJobChanges);
