// One bounded page at a time. Progress patches retain the actual input/button nodes.
let transferView=null;
const TRANSFER_TABS=[['all','全部'],['active','进行中'],['queued','等待'],['retry','自动重试'],['failed','失败'],['done','已完成'],['cancelled','已取消']];
const TRANSFER_CODES={queued:'已加入队列',cancelled:'已取消',cancelling:'正在取消',unavailable:'内容或权限已变化',state_changed:'任务状态已变化',version_changed:'任务已更新，请刷新后重试'};
function transferCurrent(view){return transferView===view && view.owner===storageOwner && view.privacy===privateViewEpoch && view.token===privacyToken;}
function resetTransfers(){
  const view=transferView;if(view){clearTimeout(view.timer);view.controller?.abort();}
  transferView=null;
  const box=document.getElementById('transferSheet');if(box){box.hidden=true;box.querySelector('[data-transfer-list]').replaceChildren();box.querySelector('[data-transfer-result]').replaceChildren();}
}
function transferSheet(){
  let box=document.getElementById('transferSheet');if(box)return box;
  box=document.createElement('div');box.id='transferSheet';box.className='sheet-bg';box.hidden=true;
  box.innerHTML=`<section class="sheet transfer-sheet" role="dialog" aria-modal="true" aria-labelledby="transferTitle"><div class="transfer-heading"><h2 id="transferTitle">传输中心</h2><button class="btn plain" data-transfer-close>关闭</button></div>
    <nav class="transfer-tabs" aria-label="任务状态">${TRANSFER_TABS.map(([key,label])=>`<button class="btn plain" data-transfer-tab="${key}">${label}</button>`).join('')}</nav>
    <p data-transfer-error class="form-err" role="alert" hidden></p><div class="transfer-batch"><label><input type="checkbox" data-transfer-all>选择本页</label><span data-transfer-selected></span><button class="btn plain" data-transfer-batch="retry">重试所选</button><button class="btn plain" data-transfer-batch="cancel">取消所选</button></div>
    <div data-transfer-result role="status" aria-live="polite"></div><div data-transfer-list></div><div class="transfer-pages"><button class="btn plain" data-transfer-page="prev">上一页</button><span data-transfer-page-label></span><button class="btn plain" data-transfer-page="next">下一页</button><button class="btn plain" data-transfer-refresh>刷新</button></div></section>`;
  box.addEventListener('click',event=>{
    if(event.target===box || event.target.closest('[data-transfer-close]')){hide(box);return;}
    const view=transferView;if(!view)return;
    const tab=event.target.closest('[data-transfer-tab]');if(tab && !view.busy){view.tab=tab.dataset.transferTab;view.cursor='';view.history=[];showTransferPage(view);return;}
    const open=event.target.closest('[data-transfer-open]');if(open){const id=Number(open.closest('[data-transfer]').dataset.transfer);closeTransfers();openWatch(id);return;}
    const itemAction=event.target.closest('[data-transfer-action]');if(itemAction){runTransferAction(itemAction.dataset.transferAction,[Number(itemAction.closest('[data-transfer]').dataset.transfer)]);return;}
    const batch=event.target.closest('[data-transfer-batch]');if(batch){runTransferAction(batch.dataset.transferBatch,[...view.picked]);return;}
    const page=event.target.closest('[data-transfer-page]');if(page && !view.busy && !view.loadingPage){
      if(page.dataset.transferPage==='next' && view.next){view.history.push(view.cursor);view.cursor=view.next;}
      else if(page.dataset.transferPage==='prev' && view.history.length)view.cursor=view.history.pop();else return;
      showTransferPage(view);return;
    }
    if(event.target.closest('[data-transfer-refresh]'))loadTransfers();
    if(event.target.closest('[data-transfer-failed]'))runTransferAction(view.lastAction,view.results.filter(result=>!result.ok).map(result=>result.id),true);
    if(event.target.closest('[data-transfer-pending]'))submitTransferBatch(view,view.pending);
  });
  box.addEventListener('change',event=>{
    const view=transferView;if(!view)return;
    if(event.target.matches('[data-transfer-all]')){view.picked=new Set(event.target.checked?view.items.map(item=>item.id):[]);renderTransfers();}
    if(event.target.matches('[data-transfer-pick]')){const id=Number(event.target.closest('[data-transfer]').dataset.transfer);if(event.target.checked)view.picked.add(id);else view.picked.delete(id);renderTransfers();}
  });
  document.body.append(box);return box;
}
function closeTransfers(){resetTransfers();}
async function openTransfers(){
  resetTransfers();const box=transferSheet();
  transferView={owner:storageOwner,privacy:privateViewEpoch,token:privacyToken,tab:'all',items:[],counts:{},cursor:'',next:'',history:[],picked:new Set(),results:[],lastAction:'',busy:false,flight:false,error:'',timer:null,controller:null,pending:null};
  box.hidden=false;renderTransfers();await loadTransfers();
}
async function transferApi(view,path,body){
  const controller=new AbortController();view.controller=controller;const timeout=setTimeout(()=>controller.abort(),10000);
  try{
    const response=await fetch('/api/transfers'+path,{signal:controller.signal,cache:'no-store',headers:{'X-Storage-Owner':encodeURIComponent(view.owner),'X-Expected-Private':view.token && state.privacy?.revealed?'1':'0',...(body?{'Content-Type':'application/json'}:{})},...(body?{method:'POST',body:JSON.stringify(body)}:{})});
    const data=await response.json().catch(()=>null);
    if(controller.signal.aborted || !transferCurrent(view))throw new DOMException('视图已变化','AbortError');
    if(response.status===403 || response.status===401 || data && data.storage_owner!==view.owner){resetTransfers();toast('访问权限已变化，请重新打开传输中心');throw new DOMException('访问范围已变化','AbortError');}
    if(!data)throw Error('传输服务暂时不可用，请稍后重试');
    if(!response.ok){const error=Error(data.error || '传输暂时不可用，请重试');error.definite=response.status<500;error.reset=response.status===409 && data.refresh_required;throw error;}return data;
  }finally{clearTimeout(timeout);if(view.controller===controller)view.controller=null;}
}
function scheduleTransfers(view){
  clearTimeout(view.timer);view.timer=null;
  if(!transferCurrent(view) || document.hidden || document.getElementById('transferSheet')?.hidden)return;
  view.timer=setTimeout(()=>loadTransfers(),2000+Math.random()*100);
}
// Navigation and explicit actions take priority over a slow background poll.
function cancelTransferLoad(view){
  if(!view.flight)return;
  view.request=null;view.flight=false;view.controller?.abort();
}
function showTransferPage(view){
  cancelTransferLoad(view);
  view.items=[];view.next='';view.error='';view.actionError='';view.picked.clear();
  document.querySelector('#transferSheet [data-transfer-list]').scrollTop=0;
  loadTransfers(true);
}
async function loadTransfers(navigating=false){
  const view=transferView;if(!view || view.busy || view.flight)return;
  clearTimeout(view.timer);view.flight=true;view.loadingPage=navigating || view.counts.all===undefined;
  const request=view.request={};
  if(view.loadingPage)renderTransfers();
  try{
    const params=new URLSearchParams({state:view.tab,limit:'30'});if(view.cursor)params.set('cursor',view.cursor);
    const data=await transferApi(view,'?'+params);if(!transferCurrent(view) || view.request!==request)return;
    view.items=data.items;view.counts=data.counts;view.next=data.next_cursor;view.error='';
    view.picked=new Set([...view.picked].filter(id=>view.items.some(item=>item.id===id)));
  }catch(error){if(view.request===request && transferCurrent(view) && !document.hidden){if(error.reset){view.items=[];view.counts={};view.cursor='';view.history=[];view.next=null;view.picked.clear();}view.error=error.name==='AbortError'?'加载超时，请重试':error.message;}}
  finally{if(view.request===request){view.flight=false;view.loadingPage=false;if(transferCurrent(view))renderTransfers();scheduleTransfers(view);}}
}
function renderTransfers(){
  const view=transferView,box=document.getElementById('transferSheet');if(!view || !box || box.hidden)return;
  for(const [key,label] of TRANSFER_TABS){const button=box.querySelector(`[data-transfer-tab="${key}"]`);button.textContent=label+' '+(view.counts[key] ?? '');button.setAttribute('aria-pressed',String(view.tab===key));button.disabled=view.busy;}
  const error=box.querySelector('[data-transfer-error]');error.hidden=!(view.actionError || view.error);error.textContent=view.actionError || view.error;
  box.querySelector('[data-transfer-selected]').textContent=`已选 ${view.picked.size} 项`;
  const all=box.querySelector('[data-transfer-all]');all.checked=!!view.items.length && view.picked.size===view.items.length;all.indeterminate=view.picked.size>0 && view.picked.size<view.items.length;all.disabled=view.busy || !view.items.length;
  box.querySelectorAll('[data-transfer-batch]').forEach(button=>{
    button.hidden=!view.picked.size;
    button.disabled=view.busy || !view.picked.size || !!view.pending;
  });
  const list=box.querySelector('[data-transfer-list]'),nodes=new Map([...list.children].filter(node=>node.dataset.transfer).map(node=>[Number(node.dataset.transfer),node]));
  for(const item of view.items){
    let row=nodes.get(item.id);
    if(!row){row=document.createElement('article');row.dataset.transfer=item.id;row.className='transfer-row';row.innerHTML=`<label class="transfer-pick"><input type="checkbox" data-transfer-pick aria-label="选择任务"></label><div class="transfer-content"><h3></h3><p data-transfer-meta></p><progress max="100" aria-label="下载进度"></progress><p data-transfer-detail class="transfer-detail"></p><div class="transfer-row-actions"><button class="btn plain" data-transfer-open>详情</button><button class="btn plain" data-transfer-action="retry">立即重试</button><button class="btn plain" data-transfer-action="cancel">取消</button></div></div>`;}
    nodes.delete(item.id);row.querySelector('h3').textContent=item.title;row.querySelector('input').setAttribute('aria-label','选择 '+item.title);row.querySelector('input').checked=view.picked.has(item.id);row.querySelector('input').disabled=view.busy;
    const status=item.cancel?'正在取消…':waitingDownloadRetry(item)?downloadRetryLabel(item):({queued:'等待下载',linked:'等待源任务',downloading:'正在下载',processing:'正在处理',failed:'下载失败',done:'已完成',cancelled:'已取消'}[item.status] || item.status);
    row.querySelector('[data-transfer-meta]').textContent=[status,STAGES[item.stage] || item.stage,item.speed].filter(Boolean).join(' · ');
    const progress=row.querySelector('progress');progress.value=Math.max(0,Math.min(100,Number(item.progress)||0));progress.hidden=!['downloading','processing'].includes(item.status);
    row.querySelector('[data-transfer-detail]').textContent=item.status==='failed'?item.error:'';
    for(const action of ['retry','cancel']){const button=row.querySelector(`[data-transfer-action="${action}"]`);button.hidden=!item['can_'+action];button.disabled=view.busy || !!view.pending || !!item.cancel && action==='cancel';}
    const position=view.items.indexOf(item);if(list.children[position]!==row)list.insertBefore(row,list.children[position] || null);
  }
  for(const node of nodes.values())node.remove();
  let empty=list.querySelector('.transfer-empty');
  if(view.items.length || view.error){empty?.remove();}else{if(!empty){empty=document.createElement('p');empty.className='transfer-empty';empty.setAttribute('role','status');list.append(empty);}empty.textContent=view.loadingPage || view.counts.all===undefined?'正在读取任务…':'当前状态没有任务';}
  box.querySelector('[data-transfer-page="prev"]').disabled=view.busy || view.loadingPage || !view.history.length;
  box.querySelector('[data-transfer-page="next"]').disabled=view.busy || view.loadingPage || !view.next;
  box.querySelector('[data-transfer-refresh]').disabled=view.busy || !!view.loadingPage;
  box.querySelector('[data-transfer-page-label]').textContent=`第 ${view.history.length+1} 页 · 本页 ${view.items.length} 项`;
  const result=box.querySelector('[data-transfer-result]');
  const resultKey=JSON.stringify([view.results,!!view.pending]);
  if(result.dataset.key!==resultKey){
    result.dataset.key=resultKey;result.replaceChildren();
    if(view.pending){const note=document.createElement('p');note.textContent='连接中断，操作结果尚未确认。重新查询会复用同一操作标识。';result.append(note);const button=document.createElement('button');button.className='btn plain';button.dataset.transferPending='';button.textContent='重新查询操作结果';result.append(button);}
    if(view.results.length){const note=document.createElement('p');note.textContent=`成功 ${view.results.filter(item=>item.ok).length} 项，失败 ${view.results.filter(item=>!item.ok).length} 项`;result.append(note);
      for(const item of view.results.filter(item=>!item.ok)){const line=document.createElement('p');line.textContent=`任务 #${item.id}：${TRANSFER_CODES[item.code] || '暂时无法操作'}`;result.append(line);}
      if(view.results.some(item=>!item.ok)){const button=document.createElement('button');button.className='btn plain';button.dataset.transferFailed='';button.textContent='仅重试失败项';result.append(button);}}
  }
  result.querySelectorAll('button').forEach(button=>button.disabled=view.busy);
}
async function runTransferAction(action,ids,fresh=false){
  const view=transferView;if(!view || view.busy || view.pending || !ids.length)return;
  cancelTransferLoad(view);
  view.busy=true;view.actionError='';clearTimeout(view.timer);renderTransfers();
  try{
    let items=view.items;
    if(fresh){const data=await transferApi(view,'?limit=100&ids='+ids.join(','));if(!transferCurrent(view))return;items=data.items;}
    const versions=new Map(items.map(item=>[item.id,item.updated]));
    const body={action,request_id:Array.from(crypto.getRandomValues(new Uint8Array(16)),byte=>byte.toString(16).padStart(2,'0')).join(''),items:ids.map(id=>({id,version:versions.get(id) ?? 0}))};
    view.lastAction=action;await submitTransferBatch(view,body,true);
  }catch(error){if(transferCurrent(view)){view.actionError=error.message || '操作失败，请重试';view.busy=false;renderTransfers();scheduleTransfers(view);}}
}
async function submitTransferBatch(view,body,alreadyBusy=false){
  if(!transferCurrent(view) || view.busy && !alreadyBusy)return;cancelTransferLoad(view);view.busy=true;view.pending=body;view.error='';view.actionError='';renderTransfers();
  try{const data=await transferApi(view,'/action',body);if(!transferCurrent(view))return;view.pending=null;view.results=data.results;view.picked.clear();}
  catch(error){if(transferCurrent(view)){if(error.definite)view.pending=null;view.actionError=error.name==='AbortError'?'操作超时，请查询操作结果':error instanceof TypeError?'网络连接中断，请查询操作结果':error.message;}}
  finally{view.busy=false;if(transferCurrent(view)){renderTransfers();await loadTransfers();}}
}
document.addEventListener('visibilitychange',()=>{const view=transferView;if(!view)return;if(document.hidden){clearTimeout(view.timer);view.controller?.abort();}else loadTransfers();});
