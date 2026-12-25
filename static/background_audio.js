// Listening is a deliberate handoff. The video stays usable until its seekable
// audio track is ready. A late response must never replace a different player.
function listenURL(source) {
  const url = new URL(source, location.href);
  if (url.origin !== location.origin || !/^\/play\/\d+\/\d+$/.test(url.pathname)) return '';
  url.searchParams.set('listen','1');
  return url.pathname + url.search;
}

function setupListening(job, item, playback, media) {
  const button = playback.listening ? $('#backToVideo') : $('#listenToggle'), panel = $('#listenStatus');
  if (!button || !panel || !media || casting) return;
  const owner = storageOwner, view = privateViewEpoch, epoch = watchOpenEpoch;
  if (playback.listening) {
    media.addEventListener('error', () => {
      if (watching === playback && media.error && media.error.code !== 1) {
        panel.hidden = false;
        panel.textContent = '音轨暂时不可用，可切回视频继续。';
      }
    });
  }
  const current = () => watching === playback && media.isConnected && owner === storageOwner
    && view === privateViewEpoch && epoch === watchOpenEpoch && !casting;
  let poll, request;
  const dismiss = () => {
    clearTimeout(poll);
    request?.abort(); request = null;
    panel.hidden = true;
    button.textContent = playback.listening ? '切回视频' : '后台听';
  };
  playback.stopListen = dismiss;
  const switchMode = () => {
    if (!current()) return;
    const time = Number.isFinite(media.currentTime) && media.readyState ? media.currentTime : playback.switchPosition || 0;
    openWatch(playback.id, playback.part, time, {
      from:playback, job, listening:!playback.listening, paused:media.paused,
      rate:media.playbackRate, volume:media.volume, muted:media.muted
    });
  };
  button.onclick = async () => {
    if (!current()) return;
    if (request) { dismiss(); return; }
    if (playback.listening) { switchMode(); return; }
    const url = listenURL(item.src);
    if (!url) { toast('这个视频暂时无法提取音轨'); return; }
    const controller = request = new AbortController();
    const pending = () => current() && request === controller && !controller.signal.aborted;
    const deadline = Date.now() + 1800000;
    button.textContent = '取消切换';
    $('#playbackSettings').open = false;
    panel.hidden = false;
    panel.innerHTML = '正在准备音轨，视频可继续播放。<button class="link" type="button">取消</button>';
    panel.querySelector('button').onclick = dismiss;
    let errors = 0;
    async function check() {
      if (!pending()) return;
      try {
        const result = await fetch(url,{method:'HEAD',signal:controller.signal,cache:'no-store'});
        if (!pending()) return;
        if (result.status === 200 && result.headers.get('Content-Type')?.startsWith('audio/')) {
          if (document.hidden || media.ended) {
            dismiss();
            panel.hidden = false;
            panel.innerHTML = '音轨已就绪。<button type="button" class="link">切换到后台听</button>';
            panel.querySelector('button').onclick = switchMode;
          } else switchMode();
          return;
        }
        if (result.status !== 202) {
          dismiss(); toast(result.status === 404 ? '播放权限或文件已变更，请重新打开' : '没有可用音轨或音轨准备失败');
          return;
        }
        errors = 0;
      } catch (_) {
        if (!pending()) return;
        ++errors;
      }
      if (Date.now() >= deadline || errors >= 3) {
        dismiss(); toast('暂时无法准备音轨，请稍后重新尝试'); return;
      }
      poll = setTimeout(check,2000);
    }
    await check();
  };
}

function bindSystemPlayback(el, playback) {
  const session = navigator.mediaSession;
  const active = () => watching === playback && el.isConnected && !casting;
  const signal = new AbortController();
  const registered = [];
  function on(action, fn) {
    try {
      session.setActionHandler(action, details => {
        if (active()) fn(details);
      });
      registered.push(action);
    } catch (_) {} // Supported actions vary even among Media Session implementations.
  }
  function sync() {
    if (!session || !active()) return;
    try {
      session.playbackState = el.paused || el.ended ? 'paused' : 'playing';
      if (Number.isFinite(el.duration) && el.duration > 0 && el.playbackRate > 0) {
        session.setPositionState?.({duration:el.duration, playbackRate:el.playbackRate,
          position:Math.min(el.duration,Math.max(0,el.currentTime))});
      }
    } catch (_) {}
  }
  let previous;
  if (el.tagName === 'AUDIO' && navigator.audioSession) {
    try {
      previous = navigator.audioSession.type;
      navigator.audioSession.type = 'playback';
    } catch (_) {}
  }
  if (session) {
    on('play', () => el.play().catch(()=>toast('请回到页面点播放')));
    on('pause', () => { el.pause(); if (typeof cancelNextEpisode === 'function') cancelNextEpisode(); });
    on('seekbackward', event => shiftWatchTime(el,-(event.seekOffset || 10)));
    on('seekforward', event => shiftWatchTime(el,event.seekOffset || 10));
    on('seekto', event => {
      if (Number.isFinite(event.seekTime) && Number.isFinite(el.duration)) el.currentTime = Math.min(el.duration,Math.max(0,event.seekTime));
    });
    for (const event of ['play','playing','pause','ended','seeked','loadedmetadata','durationchange','ratechange']) {
      el.addEventListener(event, sync, {signal:signal.signal});
    }
    sync();
  }
  playback.stopSystem = () => {
    signal.abort();
    for (const action of registered) { try { session.setActionHandler(action,null); } catch (_) {} }
    if (session) {
      try { session.setPositionState?.(); } catch (_) {}
      try { session.playbackState = 'none'; } catch (_) {}
      try { session.metadata = null; } catch (_) {}
    }
    if (previous !== undefined) { try { navigator.audioSession.type = previous; } catch (_) {} }
  };
}

function compactListening(compact) {
  const watch = $('#watch'), audio = $('#watchBody audio');
  if (compact && (!audio || !watching || casting)) return;
  watch.classList.toggle('listening-dock', compact);
  document.body.classList.toggle('listening-active', compact);
  document.body.style.overflow = compact ? '' : 'hidden';
  if (compact) {
    watch.scrollTop = 0;
    $('#listenExpand').focus({preventScroll:true});
  } else {
    $('#listenMinimize')?.focus({preventScroll:true});
  }
}
