let learningMapView = null;

function releaseLearningVideo(view) {
  view.mediaRequest?.abort();
  if (view.video) {
    view.video.pause();
    view.video.removeAttribute('src');
    view.video.replaceChildren();
    view.video.load();
  }
  view.video = view.playback = view.highlight = view.target = view.detail = null;
}

function resetLearningMap() {
  const view = learningMapView;
  learningMapView = null;
  if (view) {
    clearTimeout(view.poll);
    view.abort.abort();
    releaseLearningVideo(view);
  }
  $('#learningMapSheet').hidden = true;
  $('#learningMapBody').replaceChildren();
}

function learningMapCurrent(view) {
  return learningMapView === view && storageOwner === view.owner && privacyToken === view.privacy;
}

function openLearningMap(jid, mode = 'video', part = 0) {
  resetLearningMap();
  const previous = $('#watchBody video, #watchBody audio');
  const resume = previous && watching ? {...watching, t: previous.currentTime} : null;
  previous?.pause();
  const view = {jid, mode, part, owner: storageOwner, privacy: privacyToken, resume,
    abort: new AbortController(), drafts: new Map()};
  learningMapView = view;
  $('#learningMapSheet').hidden = false;
  $('#learningMapBody').innerHTML = learningMapHeader('') + '<p role="status">正在打开…</p>';
  loadLearningMap(view);
}

function learningMapTime(seconds) {
  const s = Math.floor(seconds || 0);
  const clock = [Math.floor(s / 60) % 60, s % 60].map(n => String(n).padStart(2, '0')).join(':');
  return s >= 3600 ? `${Math.floor(s / 3600)}:${clock}` : clock;
}

async function loadLearningMap(view, method = 'GET') {
  clearTimeout(view.poll);
  const status = $('#learningMapStatus');
  if (method === 'POST' && status) status.textContent = '正在提交…';
  try {
    const response = await fetch(`/api/learning-map/${view.jid}?mode=${view.mode}&part=${view.part}`,
      {method, signal: view.abort.signal, cache: 'no-store'});
    const data = await response.json();
    if (!learningMapCurrent(view)) return;
    if (!response.ok) throw Error(data.error || '打开失败');
    if (view.data?.map_id !== data.map_id || view.data?.state !== data.state) {
      releaseLearningVideo(view);
      view.data = data;
      view.drafts.clear();
      renderLearningMap(view);
    }
    const busy = ['queued', 'running'].includes(data.state);
    if (busy || data.state === 'done') view.poll = setTimeout(() => loadLearningMap(view), busy ? 2600 : 20000);
  } catch (error) {
    if (!learningMapCurrent(view)) return;
    releaseLearningVideo(view);
    view.data = null;
    $('#learningMapBody').innerHTML = learningMapHeader('') + `<p role="alert">${esc(error.message)}</p><button class="btn" data-map-action="load">重新打开</button>`;
  }
}

function learningMapHeader(range) {
  return `<header class="lm-head"><div><h2 id="learningMapTitle">视频思维导图</h2>${range ? `<p>${esc(range)}</p>` : ''}</div>
    <button type="button" class="lm-close" data-map-action="close" aria-label="关闭学习导图">×</button></header>`;
}

function learningPointContent(point) {
  return `${point.summary ? `<p>${esc(point.summary)}</p>` : ''}
    ${point.example ? `<p><strong>例子与结果</strong> ${esc(point.example)}</p>` : ''}
    ${point.boundary ? `<p><strong>条件与限制</strong> ${esc(point.boundary)}</p>` : ''}`;
}

