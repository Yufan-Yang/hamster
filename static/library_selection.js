// Selection scope is held only in this open query, never in storage/history.
function newLibrarySelection(){return {mode:'ids',ids:new Set(),exclude:new Set(),targets:[],target:'later',busy:false,error:'',review:null,controller:null,commitBody:null};}
function clearLibrarySelection(v=libraryQueryView){const s=v.selection;if(s)s.controller?.abort();v.selection=null;if(v===libraryQueryView){const root=document.querySelector('[data-lq-selection]');if(root){root.replaceChildren();delete root.dataset.html;}}}
function startLibrarySelection(){const v=libraryQueryView;if(v.pending || v.indexing || !v.snapshot || v.total===null)return;stopLibraryQuery(v);v.epoch++;v.selection=newLibrarySelection();renderLibraryQueryPages();renderLibrarySelection();void loadLibrarySelectionTargets(v,v.selection);}
function cancelLibrarySelection(){const v=libraryQueryView;clearLibrarySelection(v);renderLibraryQueryPages();renderLibrarySelection();scheduleLibraryQuery(v);}
function librarySelectionCount(v=libraryQueryView){const s=v.selection;return !s?0:s.mode==='all'?Math.max(0,v.total-s.exclude.size):s.ids.size;}
function selectedLibraryItem(id){const s=libraryQueryView.selection;return !!s && (s.mode==='all'?!s.exclude.has(id):s.ids.has(id));}
function librarySelectionControl(item){if(!libraryQueryView.selection)return '';return `<label class="lq-pick"><input type="checkbox" data-lq-pick="${Number(item.id)}" onchange="toggleLibrarySelection(${Number(item.id)},this.checked)" aria-label="选择 ${esc(item.title || '未命名内容')}"><span>选择</span></label>`;}
function librarySelectionPageHeader(index){const v=libraryQueryView;if(!v.selection || !v.cache.get(index))return '';return `<div class="lq-page-selection"><button class="btn plain" type="button" onclick="selectLibraryQueryPage(${index})" ${v.selection.busy || v.pending?'disabled':''}>选择当前页（第 ${index+1} 页，${v.cache.get(index).items.length} 项）</button></div>`;}
function changeLibrarySelection(){const s=libraryQueryView.selection;if(!s || s.busy)return false;s.review=null;s.commitBody=null;s.excludedPage=null;s.excludedOffset=0;s.error='';return true;}
function toggleLibrarySelection(id,checked){const s=libraryQueryView.selection;if(!changeLibrarySelection())return;const set=s.mode==='all'?s.exclude:s.ids;if(checked===(s.mode==='all'))set.delete(id);else set.add(id);renderLibrarySelection();}
function selectLibraryQueryPage(index){const v=libraryQueryView,s=v.selection,page=v.cache.get(index);if(!s || !page || !changeLibrarySelection())return;for(const item of page.items){if(s.mode==='all')s.exclude.delete(item.id);else s.ids.add(item.id);}renderLibrarySelection();}
function selectAllLibraryMatches(){const s=libraryQueryView.selection;if(!changeLibrarySelection())return;s.mode='all';s.ids.clear();s.exclude.clear();renderLibrarySelection();}
function setLibrarySelectionTarget(value){const s=libraryQueryView.selection;if(!changeLibrarySelection())return;s.target=value==='later'?'later':Number(value);renderLibrarySelection();}
async function loadLibrarySelectionTargets(v,s){
  if(s.controller || s.busy)return;
  const controller=new AbortController();s.controller=controller;const timeout=setTimeout(()=>controller.abort(),10000);
  try{const response=await fetch('/api/collections?limit=100&offset='+(s.targetOffset || 0),{signal:controller.signal});const data=await readLibraryQueryReply(response);if(!currentLibraryQuery(v) || v.selection!==s || s.controller!==controller)return;if(!response.ok)throw Error(data.error || '合集读取失败');s.targets=[...new Map([...s.targets,...data.items.filter(item=>!item.watch_later)].map(item=>[item.id,item])).values()];s.targetOffset=(s.targetOffset || 0)+data.items.length;s.targetMore=!!data.more;}
  catch(error){if(currentLibraryQuery(v) && v.selection===s && s.controller===controller)s.error='命名合集暂时无法读取，仍可选择稍后看。';}
  finally{clearTimeout(timeout);if(currentLibraryQuery(v) && v.selection===s && s.controller===controller){s.controller=null;renderLibrarySelection();}}
}
function librarySelectionValue(v,s){return {rule:structuredClone(v.rule),snapshot:v.snapshot,selection:s.mode==='all'?{mode:'all',exclude:[...s.exclude].sort((a,b)=>a-b)}:{mode:'ids',ids:[...s.ids].sort((a,b)=>a-b)},target:s.target};}
async function previewLibrarySelection(){
  const v=libraryQueryView,s=v.selection;if(!s || s.busy || !librarySelectionCount())return;
  s.controller?.abort();s.busy=true;s.error='';s.review=null;s.commitBody=null;const value=librarySelectionValue(v,s);s.controller=new AbortController();const timeout=setTimeout(()=>s.controller.abort(),10000);renderLibrarySelection();
  try{const response=await fetch('/api/library/selection/preview',{method:'POST',signal:s.controller.signal,headers:{'Content-Type':'application/json','X-Storage-Owner':encodeURIComponent(v.owner),'X-Expected-Private':String(Number(v.private))},body:JSON.stringify(value)});const data=await readLibraryQueryReply(response);if(!currentLibraryQuery(v) || v.selection!==s)return;if(!response.ok){if(response.status===409)v.pending=true;if(response.status===403){resetPrivateViews();throw Error(data.error || '权限已变化');}throw Error(data.error || '范围核对失败');}s.review=data;s.excludedPage=null;s.excludedOffset=0;s.commitBody={...value,confirmation:data.confirmation,request_id:Array.from(crypto.getRandomValues(new Uint8Array(16)),byte=>byte.toString(16).padStart(2,'0')).join('')};}
  catch(error){if(currentLibraryQuery(v) && v.selection===s)s.error=error.name==='AbortError'?'范围核对超时，请重试。':error.message;}
  finally{clearTimeout(timeout);if(currentLibraryQuery(v) && v.selection===s){s.busy=false;s.controller=null;renderLibrarySelection();renderLibraryQuery();}}
}
async function loadLibraryExcludedPage(offset){
  const v=libraryQueryView,s=v.selection,review=s?.review;
  if(!review || !s.commitBody || s.busy || v.pending || !Number.isInteger(offset) || offset<0 || offset>=review.excluded)return;
  s.controller?.abort();s.busy=true;s.error='';s.controller=new AbortController();const timeout=setTimeout(()=>s.controller.abort(),10000);renderLibrarySelection();
  const {request_id,...value}=s.commitBody;
  try{
    const response=await fetch('/api/library/selection/excluded',{method:'POST',signal:s.controller.signal,headers:{'Content-Type':'application/json','X-Storage-Owner':encodeURIComponent(v.owner),'X-Expected-Private':String(Number(v.private))},body:JSON.stringify({...value,offset})});
    const data=await readLibraryQueryReply(response);if(!currentLibraryQuery(v) || v.selection!==s || s.review!==review)return;
    if(!response.ok){if(response.status===409){v.pending=true;s.review=null;s.commitBody=null;s.excludedPage=null;}if(response.status===403){resetPrivateViews();throw Error(data.error || '权限已变化');}throw Error(data.error || '排除项读取失败');}
    s.excludedPage=data.items;s.excludedOffset=data.offset;
  }catch(error){if(currentLibraryQuery(v) && v.selection===s)s.error=error.name==='AbortError'?'排除项读取超时，请重试。':error.message;}
  finally{clearTimeout(timeout);if(currentLibraryQuery(v) && v.selection===s){s.busy=false;s.controller=null;renderLibrarySelection();renderLibraryQuery();}}
}
async function commitLibrarySelection(){
  const v=libraryQueryView,s=v.selection;if(!s?.review || !s.commitBody || s.busy || v.pending)return;
  s.busy=true;s.error='';s.controller=new AbortController();const timeout=setTimeout(()=>s.controller.abort(),10000);renderLibrarySelection();
  try{const response=await fetch('/api/library/selection/commit',{method:'POST',signal:s.controller.signal,headers:{'Content-Type':'application/json','X-Storage-Owner':encodeURIComponent(v.owner),'X-Expected-Private':String(Number(v.private))},body:JSON.stringify(s.commitBody)});const data=await readLibraryQueryReply(response);if(!currentLibraryQuery(v) || v.selection!==s)return;if(!response.ok){if(response.status===409){v.pending=true;s.review=null;s.commitBody=null;}if(response.status===403){resetPrivateViews();throw Error(data.error || '权限已变化');}throw Error(data.error || '加入合集失败');}const message=`已加入 ${data.added} 项，原有 ${data.already_present} 项`;cancelLibrarySelection();toast(message);}
  catch(error){if(currentLibraryQuery(v) && v.selection===s)s.error=['AbortError','TypeError'].includes(error.name)?'未确认提交结果，可重试；相同请求不会重复加入。':error.message;}
  finally{clearTimeout(timeout);if(currentLibraryQuery(v) && v.selection===s){s.busy=false;s.controller=null;renderLibrarySelection();renderLibraryQuery();}}
}
function renderLibrarySelection(){
  const v=libraryQueryView,root=document.querySelector('[data-lq-selection]');if(!root)return;const s=v.selection;
  const start=document.querySelector('[data-lq-start-selection]');if(start){start.hidden=!!s;start.disabled=v.pending || v.indexing || !v.snapshot || !v.total;}
  let html='';
  if(s){const count=librarySelectionCount(v),review=s.review;
    html=`<div class="lq-selection-actions"><span role="status">${s.mode==='all'?`所有匹配 ${Number(v.total)} 项，排除 ${s.exclude.size} 项`:'逐项选择'} · 已选 ${count} 项</span><button class="btn plain" type="button" onclick="selectAllLibraryMatches()" ${s.busy || v.pending?'disabled':''}>选择所有匹配项（${Number(v.total)} 项）</button><button class="btn plain" type="button" onclick="cancelLibrarySelection()" ${s.busy?'disabled':''}>取消选择</button><label>加入合集<select data-lq-target data-lq-focus="target" onchange="setLibrarySelectionTarget(this.value)" ${s.busy?'disabled':''}><option value="later">稍后看</option>${s.targets.map(item=>`<option value="${Number(item.id)}"${s.target===item.id?' selected':''}>${esc(item.name)}</option>`).join('')}</select></label>${s.targetMore?`<button class="btn plain" type="button" onclick="loadLibrarySelectionTargets(libraryQueryView,libraryQueryView.selection)" ${s.busy?'disabled':''}>加载更多合集</button>`:''}<button class="btn" type="button" data-lq-focus="preview" onclick="previewLibrarySelection()" ${s.busy || !count || v.pending?'disabled':''}>核对范围</button></div><p class="hint">批量选择期间暂停自动更新；提交前会重新核对结果与权限。</p>`;
    if(review)html+=`<section class="lq-review" aria-label="提交前确认"><h3>确认加入「${esc(review.target.name)}」</h3><p>匹配 ${review.matched} 项 · 选择 ${review.selected} 项 · 排除 ${review.excluded} 项</p><p>新增 ${review.will_add} 项 · 已在合集 ${review.already_present} 项</p>${review.excluded?`<details data-lq-exclusions><summary data-lq-focus="excluded-toggle">查看排除项（共 ${review.excluded} 项）</summary><ul>${(s.excludedPage || review.excluded_preview).map(item=>'<li>'+esc(item.title)+'</li>').join('')}</ul>${review.excluded>20?`<div class="lq-selection-actions"><span>第 ${Math.floor((s.excludedOffset || 0)/20)+1} / ${Math.ceil(review.excluded/20)} 页</span><button class="btn plain" type="button" data-lq-focus="excluded-prev" onclick="loadLibraryExcludedPage(${(s.excludedOffset || 0)-20})" ${s.busy || v.pending || !s.excludedOffset?'disabled':''}>上一页排除项</button><button class="btn plain" type="button" data-lq-focus="excluded-next" onclick="loadLibraryExcludedPage(${(s.excludedOffset || 0)+20})" ${s.busy || v.pending || (s.excludedOffset || 0)+20>=review.excluded?'disabled':''}>下一页排除项</button></div>`:''}</details>`:''}<p class="hint">结果、排除范围或目标变化后需重新确认。本次确认五分钟内有效。</p><button class="btn" type="button" data-lq-focus="commit" onclick="commitLibrarySelection()" ${s.busy || v.pending?'disabled':''}>确认加入 ${review.selected} 项</button></section>`;
    if(s.error)html+=`<p role="alert">${esc(s.error)}</p>`;
    if(s.busy)html+='<p role="status">正在处理，请稍候…</p>';
  }
  if(root.dataset.html!==html){
    const active=document.activeElement,inside=root.contains(active),expanded=root.querySelector('[data-lq-exclusions]')?.open;
    if(s && inside && active?.dataset.lqFocus)s.focusKey=active.dataset.lqFocus;
    root.innerHTML=html;root.dataset.html=html;
    const details=root.querySelector('[data-lq-exclusions]');if(details && expanded)details.open=true;
    if(s && !s.busy && (inside || active===document.body)){
      let control=[...root.querySelectorAll('[data-lq-focus]')].find(node=>node.dataset.lqFocus===s.focusKey);
      if(control?.disabled)control=root.querySelector('[data-lq-focus="excluded-toggle"]');
      control?.focus({preventScroll:true});
    }
  }
  document.querySelectorAll('[data-lq-pick]').forEach(input=>{input.checked=selectedLibraryItem(Number(input.dataset.lqPick));input.disabled=!!s?.busy || v.pending;});
}
