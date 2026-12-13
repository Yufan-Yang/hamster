function setupVideoPreview(el, media, playback) {
  const panel = document.getElementById("videoPreview");
  if (!panel || casting || media.audio || !media.src.startsWith("/play/")) return;
  const api = new URL(media.src,location.origin);
  api.pathname += "/preview";
  const current = () => watching === playback && panel.isConnected && el.isConnected;
  const trigger = document.createElement("button");
  trigger.textContent = "画面预览";
  const hint = document.createElement("p");
  hint.className = "sub";
  hint.textContent = "按缩略图查看位置，拖动后松开即可跳转。";
  panel.append(hint);
  panel.append(trigger);
  const message = document.createElement("span");
  message.setAttribute("role","status");
  panel.append(message);
  trigger.onclick = async () => {
    trigger.disabled = true;
    message.textContent = " 正在准备预览，播放可继续";
    try {
      for (let i=0; i<120 && current(); i++) {
        const result = await fetch(api,{method:i ? "GET" : "POST",cache:"no-store"});
        if (!result.ok) throw Error();
        const data = await result.json();
        if (!current()) return;
        if (data.state === "ready") {
          const image = new Image();
          const url = new URL(api);
          url.searchParams.set("image","1");
          image.src = url.href;
          await image.decode();
          if (!current()) return;
          const canvas = document.createElement("canvas");
          canvas.width=data.width; canvas.height=data.height;
          canvas.style.cssText="display:block;max-width:100%;border-radius:8px;margin:auto";
          const range = document.createElement("input");
          range.type="range"; range.min=0; range.step=.1;
          range.max=Math.max(0,data.duration-.01);
          range.value=el.currentTime;
          range.style.cssText="width:100%;min-height:44px;margin:0";
          range.setAttribute("aria-label","拖动预览，松开跳转");
          const label=document.createElement("output");
          function draw() {
            const time=Number(range.value);
            const i=Math.min(data.times.length-1,Math.floor(time/data.interval));
            canvas.getContext("2d").drawImage(image,i%data.columns*data.width,
              Math.floor(i/data.columns)*data.height,data.width,data.height,0,0,data.width,data.height);
            label.textContent="预览 "+dur(data.times[i])+" · 跳转到 "+dur(time);
            range.setAttribute("aria-valuetext",dur(time));
          }
          range.oninput=draw;
          range.onchange=()=>{if(current())el.currentTime=Number(range.value);};
          panel.replaceChildren(canvas,label,range);
          draw();
          return;
        }
        if (!["queued","running"].includes(data.state)) throw Error();
        await new Promise(resolve=>setTimeout(resolve,Math.min(15000,2000+i*1000)));
      }
      throw Error();
    } catch {
      if (!current()) return;
      trigger.disabled=false;
      message.textContent=" 暂时无法显示预览，请稍后重试";
    }
  };
}
