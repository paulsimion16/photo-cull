// Keeps the whole app on the phone, so it opens without internet.
const CACHE = "photo-cull";
const FILES = ["./", "app.webmanifest", "icon-180.png", "icon-192.png", "icon-512.png"];

self.addEventListener("install", (e) => {
  e.waitUntil((async () => {
    const cache = await caches.open(CACHE);
    await cache.addAll(FILES.map((url) => new Request(url, { cache: "reload" })));
    await self.skipWaiting();
  })());
});
self.addEventListener("activate", (e) => e.waitUntil(self.clients.claim()));

self.addEventListener("fetch", (e) => {
  if (e.request.method !== "GET" || new URL(e.request.url).origin !== location.origin) return;
  const page = e.request.mode === "navigate";
  e.respondWith((async () => (await caches.match(page ? "./" : e.request, { cacheName: CACHE, ignoreSearch: true })) || fetch(e.request))());
  if (page) e.waitUntil(renew());
});

/** With internet, get a newer version and tell the open app about it. */
async function renew() {
  try {
    const res = await fetch("./", { cache: "no-cache" });
    // The sign-in page of a hotel or train Wi-Fi must not take the place of the app.
    const text = await res.clone().text();
    if (!res.ok || res.redirected || !text.includes("<title>Photo Cull</title>")) return;
    const cache = await caches.open(CACHE), before = await (await cache.match("./"))?.text();
    if (text === before) return;
    await cache.put("./", res);
    for (const client of await self.clients.matchAll()) client.postMessage("newer");
  } catch { /* no internet */ }
}
