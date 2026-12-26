let fileDialog = null;
function dismissFileStep() {
  return fileDialog?.dismissStep?.() || false;
}
function closeFiles() {
  if (fileDialog) {
    const dialog = fileDialog;
    fileDialog = null;
    dialog.close();
    dialog.remove();
  }
}
async function openFiles(jobId=null,part=0) {
  closeFiles();
  const owner = storageOwner, epoch = privateViewEpoch;
  const dialog = fileDialog = document.createElement('dialog');
  dialog.className = 'file-browser file-manager';
  dialog.setAttribute('aria-label','文件');
  dialog.innerHTML = `<header>
    <strong>个人文件</strong><button data-layout>网格</button><button data-close>关闭</button>
    </header>
    <div class="file-locations">
      <nav aria-label="文件位置"></nav>
      <details class="file-tree"><summary>目录树</summary><div></div></details>
    </div>
    <div class="file-body">
      <main><div class="file-path"></div><div class="file-items"></div><button data-more hidden>加载更多</button></main>
      <aside aria-label="文件详情" hidden></aside>
    </div><p role="status">读取中…</p>`;
  document.body.append(dialog);
  const find = s => dialog.querySelector(s);
  const items=find('.file-items'), side=find('aside'), status=find('[role=status]'), more=find('[data-more]');
  const sameView = () => fileDialog===dialog && owner===storageOwner && epoch===privateViewEpoch;
  const current = () => sameView() && items.isConnected;
  let root, parent, mode, cursor, generation=0, operations=[], moving=null, pages=0, parentFolder=null;
  let previousList=null, listing=null;
  const tree=find('.file-tree'), nav=find('nav');
  const dateFormat=new Intl.DateTimeFormat('zh-CN',{year:'numeric',month:'2-digit',day:'2-digit'});
  function sizeLabel(n) {
    const units=['B','KB','MB','GB','TB'];
    let i=0;
    while(n>=1024 && i<units.length-1) {n/=1024;i++;}
    return Number(n.toFixed(1))+' '+units[i];
  }
  function button(label, fn, cls='') {
    const b=document.createElement('button');
    if (cls) b.className=cls;
    b.textContent=label;
    b.onclick=fn;
    return b;
  }
  function group(cls,...children) {
    const el=document.createElement('div');
    el.className=cls;
    el.append(...children);
    return el;
  }
  function tools(label,actions) {
    const menu=document.createElement('details');
    menu.className='file-tools';
    const toggle=document.createElement('summary');
    toggle.textContent=label;
    menu.append(toggle,actions);
    return menu;
  }
  function dismissMenus(except=null) {
    for (const menu of dialog.querySelectorAll('details[open]')) {
      if(menu!==except) menu.open=false;
    }
  }
  dialog.addEventListener('click',e=>{
    const menu=e.target.closest('details');
    if(menu?.matches('.file-tools') && e.target.closest('button')) menu.open=false;
    dismissMenus(menu);
  });
  dialog.addEventListener('click',e=>{
    if(side.querySelector('[data-dismiss]:disabled') && e.target.closest('.file-locations,main')) {
      e.preventDefault();e.stopPropagation();
      status.textContent='正在处理文件，请稍候';
      return;
    }
    if(!selectingFiles || !chosen.size || !e.target.closest('nav button,.file-tree,.file-crumbs button,.folder .file-name')) return;
    e.preventDefault();e.stopPropagation();
    status.textContent='已选择 '+chosen.size+' 项，请先完成批量操作或取消多选';
  },true);
  dialog.dismissStep=()=>{
    const open=find('details[open]');
    if(open) {dismissMenus();open.querySelector('summary').focus();return true;}
    if(!side.hidden) {
      const close=side.querySelector('.file-collapse,.file-pane-title button,[data-dismiss]');
      if(close?.dataset.completed) return false;
      if(close) {close.click();return true;}
    }
    if(moving) {cancelDestination();return true;}
    if(selectingFiles) {toggleSelection();return true;}
    if(previousList) {restoreList(previousList);return true;}
    if(parentFolder!==null && !jobId) {
      const child=parent;
      load('folder',parentFolder).then(()=>{
        const row=Array.from(items.children).find(el=>el.dataset.file===String(child));
        row?.querySelector('.file-name')?.focus();
      });
      return true;
    }
    return false;
  };
  dialog.oncancel=e=>{
    e.preventDefault();
    if(!dismissFileStep()) closeFiles();
  };
  find('[data-close]').onclick=closeFiles;
  find('[data-layout]').onclick=e=>{e.currentTarget.textContent=items.classList.toggle('tiles')?'列表':'网格';};
  dialog.showModal();
  function showPanel(label,...children) {
    const close=button('收起',()=>{side.hidden=true;side.replaceChildren();});
    side.replaceChildren(group('file-pane-title',label,close),...children);
    side.hidden=false;
    side.scrollTop=0;
    side.scrollIntoView({block:'nearest'});
    close.focus({preventScroll:true});
  }
  async function read(url, options={}) {
    const r=await fetch(url,{cache:'no-store',...options});
    if (!r.ok) throw Error();
    const data=await r.json();
    if (!current() || (data.storage_owner && data.storage_owner!==owner)) throw Error();
    return data;
  }
  function failed() {
    if (!current()) return;
    // Reopen the read-only entry point, never repeat a write whose outcome is unknown.
    const message=document.createElement('p');
    message.setAttribute('role','alert');
    message.textContent='暂时无法读取文件，请确认目录和连接可用后重试。';
    const retry=button('重新读取',()=>{if(sameView()) openFiles(jobId,part);},'file-primary');
    find('[data-layout]').hidden=true;
    dialog.replaceChildren(find('header'),message,retry);
    retry.focus();
  }
  function duplicatePanel() {
    const volume=root.id,panel=document.createElement('section'),message=document.createElement('p');
    panel.append(message);
    showPanel('重复文件',panel);
    message.textContent='正在筛选大小相同的文件…';
    async function refresh(method='GET',after='') {
      if(!current() || !panel.isConnected || root.id!==volume) return;
      try {
        const data=await read('/api/files/'+volume+'/duplicates?after='+encodeURIComponent(after),{method});
        if(!panel.isConnected || root.id!==volume) return;
        const stat=data.status;
        if(stat.state==='running') {
          message.textContent='核对完整文件 · '+stat.checked+' / '+(stat.total??'…');
          setTimeout(()=>refresh(),1200);
          return;
        }
        if(stat.state!=='done') {message.textContent='检查中断，请重新检查。';return;}
        message.textContent='已核对 '+stat.checked+' 个候选文件，跳过 '+stat.skipped+' 个。仅列出大小和 SHA-256 一致的文件，不会自动删除。';
        if(!after && !data.groups.length && !data.next) message.append(' 未发现完全重复的文件。');
        for(const group of data.groups) {
          const block=document.createElement('section'),label=document.createElement('p');
          label.textContent=group.count+' 份 · '+group.size.toLocaleString()+' 字节 · SHA-256 '+group.sha;
          label.style.overflowWrap='anywhere';
          block.append(label);
          for(const item of group.items) block.append(button(item.name,async()=>{
            await load('folder',item.parent);
            if(current() && root.id===volume) status.textContent='已定位目录 · '+item.name;
          }));
          if(group.items.length<group.count) block.append('仅显示前 20 份');
          panel.append(block);
        }
        if(data.next) {
          const more=button('更多重复组',()=>{more.remove();refresh('GET',data.next);});
          panel.append(more);
        }
      } catch {if(panel.isConnected) message.textContent='无法核对文件，请稍后重试。';}
    }
    refresh('POST');
  }
  function recycleAction(container,item,kind,input=null) {
    const volume=root.id;
    let name,requestId;
    const action=button(kind==='trash'?'确认移入回收站':'恢复文件',async()=>{
      if (!current() || !container.isConnected || volume!==root.id || action.disabled) return;
      if (!requestId || name!==input?.value) {
        name=input?.value;
        requestId=Array.from(crypto.getRandomValues(new Uint8Array(16)),v=>v.toString(16).padStart(2,'0')).join('');
      }
      action.disabled=true;
      try {
        const r=await fetch('/api/files/'+volume+'/operations',{method:'POST',headers:{'Content-Type':'application/json'},
          body:JSON.stringify({kind,id:item.id,version:item.version,name,request_id:requestId})});
        const result=await r.json();
        if(!current() || !container.isConnected || volume!==root.id) return;
        if(!r.ok) {status.textContent=result.error || '文件不可用';return;}
        await load('folder',kind==='restore'?item.parent:parent);
        if(current() && volume===root.id) status.textContent=kind==='trash'?'已移入回收站，保留 30 天':'文件已恢复';
      } catch {
        if(current() && container.isConnected) status.textContent='结果尚未确认，请重试以核对。';
      } finally {action.disabled=false;}
    });
    container.append(action);
  }
  async function recyclePanel(item=null) {
    const panel=document.createElement('section');
    showPanel(item?'移入回收站':'文件回收站',panel);
    panel.textContent='读取中…';
    try {
      const data=await read('/api/files/'+root.id+'/recycle'+(item?'/preview/'+item.id:''));
      if (!panel.isConnected) return;
      if(item) {
        if(data.version!==item.version) {panel.textContent='文件已变化，请刷新。';return;}
        panel.textContent=data.name+' · 1 个文件。'+(data.referenced?'存在关联或共享引用，请从视频详情管理。':
          '未发现共享引用。移入回收站后保留 30 天，暂不释放空间。到期预计释放 '+data.estimated.toLocaleString()+' 字节。');
        if(!data.referenced) recycleAction(panel,item,'trash');
        panel.append(button('取消',()=>detail(item)));
      } else {
        panel.textContent=data.items.length?'恢复到原目录，重名时可修改文件名。':'文件回收站为空';
        for(const row of data.items) {
          const block=document.createElement('p'),input=document.createElement('input');
          input.value=row.name;
          input.setAttribute('aria-label','恢复名称');
          block.textContent=row.size.toLocaleString()+' 字节 · '+new Date(row.expires*1000).toLocaleDateString()+' 到期';
          block.append(input);
          recycleAction(block,row,'restore',input);
          panel.append(block);
        }
      }
    } catch {if(panel.isConnected) panel.textContent='无法读取回收站，请重新打开。';}
  }
  function uploadPanel() {
    const volume=root.id,destination=parent || volume;
    const picker=document.createElement('input'),info=document.createElement('p'),meter=document.createElement('progress');
    picker.type='file';picker.setAttribute('aria-label','选择上传文件');
    info.textContent='断线或暂停后，回到同一目录重新选择原文件即可续传。未完成的上传保留 24 小时。';
    meter.hidden=true;
    let controller;
    const pause=button('暂停上传',()=>controller?.abort());
    pause.hidden=true;
    const submit=button('开始上传',async()=>{
      const file=picker.files[0];
      if(!file || submit.disabled || !current()) return;
      controller=new AbortController();
      const signal=controller.signal;
      const active=()=>current() && picker.isConnected && !signal.aborted;
      const api=async(url,options)=>{
        if(!active()) throw Error('已暂停');
        const r=await fetch(url,{cache:'no-store',signal,...options});
        const result=await r.json();
        if(!r.ok) {
          if(r.status===404 || result.error?.includes('已过期')) localStorage.removeItem(storageKey);
          throw Error(result.error || '上传不可用，请重新选择文件');
        }
        return result;
      };
      const signature=JSON.stringify([owner,volume,destination,file.name,file.size,file.lastModified]);
      const storageKey='file-upload-'+new FileSHA256().update(new TextEncoder().encode(signature)).hex();
      picker.disabled=submit.disabled=true;
      meter.hidden=pause.hidden=false;
      meter.max=file.size || 1;meter.value=0;
      info.textContent='正在预留磁盘空间…';
      try {
        const id=localStorage.getItem(storageKey) || Array.from(crypto.getRandomValues(new Uint8Array(16)),v=>v.toString(16).padStart(2,'0')).join('');
        localStorage.setItem(storageKey,id);
        const url='/api/files/'+volume+'/uploads/'+id;
        const post=body=>api(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
        const saved=await post({name:file.name,size:file.size,parent:destination});
        const hash=new FileSHA256();
        for(let pos=0;pos<file.size;pos+=saved.block) {
          if(!active()) return;
          info.textContent=(pos<saved.offset?'核对已上传部分':'上传中')+' · '+Math.floor(pos/file.size*100)+'%';
          const bytes=new Uint8Array(await file.slice(pos,pos+saved.block).arrayBuffer());
          hash.update(bytes);
          const sha=new FileSHA256().update(bytes).hex();
          if(pos<saved.offset) {
            if(saved.hashes[pos/saved.block]!==sha) {
              localStorage.removeItem(storageKey);
              throw Error('已上传部分与所选文件不同，再次开始将新建上传。');
            }
          } else {
            const result=await api(url,{method:'PUT',headers:{'Upload-Offset':String(pos),'X-Chunk-SHA256':sha},body:bytes});
            if(result.offset!==pos+bytes.length || result.sha!==sha) throw Error('分块确认失败');
          }
          meter.value=pos+bytes.length;
        }
        info.textContent='正在核对完整文件…';
        pause.hidden=true;
        const sha=hash.hex();
        let result=await post({finish:true,sha,background:true});
        while(result.state==='checking') {
          if(!active()) return;
          meter.value=result.checked;
          info.textContent='后台校验中 · '+Math.floor(result.checked/Math.max(1,result.size)*100)+'% · 可关闭页面';
          await new Promise(resolve=>setTimeout(resolve,1200));
          result=await api(url,{method:'GET'});
        }
        if(result.state==='failed') throw Error(result.error || '校验中断，请重试');
        if(result.sha!==sha || result.state!=='done') throw Error('完整文件校验失败');
        localStorage.removeItem(storageKey);
        if(active()) {
          await load('folder',destination);
          if(current() && root.id===volume) status.textContent='已上传并校验 · '+file.name;
        }
      } catch(error) {
        info.textContent=signal.aborted?'已暂停，可继续上传。':error instanceof TypeError?'连接中断，请继续上传。':error.message;
      } finally {
        submit.disabled=picker.disabled=false;
        pause.hidden=true;submit.textContent='继续上传';
      }
    });
    picker.onchange=()=>{submit.disabled=!picker.files.length;submit.textContent='开始上传';};
    submit.disabled=true;
    submit.className='file-primary';
    showPanel('上传文件',picker,info,meter,submit,pause);
  }
  function historyPanel() {
    const volume=root.id;
    const filter=document.createElement('select'), list=document.createElement('div');
    const labels={trash:'移入回收站',restore:'恢复文件',upload:'上传',copy:'复制',transfer:'跨目录移动',cleanup:'待清理原件',done:'已完成',prepared:'待处理',skipped:'已跳过',rename:'重命名',move:'移动',mkdir:'新建文件夹',undo:'撤销'};
    filter.setAttribute('aria-label','操作结果');
    filter.add(new Option('全部结果',''));
    for(const state of ['done','prepared','cleanup','skipped']) filter.add(new Option(labels[state],state));
    showPanel('操作历史',filter,list);
    let seq=0;
    async function page(before='') {
      const ticket=++seq;
      if(!before) list.replaceChildren();
      try {
        const data=await read('/api/files/'+volume+'/operations?'+new URLSearchParams({state:filter.value,before}));
        if(!list.isConnected || ticket!==seq) return;
        for(const item of data.items) {
          const line=document.createElement('p');
          line.textContent=[new Date(item.created*1000).toLocaleString(),labels[item.kind],item.name,labels[item.state]].filter(Boolean).join(' · ');
          if(item.undo) {
            const request_id=Array.from(crypto.getRandomValues(new Uint8Array(16)),v=>v.toString(16).padStart(2,'0')).join('');
            const undo=button('撤销'+labels[item.kind],async()=>{
              if(!current() || !line.isConnected || undo.disabled) return;
              undo.disabled=true;
              try {
                const r=await fetch('/api/files/'+volume+'/operations',{method:'POST',headers:{'Content-Type':'application/json'},
                  body:JSON.stringify({kind:'undo',original:item.undo,request_id})});
                const result=await r.json();
                if(!current() || !line.isConnected) return;
                if(!r.ok) {status.textContent=result.error || '无法撤销';return;}
                tree.open=false;
                await load(mode,parent);
                if(current()) status.textContent='已撤销'+labels[item.kind];
              } catch {if(current() && line.isConnected) status.textContent='结果尚未确认，请重试以核对。';}
              finally {undo.disabled=false;}
            });
            line.append(undo);
          }
          list.append(line);
        }
        if(data.next) {
          const moreRows=button('更早记录',()=>{moreRows.remove();page(data.next);});
          list.append(moreRows);
        } else if(!list.childElementCount) list.textContent='暂无操作记录';
      } catch {if(current() && list.isConnected && ticket===seq) list.textContent='无法读取操作记录';}
    }
    filter.onchange=()=>page();
    page();
  }
  function edit(kind,item=null) {
    const destination=parent || root.id;
    const volume=['copy','transfer'].includes(kind)?moving.volume:root.id;
    const form=document.createElement('form');
    form.innerHTML='<label>名称 <input maxlength="240" required></label><label>遇到重名 <select><option value="cancel">停止</option><option value="keep">保留两份</option><option value="skip">跳过</option></select></label><button type="submit">确认</button><p role="status"></p>';
    const input=form.querySelector('input'), policy=form.querySelector('select'), submit=form.querySelector('button');
    input.value=item?.name || '';
    input.readOnly=['move','transfer','copy'].includes(kind);
    if (kind==='copy') submit.textContent='确认复制到这里';
    if (kind==='transfer') submit.textContent='确认跨目录移动';
    if (kind==='move') submit.textContent='确认移到这里';
    const cancel=button('取消',()=>{
      side.replaceChildren();side.hidden=true;
      if(kind==='rename') detail(item,items.querySelector('.previewing .file-name'));
      else if(moving && kind!=='mkdir') cancelDestination();
    });
    cancel.dataset.dismiss='';
    cancel.type='button';
    form.append(cancel);
    submit.className='file-primary';
    const heading={mkdir:'新建文件夹',rename:'重命名',copy:'复制文件',move:'移动文件',transfer:'跨目录移动'};
    side.replaceChildren(group('file-pane-title',heading[kind]),form);
    side.hidden=false;
    input.focus();
    let signature,requestId;
    form.onsubmit=async e=>{
      e.preventDefault();
      if (submit.disabled || !current()) return;
      submit.disabled=cancel.disabled=true;
      const body={kind,parent:destination,id:item?.id,version:item?.version,name:input.value,conflict:policy.value};
      if (['copy','transfer'].includes(kind)) body.destination=root.id;
      if (signature!==JSON.stringify(body)) {
        signature=JSON.stringify(body);
        requestId=Array.from(crypto.getRandomValues(new Uint8Array(16)),v=>v.toString(16).padStart(2,'0')).join('');
      }
      body.request_id=requestId;
      try {
        const r=await fetch('/api/files/'+volume+'/operations',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
        const result=await r.json();
        if (!current() || !form.isConnected) return;
        if (!r.ok) {form.querySelector('p').textContent=result.error || '目录已不可用';return;}
        if(kind!=='mkdir') moving=null;
        tree.open=false;
        await load('folder',destination);
        if (current()) status.textContent=result.state==='skipped'?'已跳过重名项':'操作完成';
      } catch {if(current())form.querySelector('p').textContent='结果尚未确认，请重试以核对。';}
      finally {submit.disabled=cancel.disabled=false;}
    };
  }
  function detail(item,trigger=null) {
    items.querySelector('.previewing')?.classList.remove('previewing');
    trigger?.closest('.file-row')?.classList.add('previewing');
    const previousTop=dialog.scrollTop, anchor=trigger?.getBoundingClientRect().top;
    const collapse=button('收起详情',()=>{
      side.hidden=true;
      side.replaceChildren();
      if (trigger?.isConnected) {
        // Removing the preview changes the row's position on phones and in grid view.
        dialog.scrollTop+=trigger.getBoundingClientRect().top-anchor;
        trigger.focus({preventScroll:true});
      } else dialog.scrollTop=previousTop;
    });
    side.hidden=false;
    side.scrollTop=0;
    const base='/api/files/'+root.id+'/'+item.id;
    const title=document.createElement('h3');
    title.textContent=item.name;
    const info=document.createElement('p');
    info.className='file-info';
    info.textContent=(item.directory?'文件夹':sizeLabel(item.size))+' · '+new Date(item.modified/1e6).toLocaleString('zh-CN')+' 修改';
    const favorite=button(item.favorite?'取消收藏':'收藏', async()=>{
      favorite.disabled=true;
      try {
        const data=await read(base+'/favorite',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({favorite:!item.favorite})});
        if (!favorite.isConnected) return;
        item.favorite=data.favorite;
        trigger?.closest('.file-row')?.classList.toggle('favorite',item.favorite);
        favorite.textContent=data.favorite?'取消收藏':'收藏';
        if (mode==='favorites' && !item.favorite) load(mode);
      } catch {if (favorite.isConnected) failed();}
      finally {favorite.disabled=false;}
    });
    collapse.className='file-collapse';
    collapse.setAttribute('aria-label','收起详情');
    const actions=group('file-detail-actions',favorite);
    const secondary=group('file-extra');
    side.replaceChildren(collapse,title,info,actions);
    if (mode==='folder' && !moving && !selectingFiles && (!item.links?.length || (item.links.length===1 && item.links[0].role==='media'))) {
      if (operations.includes('rename')) secondary.append(button('重命名',()=>edit('rename',item)));
      if (!item.directory && operations.includes('copy')) secondary.append(button('复制',()=>{
        moving={item,volume:root.id,copy:true,origin:root,parent,top:previousTop,pages,previousList};
        load(mode,parent);
      }));
      if (operations.includes('move') || (!item.directory && operations.includes('transfer'))) secondary.append(button('移动',()=>{
        moving={item,volume:root.id,origin:root,parent,top:previousTop,pages,previousList};
        load(mode,parent);
      }));
      if (!item.directory && !item.links?.length && operations.includes('trash'))
        secondary.append(button('移入回收站',()=>recyclePanel(item),'file-danger'));
    }
    for (const link of item.links || []) {
      side.append(button('返回视频 · 第 '+(link.part+1)+' 部分',()=>{
        closeFiles();
        if (watching?.id!==link.job || watching.part!==link.part) openWatch(link.job,link.part);
      }));
    }
    if (!item.directory) {
      const link=document.createElement('a');
      link.href=base+'/content?download=1';link.download=item.name;link.textContent='下载原文件';
      link.className='file-primary';
      actions.prepend(link);
      const ext=item.name.split('.').pop().toLowerCase();
      const type=['png','jpg','jpeg','webp'].includes(ext)?'img':['mp4','webm'].includes(ext)?'video':['mp3','m4a','wav'].includes(ext)?'audio':['txt','srt','md','pdf'].includes(ext)?'iframe':null;
      if (type) {
        const preview=document.createElement(type);
        preview.title=item.name;
        preview.controls=true;
        preview.src=base+'/content';
        side.append(preview);
      }
    }
    if (secondary.childElementCount) actions.append(tools('更多',secondary));
    side.scrollIntoView({block:matchMedia('(max-width:680px)').matches?'start':'nearest'});
    collapse.focus({preventScroll:true});
  }
  const chosen=new Map();
  let selectingFiles=false;
  function enterFolder(item) {
    const back={origin:root,mode,parent,top:dialog.scrollTop,pages,focusId:item.id,previousList};
    load('folder',item.id,false,null,back);
  }
  async function restoreList(source) {
    root=source.origin;
    for(let page=0; page<source.pages && (!page || cursor); page++) {
      if(!await load(source.mode || 'folder',source.parent,page>0,source.batch,source.previousList)) return;
      if(!current() || moving || selectingFiles!==!!source.batch) return;
    }
    dialog.scrollTop=source.top;
    const id=source.focusId || source.item?.id;
    const row=Array.from(items.children).find(el=>el.dataset.file===String(id));
    row?.querySelector('.file-name')?.focus({preventScroll:true});
  }
  function cancelDestination() {
    const source=moving;
    moving=null;
    return restoreList(source);
  }
  function toggleSelection() {
    selectingFiles=!selectingFiles;
    chosen.clear();
    if(!listing) return;
    const top=dialog.scrollTop;
    items.replaceChildren();
    side.hidden=true;side.replaceChildren();
    renderPage(listing);
    dialog.scrollTop=top;
  }
  function updateBatchControls() {
    for(const action of dialog.querySelectorAll('.file-actions [data-batch]')) action.disabled=!chosen.size;
  }
  function chooseBatch(copy) {
    if(!chosen.size) {status.textContent='请先选择文件';return;}
    moving={volume:root.id,copy,batch:Array.from(chosen.values()),origin:root,parent,top:dialog.scrollTop,pages,previousList};
    selectingFiles=false;
    load(mode,parent);
  }
  function batchPanel(action) {
    const source=moving.volume,destination=root.id,target=parent||destination;
    const records=moving.batch.map(item=>({item,state:'pending',request_id:Array.from(
      crypto.getRandomValues(new Uint8Array(16)),v=>v.toString(16).padStart(2,'0')).join('')}));
    const panel=document.createElement('section'),summary=document.createElement('p');
    const policy=document.createElement('select'),lines=document.createElement('div');
    policy.setAttribute('aria-label','批量重名处理');
    policy.add(new Option('跳过重名文件','skip'));
    policy.add(new Option('保留两份','keep'));
    policy.add(new Option('重名项报错','cancel'));
    const active=()=>current() && panel.isConnected && root.id===destination;
    const submit=button(action==='copy'?'确认批量复制':'确认批量移动',run);
    const close=button('取消批量操作',()=>{
      if(records.every(r=>r.state==='pending')) return cancelDestination();
      moving=null;load(mode,parent);
    });
    close.dataset.dismiss='';
    const labels={pending:'待处理',running:'处理中',done:'成功',skipped:'跳过',failed:'失败',retry:'可重试'};
    function render() {
      const count=state=>records.filter(r=>r.state===state).length;
      summary.textContent='共 '+records.length+' 项 · 成功 '+count('done')+' · 跳过 '+count('skipped')+
        ' · 失败 '+(count('failed')+count('retry'))+' · 可重试 '+count('retry');
      for(const r of records) r.line.textContent=r.item.name+' · '+labels[r.state]+(r.error?' · '+r.error:'');
    }
    async function run() {
      if(!active() || submit.disabled) return;
      submit.disabled=policy.disabled=close.disabled=true;
      for(const r of records) {
        if(!active()) return;
        if(!['pending','retry'].includes(r.state)) continue;
        r.state='running';r.error='';render();
        const body={id:r.item.id,version:r.item.version,kind:action,parent:target,
          request_id:r.request_id,conflict:policy.value};
        if(action!=='move') body.destination=destination;
        try {
          const response=await fetch('/api/files/'+source+'/operations',{method:'POST',
            headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
          if(response.status===404 || response.status===403) {
            r.state='failed';r.error='文件不可用或权限已变化';
          } else {
            const result=await response.json();
            if(response.ok && ['done','skipped'].includes(result.state)) r.state=result.state;
            else {
              r.state=response.status===409 || response.status>=500 || response.status===429?'retry':'failed';
              r.error=result.error || '操作未完成';
            }
          }
        } catch {r.state='retry';r.error='未收到确认';}
        if(!active()) return;
        render();
      }
      submit.textContent='仅重试失败项';
      submit.hidden=!records.some(r=>r.state==='retry');
      submit.disabled=close.disabled=false;
      if(submit.hidden) close.dataset.completed='true';
      status.textContent='';
      close.textContent='返回目录';
      tree.open=false;
    }
    for(const r of records) {r.line=document.createElement('p');lines.append(r.line);}
    panel.append(summary,policy,submit,close,lines);
    side.replaceChildren(panel);side.hidden=false;
    render();
    panel.scrollIntoView({block:'nearest'});
  }
  async function load(nextMode='folder',nextParent='',append=false,restore=null,back=null) {
    const seq=++generation;
    if(!append) {
      if(nextMode!==mode || nextParent!==parent || moving) selectingFiles=false;
      if(restore) selectingFiles=true;
      chosen.clear();
      parentFolder=null;
      previousList=back;
      listing=null;
      pages=0;
    }
    mode=nextMode;parent=nextParent;more.hidden=true;
    if (!append) {
      items.replaceChildren();side.hidden=true;side.replaceChildren();
      find('.file-path').replaceChildren();
      dialog.scrollTop=0;
    }
    status.textContent='读取中…';
    try {
      const args=new URLSearchParams({mode,parent,after:append?cursor:''});
      const data=await read('/api/files/'+root.id+'?'+args);
      if (seq!==generation) return;
      pages++;
      if(append) {
        listing.items.push(...data.items);
        listing.next=data.next;
        listing.crumbs=data.crumbs;
      } else listing={...data,items:[...data.items]};
      renderPage(data,restore);
      return true;
    } catch {if(seq===generation)failed();}
  }
  function renderPage(data,restore=null) {
      parentFolder=mode==='folder' && data.crumbs.length ? data.crumbs.at(-2)?.id || '' : null;
      for (const b of nav.children) {
        b.setAttribute('aria-pressed',String(b.dataset.location===(mode==='folder'?root.id:mode)));
        if(['favorites','recent'].includes(b.dataset.location)) b.disabled=!!moving;
      }
      const crumbs=group('file-crumbs',button(root.name,()=>load()));
      for (const part of data.crumbs) crumbs.append(' / ',button(part.name,()=>load('folder',part.id)));
      if (mode!=='folder') crumbs.append(mode==='favorites'?' / 收藏':' / 最近修改');
      const path=group('file-actions'), secondary=group('file-extra');
      const pathBar=find('.file-path');
      pathBar.classList.toggle('selecting',selectingFiles);
      pathBar.replaceChildren(crumbs,path);
      if(mode==='folder' && !moving && operations.some(k=>['copy','move','transfer'].includes(k))) {
        (selectingFiles?path:secondary).append(button(selectingFiles?'取消多选':'多选文件',toggleSelection));
        if(selectingFiles) {
          const batchButton=(label,copy)=>{
            const action=button(label,()=>chooseBatch(copy));
            action.dataset.batch='';
            path.append(action);
          };
          if(operations.includes('copy')) batchButton('批量复制',true);
          if(operations.includes('move') || operations.includes('transfer')) batchButton('批量移动',false);
        }
      }
      if (!moving && !selectingFiles) {
        if (mode==='folder' && operations.includes('upload')) path.append(button('上传文件',uploadPanel,'file-primary'));
        if (operations.includes('duplicates')) secondary.append(button('检查重复文件',duplicatePanel));
        if (operations.length) secondary.append(button('操作历史',historyPanel));
        if (operations.includes('restore')) secondary.append(button('文件回收站',()=>recyclePanel()));
      }
      if (mode==='folder' && operations.includes('mkdir') && !selectingFiles) path.append(button('新建文件夹',()=>edit('mkdir')));
      if (secondary.childElementCount) path.append(tools('整理',secondary));
      if (mode==='folder' && moving) {
        const action=moving.copy?'copy':moving.volume===root.id?'move':'transfer';
        if (operations.includes(action) && !(action==='transfer' && moving.item?.directory)) {
          path.append(button(moving.copy?'复制到这里':'移到这里',()=>moving.batch?batchPanel(action):edit(action,moving.item)));
        }
        path.append(button(moving.copy?'取消复制':'取消移动',cancelDestination));
      }
      for (const item of data.items) {
        const row=group('file-row');
        row.dataset.file=item.id;
        row.classList.toggle('folder',!!item.directory);
        row.classList.toggle('favorite',item.favorite);
        const name=button('',()=>item.directory?enterFolder(item):detail(item,name),'file-name');
        name.setAttribute('aria-label',item.name);
        name.title=item.name;
        const label=document.createElement('span'), icon=document.createElement('span'), meta=document.createElement('span');
        label.className='file-label';
        label.textContent=item.name;
        icon.className='file-icon';
        icon.setAttribute('aria-hidden','true');
        const ext=item.name.match(/\.([a-z0-9]{1,5})$/i)?.[1]?.toUpperCase();
        if (!item.directory) {
          const badge=document.createElement('span');
          badge.textContent=ext || '···';
          if (['MP4','WEBM','MKV','MOV','MP3','WAV','M4A'].includes(ext)) badge.className='file-media';
          if (['TXT','MD','SRT','DOC','DOCX'].includes(ext)) badge.className='file-text';
          if (['CSV','XLS','XLSX'].includes(ext)) badge.className='file-sheet';
          icon.append(badge);
        }
        meta.className='file-meta';
        meta.textContent=(item.directory?'文件夹':sizeLabel(item.size))+' · '+dateFormat.format(new Date(item.modified/1e6));
        name.append(icon,label,meta);
        row.append(name);
        if (item.directory || selectingFiles) {
          const extra=button('···',()=>detail(item,extra),'file-details');
          extra.setAttribute('aria-label',item.name+' 详情');
          extra.title='详情';
          row.append(extra);
        }
        if(selectingFiles && !item.directory && (!item.links?.length || (item.links.length===1 && item.links[0].role==='media'))) {
          const check=document.createElement('input');
          check.type='checkbox';check.setAttribute('aria-label','选择 '+item.name);
          if(restore?.some(old=>old.id===item.id && old.version===item.version)) {
            check.checked=true;chosen.set(item.id,item);
          }
          check.onchange=()=>{
            if(check.checked) chosen.set(item.id,item);else chosen.delete(item.id);
            updateBatchControls();
            status.textContent='已选择 '+chosen.size+' 项';
          };
          row.prepend(check);
          name.onclick=()=>check.click();
        }
        items.append(row);
      }
      cursor=data.next;
      more.hidden=!cursor;
      if(selectingFiles) updateBatchControls();
      status.textContent=chosen.size?'已选择 '+chosen.size+' 项':items.childElementCount?'':mode==='folder'?'这里还没有文件。':mode==='favorites'?'还没有收藏的文件。':'还没有最近修改的文件。';
  }
  async function branches(container,volume,folder='',after='') {
    const params=new URLSearchParams({parent:folder,after,mode:'tree'});
    try {
      const page=await read('/api/files/'+volume.id+'?'+params);
      if (!container.isConnected) return;
      for (const child of page.items) {
        const children=document.createElement('div');
        children.hidden=true;
        const expand=button('＋',()=>{
          children.hidden=!children.hidden;
          expand.textContent=children.hidden?'＋':'−';
          expand.setAttribute('aria-expanded',String(!children.hidden));
          children.replaceChildren();
          if (!children.hidden) branches(children,volume,child.id);
        });
        expand.setAttribute('aria-label','展开或收起 '+child.name);
        expand.setAttribute('aria-expanded','false');
        const go=button(child.name,()=>{root=volume;tree.open=false;load('folder',child.id);});
        const branch=document.createElement('section');
        branch.append(expand,go,children);
        container.append(branch);
      }
      if (page.next) {
        const next=button('更多目录',()=>{next.remove();branches(container,volume,folder,page.next);});
        container.append(next);
      } else if (!after && !page.items.length) container.textContent='没有子目录';
    } catch {if(current() && container.isConnected) failed();}
  }
  function setupTree(volumes) {
    tree.ontoggle=()=>{
      const contents=find('.file-tree div');
      contents.replaceChildren();
      if (!tree.open) return;
      for (const volume of volumes) {
        if (!['ready','scanning'].includes(volume.state)) continue;
        const children=document.createElement('div');
        contents.append(button(volume.name,()=>{root=volume;tree.open=false;load();}),children);
        branches(children,volume);
      }
    };
  }
  more.onclick=()=>load(mode,parent,true);
  try {
    const data=await read('/api/files');
    operations=data.operations || [];
    setupTree(data.roots);
    for (const r of data.roots) {
      const b=button(data.roots.length===1?'全部文件':r.name,()=>{root=r;load();});
      b.dataset.location=r.id;
      if (!['ready','scanning'].includes(r.state)) { b.disabled=true;b.textContent+='（暂不可用）'; }
      else if (!root) root=r;
      nav.append(b);
    }
    if (!root) {status.textContent='暂无可用目录。';return;}
    for (const [key,label] of [['recent','最近修改'],['favorites','收藏']]) {
      const b=button(label,()=>load(key));
      b.dataset.location=key;
      nav.append(b);
    }
    if (jobId) {
      for (const candidate of data.roots.filter(r=>r.state==='ready')) {
        const result=await read('/api/files/'+candidate.id+'/job/'+jobId);
        const target=result.items.find(i=>i.role==='media' && i.part===part);
        if (!target) continue;
        root=candidate;
        await load('folder',target.parent);
        if (current() && root===candidate && parent===target.parent) {
          detail({...target,links:[{job:jobId,part}]});
        }
        return;
      }
      status.textContent='这个视频尚未关联到可浏览的目录。';
      return;
    }
    await load();
  } catch {failed();}
}

// Streaming SHA-256 also works over plain HTTP on a private LAN, where SubtleCrypto is absent.
class FileSHA256 {
  static constants=Uint32Array.from([
    0x428a2f98,0x71374491,0xb5c0fbcf,0xe9b5dba5,0x3956c25b,0x59f111f1,0x923f82a4,0xab1c5ed5,
    0xd807aa98,0x12835b01,0x243185be,0x550c7dc3,0x72be5d74,0x80deb1fe,0x9bdc06a7,0xc19bf174,
    0xe49b69c1,0xefbe4786,0x0fc19dc6,0x240ca1cc,0x2de92c6f,0x4a7484aa,0x5cb0a9dc,0x76f988da,
    0x983e5152,0xa831c66d,0xb00327c8,0xbf597fc7,0xc6e00bf3,0xd5a79147,0x06ca6351,0x14292967,
    0x27b70a85,0x2e1b2138,0x4d2c6dfc,0x53380d13,0x650a7354,0x766a0abb,0x81c2c92e,0x92722c85,
    0xa2bfe8a1,0xa81a664b,0xc24b8b70,0xc76c51a3,0xd192e819,0xd6990624,0xf40e3585,0x106aa070,
    0x19a4c116,0x1e376c08,0x2748774c,0x34b0bcb5,0x391c0cb3,0x4ed8aa4a,0x5b9cca4f,0x682e6ff3,
    0x748f82ee,0x78a5636f,0x84c87814,0x8cc70208,0x90befffa,0xa4506ceb,0xbef9a3f7,0xc67178f2]);
  constructor() {
    this.state=Uint32Array.from([0x6a09e667,0xbb67ae85,0x3c6ef372,0xa54ff53a,0x510e527f,0x9b05688c,0x1f83d9ab,0x5be0cd19]);
    this.words=new Uint32Array(64);
    this.length=0;
    this.rest=new Uint8Array(0);
  }
  update(bytes) {
    this.length+=bytes.length;
    if(this.rest.length) {
      const combined=new Uint8Array(this.rest.length+bytes.length);
      combined.set(this.rest);combined.set(bytes,this.rest.length);bytes=combined;
    }
    const data=new DataView(bytes.buffer,bytes.byteOffset,bytes.length);
    const w=this.words,k=FileSHA256.constants,s=this.state;
    let offset=0;
    for(;offset+64<=bytes.length;offset+=64) {
      for(let i=0;i<16;i++) w[i]=data.getUint32(offset+4*i);
      for(let i=16;i<64;i++) {
        const x=w[i-15],y=w[i-2];
        w[i]=w[i-16]+((x>>>7|x<<25)^(x>>>18|x<<14)^x>>>3)+w[i-7]+((y>>>17|y<<15)^(y>>>19|y<<13)^y>>>10);
      }
      let a=s[0],b=s[1],c=s[2],d=s[3],e=s[4],f=s[5],g=s[6],h=s[7];
      for(let i=0;i<64;i++) {
        const t=h+((e>>>6|e<<26)^(e>>>11|e<<21)^(e>>>25|e<<7))+((e&f)^(~e&g))+k[i]+w[i];
        const u=((a>>>2|a<<30)^(a>>>13|a<<19)^(a>>>22|a<<10))+((a&b)^(a&c)^(b&c));
        h=g;g=f;f=e;e=(d+t)|0;d=c;c=b;b=a;a=(t+u)|0;
      }
      s[0]+=a;s[1]+=b;s[2]+=c;s[3]+=d;s[4]+=e;s[5]+=f;s[6]+=g;s[7]+=h;
    }
    this.rest=bytes.slice(offset);
    return this;
  }
  hex() {
    const tail=new Uint8Array((this.rest.length<56?64:128)-this.rest.length);
    tail[0]=128;
    new DataView(tail.buffer).setBigUint64(tail.length-8,BigInt(this.length)*8n);
    this.update(tail);
    return Array.from(this.state,n=>n.toString(16).padStart(8,'0')).join('');
  }
}
