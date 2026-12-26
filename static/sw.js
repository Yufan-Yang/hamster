// Network first for the app shell. Private data, media and API traffic bypass this worker.
const CACHE = "shiguang-shell-v36-navigation";
const SHELL = [
  "/",
  "/static/favicon.png?v=2",
  "/static/apple-touch-icon.png?v=2",
  "/static/pixel.woff2?v=1",
  "/static/sections.css?v=20261226-nav1",
  "/static/motion.css?v=1",
  "/static/pdfjs/pdf.min.mjs?v=1",
  "/static/pdfjs/pdf.worker.min.mjs?v=1",
  "/static/live.js?v=20261226-archive",
  "/static/trash.js?v=20261226-nav1",
  "/static/transfers.js?v=20261226-nav1",
  "/static/job_progress.js?v=20261212-v1",
  "/static/main_search.js?v=20261226-nav1",
  "/static/saved_search.js?v=20261212-media-v1",
  "/static/sources.js?v=20261226-nav1",
  "/static/personal_collections.js?v=20261226-nav1",
  "/static/library_updates.js?v=20261213-classic",
  "/static/ai_activity.js?v=20261024-v2",
  "/static/health_monitor.js?v=20261115-v1",
  "/static/video_preview.js?v=20261213-clean",
  "/static/background_audio.js?v=20261226-a1",
  "/static/playback_health.js?v=20261213-clean",
  "/static/playback_assist.js?v=20261115-v1",
  "/static/goals.js?v=2",
  "/static/steward.js?v=20261226-parts",
  "/static/intro.js?v=20261024-v2",
  "/static/player_series.js?v=20261226-nav1",
  "/static/learning_map.js?v=20261226-nav1",
  "/static/file_browser.css?v=20261226-2",
  "/static/file_browser.js?v=20261226-nav1",
  "/static/content_search.js?v=1",
  "/static/library_views.js?v=20261226-nav1",
  "/static/private_assets.js?v=20261213-v1",
  "/static/library_selection.js?v=20261213-v3"
];

self.addEventListener("install", e => {
  // Match the page's exact versioned URLs. Never reuse a stale, unversioned
  // HTTP response when installing a new shell.
  const assets = SHELL.map(path => new Request(path, {cache: path.includes('?v=') ? 'default' : 'no-cache'}));
  e.waitUntil(caches.open(CACHE).then(c => c.addAll(assets)).then(() => self.skipWaiting()));
});
self.addEventListener("activate", e => {
  e.waitUntil(caches.keys().then(keys => Promise.all(keys.filter(k => k.startsWith("shiguang-shell-") && k !== CACHE).map(k => caches.delete(k))))
    .then(() => self.clients.claim()));
});
self.addEventListener("fetch", e => {
  const url = new URL(e.request.url);
  if (e.request.method !== "GET" || url.origin !== location.origin) return;
  const key = url.pathname === '/' ? '/' : url.pathname + url.search;
  if (!SHELL.includes(key) || (key === "/" && e.request.mode !== "navigate")) return;

  // An online visit can see the next release before its worker is ready.
  // Only install() may write a complete offline snapshot.
  const network = fetch(e.request);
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
