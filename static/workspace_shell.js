// Opt-in layout reuses the library's actual nodes and permission-aware modules.
const SHELL_SECTIONS=[['continue','继续观看'],['recent','最近添加'],['collections','我的合集'],['updates','订阅更新']];
const SHELL_WORKSPACES=[['notes','随记'],['books','书架'],['live','直播切片'],['subs','追更']];
let shellMenuPopPending=false,shellMenuPopResolve=null;
let workspaceShell={enabled:false,space:'home',mounted:false,navigating:false,owner:'',prefs:null,anchors:new Map(),observer:null,
  collections:[],collectionScope:null,collectionAt:0,collectionLoaded:false,collectionError:'',updatesNear:false};
function shellPreferences(){
  let saved={};try{saved=JSON.parse(lsGet(privateKey('workspaceShell'),'{}'));}catch(_){}
  if(!saved || typeof saved!=='object' || Array.isArray(saved))saved={};
  const keys=SHELL_SECTIONS.map(([key])=>key),order=Array.isArray(saved.order)?[...new Set(saved.order.filter(key=>keys.includes(key)))]:[];
  return {enabled:!!saved.enabled,order:[...order,...keys.filter(key=>!order.includes(key))],
    hidden:Array.isArray(saved.hidden)?saved.hidden.filter(key=>keys.includes(key)):[],
    pins:Array.isArray(saved.pins)?[...new Set(saved.pins.filter(key=>SHELL_WORKSPACES.some(([id])=>id===key)))]:['notes','books']};
}
function saveShellPreferences(){lsSet(privateKey('workspaceShell'),JSON.stringify(workspaceShell.prefs));}
function resetWorkspaceShell(){
  resetShellMenu();
  const s=workspaceShell;s.collectionScope?.controller.abort();s.collectionScope=null;s.collections=[];s.collectionAt=0;s.collectionLoaded=false;s.collectionError='';s.updatesNear=false;
  s.owner=storageOwner;s.allowed=false;s.prefs=shellPreferences();
  const list=document.getElementById('shellCollectionsList');if(list){list.replaceChildren();delete list.dataset.html;}
  // Account and privacy changes must also discard names while requests are offline.
  if(document.getElementById('shellCollections'))document.getElementById('shellCollections').hidden=true;
}
function shellAllowed(){
  return typeof state!=='undefined' && state.features?.workspace_shell===true;
}
function shellRestoreNavigation(){
  const s=workspaceShell;if(s.owner!==storageOwner || !s.prefs)resetWorkspaceShell();
  const params=new URLSearchParams(location.search),ui=params.get('ui');
  s.enabled=shellAllowed() && (ui==='next' || ui!=='classic' && s.prefs.enabled);
  s.space=params.get('space')==='library' || chip!=='all' || query?'library':'home';
}
function shellNavigation(url){
  const s=workspaceShell;if(!s.enabled)return;
  if(query || chip!=='all')s.space='library';
  url.searchParams.set('ui','next');url.searchParams.set('space',s.space);
}
function shellChipChanged(){
  const s=workspaceShell;if(s.enabled && !s.navigating)s.space='library';
}
function enableWorkspaceShell(enabled){
  if(enabled && !shellAllowed())return;
  const s=workspaceShell;if(!s.prefs)resetWorkspaceShell();s.enabled=!!enabled;s.prefs.enabled=s.enabled;saveShellPreferences();
  const url=new URL(location.href);url.searchParams.set('ui',s.enabled?'next':'classic');url.searchParams.delete('space');
  history.replaceState({...history.state},'',url);s.space=chip==='all' && !query?'home':'library';render();
}
function shellGo(space){
  if(space==='add'){openAdd();return;}if(space==='transfers'){openTransfers();return;}if(space==='my'){openShellMenu();return;}
  if(space==='content'){openContentSearch();return;}
  if(space==='files'){if(typeof openFiles==='function')openFiles();return;}
  const s=workspaceShell;s.navigating=true;
  try{const oldQuery=!!query;query='';$('#search').value='';s.space=space==='home'?'home':'library';setChip('all');if(oldQuery)refresh();else render();}
  finally{s.navigating=false;}window.scrollTo(0,0);
}
function shellNode(tag,cls){const node=document.createElement(tag);if(cls)node.className=cls;return node;}
function buildWorkspaceShell(){
  const s=workspaceShell;if(s.mounted)return;s.mounted=true;
  const main=document.querySelector('main'),home=shellNode('div','shell-home-layout');home.id='shellHome';home.hidden=true;
  main.insertBefore(home,document.getElementById('continue'));
  for(const [key,label] of SHELL_SECTIONS){const section=shellNode('section','shell-section');section.id='shell-'+key;section.dataset.section=key;
    if(key==='recent')section.innerHTML='<div class="shell-section-heading"><h2>最近添加</h2><button class="link" onclick="shellGo(\'library\')">浏览全部 →</button></div>';
    if(key==='collections'){section.id='shellCollections';section.innerHTML='<div class="shell-section-heading"><h2>我的合集</h2><button class="link" onclick="openPersonalCollections()">管理合集</button></div><div id="shellCollectionsList" class="shell-collections"></div><p id="shellCollectionMessage" role="status">滚动到这里时读取合集…</p><button class="link" id="shellCollectionRetry" onclick="loadShellCollections(true)" hidden>重新加载</button>';}
    home.append(section);
  }
  const empty=shellNode('section','shell-empty');empty.id='shellHomeEmpty';empty.innerHTML='<h2>从第一条收藏开始</h2><p>添加喜欢的内容，或在下方调整首页栏目。</p><button class="btn" onclick="openAdd()">添加内容</button>';home.append(empty);
  const settings=shellNode('details','shell-settings');settings.id='shellSettings';settings.innerHTML='<summary>调整首页</summary><div id="shellSectionSettings"></div>';home.append(settings);
  for(const id of ['continue','contRead','grid','more','empty','libraryUpdates']){const node=document.getElementById(id),anchor=document.createComment('shell-anchor:'+id);node.before(anchor);s.anchors.set(id,anchor);}
  const aside=shellNode('aside','shell-sidebar');aside.id='shellSidebar';aside.setAttribute('aria-label','工作区导航');document.body.prepend(aside);
  const bottom=shellNode('nav','shell-bottom');bottom.id='shellBottom';bottom.setAttribute('aria-label','底部导航');document.body.append(bottom);
  const quick=shellNode('nav','shell-quick');quick.id='shellQuick';quick.setAttribute('aria-label','常用工作区');document.getElementById('workspaceNav').after(quick);
  if(typeof IntersectionObserver==='function'){
    s.observer=new IntersectionObserver(entries=>{if(!s.enabled || s.space!=='home')return;for(const entry of entries)if(entry.isIntersecting){if(entry.target.id==='shellCollections')loadShellCollections();else{s.updatesNear=true;if(typeof refreshLibraryUpdates==='function')refreshLibraryUpdates();}}},{rootMargin:'200px'});
    s.observer.observe(document.getElementById('shellCollections'));s.observer.observe(document.getElementById('shell-updates'));
  }
}
function shellLayout(home){
  const s=workspaceShell;const targets={continue:'shell-continue',contRead:'shell-continue',grid:'shell-recent',more:'shell-recent',empty:'shell-recent',libraryUpdates:'shell-updates'};
  for(const [id,parent] of Object.entries(targets)){const node=document.getElementById(id),anchor=s.anchors.get(id);
    if(home){const target=document.getElementById(parent);if(node.parentNode!==target)target.append(node);}
    else if(node.parentNode!==anchor.parentNode || node.previousSibling!==anchor)anchor.after(node);
  }
}
function shellWantsUpdates(){const s=workspaceShell;return !s.enabled || s.space==='home' && s.updatesNear && !s.prefs.hidden.includes('updates');}
async function loadShellCollections(force=false){
  const s=workspaceShell;if(!s.enabled || s.space!=='home' || !workspaceLoaded || s.prefs.hidden.includes('collections') || s.collectionScope || !force && Date.now()-s.collectionAt<60000)return;
  const scope=personalCollectionScope();s.collectionScope=scope;s.collectionError='';let timedOut=false;
  const timeout=setTimeout(()=>{timedOut=true;scope.controller.abort();},10000);
  try{
    const data=await personalCollectionApi(scope,'?limit=12&nonempty=1');
    if(s.collectionScope!==scope || !currentCollectionScope(scope))return;
    s.collections=data.items || [];s.collectionAt=Date.now();s.collectionLoaded=true;s.collectionError='';
  }catch(error){if(s.collectionScope===scope && (timedOut || currentCollectionScope(scope))){s.collectionError=timedOut?'合集读取超时，片库仍可使用':'合集暂时无法读取，请重试';s.collectionLoaded=true;s.collectionAt=Date.now();}}
  finally{clearTimeout(timeout);if(s.collectionScope===scope){s.collectionScope=null;renderWorkspaceShell();}}
}
function invalidateShellCollections(){
  const s=workspaceShell;s.collectionScope?.controller.abort();s.collectionScope=null;s.collectionAt=0;s.collectionLoaded=false;s.collections=[];s.collectionError='';
  if(s.enabled)renderWorkspaceShell();
}
function shellPreferenceAction(key,action){
  const focused=document.activeElement?.dataset.shellPref;
  const s=workspaceShell;if(!SHELL_SECTIONS.some(([id])=>id===key))return;
  if(action==='toggle'){s.prefs.hidden=s.prefs.hidden.includes(key)?s.prefs.hidden.filter(id=>id!==key):[...s.prefs.hidden,key];}
  else{const index=s.prefs.order.indexOf(key),next=index+(action==='up'?-1:1);if(next<0 || next>=s.prefs.order.length)return;[s.prefs.order[index],s.prefs.order[next]]=[s.prefs.order[next],s.prefs.order[index]];}
  saveShellPreferences();renderWorkspaceShell();
  if(focused){const target=document.querySelector('[data-shell-pref="'+focused+'"]');if(target && !target.disabled)target.focus({preventScroll:true});else document.querySelector('[data-shell-pref="'+key+'"]')?.focus({preventScroll:true});}
}
function shellPin(key){const focused=document.activeElement?.dataset.shellPin;const s=workspaceShell;if(!SHELL_WORKSPACES.some(([id])=>id===key))return;s.prefs.pins=s.prefs.pins.includes(key)?s.prefs.pins.filter(id=>id!==key):[...s.prefs.pins,key];saveShellPreferences();renderWorkspaceShell();renderShellMenu();if(focused)document.querySelector('[data-shell-pin="'+focused+'"]')?.focus();}
function resetShellMenu(){
  const box=document.getElementById('shellMenu');if(box)box.hidden=true;
  if(history.state?.shellMenu){const next={...history.state};delete next.shellMenu;history.replaceState(next,'',location.href);}
}
function closeShellMenu(){
  const back=!!history.state?.shellMenu;resetShellMenu();
  if(!back)return Promise.resolve();
  shellMenuPopPending=true;const done=new Promise(resolve=>shellMenuPopResolve=resolve);history.back();return done;
}
async function shellMenuThen(action){const owner=storageOwner;await closeShellMenu();if(owner===storageOwner)action();}
function handleShellPopstate(){
  if(shellMenuPopPending){shellMenuPopPending=false;const resolve=shellMenuPopResolve;shellMenuPopResolve=null;resolve?.();return true;}
  const box=document.getElementById('shellMenu');
  if(box && !box.hidden && !history.state?.shellMenu){resetShellMenu();return true;}
  if((!box || box.hidden) && history.state?.shellMenu){openShellMenu(false);return true;}
  return false;
}
function openShellMenu(pushHistory=true){
  let box=document.getElementById('shellMenu');if(!box){box=shellNode('div','sheet-bg');box.id='shellMenu';box.hidden=true;box.innerHTML='<section class="sheet shell-menu"><div class="shell-section-heading"><h2>我的空间</h2><button class="btn plain" onclick="hide(document.getElementById(\'shellMenu\'))">关闭</button></div><div id="shellMenuBody"></div></section>';box.addEventListener('click',event=>{if(event.target===box)hide(box);});document.body.append(box);}
  if(!box.hidden)return;renderShellMenu();if(pushHistory)history.pushState({...history.state,shellMenu:true},'',location.href);else history.replaceState({...history.state,shellMenu:true},'',location.href);box.hidden=false;
}
function renderShellMenu(){
  const body=document.getElementById('shellMenuBody');if(!body)return;const s=workspaceShell;
  body.innerHTML=`${state.features?.content_search?'<button class="btn plain" onclick="shellMenuThen(()=>openContentSearch())">跨内容检索</button>':''}<button class="btn plain" onclick="shellMenuThen(()=>openAccount())">账号与设备</button><button class="btn plain" onclick="shellMenuThen(()=>openPersonalCollections())">我的合集</button><h3>工作区</h3>${SHELL_WORKSPACES.map(([key,label])=>`<div class="shell-menu-workspace"><button class="btn plain" onclick="shellMenuThen(()=>setChip('${key}'))">${label}</button><button class="link" data-shell-pin="${key}" aria-pressed="${s.prefs.pins.includes(key)}" onclick="shellPin('${key}')">${s.prefs.pins.includes(key)?'取消固定':'固定到导航'}</button></div>`).join('')}<button class="link" onclick="shellMenuThen(()=>enableWorkspaceShell(false))">切回原版界面</button>`;
}
function renderWorkspaceShell(){
  const s=workspaceShell;if(!s.prefs || s.owner!==storageOwner)resetWorkspaceShell();
  const allowed=shellAllowed();
  if(!allowed)s.enabled=false;
  else if(!s.allowed)shellRestoreNavigation();
  s.allowed=allowed;
  document.body.classList.toggle('workspace-next',s.enabled);
  const switcher=document.getElementById('shellSwitch');if(switcher)switcher.hidden=!allowed || s.enabled;
  if(!s.enabled){if(s.mounted){shellLayout(false);document.getElementById('shellHome').hidden=true;}document.body.classList.remove('shell-home');return;}
  buildWorkspaceShell();if(query || chip!=='all')s.space='library';
  const home=s.space==='home' && chip==='all' && !query && !selecting;
  document.body.classList.toggle('shell-home',home);shellLayout(home);document.getElementById('shellHome').hidden=!home;
  const nav=(key,label,icon)=>`<button class="shell-nav-button${(key===s.space && chip==='all')?' current':''}" onclick="shellGo('${key}')" ${key===s.space && chip==='all'?'aria-current="page"':''}><span aria-hidden="true">${icon}</span>${label}</button>`;
  const files=state.features?.files && typeof openFiles==='function';
  const common=nav('home','首页','⌂')+nav('library','片库','▦');
  const main=common+nav('add','添加','＋')+(files?nav('files','文件','▤'):nav('transfers','传输','↓'))+nav('my','我的','○');
  const sidebar=`<p class="shell-nav-caption">你的空间</p>${common}${state.features?.content_search?nav('content','跨内容检索','⌕'):''}${nav('transfers','传输中心','↓')}${files?nav('files','文件','▤'):''}<p class="shell-nav-caption">常用工作区</p>${s.prefs.pins.map(key=>`<button class="shell-nav-button${chip===key?' current':''}" onclick="setChip('${key}')">${SHELL_WORKSPACES.find(([id])=>id===key)[1]}</button>`).join('')}${nav('my','更多与设置','…')}<button class="shell-classic" onclick="enableWorkspaceShell(false)">切回原版</button>`;
  for(const [id,html] of [['shellSidebar',sidebar],['shellBottom',main],['shellQuick',s.prefs.pins.map(key=>`<button class="link" onclick="setChip('${key}')">${SHELL_WORKSPACES.find(([id])=>id===key)[1]}</button>`).join('')+'<button class="link" onclick="openShellMenu()">更多</button>']]){const node=document.getElementById(id);if(node.dataset.html!==html){node.innerHTML=html;node.dataset.html=html;}}
  if(!home)return;
  document.getElementById('workspaceTitle').textContent='首页';document.getElementById('workspaceDescription').textContent='接着上次的进度，找回值得再看的内容。';
  const root=document.getElementById('shellHome');
  s.prefs.order.forEach((key,index)=>{const node=document.getElementById(key==='collections'?'shellCollections':'shell-'+key);if(root.children[index]!==node)root.insertBefore(node,root.children[index]);
    const empty=key==='continue'?document.getElementById('continue').hidden && document.getElementById('contRead').hidden:key==='recent'?!document.getElementById('grid').children.length:key==='collections'?s.collectionLoaded && !s.collections.length && !s.collectionError:!s.updatesNear?false:document.getElementById('libraryUpdates').hidden;
    node.hidden=s.prefs.hidden.includes(key) || empty;
  });
  const collectionBox=document.getElementById('shellCollectionsList'),collectionHtml=s.collections.map(item=>`<button class="shell-collection" onclick="openPersonalCollections([],${Number(item.id)})"><b>${esc(item.name)}</b><span>${Number(item.count)||0} 项</span></button>`).join('');
  if(collectionBox.dataset.html!==collectionHtml){collectionBox.innerHTML=collectionHtml;collectionBox.dataset.html=collectionHtml;}
  const message=document.getElementById('shellCollectionMessage');message.textContent=s.collectionError || (!s.collectionLoaded?'接近这里时读取合集…':'');message.hidden=!message.textContent;document.getElementById('shellCollectionRetry').hidden=!s.collectionError;
  document.getElementById('shellHomeEmpty').hidden=s.prefs.order.some(key=>!document.getElementById(key==='collections'?'shellCollections':'shell-'+key).hidden);
  const settings=s.prefs.order.map((key,index)=>`<div class="shell-setting-row"><label><input type="checkbox" data-shell-pref="${key}" ${s.prefs.hidden.includes(key)?'':'checked'} onchange="shellPreferenceAction('${key}','toggle')">${SHELL_SECTIONS.find(([id])=>id===key)[1]}</label><button class="link" data-shell-pref="${key}:up" aria-label="上移${SHELL_SECTIONS.find(([id])=>id===key)[1]}" onclick="shellPreferenceAction('${key}','up')" ${index===0?'disabled':''}>↑</button><button class="link" data-shell-pref="${key}:down" aria-label="下移${SHELL_SECTIONS.find(([id])=>id===key)[1]}" onclick="shellPreferenceAction('${key}','down')" ${index===3?'disabled':''}>↓</button></div>`).join('');
  const settingsBox=document.getElementById('shellSectionSettings');if(settingsBox.dataset.html!==settings){settingsBox.innerHTML=settings;settingsBox.dataset.html=settings;}
  const collection=document.getElementById('shellCollections'),updates=document.getElementById('shell-updates');
  if(workspaceLoaded && !collection.hidden && collection.getBoundingClientRect().top<innerHeight+200)loadShellCollections();
  if(!updates.hidden && updates.getBoundingClientRect().top<innerHeight+200){s.updatesNear=true;refreshLibraryUpdates();}
  if(!s.observer){loadShellCollections();s.updatesNear=true;refreshLibraryUpdates();}
}
