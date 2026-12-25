// 拾光's service worker. Its only job: the page opens without the Pi, so books cached on this device can be read
// (away from home). Browsers run service workers only over https or on localhost — on the LAN's plain http the page
// never registers it. The network always comes first; the cached page and static files are used only when the
// network fails. The API, videos and books never go through it (books are cached by the page, in IndexedDB).
const CACHE = "shiguang-shell-v30-goals";
const SHELL = ["/", "/static/library_selection.js", "/static/private_assets.js", "/static/library_views.js", "/static/library_views.css", "/static/transfers.js", "/static/transfers.css", "/static/job_progress.js", "/static/live.js", "/static/live.css", "/static/crawl.js", "/static/crawl.css", "/static/trash.js", "/static/trash.css", "/static/personal_collections.js", "/static/personal_collections.css", "/static/main_search.js", "/static/saved_search.js", "/static/saved_search.css", "/static/sources.js", "/static/sources.css", "/static/ai_activity.js", "/static/ai_activity.css", "/static/playback_assist.js", "/static/playback_assist.css", "/static/health_monitor.js", "/static/goals.js?v=1", "/static/goals.css?v=1", "/static/steward.js", "/static/steward.css", "/static/intro.js", "/static/player_series.js", "/static/player_series.css", "/static/pixel.woff2", "/static/pdfjs/pdf.min.mjs", "/static/pdfjs/pdf.worker.min.mjs", "/static/favicon.png", "/static/apple-touch-icon.png", "/static/library_updates.css", "/static/learning_map.css", "/static/library_updates.js", "/static/video_preview.js", "/static/background_audio.js", "/static/playback_health.js", "/static/learning_map.js", "/static/file_browser.css", "/static/file_browser.js", "/static/content_search.js"];

self.addEventListener("install", e => {
  e.waitUntil(caches.open(CACHE).then(c => c.addAll(SHELL.map(path => new Request(path, {cache: 'reload'})))).then(() => self.skipWaiting()));
});
self.addEventListener("activate", e => {
  e.waitUntil(caches.keys().then(keys => Promise.all(keys.filter(k => k !== CACHE).map(k => caches.delete(k))))
    .then(() => self.clients.claim()));
});
self.addEventListener("fetch", e => {
  const url = new URL(e.request.url);
  if (e.request.method !== "GET" || url.origin !== location.origin) return;
  const nav = e.request.mode === "navigate";
  if (!nav && !url.pathname.startsWith("/static/")) return;  // as if there were no service worker
  const key = nav ? "/" : url.pathname;
  e.respondWith(fetch(e.request).then(r => {
    if (r.ok && (!nav || url.pathname === "/")) { const copy = r.clone(); caches.open(CACHE).then(c => c.put(key, copy)); }
    return r;
  }).catch(() => caches.match(key).then(r => r || Response.error())));
});
