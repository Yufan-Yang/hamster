/* One place to delegate, inspect evidence and stop recurring work. */
(() => {
  const panel = $('#goalPanel'), entry = $('#goalEntry'), sheet = $('#askSheet');
  const examples = {
    course: '从第一讲开始，每周看两小时', follow: '跟进正篇，排除花絮和混剪',
    research: '比较这些老师如何讲过拟合，留意反例', review: '从我看过的课程中挑三个术语复习',
    queue: '半小时，优先看游戏实况', compare: '这两个版本重合在哪？',
    proof: '逐句核对这门课中的术语', health: '检查最近的播放和服务异常',
    space: '给下周下载预留 50 GB', prepare: '帮我准备今晚用手机听的内容'
  };
  const hints = {
    follow:'选一条 B 站投稿，核对分 P 与合集。补下载由你勾选确认。',
    course:'选同一门课的各讲。根据本周预算、课序和观看进度安排下一步。',
    compare:'按甲、乙顺序选择两条视频。字幕和画面可用时估算重合区间。',
    review:'只使用已看过的字幕。没有观看记录时先看一段。',
    proof:'逐条采用后在个人播放首轨显示。可撤销，结束任务后恢复原文。',
    research:'最多 32 条视频。有新字幕时检查观点变化，点结果能回到原片。',
    prepare:'按选择顺序检查前六项，默认只检查。需要听音频时在目标里写“后台听”。',
    health:'管理员可查看巡检记录，可选视频做可读性检查。',
    space:'管理员只读盘点。可在目标里写预留空间。',
    queue:'按剩余时间挑选，结果按播放顺序排列。'
  };
  let epoch = 0, revision = 0, timer, data, expanded, selection, searchId = 0;
  const post = body => ({method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  async function api(path = '', options = {}) {
    const generation = epoch, owner = storageOwner, privacy = privateViewEpoch;
    const headers = {...options.headers, 'X-Storage-Owner':encodeURI(owner)};
    const response = await fetch('/api/goals' + path, {...options,headers,cache:'no-store'}).catch(() => null);
    const result = response && await response.json().catch(() => null);
    if (generation !== epoch || privacy !== privateViewEpoch || sheet.hidden)
      throw new DOMException('closed', 'AbortError');
    if (owner !== storageOwner || response?.status === 401 || (response?.status === 409 && result?.owner_changed) ||
        ((response?.ok || result?.storage_owner !== undefined) && result?.storage_owner !== owner)) {
      sheet.hidden = true;
      resetGoals();
      $('#askText').value = '';
      $('#askOut').replaceChildren();
      toast('账号状态已变化，请刷新后重试');
      throw new DOMException('closed', 'AbortError');
    }
    if (!response?.ok || !result) throw new Error(result?.error || '任务暂时不可用，请稍后重试');
    return result;
  }
  function fail(error) {
    const message = $('#goalError');
    if (error.name === 'AbortError' || !message) return;
    message.textContent = error.message;
    message.scrollIntoView({block:'nearest'});
  }
  function resetGoals() {
    epoch++;
    clearTimeout(timer);
    data = expanded = selection = null;
    panel.replaceChildren();
    panel.hidden = true;
    for (const child of panel.parentElement.children) if (child !== panel) child.hidden = false;
    entry.textContent = '交给拾光 →';
  }
  window.resetGoals = resetGoals;
  const observer = new MutationObserver(() => { if (sheet.hidden) resetGoals(); });
  observer.observe(sheet, {attributes:true,attributeFilter:['hidden']});
  entry.onclick = () => {
    if (!panel.hidden) { resetGoals(); $('#askText').focus(); return; }
    epoch++;
    panel.hidden = false;
    for (const child of panel.parentElement.children) if (child !== panel && !child.contains(entry)) child.hidden = true;
    entry.textContent = '返回提问';
    panel.innerHTML = '<p id="goalError" role="alert"></p><div id="goalList"></div>';
    load().catch(fail);
  };
  async function load() {
    if (selection) return;
    const nonce = ++revision;
    const list = $('#goalList');
    // A saved form is no longer editable, even if fetching the updated list fails.
    if (!list.querySelector('article')) list.textContent = '正在读取…';
    let result;
    try { result = await api(); }
    catch (error) {
      if (nonce !== revision || selection || error.name === 'AbortError') return;
      if (!list.querySelector('article')) list.innerHTML = button('retry','重新读取');
      throw error;
    }
    if (nonce !== revision || selection) return;
    data = result;
    $('#goalError').textContent = '';
    render();
    clearTimeout(timer);
    if (data.goals.some(t => t.pending))
      timer = setTimeout(() => { if (!document.hidden && !sheet.hidden) load().catch(fail); }, 2800);
  }
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden && !sheet.hidden && !panel.hidden && !selection) load().catch(fail);
  });
  function button(action, text, attrs='') {
    return '<button type="button" class="link" data-action="'+action+'" '+attrs+'>'+esc(text)+'</button>';
  }
  function rowHtml(row, i, task) {
    const actions = [];
    if (row.job) {
      const seconds = Math.floor(row.start || 0);
      const timestamp = Math.floor(seconds/60) + ':' + String(seconds%60).padStart(2,'0');
      actions.push(button(row.inspect_parts ? 'parts' : 'play',
        row.inspect_parts ? '核对并补下载' : (task.kind==='queue'?'从这里连播 ':'播放 ')+timestamp));
    }
    if (task.active && !task.pending && row.choices)
      row.choices.forEach((choice,n) => actions.push(button('feedback',choice,'data-choice="'+n+'"')));
    return '<li data-row="'+i+'"><strong>'+esc(row.label)+'</strong><div class="hint">'+
      esc(row.detail || '')+'</div><div class="goal-actions">'+actions.join('')+'</div></li>';
  }
  function card(t) {
    const active = expanded === t.id;
    const stateText = !t.active ? '暂停' : t.pending ? '正在跟进…' : t.error ? '待重试' :
      new Date(t.checked*1000).toLocaleString('zh-CN',{month:'numeric',day:'numeric',hour:'2-digit',minute:'2-digit'});
    const rows = t.result.rows || [];
    const controls = [button(t.active?'pause':'resume',t.active?'暂停':'继续')];
    if (t.active && !t.pending) {
      controls.push(button('refresh','重新检查'));
      if (['course','queue'].includes(t.kind)) controls.push(button('budget','调整时长'));
    }
    controls.push(button('end','结束'));
    return '<article data-id="'+t.id+'"><button class="goal-head" data-action="toggle" aria-expanded="'+active+
      '"><span>'+esc(data.kinds[t.kind])+' · '+esc(stateText)+'</span><strong>'+esc(t.goal)+'</strong></button>'+
      (t.error?'<p role="alert">'+esc(t.error)+'</p>':'')+
      '<p>'+esc(t.result.summary || '等待后台执行')+'</p>'+
      (active ? '<div class="goal-actions">'+controls.join('')+'</div><p class="hint">已选 '+t.ids.length+
        ' 条 · 模型调用 '+t.calls+' 次</p><ol>'+rows.map((r,i)=>rowHtml(r,i,t)).join('')+'</ol>' : '')+'</article>';
  }
  function render() {
    $('#goalList').innerHTML = '<div class="goal-top"><b>持续跟进</b>'+
      (data.goals.length ? button('new','新增目标 ＋') : '')+'</div>'+data.goals.map(card).join('');
    if (!data.goals.length) createForm();
  }
  function createForm() {
    selection = new Map();
    const draft = $('#askText').value.trim().slice(0,300);
    $('#goalList').innerHTML = `<form id="goalForm">
      <label>任务类型<select id="goalKind">${Object.keys(examples).filter(k => data.kinds[k]).map(k => [k,data.kinds[k]]).map(([k,v]) =>
        '<option value="'+k+'">'+esc(v)+'</option>').join('')}</select></label>
      <label>要跟进什么<input id="goalText" type="text" maxlength="300" value="${esc(draft)}"></label>
      <div id="goalSettings"></div>
      <section id="goalScope">
        <label>从我的片库选择 <span id="goalCount"></span><input type="text" id="goalSearch" placeholder="按标题搜索" autocomplete="off"></label>
        <div id="goalPicked"></div>
        <div id="goalMatches"></div>
      </section>
      <p class="hint" id="goalNotice"></p>
      <div class="goal-actions"><button type="submit" class="btn">确认跟进</button>${button('cancel','取消')}</div>
    </form>`;
    const kind = $('#goalKind');
    function settings() {
      const k = kind.value;
      $('#goalText').placeholder = examples[k];
      $('#goalSettings').innerHTML = '<p class="hint">'+esc(hints[k])+'</p>'+
        (['course','queue'].includes(k) ? '<label>可用分钟数（可选）<input type="number" min="1" max="10080" id="goalMinutes" placeholder="从目标中识别"></label>' : '')+
        (k==='proof' ? '<div class="row"><input id="goalBefore" type="text" placeholder="原词" required maxlength="40"><input id="goalAfter" type="text" placeholder="修订词" required maxlength="40"></div>' : '')+
        (k==='prepare' ? '<label><input id="goalPrepare" type="checkbox"> 允许在后台生成音轨或封装缓存</label>' : '');
      $('#goalScope').hidden = k==='space';
      $('#goalNotice').textContent = '确认后每 ' + data.intervals[k] + ' 分钟复查一次，直到暂停或结束。' +
        (['research','review','queue'].includes(k)?'选定材料可发送至已配置的 AI 服务，每账号每天最多 8 次任务推理。':'');
    }
    kind.onchange = settings;
    settings();
    let wait;
    $('#goalSearch').oninput = () => {
      clearTimeout(wait);
      searchId++;
      wait = setTimeout(() => search().catch(fail), 200);
    };
    $('#goalForm').onsubmit = async event => {
      event.preventDefault();
      $('#goalError').textContent = '';
      const k = kind.value;
      if (!selection.size && !['health','space'].includes(k)) {
        fail(new Error('请先勾选要跟进的内容'));
        $('#goalSearch').focus({preventScroll:true});
        return;
      }
      const body = {kind:k, goal:$('#goalText').value.trim() || examples[k],
        ids:k==='space' ? [] : Array.from(selection.keys()),
        allow_prepare:$('#goalPrepare')?.checked === true,
        before:$('#goalBefore')?.value, after:$('#goalAfter')?.value,
        minutes:Number($('#goalMinutes')?.value) || null};
      event.submitter?.setAttribute('disabled','');
      try {
        const result = await api('',post(body));
        expanded = result.id;
        selection = null;
        await load();
      } catch (e) { fail(e); event.submitter?.removeAttribute('disabled'); }
    };
    search().catch(fail);
  }
  async function search() {
    if (!selection) return;
    const id = ++searchId;
    const list = await api('/media?q='+encodeURIComponent($('#goalSearch').value));
    if (id !== searchId || !selection) return;
    $('#goalMatches').innerHTML = list.items.map(item => '<label><input type="checkbox" value="'+item.id+'" '+
      (selection.has(item.id)?'checked':'')+'><span>'+esc(item.title)+'</span></label>').join('') || '未找到可选视频';
    $('#goalMatches').onchange = e => {
      const input = e.target;
      if (input.checked) selection.set(+input.value,input.nextElementSibling.textContent);
      else selection.delete(+input.value);
      picked();
    };
    picked();
  }
  function picked() {
    $('#goalCount').textContent = '· 已选 '+selection.size;
    $('#goalPicked').innerHTML = Array.from(selection, ([id,title]) =>
      button('remove',title+' ×','data-media="'+id+'"')).join('');
  }
  function jump(row,task,i) {
    const owner = storageOwner, privacy = privateViewEpoch;
    const queue = task.kind === 'queue' ? task.result.rows.slice(i+1).filter(r=>r.job) : [];
    hide(sheet, () => {
      if (owner !== storageOwner || privacy !== privateViewEpoch) return;
      if (row.inspect_parts) openVideoParts(row.job);
      else if (row.end) openWatch(row.job, row.part, row.start || .01, null, {row,queue,owner,privacy});
      else openJob(row.job, row.part || 0, row.start || 0);
    });
  }
  // Tie playback limits to this media instance. Closing or changing accounts invalidates it.
  window.followGoalPlan = (plan, playback, media) => {
    if (!plan || casting) return;
    const current = () => watching === playback && media.isConnected && !casting &&
      storageOwner === plan.owner && privateViewEpoch === plan.privacy;
    const stop = plan.row.end;
    function atLimit() {
      if (!current() || !(stop > 0) || stop >= media.duration - .25 || media.currentTime < stop) return;
      media.removeEventListener('timeupdate',atLimit);
      media.pause();
      toast('到安排的时间了，点播放可以继续');
    }
    media.addEventListener('timeupdate',atLimit);
    playback.goalEnded = () => {
      if (!current()) return;
      const next = plan.queue.shift();
      if (!next) { toast('本轮播放完毕'); return; }
      openWatch(next.job, next.part, next.start || .01, null, {...plan,row:next});
    };
  };
  panel.addEventListener('click', async e => {
    const btn = e.target.closest('button[data-action]');
    if (!btn) return;
    const action = btn.dataset.action;
    $('#goalError').textContent = '';
    if (action === 'retry') return load().catch(fail);
    if (action === 'new') return createForm();
    if (action === 'cancel') {
      selection = null;
      if (!data.goals.length) resetGoals(); else load().catch(fail);
      return;
    }
    if (action === 'remove') {
      selection.delete(+btn.dataset.media);
      const match = $('#goalMatches input[value="'+btn.dataset.media+'"]');
      if (match) match.checked = false;
      picked();
      return;
    }
    const t = data.goals.find(x=>x.id===btn.closest('article').dataset.id);
    if (action === 'toggle') { expanded = expanded===t.id ? null : t.id; render(); return; }
    const row = t.result.rows?.[+btn.closest('li')?.dataset.row];
    if (action === 'play' || action === 'parts') return jump(row,t,+btn.closest('li').dataset.row);
    if (action === 'end' && !confirm('结束跟进并移除这项任务的结果和反馈？')) return;
    const body = {action,rev:t.rev};
    if (action === 'feedback') {
      body.key = row.key;
      body.choice = row.choices[+btn.dataset.choice];
      if (body.key.startsWith('reset:') && !confirm('清空此目标的复习记录？')) return;
    }
    if (action === 'budget') {
      const minutes = prompt('可用时长（分钟）',t.minutes || '');
      if (!minutes) return;
      body.minutes = Number(minutes);
    }
    btn.disabled = true;
    try {
      await api('/'+t.id,post(body));
      await load();
    } catch (err) { fail(err); btn.disabled = false; }
  });
})();
