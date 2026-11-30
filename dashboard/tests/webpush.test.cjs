"use strict";
// Delivery: the VAPID token, payload-less Web Push, dropping dead subscriptions, ntfy, and the session endpoints a
// phone uses (/api/push/*, /api/notifications).
const test = require("node:test"), assert = require("node:assert/strict");
const { database, call, post, iso, MIN, HOUR } = require("./d1-shim.cjs");

const lib = () => import("../lib/webpush.js");
const b64url = (buf) => Buffer.from(buf).toString("base64url");
const unb64url = (s) => new Uint8Array(Buffer.from(s, "base64url"));

async function vapidPair() {
  const pair = await crypto.subtle.generateKey({ name: "ECDSA", namedCurve: "P-256" }, true, ["sign", "verify"]);
  const jwk = await crypto.subtle.exportKey("jwk", pair.privateKey);
  return {
    pair,
    VAPID_PUBLIC_KEY: b64url(await crypto.subtle.exportKey("raw", pair.publicKey)),
    VAPID_PRIVATE_KEY: b64url(await crypto.subtle.exportKey("pkcs8", pair.privateKey)),
    raw: jwk.d,
  };
}

async function verifies(publicKey, jwt) {
  const [h, c, s] = jwt.split(".");
  return crypto.subtle.verify({ name: "ECDSA", hash: "SHA-256" }, publicKey, unb64url(s), new TextEncoder().encode(`${h}.${c}`));
}

// A fetch stand-in that records calls and answers with the status the URL maps to (default 201).
function recorder(statuses = {}) {
  const calls = [];
  const fetcher = async (url, init) => {
    calls.push({ url: String(url), method: init.method, headers: { ...init.headers }, body: init.body });
    return new Response(null, { status: statuses[url] || 201 });
  };
  return { calls, fetcher };
}

function subscribe(db, endpoint, failCount = 0) {
  db.sql.prepare("INSERT INTO push_subscriptions (endpoint, p256dh, auth, label, created_at, fail_count) VALUES (?, 'p', 'a', 'phone', ?, ?)")
    .run(endpoint, iso(), failCount);
}
const endpoints = (db) => db.sql.prepare("SELECT endpoint FROM push_subscriptions ORDER BY endpoint").all().map((r) => r.endpoint);

test("the VAPID token: ES256 header, the push service as audience, a 12-hour expiry, the subject, and a signature that verifies", async () => {
  const { vapidJwt } = await lib();
  const keys = await vapidPair();
  const env = { ...keys, VAPID_SUBJECT: "mailto:owner@example.com" };
  const now = Date.parse("2026-11-30T12:00:00Z");
  const jwt = await vapidJwt(env, "https://fcm.googleapis.com", now);
  const [h, c, s] = jwt.split(".");
  assert.deepEqual(JSON.parse(Buffer.from(h, "base64url")), { typ: "JWT", alg: "ES256" });
  assert.deepEqual(JSON.parse(Buffer.from(c, "base64url")),
    { aud: "https://fcm.googleapis.com", exp: now / 1000 + 12 * 3600, sub: "mailto:owner@example.com" });
  assert.equal(unb64url(s).length, 64, "raw r||s, as JWS wants");
  assert.ok(await verifies(keys.pair.publicKey, jwt));
  // A bare 32-byte private key (as other VAPID tools print it) signs the same way.
  const raw = await vapidJwt({ ...env, VAPID_PRIVATE_KEY: keys.raw }, "https://web.push.apple.com", now);
  assert.ok(await verifies(keys.pair.publicKey, raw));
  // Without VAPID_SUBJECT the dashboard's address is the subject.
  const noSub = await vapidJwt({ ...keys, DASHBOARD_URL: "https://dash.example.workers.dev" }, "https://x.example", now);
  assert.equal(JSON.parse(Buffer.from(noSub.split(".")[1], "base64url")).sub, "https://dash.example.workers.dev");
});

