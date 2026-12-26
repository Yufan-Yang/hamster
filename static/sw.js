// Network first for the app shell. Private data, media and API traffic bypass this worker.
const CACHE = "shiguang-shell-v31-motion";
const SHELL = ["/", "/static/library_selection.js", "/static/private_assets.js", "/static/library_views.js", "/static/library_views.css", "/static/transfers.js", "/static/transfers.css", "/static/job_progress.js", "/static/live.js", "/static/live.css", "/static/crawl.js", "/static/crawl.css", "/static/trash.js", "/static/trash.css", "/static/personal_collections.js", "/static/personal_collections.css", "/static/main_search.js", "/static/saved_search.js", "/static/saved_search.css", "/static/sources.js", "/static/sources.css", "/static/ai_activity.js", "/static/ai_activity.css", "/static/playback_assist.js", "/static/playback_assist.css", "/static/health_monitor.js", "/static/motion.css", "/static/goals.js", "/static/goals.css", "/static/steward.js", "/static/steward.css", "/static/intro.js", "/static/player_series.js", "/static/player_series.css", "/static/pixel.woff2", "/static/pdfjs/pdf.min.mjs", "/static/pdfjs/pdf.worker.min.mjs", "/static/favicon.png", "/static/apple-touch-icon.png", "/static/library_updates.css", "/static/learning_map.css", "/static/library_updates.js", "/static/video_preview.js", "/static/background_audio.js", "/static/playback_health.js", "/static/learning_map.js", "/static/file_browser.css", "/static/file_browser.js", "/static/content_search.js"];

self.addEventListener("install", e => {
  e.waitUntil(caches.open(CACHE).then(c => c.addAll(SHELL.map(path => new Request(path, {cache: 'reload'})))).then(() => self.skipWaiting()));
});
self.addEventListener("activate", e => {
  e.waitUntil(caches.keys().then(keys => Promise.all(keys.filter(k => k.startsWith("shiguang-shell-") && k !== CACHE).map(k => caches.delete(k))))
    .then(() => self.clients.claim()));
});
self.addEventListener("fetch", e => {
  const url = new URL(e.request.url);
  if (e.request.method !== "GET" || url.origin !== location.origin) return;
  const key = url.pathname;
  if (!SHELL.includes(key) || (key === "/" && e.request.mode !== "navigate")) return;

  const network = fetch(e.request);
  e.waitUntil(network.then(response => {
    if (!response.ok || response.redirected) return;
    const copy = response.clone();
    return caches.open(CACHE).then(cache => cache.put(key, copy));
  }).catch(() => {}));

  e.respondWith((async () => {
    // A gateway can stall or return an error even when the device is online.
    // Only use the current build, and keep the original response on a cache miss.
    let timer;
    try {
      const timeout = new Promise(resolve => {timer = setTimeout(resolve, 4000);});
      const response = await Promise.race([network.catch(() => null), timeout]);
      if (response && response.status < 500) return response;
      const saved = await caches.match(key, {cacheName: CACHE}).catch(() => null);
      return saved || response || await network;
    } finally {
      clearTimeout(timer);
    }
  })());
});
