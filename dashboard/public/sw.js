// Index Engine's service worker: it only shows the dashboard's notifications. A push carries no content; the worker
// asks the dashboard what is new (GET /api/notifications?since=...) and shows each item. A tap opens its page.
// No caching and no fetch handler: the dashboard always loads fresh.
"use strict";
const LAST = "/__ie-last-notification";       // remembered in the Cache API: a worker has no localStorage
const HOME = "/#/";
const MAX_SHOWN = 4;

const sameOrigin = (url) => {
  try {
    const u = new URL(url || HOME, self.location.origin);
    return u.origin === self.location.origin ? u.href : new URL(HOME, self.location.origin).href;
  } catch { return new URL(HOME, self.location.origin).href; }
};
async function lastSeen() {
  try { const r = await (await caches.open("ie-notify")).match(LAST); return r ? await r.text() : ""; } catch { return ""; }
}
async function remember(at) {
  try { await (await caches.open("ie-notify")).put(LAST, new Response(at)); } catch { /* shown again next time at worst */ }
}
const show = (title, body, url, tag, at) => self.registration.showNotification(title || "Index Engine", {
  body: body || "", tag, icon: "/icon-192.png", badge: "/icon-192.png", data: { url: sameOrigin(url) }, timestamp: Date.parse(at || "") || Date.now() });

self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (event) => event.waitUntil(self.clients.claim()));

self.addEventListener("push", (event) => event.waitUntil((async () => {
  const since = await lastSeen();
  let items = [];
  try {
    const r = await fetch(`/api/notifications${since ? `?since=${encodeURIComponent(since)}` : ""}`, { credentials: "include", cache: "no-store" });
    const body = r.ok && (r.headers.get("Content-Type") || "").includes("json") ? await r.json() : null;
    items = Array.isArray(body && body.items) ? body.items : [];
  } catch { /* offline or signed out: the generic notification below */ }
  if (!items.length) {        // a push must always show something
    await show("Index Engine", "Something new needs a look. Open the dashboard to see it.", HOME, "ie-generic");
    return;
  }
  items.sort((a, b) => (String(a.at) < String(b.at) ? -1 : 1));
  const recent = items.slice(-MAX_SHOWN);
  for (const it of recent) await show(it.title, it.body, it.url, `ie-${it.kind || "note"}-${it.id}`, it.at);
  if (items.length > recent.length) await show("Index Engine", `And ${items.length - recent.length} more. Open the dashboard to see them.`, HOME, "ie-more");
  await remember(String(items[items.length - 1].at || ""));
})()));

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  const url = sameOrigin((event.notification.data || {}).url);
  event.waitUntil((async () => {
    const wins = await self.clients.matchAll({ type: "window", includeUncontrolled: true });
    const open = wins.find((w) => new URL(w.url).origin === self.location.origin);
    if (!open) { await self.clients.openWindow(url); return; }
    try { await open.focus(); } catch { /* focus is best effort */ }
    try { if ("navigate" in open && await open.navigate(url)) return; } catch { /* a page this worker does not control yet */ }
    open.postMessage({ type: "ie-open", url });          // notify.js on the page follows it
  })());
});
