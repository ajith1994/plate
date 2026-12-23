// Service worker: a script the browser keeps and runs even without the server.
// Its only jobs are opening the page offline and showing notifications. The
// tasks themselves live in IndexedDB (see offline.js), never in this cache.
"use strict";
const CACHE = "plate-shell";
const SHELL = ["./", "offline.js", "favicon.svg", "manifest.webmanifest"];
const WAIT_MS = 3000;   // without the VPN a request can hang instead of failing

self.addEventListener("install", e => e.waitUntil((async () => {
  const cache = await caches.open(CACHE);
  await cache.addAll(SHELL.map(u => new Request(u, {cache: "reload"})));
  await self.skipWaiting();
})()));
self.addEventListener("activate", e => e.waitUntil(self.clients.claim()));

self.addEventListener("fetch", e => {
  const url = new URL(e.request.url);
  url.search = ""; url.hash = "";
  const shellUrls = SHELL.map(u => new URL(u, self.registration.scope).href);
  if (e.request.method === "GET" && shellUrls.includes(url.href)) {
    e.respondWith(networkFirst(url.href));
  }
});

let useSavedUntil = 0;   // once one file was too slow, don't wait for the next ones
// The server's version when it answers in time, so updates show up at once;
// otherwise the saved one.
async function networkFirst(href) {
  const cache = await caches.open(CACHE);
  if (Date.now() < useSavedUntil) {
    const saved = await cache.match(href);
    if (saved) return saved;
  }
  const fromServer = fetch(href, {cache: "no-cache"}).then(async r => {
    if (!r.ok) throw new Error("HTTP " + r.status);
    await cache.put(href, r.clone());
    return r;
  });
  const tooSlow = new Promise((_, no) => setTimeout(() => no(new Error("timeout")), WAIT_MS));
  try {
    return await Promise.race([fromServer, tooSlow]);
  } catch (e) {
    fromServer.catch(() => {});
    useSavedUntil = Date.now() + 5000;
    return (await cache.match(href)) || fromServer;
  }
}

self.addEventListener("notificationclick", e => {
  e.notification.close();
  e.waitUntil((async () => {
    const open = await self.clients.matchAll({type: "window"});
    return open.length ? open[0].focus() : self.clients.openWindow("./");
  })());
});