function renderLearningMap(view) {
  const data = view.data;
  const range = view.mode === 'series' ? `合集 · ${data.source_count || 0} 个视频` : '单集';
  const waiting = ['queued', 'running'].includes(data.state);
  const done = data.state === 'done';
  const message = waiting ? (data.state === 'running' ? '正在梳理视频要点…' : '已排队。可以关闭，生成后会保留。')
    : data.state === 'failed' ? '生成中断，可以重试。'
    : done ? '没有找到可读取的视频片段。' : '从字幕生成主题分支，让节点随视频播放高亮。';
  const branches = data.branches || [];
  const body = $('#learningMapBody');
  const restoreClose = body.contains(document.activeElement);
  if (!branches.some(branch => branch.points?.length)) {
    body.innerHTML = learningMapHeader(range) + `<p id="learningMapStatus" role="status">${esc(message)}</p>
      ${waiting || done ? '' : `<button class="btn" type="button" data-map-action="generate">${data.state === 'failed' ? '重试生成' : '生成导图'}</button>`}`;
    if (restoreClose) body.querySelector('.lm-close').focus({preventScroll:true});
    return;
  }
  const order = new Map((data.source_order || []).map((job, index) => [job, index]));
  view.points = new Map(branches.flatMap(branch => branch.points).map(point => [point.node, point]));
  view.timeline = [...view.points.values()].sort((a, b) =>
    (order.get(a.job) ?? a.job) - (order.get(b.job) ?? b.job) || a.part - b.part || a.t - b.t);
  body.innerHTML = learningMapHeader(range) + `${data.overview ? `<p class="lm-overview">${esc(data.overview)}</p>` : ''}
    <div class="lm-workspace">
    <section class="lm-player" aria-label="节点视频">
      <div class="lm-screen"><video controls playsinline preload="metadata" aria-label="要点原视频"></video></div>
      <div class="lm-player-meta"><strong id="lmPlayingTitle"></strong><span id="lmClock" aria-hidden="true">00:00</span></div>
      <div class="lm-pins" id="lmPins" aria-label="本视频要点"></div>
      <div class="lm-controls">
        <button type="button" data-map-action="previous" disabled>上一要点</button>
        <button type="button" data-map-action="back" disabled>−10 秒</button>
        <button type="button" data-map-action="forward" disabled>+10 秒</button>
        <button type="button" data-map-action="next" disabled>下一要点</button>
      </div>
      <p id="lmPlaybackError" role="status" hidden></p>
    </section>
    <section class="lm-map-pane" aria-label="思维导图">
      <div class="lm-view" aria-label="显示方式">
        <button type="button" data-map-action="graph" aria-pressed="true">思维导图</button>
        <button type="button" data-map-action="reading" aria-pressed="false">通读要点</button>
      </div>
      <div class="lm-canvas" aria-label="思维导图节点"><div class="lm-graph">
        <div class="lm-root">${esc(data.name)}</div>
        <ul class="lm-branches">
          ${branches.map((branch, index) => `<li class="lm-branch" data-tone="${index % 4}">
            <h3 class="lm-topic">${esc(branch.label)}</h3>
            <ul class="lm-leaves">${branch.points.map(point => `<li class="lm-leaf">
              <button type="button" class="lm-point" data-map-action="jump" data-node="${esc(point.node)}">
                <span>${esc(point.title)}</span><time>${learningMapTime(point.t)}</time>
                ${point.takeaway ? `<small>${esc(point.takeaway)}</small>` : ''}
              </button>
            </li>`).join('')}</ul>
          </li>`).join('')}
        </ul>
      </div></div>
      <div class="lm-reading" aria-label="完整要点" hidden>
        ${branches.map(branch => `<section><h3>${esc(branch.label)}</h3>
          ${branch.points.map(point => `<article class="lm-reading-point" data-node="${esc(point.node)}">
            <div><h4>${esc(point.title)}</h4><button type="button" data-map-action="jump"
              data-node="${esc(point.node)}" aria-label="播放 ${esc(point.title)} ${learningMapTime(point.t)}">▶ ${learningMapTime(point.t)}</button></div>
            ${learningPointContent(point)}
          </article>`).join('')}
        </section>`).join('')}
      </div>
    </section>
    <section class="lm-detail" id="lmDetail" aria-label="要点说明和笔记"></section>
    </div>`;
  if (restoreClose) body.querySelector('.lm-close').focus({preventScroll:true});
  view.video = body.querySelector('video');
  for (const event of ['timeupdate', 'seeked', 'ended']) view.video.addEventListener(event, () => syncLearningMap(view));
  view.video.addEventListener('loadedmetadata', () => {
    if (!learningMapCurrent(view) || !view.target) return;
    const {t, autoplay} = view.target;
    view.target = null;
    seekLearningVideo(view, t, autoplay);
    renderLearningPins(view);
    syncLearningMap(view);
  });
  view.video.addEventListener('error', () => {
    if (learningMapCurrent(view) && fallbackBrowserVideo(view.video, view.playback?.media, view.target?.t)) return;
    if (learningMapCurrent(view) && view.video?.getAttribute('src')) learningPlaybackMessage('这个视频暂时无法播放。可以重试点击节点。');
  });
  const resume = view.resume;
  const local = resume && view.timeline.filter(p => p.job === resume.id && p.part === resume.part);
  const initial = local?.findLast(p => p.t <= resume.t + .05) || local?.[0];
  openLearningPin(view, (initial || view.timeline[0]).node, false, initial ? resume.t : undefined);
}