test("a notification is recorded and pushed without payload (TTL 3600, Urgency high for urgent kinds); a 410 removes the subscription", async () => {
  const { sendNotification } = await lib();
  const keys = await vapidPair();
  const db = database(); try {
    const live = "https://fcm.googleapis.com/fcm/send/live", gone = "https://updates.push.services.mozilla.com/wpush/v2/gone";
    const missing = "https://web.push.apple.com/missing";
    subscribe(db, live); subscribe(db, gone); subscribe(db, missing);
    const { calls, fetcher } = recorder({ [gone]: 410, [missing]: 404 });
    const env = { DB: db.DB, ...keys, VAPID_SUBJECT: "mailto:owner@example.com" };
    const n = { kind: "engine_silent", severity: "high", urgency: "high", title: "Your PC has gone silent", body: "No heartbeat since 10:30.",
      url: "/#/", dedupe_key: "engine_silent:2026-11-30T08:30:00.000Z" };
    const r = await sendNotification(env, n, { fetcher });
    assert.deepEqual(r.push, { sent: 1, failed: 0, removed: 2 });
    assert.equal(r.channels, "push:1");
    assert.equal(r.ntfy, null);
    assert.equal(calls.length, 3);
    for (const c of calls) {
      assert.equal(c.method, "POST");
      assert.equal(c.body, "", "no payload");
      assert.equal(c.headers.TTL, "3600");
      assert.equal(c.headers.Urgency, "high");
      const m = c.headers.Authorization.match(/^vapid t=([^,]+), k=(.+)$/);
      assert.ok(m, c.headers.Authorization);
      assert.equal(m[2], keys.VAPID_PUBLIC_KEY);
      assert.equal(JSON.parse(Buffer.from(m[1].split(".")[1], "base64url")).aud, new URL(c.url).origin);
      assert.ok(await verifies(keys.pair.publicKey, m[1]));
    }
    assert.deepEqual(endpoints(db), [live]);
    assert.ok(db.sql.prepare("SELECT last_ok_at FROM push_subscriptions").get().last_ok_at);
    const row = db.sql.prepare("SELECT kind, title, sent_at, channels FROM notifications").get();
    assert.equal(row.kind, "engine_silent");
    assert.ok(row.sent_at);
    assert.equal(row.channels, "push:1");
    // The same dedupe_key again: already sent, nothing happens.
    assert.equal(await sendNotification(env, n, { fetcher }), null);
    assert.equal(calls.length, 3);
    // A normal one goes with Urgency normal.
    await sendNotification(env, { ...n, kind: "digest", severity: "info", urgency: "normal", dedupe_key: "digest:2026-11-30" }, { fetcher });
    assert.equal(calls[3].headers.Urgency, "normal");
  } finally { db.sql.close(); }
});

test("a subscription that keeps failing is dropped after 10 failures in a row; without VAPID keys nothing is pushed", async () => {
  const { pushAll } = await lib();
  const keys = await vapidPair();
  const db = database(); try {
    const flaky = "https://fcm.googleapis.com/fcm/send/flaky";
    subscribe(db, flaky, 9);
    const { calls, fetcher } = recorder({ [flaky]: 500 });
    assert.deepEqual(await pushAll({ DB: db.DB }, "normal", { fetcher }), { sent: 0, failed: 0, removed: 0 });
    assert.equal(calls.length, 0, "no keys: no push");
    assert.deepEqual(await pushAll({ DB: db.DB, ...keys }, "normal", { fetcher }), { sent: 0, failed: 1, removed: 0 });
    assert.deepEqual(endpoints(db), []);
  } finally { db.sql.close(); }
});

test("with NTFY_URL set, ntfy gets the text with Title, Click (the deep link), Priority and Tags", async () => {
  const { sendNotification } = await lib();
  const db = database(); try {
    const { calls, fetcher } = recorder();
    const env = { DB: db.DB, NTFY_URL: "https://ntfy.sh/ie-test-topic", NTFY_TOKEN: "tk_test", DASHBOARD_URL: "https://dash.example.workers.dev" };
    const r = await sendNotification(env, { kind: "run_failed", severity: "warn", urgency: "normal", title: "Today's daily run failed",
      body: "Started 10:30. SSLError", url: "/#/runs", dedupe_key: "run_failed:7" }, { fetcher });
    assert.equal(r.ntfy, true);
    assert.equal(r.channels, "ntfy");
    assert.equal(calls.length, 1);
    const c = calls[0];
    assert.equal(c.url, "https://ntfy.sh/ie-test-topic");
    assert.equal(c.method, "POST");
    assert.equal(c.body, "Started 10:30. SSLError");
    assert.equal(c.headers.Title, "Today's daily run failed");
    assert.equal(c.headers.Click, "https://dash.example.workers.dev/#/runs");
    assert.equal(c.headers.Priority, "3");
    assert.equal(c.headers.Tags, "warning");
    assert.equal(c.headers.Authorization, "Bearer tk_test");
    // Urgent, and a title outside Latin-1 (RFC 2047 encoded word).
    await sendNotification(env, { kind: "engine_silent", severity: "high", urgency: "high", priority: 5, title: "Still silent — 3 h",
      body: "b", url: "/#/", dedupe_key: "x" }, { fetcher });
    assert.equal(calls[1].headers.Priority, "5");
    assert.equal(calls[1].headers.Tags, "rotating_light");
    assert.match(calls[1].headers.Title, /^=\?UTF-8\?B\?[A-Za-z0-9+/=]+\?=$/);
    assert.equal(Buffer.from(calls[1].headers.Title.slice(10, -2), "base64").toString(), "Still silent — 3 h");
    // ntfy down: recorded as not delivered, no exception.
    const down = async () => { throw new Error("connection refused"); };
    const r3 = await sendNotification(env, { kind: "digest", severity: "info", urgency: "normal", title: "t", body: "b", url: "/#/", dedupe_key: "y" },
      { fetcher: down });
    assert.equal(r3.ntfy, false);
    assert.equal(r3.channels, "");
  } finally { db.sql.close(); }
});

