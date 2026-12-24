const CACHE_NAME = "cubeplus-pwa-v1";
const SHELL_ASSETS = [
  "/",
  "/manifest.json",
  "/static/icons/icon-192.png",
  "/static/icons/icon-512.png",
  "/static/icons/favicon-64.png"
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => cache.addAll(SHELL_ASSETS)).catch(() => {})
  );
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k)))
    )
  );
  self.clients.claim();
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;

  // Never cache live trading, auth, or admin API endpoints
  if (
    url.pathname.startsWith("/api/") ||
    url.pathname.startsWith("/bot/") ||
    url.pathname.startsWith("/admin/") ||
    url.pathname === "/logs" ||
    url.pathname === "/login" ||
    url.pathname === "/register" ||
    url.pathname === "/connect-broker" ||
    url.pathname === "/broker-config" ||
    url.pathname === "/start-bot" ||
    url.pathname === "/stop-bot"
  ) {
    return;
  }

  // Cache-first for static icons
  if (url.pathname.startsWith("/static/")) {
    event.respondWith(
      caches.match(req).then((cached) => cached || fetch(req))
    );
    return;
  }

  // Network-first for app shell pages
  event.respondWith(
    fetch(req)
      .then((resp) => {
        if (resp && resp.status === 200) {
          const clone = resp.clone();
          caches.open(CACHE_NAME).then((cache) => cache.put(req, clone)).catch(() => {});
        }
        return resp;
      })
      .catch(() => caches.match(req))
  );
});