function renderLearningDetail(view, node) {
  const point = view.points.get(node);
  view.detail = node;
  $('#lmDetail').innerHTML = `<h3>${esc(point.title)}</h3>
    ${learningPointContent(point)}
    ${point.text ? `<details><summary>原字幕</summary><blockquote>${esc(point.text)}</blockquote></details>` : ''}
    <label class="lm-note-label" for="lmNote">这个要点的笔记</label>
    <textarea id="lmNote" rows="2" maxlength="4000" placeholder="记下自己的理解或疑问">${esc(view.drafts.get(node) ?? point.note)}</textarea>
    <div class="lm-note-actions"><button type="button" data-map-action="note">保存笔记</button><span id="lmNoteStatus" role="status"></span></div>`;
}

function localLearningTimeline(view) {
  return view.timeline.filter(point => point.job === view.playback?.job && point.part === view.playback.part);
}

function renderLearningPins(view) {
  view.pinsChanged = true;
  const duration = view.video.duration;
  $('#lmPins').innerHTML = Number.isFinite(duration) && duration > 0
    ? localLearningTimeline(view).map(point => `<button type="button" class="lm-pin" data-map-action="jump" data-node="${esc(point.node)}"
       style="--at:${Math.min(100, 100 * point.t / duration)}%" title="${esc(point.title)} · ${learningMapTime(point.t)}"
       aria-label="${esc(point.title)} ${learningMapTime(point.t)}"></button>`).join('')
    : '';
}

function syncLearningMap(view) {
  if (!learningMapCurrent(view) || !view.video || !view.playback) return;
  const cursor = view.target?.t ?? view.video.currentTime;
  const timeline = localLearningTimeline(view);
  const current = timeline.findLast(point => cursor + .05 >= point.t);
  const node = current?.node;
  // Follow native seeking and natural playback, without stealing a note in progress.
  const detail = node || timeline[0]?.node;
  if (detail && detail !== view.detail && !$('#lmDetail').contains(document.activeElement)) {
    renderLearningDetail(view, detail);
  }
  if (view.highlight !== node || view.pinsChanged) {
    const changed = view.highlight !== node;
    view.highlight = node;
    view.pinsChanged = false;
    for (const item of $('#learningMapBody').querySelectorAll('.lm-point, .lm-pin, .lm-reading-point')) {
      if (item.dataset.node === node) item.setAttribute('aria-current', 'true');
      else item.removeAttribute('aria-current');
    }
    for (const branch of $('#learningMapBody').querySelectorAll('.lm-branch')) {
      branch.classList.toggle('is-current', Boolean(branch.querySelector('[aria-current="true"]')));
    }
    if (changed && node && !$('.lm-canvas').hidden) {
      const canvas = $('.lm-canvas');
      const active = canvas.querySelector('.lm-point[aria-current="true"]').getBoundingClientRect();
      const bounds = canvas.getBoundingClientRect();
      const margin = 10;
      const dx = Math.max(0, active.right - bounds.right + margin) + Math.min(0, active.left - bounds.left - margin);
      const dy = Math.max(0, active.bottom - bounds.bottom + margin) + Math.min(0, active.top - bounds.top - margin);
      if (dx || dy) canvas.scrollBy(dx, dy);
    }
  }
  $('#lmClock').textContent = `${learningMapTime(cursor)} / ${learningMapTime(view.video.duration || view.playback.media.duration)}`;
  const firstLocal = view.timeline.indexOf(timeline[0]);
  const index = current ? view.timeline.indexOf(current) : firstLocal - 1;
  const previous = view.timeline[index - (current ? 1 : 0)];
  const next = view.timeline[index + 1];
  const controls = $('#learningMapBody');
  for (const [action, point] of [['previous', previous], ['next', next]]) {
    const button = controls.querySelector(`[data-map-action="${action}"]`);
    button.dataset.node = point?.node || '';
    button.disabled = !point;
  }
  for (const action of ['back', 'forward']) controls.querySelector(`[data-map-action="${action}"]`).disabled = view.video.readyState < 1;
}

