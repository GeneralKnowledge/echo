// Keeps a copy of the page, so that it opens and records without the laptop.

const CACHE = "echo";
const FILES = [
  "./", "style.css", "app.js", "api.js", "recorder.js", "store.js", "transcript.js", "uploader.js",
  "worklet.js", "icon.svg",
];
const SLOW_MS = 2500;

self.addEventListener("install", (event) => {
  self.skipWaiting();
  event.waitUntil(caches.open(CACHE).then((cache) => cache.addAll(FILES)));
});
self.addEventListener("activate", (event) => event.waitUntil(self.clients.claim()));

self.addEventListener("fetch", (event) => {
  const { pathname } = new URL(event.request.url);
  if (event.request.method !== "GET" || pathname.startsWith("/v1/")) return;
  event.respondWith(load(event.request));
});

async function load(request) {
  const cache = await caches.open(CACHE);
  const saved = await cache.match(request, { ignoreSearch: true });
  const latest = fetch(request).then((response) => {
    if (response.ok) cache.put(request, response.clone());
    return response;
  });
  if (!saved) return latest;
  const slow = new Promise((resolve) => setTimeout(resolve, SLOW_MS, saved));
  return Promise.race([latest.catch(() => saved), slow]);
}
