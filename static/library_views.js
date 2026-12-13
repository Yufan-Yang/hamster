// Shared query state for all views. Private rules stay only in this open page.
const LIBRARY_VIEWS=['poster','landscape','table'],LIBRARY_WINDOW=8,LIBRARY_CACHE=50;
const LIBRARY_FIELDS={text:'关键词',q:'标题',type:'类型',source:'来源',author:'作者',added:'添加日期',duration:'时长',size:'大小',subtitles:'字幕',watch:'观看状态',tags:'标签',recent_days:'最近添加'};
const privateLibraryRules=new Map();
function libraryViewPreference(){const value=lsGet(privateKey('libraryView'),'poster');return LIBRARY_VIEWS.includes(value)?value:'poster';}
function newLibraryQuery(){return {enabled:false,owner:storageOwner,privacy:privateViewEpoch,private:!!(privacyToken && state.privacy?.revealed),view:libraryViewPreference(),
  rule:{version:1,filters:{},sort:{field:'added',direction:'desc'}},epoch:0,flight:null,timer:null,cache:new Map(),pages:[],windowStart:0,unitHeight:1000,total:null,revision:null,access:null,indexing:false,pending:false,error:'',collection:null,mode:'exact'};}
let libraryQueryView=newLibraryQuery();
function currentLibraryQuery(v){return v===libraryQueryView && v.owner===storageOwner && v.privacy===privateViewEpoch && v.private===!!(privacyToken && state.privacy?.revealed);}
function activeLibraryQuery(){return libraryQueryView.enabled && currentLibraryQuery(libraryQueryView) && chip==='all' && !(typeof workspaceShell!=='undefined' && workspaceShell.enabled && workspaceShell.space==='home');}
function stopLibraryQuery(v){clearTimeout(v.timer);clearTimeout(libraryQuerySearchInput.timer);v.flight?.controller.abort();v.flight=null;}
function clearLibraryQueryRows(v){if(typeof clearLibrarySelection==='function')clearLibrarySelection(v);v.cache.clear();v.pages=[];v.windowStart=0;v.total=null;v.revision=null;v.access=null;v.indexing=false;v.evaluatedAt=null;v.checkedAt=null;v.firstSignature=null;v.pending=false;document.getElementById('libraryQueryPages')?.replaceChildren();document.querySelectorAll('[data-lq-before],[data-lq-after]').forEach(node=>node.style.height='0px');}
function resetLibraryQuery(){
  const wasEnabled=libraryQueryView.enabled;stopLibraryQuery(libraryQueryView);libraryQueryView.saving?.controller.abort();clearLibraryQueryRows(libraryQueryView);privateLibraryRules.clear();
  if(wasEnabled)document.getElementById('search').value='';
  libraryQueryView=newLibraryQuery();document.body.classList.remove('library-query-active');
  const box=document.getElementById('libraryQueryWorkspace');if(box){box.hidden=true;for(const selector of ['[data-lq-title]','[data-lq-context]','[data-lq-status]','[data-lq-evaluated]','[data-lq-conditions]']){const node=box.querySelector(selector);if(node){node.replaceChildren();delete node.dataset.html;}}const name=box.querySelector('[data-lq-name]');if(name)name.value='';box.querySelector('[data-lq-form]')?.reset();const save=box.querySelector('[data-lq-save]');if(save){save.hidden=true;save.querySelector('button').disabled=false;}}
  const next={...history.state};delete next.libraryQuery;history.replaceState(next,'',location.href);
}
function libraryQueryHistory(value={...history.state}){
  if(!activeLibraryQuery()){delete value.libraryQuery;return value;}
  const v=libraryQueryView,entry={owner:v.owner,private:v.private,pushed:true};
  if(v.private){entry.key=String(v.epoch)+'-'+Date.now();privateLibraryRules.set(entry.key,{rule:v.rule,collection:v.collection});if(privateLibraryRules.size>50)privateLibraryRules.delete(privateLibraryRules.keys().next().value);}
  else {entry.rule=v.rule;entry.collection=v.collection;}
  value.libraryQuery=entry;return value;
}
function libraryQueryNavigation(url){if(activeLibraryQuery())url.searchParams.set('browse','1');else url.searchParams.delete('browse');}
function restoreLibraryQueryNavigation(){
  const entry=history.state?.libraryQuery,params=new URLSearchParams(location.search);
  if(params.get('browse')!=='1'){stopLibraryQuery(libraryQueryView);libraryQueryView.enabled=false;return;}
  const privateView=!!(privacyToken && state.privacy?.revealed);
  const saved=entry?.private?privateLibraryRules.get(entry.key):entry;
  if(entry && (entry.owner!==storageOwner || entry.private!==privateView || !saved)){resetLibraryQuery();return;}
  const rule=saved?.rule || {version:1,filters:{},sort:{field:'added',direction:'desc'}};
  if(typeof workspaceShell!=='undefined' && workspaceShell.enabled)workspaceShell.space='library';
  if(libraryQueryView.enabled && JSON.stringify(libraryQueryView.rule)===JSON.stringify(rule))return;
  stopLibraryQuery(libraryQueryView);if(typeof clearLibrarySelection==='function')clearLibrarySelection();libraryQueryView=newLibraryQuery();libraryQueryView.enabled=true;
  libraryQueryView.rule=structuredClone(rule);libraryQueryView.collection=saved?.collection || null;
  buildLibraryQuery();syncLibraryQueryForm();void loadLibraryQueryPage(0);
}
function leaveLibraryQueryForSearch(){stopLibraryQuery(libraryQueryView);if(typeof clearLibrarySelection==='function')clearLibrarySelection();libraryQueryView.enabled=false;document.body.classList.remove('library-query-active');}
async function openLibraryQuery(rule=null,options={}){
  if(!rule && query && document.getElementById('mainSearchMode').value!=='exact'){toast('组合筛选使用普通关键词；其他搜索方式请在普通片库继续使用。');return;}
  if(!rule && query)rule={version:1,filters:/^[#＃]/.test(query)?{tags:[query.slice(1).trim()]}:{text:query},sort:{field:'added',direction:'desc'}};
  stopLibraryQuery(libraryQueryView);if(typeof clearLibrarySelection==='function')clearLibrarySelection();libraryQueryView=newLibraryQuery();const v=libraryQueryView;v.enabled=true;
  v.returnFocus=document.activeElement;
  v.rule=structuredClone(rule || v.rule);v.collection=options.collectionId?{id:options.collectionId,name:options.collectionName}:null;
  v.mode=document.getElementById('mainSearchMode').value;chip='all';query='';visualSearch=smartSearch=false;document.getElementById('search').value=v.rule.filters?.text || '';
  if(typeof workspaceShell!=='undefined' && workspaceShell.enabled)workspaceShell.space='library';
  const url=new URL(location.href);for(const key of ['tab','q','mode','sort'])url.searchParams.delete(key);
  if(typeof shellNavigation==='function')shellNavigation(url);url.searchParams.set('browse','1');
  history.replaceState({...history.state,scrollY:scrollY},'',location.href);history.pushState(libraryQueryHistory(),'',url);
  buildLibraryQuery();syncLibraryQueryForm();render();await loadLibraryQueryPage(0);
}
function closeLibraryQuery(){
  if(typeof clearLibrarySelection==='function')clearLibrarySelection();
  const pushed=history.state?.libraryQuery?.pushed;stopLibraryQuery(libraryQueryView);libraryQueryView.enabled=false;
  document.getElementById('search').value='';document.getElementById('mainSearchMode').value=libraryQueryView.mode;
  if(pushed){history.back();return;}
  const url=new URL(location.href);url.searchParams.delete('browse');const next={...history.state};delete next.libraryQuery;history.replaceState(next,'',url);render();
}
function buildLibraryQuery(){
  let section=document.getElementById('libraryQueryWorkspace');if(section?.dataset.ready)return;
  if(!section){section=document.createElement('section');section.id='libraryQueryWorkspace';section.className='lq-workspace';section.setAttribute('aria-label','筛选与视图');document.querySelector('.workspace-heading').after(section);}
  if(!libraryQueryView.enabled){if(!section.children.length)section.innerHTML='<button class="btn plain" data-lq-entry onclick="openLibraryQuery()">筛选与视图</button>';return;}
  section.innerHTML=`<button class="btn plain" data-lq-entry onclick="openLibraryQuery()">筛选与视图</button><div data-lq-body hidden>
    <div class="lq-toolbar"><h2 data-lq-title>筛选片库</h2><div class="lq-views" role="group" aria-label="片库视图">${[['poster','海报'],['landscape','横向缩略图'],['table','表格']].map(([key,label])=>`<button class="btn plain" data-lq-view="${key}" onclick="setLibraryQueryView('${key}')">${label}</button>`).join('')}</div><button class="btn plain" onclick="closeLibraryQuery()" aria-label="返回上一工作区">返回</button><button class="btn plain" type="button" data-lq-start-selection onclick="startLibrarySelection()">批量选择</button></div><div class="lq-scope"><p data-lq-context class="hint lq-context"></p><button class="btn plain" data-lq-lock hidden onclick="lockPrivacy()">隐藏私密内容</button></div>
    <details class="lq-filter-details"><summary>组合筛选</summary><form data-lq-form>
      <p class="hint">同一条件内任选其一，不同条件同时满足。关键词使用顶部搜索框，可查标题、简介和字幕。</p>
      <div class="lq-filter-grid"><fieldset><legend>类型</legend>${[['video','视频'],['audio','音频'],['unknown','类型未知']].map(([key,label])=>`<label><input type="checkbox" name="type" value="${key}">${label}</label>`).join('')}</fieldset>
      <fieldset><legend>观看状态</legend>${[['unwatched','未观看'],['in_progress','观看中'],['watched','已看完']].map(([key,label])=>`<label><input type="checkbox" name="watch" value="${key}">${label}</label>`).join('')}</fieldset>
      <label>来源（多项用逗号分隔）<input name="source" maxlength="1000" autocomplete="off"></label><label>作者（多项用逗号分隔）<input name="author" maxlength="1000" autocomplete="off"></label><label>标签（多项用逗号分隔）<input name="tags" maxlength="1000" autocomplete="off"></label>
      <label>字幕<select name="subtitles"><option value="">不限</option><option value="true">有字幕</option><option value="false">无字幕</option></select></label>
      <label>添加日期起（本机时区）<input name="addedMin" type="date"></label><label>添加日期止（含当天）<input name="addedMax" type="date"></label><label>最近几天<input name="recent_days" type="number" min="1" max="36500" step="1"></label>
      ${[['duration','时长（分钟）'],['size','大小（MiB）']].map(([key,label])=>`<fieldset><legend>${label}</legend><div class="lq-range"><label>最小<input name="${key}Min" type="number" min="0" step="any"></label><label>最大<input name="${key}Max" type="number" min="0" step="any"></label></div><label><input name="${key}Unknown" type="checkbox">也包含未知值</label></fieldset>`).join('')}</div>
      <div class="lq-actions"><button class="btn" type="submit">应用筛选</button><button class="btn plain" type="button" onclick="libraryQueryRecipe()">最近 30 天未看的字幕视频</button><button class="btn plain" type="button" onclick="clearLibraryQueryFilters()">清空条件</button></div></form></details>
    <div class="lq-actions"><label>排序<select data-lq-sort onchange="changeLibraryQuerySort()">${[['added','添加日期'],['title','标题'],['duration','时长'],['size','大小'],['author','作者']].map(([key,label])=>`<option value="${key}">${label}</option>`).join('')}</select></label><label>方向<select data-lq-direction onchange="changeLibraryQuerySort()"><option value="desc">降序</option><option value="asc">升序</option></select></label><button class="btn plain" onclick="showLibraryQuerySave()">保存为智能合集</button><button class="btn plain" onclick="openSavedSearches()">常用搜索</button></div>
    <form data-lq-save hidden><label>合集名称<input data-lq-name maxlength="60" required autocomplete="off"></label><button class="btn" type="submit">保存合集</button><button class="btn plain" type="button" onclick="this.closest('form').hidden=true">取消</button></form>
    <p class="hint" data-lq-evaluated></p><div data-lq-selection></div><div class="lq-conditions" data-lq-conditions></div><p class="lq-status" data-lq-status role="status" aria-live="polite"></p><button class="btn plain" data-lq-reload onclick="reloadLibraryQuery()" hidden>刷新筛选结果</button>
    <div id="libraryQueryResults" data-view="poster"><div data-lq-before aria-hidden="true"></div><div id="libraryQueryPages"></div><div data-lq-after aria-hidden="true"></div></div><p data-lq-empty hidden>没有匹配内容。试试移除部分条件，或清空筛选。</p><button class="btn plain" data-lq-more onclick="loadNextLibraryQueryPage()" hidden>加载下一页</button></div>`;
  section.dataset.ready='1';
  section.querySelector('[data-lq-form]').addEventListener('submit',event=>{event.preventDefault();applyLibraryQueryFilters(true);});
  section.querySelector('[data-lq-save]').addEventListener('submit',saveLibraryQueryCollection);
  section.addEventListener('click',event=>{const button=event.target.closest('[data-lq-remove]');if(button)removeLibraryQueryCondition(button.dataset.lqRemove);});
  if(typeof IntersectionObserver!=='undefined'){const observer=new IntersectionObserver(entries=>{if(entries.some(item=>item.isIntersecting) && activeLibraryQuery() && !document.hidden)loadNextLibraryQueryPage();},{rootMargin:'200px'});observer.observe(section.querySelector('[data-lq-more]'));}
}
function syncLibraryQueryForm(){
  const box=document.getElementById('libraryQueryWorkspace');if(!box)return;
  const v=libraryQueryView,f=v.rule.filters || {},form=box.querySelector('[data-lq-form]');form.reset();
  for(const key of ['type','watch'])form.querySelectorAll(`[name="${key}"]`).forEach(input=>input.checked=(f[key] || []).includes(input.value));
  for(const key of ['source','author','tags'])form.elements[key].value=(f[key] || []).join('，');
  form.elements.subtitles.value=typeof f.subtitles==='boolean'?String(f.subtitles):'';form.elements.recent_days.value=f.recent_days || '';
  const localDate=at=>{const date=new Date(at*1000);return [date.getFullYear(),String(date.getMonth()+1).padStart(2,'0'),String(date.getDate()).padStart(2,'0')].join('-');};
  for(const [key,factor] of [['duration',60],['size',1048576]]){for(const bound of ['Min','Max'])form.elements[key+bound].value=f[key]?.[bound.toLowerCase()]===undefined?'':f[key][bound.toLowerCase()]/factor;form.elements[key+'Unknown'].checked=!!f[key]?.unknown;}
  for(const bound of ['Min','Max'])form.elements['added'+bound].value=f.added?.[bound.toLowerCase()]===undefined?'':localDate(f.added[bound.toLowerCase()]);
  document.getElementById('search').value=f.text || '';
  box.querySelector('[data-lq-sort]').value=v.rule.sort?.field || 'added';box.querySelector('[data-lq-direction]').value=v.rule.sort?.direction || 'desc';
}
function libraryQueryFiltersFromForm(){
  const form=document.querySelector('[data-lq-form]');if(!form.reportValidity())return null;
  const filters={},text=document.getElementById('search').value.trim();if(text)filters.text=text;
  for(const key of ['type','watch']){const values=[...form.querySelectorAll(`[name="${key}"]:checked`)].map(input=>input.value);if(values.length)filters[key]=values;}
  for(const key of ['source','author','tags']){const values=[...new Set(form.elements[key].value.split(/[,，\n]/).map(value=>value.trim()).filter(Boolean))];if(values.length)filters[key]=values;}
  if(form.elements.subtitles.value)filters.subtitles=form.elements.subtitles.value==='true';
  if(form.elements.recent_days.value)filters.recent_days=Number(form.elements.recent_days.value);
  for(const [key,factor] of [['duration',60],['size',1048576]]){const range={};for(const bound of ['Min','Max'])if(form.elements[key+bound].value!==''){const value=Number(form.elements[key+bound].value)*factor;range[bound.toLowerCase()]=key==='size'?Math.round(value):value;}if(form.elements[key+'Unknown'].checked)range.unknown=true;if(Object.keys(range).length)filters[key]=range;}
  const added={};for(const bound of ['Min','Max'])if(form.elements['added'+bound].value){const date=new Date(form.elements['added'+bound].value+'T00:00:00');if(bound==='Max')date.setDate(date.getDate()+1);added[bound.toLowerCase()]=date.getTime()/1000-(bound==='Max'?.001:0);}if(Object.keys(added).length)filters.added=added;
  return filters;
}
function showLibraryQueryResults(){const box=document.getElementById('libraryQueryWorkspace');box.querySelector('.lq-filter-details').open=false;const status=box.querySelector('[data-lq-status]');status.tabIndex=-1;status.focus({preventScroll:true});window.scrollTo(0,Math.max(0,scrollY+status.getBoundingClientRect().top-document.querySelector('.topbar').offsetHeight-12));}
function applyLibraryQueryFilters(focusResults=false){const filters=libraryQueryFiltersFromForm();if(filters){replaceLibraryQueryRule({...libraryQueryView.rule,filters});if(focusResults)showLibraryQueryResults();}}
function replaceLibraryQueryRule(rule){const v=libraryQueryView;stopLibraryQuery(v);v.epoch++;v.rule=structuredClone(rule);v.collection=null;clearLibraryQueryRows(v);v.error='';syncLibraryQueryForm();history.replaceState(libraryQueryHistory(),'',location.href);renderLibraryQuery();void loadLibraryQueryPage(0);}
function clearLibraryQueryFilters(){replaceLibraryQueryRule({...libraryQueryView.rule,filters:{}});}
function libraryQueryRecipe(){replaceLibraryQueryRule({version:1,filters:{recent_days:30,watch:['unwatched'],subtitles:true},sort:{field:'added',direction:'desc'}});showLibraryQueryResults();}
function removeLibraryQueryCondition(key){if(!Object.hasOwn(LIBRARY_FIELDS,key))return;const filters={...libraryQueryView.rule.filters};delete filters[key];replaceLibraryQueryRule({...libraryQueryView.rule,filters});}
function changeLibraryQuerySort(){const box=document.getElementById('libraryQueryWorkspace');replaceLibraryQueryRule({...libraryQueryView.rule,sort:{field:box.querySelector('[data-lq-sort]').value,direction:box.querySelector('[data-lq-direction]').value}});}
function setLibraryQueryView(view){if(!LIBRARY_VIEWS.includes(view))return;libraryQueryView.view=view;lsSet(privateKey('libraryView'),view);renderLibraryQueryPages();renderLibraryQuery();}
function libraryQuerySearchInput(immediate=false){
  if(!activeLibraryQuery())return false;
  if(document.getElementById('mainSearchMode').value!=='exact'){leaveLibraryQueryForSearch();return false;}
  clearTimeout(libraryQuerySearchInput.timer);libraryQuerySearchInput.timer=setTimeout(applyLibraryQueryFilters,immediate?0:350);return true;
}
function renderLibraryQuery(){
  if(!currentLibraryQuery(libraryQueryView)){resetLibraryQuery();}
  if(!libraryQueryView.enabled && workspaceLoaded && new URLSearchParams(location.search).get('browse')==='1')restoreLibraryQueryNavigation();
  buildLibraryQuery();const v=libraryQueryView,box=document.getElementById('libraryQueryWorkspace');
  const available=chip==='all' && !(typeof workspaceShell!=='undefined' && workspaceShell.enabled && workspaceShell.space==='home');box.hidden=!available;
  const active=activeLibraryQuery();document.body.classList.toggle('library-query-active',active);box.querySelector('[data-lq-entry]').hidden=active;const body=box.querySelector('[data-lq-body]');if(body)body.hidden=!active;
  box.querySelector('[data-lq-entry]').disabled=!workspaceLoaded;
  for(const option of document.getElementById('mainSearchMode').options)option.disabled=active && option.value!=='exact';
  if(!active){clearTimeout(v.timer);if(v.returnFocus){const focus=v.returnFocus;v.returnFocus=null;queueMicrotask(()=>{const target=focus.isConnected?focus:focus.hasAttribute?.('data-lq-entry')?box.querySelector('[data-lq-entry]'):null;if(target?.getClientRects().length)target.focus({preventScroll:true});});}return;}document.getElementById('mainSearchMode').value='exact';
  // The ordinary library remains in state for Back, but must not duplicate its
  // card nodes behind this window of results.
  const legacy=document.getElementById('grid');if(legacy.childNodes.length){legacy.replaceChildren();legacy.dataset.ids='';cardHtml=[];}
  box.querySelector('[data-lq-title]').textContent=v.collection?.name || '筛选片库';
  box.querySelector('[data-lq-context]').textContent=(v.private?'隐藏内容 · ':'')+(state.admin && !v.private?'管理员的可见片库':state.user?state.user+' 的片库':'当前设备的片库');
  box.querySelector('[data-lq-lock]').hidden=!v.private;
  const formatTime=at=>Number.isFinite(at)?new Date(at*1000).toLocaleString():'';box.querySelector('[data-lq-evaluated]').textContent=v.evaluatedAt?'结果更新于 '+formatTime(v.evaluatedAt)+(v.checkedAt && v.checkedAt!==v.evaluatedAt?' · 最近核对 '+formatTime(v.checkedAt):''):'';
  box.querySelectorAll('[data-lq-view]').forEach(button=>button.setAttribute('aria-pressed',String(button.dataset.lqView===v.view)));
  box.querySelector('[data-lq-status]').textContent=v.error || (v.pending?'结果有更新，请刷新后继续浏览。':v.total===null?'正在读取筛选结果…':`匹配 ${v.total} 项${v.indexing?'（后台更新中）':''} · 已浏览 ${v.pages.length} 页`)+(v.flight?' · 正在读取…':'');
  box.querySelector('[data-lq-reload]').hidden=!v.error && !v.pending;box.querySelector('[data-lq-empty]').hidden=v.total!==0;box.querySelector('[data-lq-empty]').textContent=v.indexing?'数据正在更新，匹配内容可能尚未显示。':'没有匹配内容。试试移除部分条件，或清空筛选。';
  const more=box.querySelector('[data-lq-more]');more.hidden=!v.pages.length || !v.pages.at(-1)?.next;more.disabled=!!v.flight || v.pending;
  const conditions=box.querySelector('[data-lq-conditions]'),html=Object.keys(v.rule.filters || {}).map(key=>`<button class="lq-condition" data-lq-remove="${esc(key)}" aria-label="移除${esc(LIBRARY_FIELDS[key] || key)}条件">${esc(LIBRARY_FIELDS[key] || key)} ×</button>`).join('');if(conditions.dataset.html!==html){conditions.innerHTML=html;conditions.dataset.html=html;}
  if(typeof renderLibrarySelection==='function')renderLibrarySelection();
  if(!v.pages.length && !v.flight && !v.error && workspaceLoaded && !v.startQueued){v.startQueued=true;queueMicrotask(()=>{v.startQueued=false;if(currentLibraryQuery(v) && activeLibraryQuery())void loadLibraryQueryPage(0);});}
}
function libraryQueryMatchReason(rule,item){
  const labels={video:'视频',audio:'音频',unknown:'未知类型',unwatched:'未观看',in_progress:'观看中',watched:'已看完'},parts=[];
  for(const [field,value] of Object.entries(rule.filters || {})){
    const label=LIBRARY_FIELDS[field] || field;
    if(Array.isArray(value))parts.push(label+'：'+value.map(entry=>labels[entry] || entry).join(' 或 '));
    else if(field==='subtitles')parts.push(value?'有字幕':'无字幕');
    else if(field==='recent_days')parts.push('最近 '+value+' 天添加');
    else if(value && typeof value==='object'){
      const number=(at)=>field==='added'?new Date(at*1000).toLocaleString():field==='duration'?dur(at):at+' B';
      const bounds=[];if(value.min!==undefined)bounds.push('至少 '+number(value.min));if(value.max!==undefined)bounds.push('至多 '+number(value.max));
      parts.push(label+'：'+bounds.join(' 且 ')+(value.unknown?(bounds.length?'，或未知':'未知'):''));
    }else parts.push(label+'：'+value);
  }
  return parts.length?'同时满足：'+parts.join('；'):'匹配当前账号有权查看的全部内容';
}
function libraryQueryCard(item,table=false){
  const title=esc(item.title || '未命名内容'),duration=item.duration===null?'未知':dur(item.duration),size=item.size===null?'未知':item.size<1024?item.size+' B':item.size<1048576?(item.size/1024).toFixed(1)+' KiB':(item.size/1048576).toFixed(1)+' MiB';
  const watch={unwatched:'未观看',in_progress:'观看中',watched:'已看完'}[item.watch_state] || '';
  const cover=item.has_cover?`<img ${thumbnailAttributes(item.id)} width="320" height="180" alt="" loading="lazy" onerror="this.hidden=true">`:'<span aria-hidden="true">'+(item.kind==='audio'?'♪':'▶')+'</span>';
  const reason=libraryQueryView.collection?`<details class="lq-match-reason"><summary>命中原因</summary><p>${esc(libraryQueryMatchReason(libraryQueryView.rule,item))}</p></details>`:'';
  const pick=typeof librarySelectionControl==='function'?librarySelectionControl(item):'';
  const open=`<button type="button" class="lq-open card-open" onclick="openWatch(${Number(item.id)})" aria-label="播放 ${title}">${table?title:'播放'}</button>`;
  if(table)return `<tr data-lq-id="${Number(item.id)}" data-job="${Number(item.id)}"><td>${pick}${open}${reason}</td><td>${esc(item.author || '未知')}</td><td>${esc(duration)}</td><td>${esc(size)}</td><td>${item.added===null?'未知':esc(new Date(item.added*1000).toLocaleDateString())}</td><td>${esc(watch)} · ${item.subtitles?'有字幕':'无字幕'}</td></tr>`;
  return `<article class="lq-card" data-lq-id="${Number(item.id)}" data-job="${Number(item.id)}"><div class="lq-cover"><button class="lq-cover-open" type="button" onclick="openWatch(${Number(item.id)})" aria-label="播放 ${title}">${cover}</button></div><div class="lq-card-info">${pick}<h3>${title}</h3><p>${esc(item.author || '作者未知')}</p><p>${esc(duration)} · ${esc(size)}</p><p>${esc(watch)} · ${item.subtitles?'有字幕':'无字幕'}</p>${open}${reason}</div></article>`;
}
function renderLibraryQueryPages(){
  const v=libraryQueryView;if(!activeLibraryQuery())return;
  const root=document.getElementById('libraryQueryPages'),results=document.getElementById('libraryQueryResults');results.dataset.view=v.view;
  const keep=new Set(),end=Math.min(v.pages.length,v.windowStart+LIBRARY_WINDOW);const focus=document.activeElement?.closest('[data-lq-id]')?.dataset.lqId;
  for(const child of [...root.children]){const index=Number(child.dataset.lqPage);if(index<v.windowStart || index>=end)child.remove();}
  for(let index=v.windowStart;index<end;index++){
    const data=v.cache.get(index);
    let page=root.querySelector(`[data-lq-page="${index}"]`);if(!page){page=document.createElement('div');page.dataset.lqPage=index;page.className='lq-page';}keep.add(page);
    if(!data){page.style.height=v.unitHeight+'px';page.textContent='正在读取这一页…';page.dataset.key='';void fetchLibraryQueryWindow(index);}
    else{page.style.height='';const key=v.view+':'+!!v.selection+':'+(v.collection?.id || '')+':'+JSON.stringify(data.items);if(page.dataset.key!==key){const cards=data.items.map(item=>libraryQueryCard(item,v.view==='table')).join('');const header=typeof librarySelectionPageHeader==='function'?librarySelectionPageHeader(index):'';page.innerHTML=header+(v.view==='table'?'<div class="lq-table-scroll" tabindex="0" aria-label="表格可横向滚动"><table><thead><tr><th>标题</th><th>作者</th><th>时长</th><th>大小</th><th>添加日期</th><th>观看与字幕</th></tr></thead><tbody>'+cards+'</tbody></table></div>':cards);page.dataset.key=key;}}
    const position=index-v.windowStart;if(root.children[position]!==page)root.insertBefore(page,root.children[position] || null);
  }
  for(const child of [...root.children])if(!keep.has(child))child.remove();
  const full=[...root.children].find(page=>v.cache.get(Number(page.dataset.lqPage))?.items.length===30);if(full?.offsetHeight)v.unitHeight=full.offsetHeight;
  results.querySelector('[data-lq-before]').style.height=(v.windowStart*v.unitHeight)+'px';results.querySelector('[data-lq-after]').style.height=(Math.max(0,v.pages.length-end)*v.unitHeight)+'px';
  if(typeof renderLibrarySelection==='function')renderLibrarySelection();
  if(focus && !document.activeElement?.closest('[data-lq-id]'))root.querySelector(`[data-lq-id="${Number(focus)}"] button`)?.focus({preventScroll:true});
}
async function fetchLibraryQueryWindow(index){if(!activeLibraryQuery() || libraryQueryView.flight || libraryQueryView.pending || libraryQueryView.error)return;await loadLibraryQueryPage(index,{old:true});}
function libraryQueryScroll(){
  if(!activeLibraryQuery())return;const v=libraryQueryView,results=document.getElementById('libraryQueryResults');if(!results || v.pages.length<=LIBRARY_WINDOW)return;
  const top=scrollY+results.getBoundingClientRect().top,visible=Math.max(0,Math.floor((scrollY-top)/Math.max(1,v.unitHeight))),start=Math.max(0,Math.min(v.pages.length-LIBRARY_WINDOW,visible-2));
  if(start!==v.windowStart){v.windowStart=start;renderLibraryQueryPages();}
}
function fillLibraryQueryViewport(){
  if(!activeLibraryQuery() || document.hidden || watching || rd.id || visibleModals().length)return;
  const v=libraryQueryView,button=document.querySelector('[data-lq-more]');
  if(!v.flight && !v.pending && !v.error && button && !button.hidden && button.getBoundingClientRect().top<innerHeight+200)void loadNextLibraryQueryPage();
}
let libraryQueryScrollFrame=false;
window.addEventListener('scroll',()=>{if(libraryQueryScrollFrame)return;libraryQueryScrollFrame=true;requestAnimationFrame(()=>{libraryQueryScrollFrame=false;libraryQueryScroll();});},{passive:true});
window.addEventListener('resize',()=>{if(activeLibraryQuery())renderLibraryQueryPages();});
function scheduleLibraryQuery(v){clearTimeout(v.timer);if(currentLibraryQuery(v) && activeLibraryQuery() && !v.selection && !document.hidden)v.timer=setTimeout(()=>loadLibraryQueryPage(0,{poll:true}),5000);}
document.addEventListener('visibilitychange',()=>{if(document.hidden){clearTimeout(libraryQueryView.timer);clearTimeout(libraryQuerySearchInput.timer);}else if(activeLibraryQuery() && !libraryQueryView.selection){if(document.getElementById('search').value.trim()!==(libraryQueryView.rule.filters.text || ''))libraryQuerySearchInput(true);else void loadLibraryQueryPage(0,{poll:true});}});
async function loadLibraryQueryPage(index,{poll=false,old=false}={}){
  const v=libraryQueryView;if(!currentLibraryQuery(v) || !v.enabled || v.flight)return;
  if(!workspaceLoaded || storageOwner==='unidentified')return;
  const cursor=index?v.pages[index-1]?.next:'';if(index && !cursor)return;
  const request={controller:new AbortController(),epoch:v.epoch};v.flight=request;renderLibraryQuery();
  const timeout=setTimeout(()=>request.controller.abort(),10000);
  try{
    const response=await fetch('/api/library/query',{method:'POST',body:JSON.stringify({rule:v.rule,limit:30,...(cursor?{cursor}:{})}),signal:request.controller.signal,headers:{'Content-Type':'application/json','X-Storage-Owner':encodeURIComponent(v.owner),'X-Expected-Private':String(Number(v.private))}});
    const data=await readLibraryQueryReply(response);if(!currentLibraryQuery(v) || request.epoch!==v.epoch)return;
    if(response.status===403){resetPrivateViews();toast('账号或权限已变化，请重新打开筛选。');return;}
    if(response.status===409){v.pending=true;throw Error(data.error || '结果已变化，请刷新');}
    if(!response.ok)throw Error(data.error || '筛选结果读取失败');
    if(data.storage_owner!==v.owner)throw Error('账号已变化');
    if(index===0)v.checkedAt=data.evaluated_at;
    if(poll && !data.library_updated && !!v.indexing===!!data.indexing && v.revision===data.revision && v.access===data.access_scope && v.total===data.total && v.firstSignature===JSON.stringify(data.items)){v.error='';return;}
    if(poll && v.pages.length>1 && data.access_scope===v.access){v.pending=true;v.error='';return;}
    // A new revision can be caused by an unrelated download or index update.
    // Refresh the cursor and selection snapshot without detaching unchanged buttons.
    const reusePage=poll && index===0 && v.pages.length===1 && !v.selection &&
      v.access===data.access_scope && v.firstSignature===JSON.stringify(data.items);
    if(!reusePage && (poll || !old && index===0))clearLibraryQueryRows(v);
    v.rule=data.rule;v.total=data.total;v.indexing=!!data.indexing;v.revision=data.revision;v.access=data.access_scope;v.snapshot=data.snapshot;if(index===0){v.evaluatedAt=data.evaluated_at;v.checkedAt=data.evaluated_at;}v.error='';v.pending=!!data.library_updated;
    v.cache.set(index,{items:data.items});v.pages[index]={next:data.next_cursor,count:data.items.length};
    if(index===0)v.firstSignature=JSON.stringify(data.items);
    if(v.cache.size>LIBRARY_CACHE){const removable=[...v.cache.keys()].find(key=>key<v.windowStart-2 || key>v.windowStart+LIBRARY_WINDOW+2);if(removable!==undefined)v.cache.delete(removable);}
    if(!old && index>=v.windowStart+LIBRARY_WINDOW)v.windowStart=index-LIBRARY_WINDOW+1;
    renderLibraryQueryPages();history.replaceState(libraryQueryHistory(),'',location.href);
  }catch(error){if(currentLibraryQuery(v) && request.epoch===v.epoch)v.error=error.name==='AbortError'?'筛选读取超时，请重试。':error.message;}
  finally{clearTimeout(timeout);if(currentLibraryQuery(v) && v.flight===request){v.flight=null;if(old && !v.error)renderLibraryQueryPages();renderLibraryQuery();scheduleLibraryQuery(v);if(!poll && !old && !v.error)requestAnimationFrame(fillLibraryQueryViewport);}}
}
function loadNextLibraryQueryPage(){const v=libraryQueryView;if(activeLibraryQuery() && !v.flight && !v.pending && v.pages.at(-1)?.next)return loadLibraryQueryPage(v.pages.length);}
function reloadLibraryQuery(){const v=libraryQueryView;stopLibraryQuery(v);v.epoch++;clearLibraryQueryRows(v);v.error='';void loadLibraryQueryPage(0);}
function showLibraryQuerySave(){const form=document.querySelector('[data-lq-save]');form.hidden=false;form.querySelector('input').focus();}
async function readLibraryQueryReply(response){try{return await response.json();}catch{throw Error(response.status===413?'筛选条件太多，请减少选择。':'服务暂时无法响应，请稍后重试。');}}
async function saveLibraryQueryCollection(event){
  event.preventDefault();const v=libraryQueryView,form=event.currentTarget;if(!currentLibraryQuery(v) || !form.reportValidity())return;
  const button=form.querySelector('button');if(v.saving)return;const saving={controller:new AbortController(),epoch:v.epoch};v.saving=saving;button.disabled=true;
  try{const response=await fetch('/api/library/collections',{method:'POST',signal:saving.controller.signal,headers:{'Content-Type':'application/json','X-Expected-Private':String(Number(v.private))},body:JSON.stringify({name:form.querySelector('input').value.trim(),rule:v.rule,expected_private:v.private})});const data=await readLibraryQueryReply(response);if(!currentLibraryQuery(v))return;if(!response.ok)throw Error(data.error || '合集保存失败');if(saving.epoch!==v.epoch){toast('合集已保存，当前筛选条件已改变');return;}v.collection={id:data.item.id,name:data.item.name};form.hidden=true;form.querySelector('input').value='';toast(data.created?'已保存智能合集':'这个条件已保存');renderLibraryQueryPages();renderLibraryQuery();}
  catch(error){if(currentLibraryQuery(v) && error.name!=='AbortError')toast(error.message);}finally{if(currentLibraryQuery(v) && v.saving===saving){v.saving=null;button.disabled=false;}}
}
