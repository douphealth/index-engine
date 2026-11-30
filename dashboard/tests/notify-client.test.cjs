"use strict";
// The phone side of "Notify me on this phone" (public/notify.js), in a stand-in browser: a subscription the dashboard
// dropped is handed back to it, and one made with a rotated VAPID key is replaced (UI-7).
const test = require("node:test"), assert = require("node:assert/strict");
const fs = require("node:fs"), path = require("node:path"), vm = require("node:vm");

const b64u = (bytes) => Buffer.from(bytes).toString("base64").replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
const NEW_KEY = new Uint8Array(65).fill(7), OLD_KEY = new Uint8Array(65).fill(3);

function browser({ subKey, publicKey = NEW_KEY }) {
  const posts = [], events = [];
  let sub = subKey ? makeSub("https://push.example/old", subKey) : null;
  function makeSub(endpoint, key) {
    return { endpoint, options: { applicationServerKey: key.buffer.slice(0) },
      toJSON: () => ({ endpoint, keys: { p256dh: b64u(new Uint8Array(65).fill(1)), auth: b64u(new Uint8Array(16).fill(2)) } }),
      unsubscribe: async () => { events.push(["unsubscribe", endpoint]); sub = null; return true; } };
  }
  const pushManager = {
    getSubscription: async () => sub,
    subscribe: async (o) => { events.push(["subscribe", b64u(o.applicationServerKey)]); sub = makeSub("https://push.example/new", o.applicationServerKey); return sub; },
  };
  const reg = { pushManager };
  const json = (body) => ({ ok: true, status: 200, headers: { get: () => "application/json" }, json: async () => body });
  const window = {
    isSecureContext: true, PushManager: function () {}, Notification: { permission: "granted", requestPermission: async () => "granted" },
    matchMedia: () => ({ matches: false }), atob: (s) => Buffer.from(s, "base64").toString("binary"),
    navigator: { userAgent: "Mozilla/5.0 (Linux; Android 14) Chrome/130", serviceWorker: {
      getRegistration: async () => reg, register: async () => reg, ready: Promise.resolve(reg), addEventListener() {} } },
    fetch: async (url, opts = {}) => {
      if (url === "/api/push/key") return json({ publicKey: b64u(publicKey), ntfy: false });
      posts.push([url, JSON.parse(opts.body || "{}")]);
      return json({ ok: true, subscriptions: 1 });
    },
    location: { origin: "https://dash.example" },
  };
  window.window = window;
  const ctx = vm.createContext({ ...window, window, document: { createElement() { return {}; } }, Uint8Array, URL });
  ctx.Notification = window.Notification;
  vm.runInContext(fs.readFileSync(path.join(__dirname, "../public/notify.js"), "utf8"), ctx);
  return { Notify: ctx.window.Notify || ctx.Notify, posts, events };
}

test("a phone's subscription the dashboard dropped is handed back once, so 'On' is true", async () => {
  const b = browser({ subKey: NEW_KEY });
  const st = await b.Notify.status();
  assert.equal(st.subscribed, true);
  assert.deepEqual(b.posts.map(([u, body]) => [u, body.endpoint]), [["/api/push/subscribe", "https://push.example/old"]]);
  await b.Notify.status();
  assert.equal(b.posts.length, 1, "once per page, not on every redraw");
});

test("a subscription made with a rotated VAPID key reads as off, and Turn on replaces it", async () => {
  const b = browser({ subKey: OLD_KEY });
  assert.equal((await b.Notify.status()).subscribed, false, "the dashboard can no longer push to it");
  assert.equal(b.posts.length, 0);
  await b.Notify.subscribe();
  assert.deepEqual(b.events, [["unsubscribe", "https://push.example/old"], ["subscribe", b64u(NEW_KEY)]]);
  assert.deepEqual(b.posts.map(([u, body]) => [u, body.endpoint]), [["/api/push/subscribe", "https://push.example/new"]]);
  assert.equal((await b.Notify.status()).subscribed, true);
});
