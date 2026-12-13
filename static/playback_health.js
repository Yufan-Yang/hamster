// Playback measurements live only as long as this player. Never record URLs or titles.
function observePlayback(el, media, playback, startAt) {
  const panel = document.getElementById("playbackHealth");
  if (!panel || casting) return;
  panel.innerHTML = '<div role="status"></div><details><summary>播放诊断</summary><div class="sub"></div></details>';
  const diagnostics = panel.querySelector('details');
  document.getElementById('playbackDiagnostics')?.append(diagnostics);
  const notice = panel.querySelector('[role=status]'), detail = diagnostics.querySelector('.sub');
  const controller = new AbortController(), signal = controller.signal;
  const current = () => !signal.aborted && watching === playback && el.isConnected && !casting;
  const on = (name, fn) => el.addEventListener(name, () => { if (current()) fn(); }, {signal});
  const now = () => performance.now();
  const started = now();
  const stats = playback.health = {firstFrame:null, buffers:0, bufferMs:0, seeks:0, seekMs:0, retries:0, error:""};
  let buffering = null, seeking = null, timer, stall, position = startAt || 0;
  let savedRate = el.playbackRate;
  on("ratechange",()=>{ if (el.readyState && !el.error) savedRate=el.playbackRate; });
  let wantsPlay = el.autoplay, recovering = false, terminal = false;
  const render = () => {
    detail.textContent = [
      stats.firstFrame === null ? "等待首帧" : "首帧 " + stats.firstFrame + " ms",
      "缓冲 " + stats.buffers + " 次，共 " + stats.bufferMs + " ms",
      "跳转 " + stats.seeks + " 次，共 " + stats.seekMs + " ms",
      "自动恢复 " + stats.retries + "/3", stats.error
    ].filter(Boolean).join(" · ");
  };
  function finishBuffer() {
    clearTimeout(stall);
    if (buffering !== null) stats.bufferMs += Math.round(now() - buffering);
    buffering = null;
    render();
  }
  function firstFrame() {
    if (current() && stats.firstFrame === null) {
      stats.firstFrame = Math.round(now() - started);
      render();
    }
  }
  if (el.requestVideoFrameCallback) el.requestVideoFrameCallback(firstFrame);
  else on("loadeddata",firstFrame);
  function retry() {
    if (!current() || terminal || recovering || timer || !el.hasAttribute('src')) return;
    if (stats.retries >= 3) {
      terminal = true;
      notice.textContent = "已停止自动恢复，请检查网络后重新打开视频。";
      return;
    }
    const src = el.src;
    const wait = [1000, 2500, 5000][stats.retries];
    notice.textContent = "连接中断，准备第 " + (stats.retries + 1) + " 次恢复。";
    timer = setTimeout(async () => {
      timer = null;
      if (!current() || terminal || el.src !== src) return;
      recovering = true;
      stats.retries++;
      render();
      const probe = new AbortController();
      const deadline = setTimeout(() => probe.abort(), 8000);
      const abort = () => probe.abort();
      signal.addEventListener('abort',abort,{once:true});
      try {
        const response = await fetch(src,{method:"HEAD",cache:"no-store",signal:probe.signal});
        if (!current() || el.src !== src || terminal) return;
        if ([401,403,404,410].includes(response.status)) {
          terminal = true;
          notice.textContent = "播放地址已失效，请重新打开。";
          return;
        }
        if (response.status !== 200) throw Error();
        const rate = savedRate, resume = wantsPlay, target = position;
        const modes = Array.from(el.textTracks,t=>t.mode);
        el.addEventListener('loadedmetadata', () => {
          if (!current() || el.src !== src) return;
          if (target > 0) el.currentTime = target;
          el.playbackRate = rate;
          Array.from(el.textTracks).forEach((track,i)=>{if(modes[i]) track.mode=modes[i];});
          if (resume) el.play().catch(()=>{if(current()) notice.textContent="连接已恢复，请点击播放。";});
          else {el.pause();notice.textContent="连接已恢复。";}
        },{once:true,signal});
        notice.textContent = "正在恢复播放…";
        el.load();
      } catch {
        recovering = false;
        if (current() && el.src === src) retry();
      } finally {
        recovering = false;
        clearTimeout(deadline);
        signal.removeEventListener('abort',abort);
      }
    }, wait);
  }
  on("timeupdate",()=>{if (el.currentTime > 0 && !el.error) position = el.currentTime;});
  on("play",()=>{wantsPlay=true;});
  on("pause",()=>{if (!el.error && !recovering) {wantsPlay=false;finishBuffer();}});
  on("playing",()=>{
    clearTimeout(timer);timer=null;
    notice.textContent="";
    finishBuffer();
  });
  on("waiting",()=>{
    if (stats.firstFrame===null || el.seeking || el.paused || buffering!==null) return;
    buffering=now();stats.buffers++;render();
    stall=setTimeout(()=>{if (!el.paused && el.readyState<3) retry();},10000);
  });
  on("seeking",()=>{finishBuffer();seeking=now();});
  on("seeked",()=>{
    position=el.currentTime;
    if (seeking!==null) {stats.seeks++;stats.seekMs+=Math.round(now()-seeking);seeking=null;render();}
  });
  on("error",()=>{
    const code = el.error?.code;
    if (!code) return;
    stats.error = !navigator.onLine ? "设备离线" : ["","播放中止","网络中断","解码失败","格式或来源不受支持"][code] || "播放失败";
    render();
    if (code===2 || (!navigator.onLine && code===4)) retry();
    else if (code===3 || code===4) notice.textContent="无法解码当前版本，请尝试兼容版本或下载原文件。";
  });
  playback.stopHealth = () => { controller.abort();clearTimeout(timer);clearTimeout(stall); };
  render();
}
