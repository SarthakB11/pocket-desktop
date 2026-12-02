// Minimal service worker: network-first shell (falls back to cache offline),
// network-passthrough for everything else.
const CACHE = "laptop-remote-v10";  // B6-Lite: bumped for Previous window button
const SHELL = ["/", "/index.html", "/manifest.webmanifest", "/icon.svg"];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches
      .open(CACHE)
      .then((cache) => cache.addAll(SHELL))
      .then(() => self.skipWaiting()),
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) =>
        Promise.all(
          keys.filter((k) => k !== CACHE).map((k) => caches.delete(k)),
        ),
      )
      .then(() => self.clients.claim()),
  );
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  const url = new URL(req.url);

  // Never touch the WebSocket endpoint, non-GET requests, or cross-origin requests.
  if (
    req.method !== "GET" ||
    url.origin !== self.location.origin ||
    url.pathname === "/ws"
  ) {
    return;
  }

  // Network-first for the app shell: always try to get the latest version so
  // a protocol/client change is picked up immediately (a standalone PWA has
  // no reload button, so a stale cached shell would otherwise be stuck).
  // Fall back to the cache only when the network is unavailable.
  event.respondWith(
    fetch(req)
      .then((res) => {
        if (res && res.ok) {
          const copy = res.clone();
          caches.open(CACHE).then((cache) => cache.put(req, copy));
        }
        return res;
      })
      .catch(() =>
        caches.match(req).then((cached) => cached || Response.error()),
      ),
  );
});