function seekLearningVideo(view, seconds, autoplay = true) {
  const video = view.video;
  const max = Number.isFinite(video.duration) ? Math.max(0, video.duration - .05) : seconds;
  video.currentTime = Math.min(max, Math.max(0, seconds));
  if (autoplay) video.play().catch(() => {});
  syncLearningMap(view);
}

function learningPlaybackMessage(text) {
  const message = $('#lmPlaybackError');
  if (message) { message.hidden = !text; message.textContent = text; }
}

function learningNodeUrl(view, node) {
  return `/api/learning-map/${view.data.map_id}/node/${encodeURIComponent(node)}`;
}

async function openLearningPin(view, node, autoplay = true, initialTime) {
  if (!node || !view.points.has(node)) return;
  view.mediaRequest?.abort();
  view.video.pause();
  view.target = null;
  const request = new AbortController();
  view.mediaRequest = request;
  learningPlaybackMessage('正在定位要点…');
  try {
    const response = await fetch(learningNodeUrl(view, node) + '?play=1', {signal: request.signal, cache: 'no-store'});
    const data = await response.json();
    if (!learningMapCurrent(view) || view.mediaRequest !== request || request.signal.aborted) return;
    if (!response.ok) throw Error(data.error || '打不开这个要点的视频');
    learningPlaybackMessage('');
    if (view.detail !== node) renderLearningDetail(view, node);
    const t = initialTime ?? data.t;
    if (view.playback?.job === data.job && view.playback.part === data.part && view.video.readyState >= 1) {
      view.target = null;
      seekLearningVideo(view, t, autoplay);
      return;
    }
    view.playback = data;
    view.target = {t, autoplay};
    $('#lmPlayingTitle').textContent = view.points.get(node).video;
    $('#lmPins').replaceChildren();
    view.video.innerHTML = data.media.subs.map((label, index) =>
      `<track kind="subtitles" src="${esc(data.media.subsrc[index])}" label="${esc(SUB_NAMES[label] || label)}" srclang="${esc(label.split('-')[0])}">`).join('');
    view.video.src = browserVideoSource(data.media) + (t ? `#t=${t}` : '');
    syncLearningMap(view);
  } catch (error) {
    if (learningMapCurrent(view) && !request.signal.aborted) learningPlaybackMessage(error.message);
  }
}

async function learningMapClick(event) {
  const control = event.target.closest('button[data-map-action]');
  const view = learningMapView;
  if (!control || !view || !learningMapCurrent(view)) return;
  const action = control.dataset.mapAction;
  if (action === 'close') { resetLearningMap(); return; }
  if (action === 'graph' || action === 'reading') {
    const reading = action === 'reading';
    $('.lm-canvas').hidden = reading;
    $('.lm-reading').hidden = !reading;
    for (const button of $('.lm-view').querySelectorAll('button')) {
      button.setAttribute('aria-pressed', String(button === control));
    }
  } else if (action === 'load' || action === 'generate') {
    control.disabled = true;
    await loadLearningMap(view, action === 'generate' ? 'POST' : 'GET');
  } else if (['jump', 'previous', 'next'].includes(action)) {
    await openLearningPin(view, control.dataset.node);
  } else if (action === 'back' || action === 'forward') {
    seekLearningVideo(view, view.video.currentTime + (action === 'back' ? -10 : 10), !view.video.paused);
  } else if (action === 'note') {
    const node = view.detail, note = $('#lmNote').value, status = $('#lmNoteStatus');
    control.disabled = true;
    status.textContent = '';
    try {
      const response = await fetch(learningNodeUrl(view, node), {method: 'PUT', signal: view.abort.signal,
        headers: {'Content-Type': 'application/json'}, body: JSON.stringify({note})});
      const result = await response.json();
      if (!learningMapCurrent(view)) return;
      if (!response.ok) throw Error(result.error || '保存失败');
      view.points.get(node).note = result.note;
      if (view.drafts.get(node) === note) view.drafts.delete(node);
      status.textContent = view.drafts.has(node) ? '有未保存的修改' : '笔记已保存';
    } catch (error) {
      if (learningMapCurrent(view)) status.textContent = error.message;
    } finally {
      control.disabled = false;
    }
  }
}

$('#learningMapBody').addEventListener('click', learningMapClick);
$('#learningMapBody').addEventListener('input', event => {
  if (event.target.id === 'lmNote' && learningMapView) {
    learningMapView.drafts.set(learningMapView.detail, event.target.value);
    $('#lmNoteStatus').textContent = '有未保存的修改';
  }
});
