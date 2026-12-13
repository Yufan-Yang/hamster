let contentDialog=null;
function closeContentSearch() {
  const old=contentDialog;
  contentDialog=null;
  if(old) {old.dispose();old.close();old.remove();}
}
function openContentSearch() {
  closeContentSearch();
  const owner=storageOwner,epoch=privateViewEpoch;
  const dialog=contentDialog=document.createElement('dialog');
  dialog.className='file-browser content-search';
  dialog.setAttribute('aria-label','跨内容检索');
  dialog.innerHTML='<header><strong>跨内容检索</strong><button type="button">关闭</button></header><form><input type="search" aria-label="跨内容关键词" maxlength="128" placeholder="搜索视频、字幕、章节、随记" required><button>查找出处</button></form><p role="status"></p><section></section>';
  document.body.append(dialog);
  const input=dialog.querySelector('input'),status=dialog.querySelector('p'),list=dialog.querySelector('section');
  const current=()=>dialog===contentDialog && owner===storageOwner && epoch===privateViewEpoch;
  dialog.querySelector('header button').onclick=closeContentSearch;
  dialog.oncancel=e=>{e.preventDefault();closeContentSearch();};
  let seq=0,timer=0,validation=null;
  const lifetime=new AbortController(),visible=new Map();
  dialog.dispose=()=>{++seq;resetResults();lifetime.abort();};
  document.addEventListener('visibilitychange',()=>{
    if(document.hidden && current())closeContentSearch();
  },{signal:lifetime.signal});
  window.addEventListener('pagehide',closeContentSearch,{signal:lifetime.signal});
  function resetResults(){
    validation?.abort();validation=null;clearTimeout(timer);timer=0;visible.clear();list.replaceChildren();
  }
  function invalidate(){
    ++seq;resetResults();status.textContent='出处已变化或无法访问，请重新检索。';
  }
  function scheduleValidation(ticket){
    if(timer || !visible.size || !current() || ticket!==seq)return;
    timer=setTimeout(async()=>{
      const controller=validation=new AbortController();
      const timeout=setTimeout(()=>controller.abort(),4000);
      try{
        const data=await post({items:[...visible.values()]},'/validate',controller.signal);
        if(!data.valid)throw Error();
      }catch{
        if(current() && ticket===seq)invalidate();
      }finally{
        clearTimeout(timeout);
        if(validation===controller)validation=null;
        if(current() && ticket===seq){timer=0;scheduleValidation(ticket);}
      }
    },3000);
  }
  const form=dialog.querySelector('form');
  const semantic=document.createElement('input'),label=document.createElement('label');
  semantic.type='checkbox';
  label.append(semantic,' 同时用 AI 扩展关键词（将查询发送给已配置的模型）');
  form.after(label);
  async function post(body,suffix='',signal=lifetime.signal) {
    const r=await fetch('/api/content-search'+suffix,{signal,method:'POST',cache:'no-store',
      headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
    if(!r.ok) throw Error();
    const data=await r.json();
    if(!current() || data.storage_owner!==owner) throw Error();
    return data;
  }
  function result(hit,term,ticket) {
    const {kind,id,part,cue,proof,recommendation}=hit;
    visible.set(proof,{kind,id,part,cue,proof,recommendation});
    scheduleValidation(ticket);
    const b=document.createElement('button');
    b.className='btn plain';
    const labels={video:'视频标题',subtitle:'字幕 · 第 '+(hit.part+1)+' 部分 · '+hit.seconds+' 秒',
      book:'书籍 · 第 '+(hit.part+1)+' 章或页',note:'随记正文'};
    const title=document.createElement('strong'),body=document.createElement('span');
    title.textContent=labels[hit.kind]+' · '+hit.title;
    body.textContent=(hit.reason?hit.reason+' · ':'')+(hit.matched?'相关词「'+hit.matched.join('、')+'」 · ':'')+hit.text;
    b.append(title,body);
    b.onclick=async()=>{
      b.disabled=true;
      try {
        const {source}=await post({source:hit});
        if(ticket!==seq || !current())return;
        closeContentSearch();
        if(source.kind==='book')openReader(source.id,{sourceVersion:source.version,
          pos:{ch:source.part,page:source.part,f:0},hit:{ch:source.part,match:hit.match ?? term,nth:0}});
        else if(source.kind==='note') {query='';openNote(source.id);}
        else openWatch(source.id,source.part,source.seconds);
      } catch {
        if(current() && seq===ticket) {
          invalidate();
        }
      }
    };
    list.append(b);
    if(hit.recommendation) {
      for(const [action,label] of [['dismiss','不感兴趣'],['source','隐藏来源 · '+hit.creator]]) {
        if(action==='source' && !hit.creator)continue;
        const control=document.createElement('button');
        control.textContent=label;
        control.onclick=()=>recommend(action,hit.recommendation);
        list.append(control);
      }
    }
  }
  semantic.onchange=()=>{if(!semantic.checked && input.value.trim())form.requestSubmit();};
  input.oninput=()=>{++seq;resetResults();status.textContent='';};
  dialog.querySelector('form').onsubmit=async e=>{
    e.preventDefault();
    const term=input.value.trim(),ticket=++seq;
    resetResults();
    if(!term) {status.textContent='请输入关键词';return;}
    status.textContent='正在查找原文…';
    try {
      const data=await post({q:term});
      if(!current() || seq!==ticket)return;
      status.textContent=data.hits.length?'原文命中 · 显示 '+data.hits.length+' 条':'未找到足够的原文依据，试试其他关键词。';
      for(const hit of data.hits)result(hit,term,ticket);
      if(semantic.checked) {
        const note=document.createElement('p');
        list.append(note);
        note.textContent='正在查找相关词…';
        try {
          const related=await post({q:term},'/related');
          if(!current() || seq!==ticket || !semantic.checked) return;
          const seen=new Set(data.hits.map(hit=>hit.proof));
          const extra=related.hits.filter(hit=>!seen.has(hit.proof));
          note.textContent=related.offline?'语义检索暂不可用，已保留原文结果。':
            extra.length?'相关词命中 · '+extra.length+' 条':'没有更多可核对的原文。';
          if(extra.length && !data.hits.length)status.textContent='未找到整句原文，以下是相关词的出处。';
          for(const hit of extra)result(hit,hit.matched[0],ticket);
        } catch {
          if(current() && seq===ticket)note.textContent='语义检索暂不可用，已保留原文结果。';
        }
      }
    } catch {if(current() && ticket===seq)status.textContent='检索暂不可用，请稍后重试。';}
  };
  const suggest=document.createElement('button');
  suggest.textContent='个性化推荐';
  suggest.onclick=()=>recommend('list');
  label.after(suggest);
  async function recommend(action,recommendation) {
    const ticket=++seq;
    resetResults();
    status.textContent='正在核对推荐来源…';
    try {
      const data=await post({action,recommendation},'/preferences');
      if(!current() || ticket!==seq)return;
      const toggle=document.createElement('button');
      toggle.textContent=data.personalized?'关闭个性化':'开启个性化';
      toggle.onclick=()=>recommend(data.personalized?'off':'on');
      list.append(toggle);
      if(!data.personalized) {
        status.textContent='个性化已关闭。开启后，按最近观看视频的共同标签在本地推荐。';
        return;
      }
      const reset=document.createElement('button');
      reset.textContent='重置隐藏与不感兴趣';
      reset.onclick=()=>recommend('reset');
      list.append(reset);
      status.textContent=data.hits.length?'根据最近观看的标签推荐':'暂无足够的推荐依据。';
      for(const hit of data.hits)result(hit,'',ticket);
    } catch {if(current() && ticket===seq)status.textContent='无法读取推荐，请重试。';}
  }
  dialog.showModal();
  input.value=document.querySelector('#search').value;
  input.focus();
}