test("GET /api/push/key: publicKey null with no secrets; the key and the ntfy flag when set", async () => {
  const { onRequestGet } = await import("../functions/api/push/key.js");
  const req = () => new Request("https://example.test/api/push/key");
  const none = await call(onRequestGet, {}, req());
  assert.equal(none.status, 200);
  assert.deepEqual(none.body, { publicKey: null, ntfy: false });
  assert.deepEqual((await call(onRequestGet, { VAPID_PUBLIC_KEY: "BPub" }, req())).body, { publicKey: null, ntfy: false },
    "half a pair cannot push");
  const keys = await vapidPair();
  assert.deepEqual((await call(onRequestGet, { ...keys, NTFY_URL: "https://ntfy.sh/t" }, req())).body,
    { publicKey: keys.VAPID_PUBLIC_KEY, ntfy: true });
});

test("subscribe validates and upserts; unsubscribe removes; the test endpoint needs somewhere to send", async () => {
  const sub = (await import("../functions/api/push/subscribe.js")).onRequestPost;
  const unsub = (await import("../functions/api/push/unsubscribe.js")).onRequestPost;
  const send = (await import("../functions/api/push/test.js")).onRequestPost;
  const db = database(); try {
    const endpoint = "https://fcm.googleapis.com/fcm/send/abc:def";
    const keys = { p256dh: b64url(new Uint8Array(65).fill(4)), auth: b64url(new Uint8Array(16).fill(1)) };
    const p = (route, body) => post(`https://example.test/api/push/${route}`, body);
    assert.equal((await call(send, db, p("test", {}))).status, 409, "nothing set up");
    for (const bad of [{ endpoint: "http://insecure.example/x", keys }, { endpoint: "not a url", keys }, { endpoint, keys: { ...keys, auth: "short" } },
      { endpoint, keys: { ...keys, p256dh: "!!" } }, { endpoint, keys, label: 5 }, { endpoint }]) {
      assert.equal((await call(sub, db, p("subscribe", bad))).status, 400, JSON.stringify(bad));
    }
    const ok = await call(sub, db, p("subscribe", { endpoint, keys, label: "  Pixel 8  " }));
    assert.deepEqual(ok.body, { ok: true, subscriptions: 1 });
    assert.equal((await call(sub, db, p("subscribe", { endpoint, keys, label: "Pixel" }))).body.subscriptions, 1, "again: updated, not added");
    assert.equal(db.sql.prepare("SELECT label FROM push_subscriptions").get().label, "Pixel");
    // With keys and a phone: a test goes out.
    const vapid = await vapidPair();
    const { calls, fetcher } = recorder();
    const real = globalThis.fetch;
    globalThis.fetch = fetcher;
    try {
      const r = await call(send, { DB: db.DB, ...vapid }, p("test", {}));
      assert.equal(r.status, 200);
      assert.equal(r.body.channels, "push:1");
      assert.equal(calls.length, 1);
      assert.equal(calls[0].headers.Urgency, "normal");
    } finally { globalThis.fetch = real; }
    assert.equal(db.sql.prepare("SELECT kind FROM notifications").get().kind, "test");
    assert.deepEqual((await call(unsub, db, p("unsubscribe", { endpoint }))).body, { ok: true, removed: 1 });
    assert.deepEqual((await call(unsub, db, p("unsubscribe", { endpoint }))).body, { ok: true, removed: 0 });
  } finally { db.sql.close(); }
});

test("GET /api/notifications returns what came after `since` (default the last hour), at most 20, oldest first", async () => {
  const { onRequestGet } = await import("../functions/api/notifications.js");
  const db = database(); try {
    const add = db.sql.prepare("INSERT INTO notifications (at, kind, severity, title, body, url, dedupe_key, sent_at, channels) VALUES (?, 'digest', 'info', ?, 'b', '/#/', ?, ?, '')");
    add.run(iso(3 * HOUR), "old", "k-old", iso(3 * HOUR));
    for (let i = 25; i >= 1; i--) add.run(iso(i * MIN), `n${i}`, `k${i}`, iso(i * MIN));
    const get = (q = "") => call(onRequestGet, db, new Request(`https://example.test/api/notifications${q}`));
    const all = await get();
    assert.equal(all.body.items.length, 20);
    assert.equal(all.body.items[0].title, "n20");
    assert.equal(all.body.items[19].title, "n1");
    assert.deepEqual(Object.keys(all.body.items[0]).sort(), ["at", "body", "id", "kind", "severity", "title", "url"]);
    const since = (await get(`?since=${encodeURIComponent(all.body.items[17].at)}`)).body.items;
    assert.deepEqual(since.map((x) => x.title), ["n2", "n1"]);
    assert.equal((await get("?since=garbage")).body.items.length, 20, "an unreadable since falls back to the last hour");
    assert.equal((await get(`?since=${encodeURIComponent(iso(4 * HOUR))}`)).body.items.length, 20);
  } finally { db.sql.close(); }
});
