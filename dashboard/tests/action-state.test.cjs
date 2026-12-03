"use strict";
// POST /api/action: dismiss, snooze and restore for the recommendations that are not queue rows (migration 0010), and
// the rows /api/state returns for them.
const test = require("node:test"), assert = require("node:assert/strict");
const { database, call, post, iso, DAY } = require("./d1-shim.cjs");

async function act(db, body) {
  const { onRequestPost } = await import("../functions/api/action.js");
  return call(onRequestPost, db, post("https://example.test/api/action", body));
}
async function state(db, etag) {
  const { onRequestGet } = await import("../functions/api/state.js");
  return call(onRequestGet, db, new Request("https://example.test/api/state", { headers: etag ? { "If-None-Match": etag } : {} }));
}
const rows = (db) => db.sql.prepare("SELECT key, site, status, until FROM action_state ORDER BY key").all().map((r) => ({ ...r }));
const version = (db) => Number(db.sql.prepare("SELECT n FROM state_version WHERE id = 1").get().n);

test("a key, site or days outside the contract is refused with 400 and writes nothing", async () => {
  const db = database(); try {
    const bad = [
      { key: "Opps:a.com", action: "dismiss" }, { key: "o", action: "dismiss" }, { key: "opps:a b", action: "dismiss" },
      { key: `opps:${"x".repeat(301)}`, action: "dismiss" }, { key: "opps:<script>", action: "dismiss" }, { key: 7, action: "dismiss" },
      { key: "opps:a.com", site: "A.COM", action: "dismiss" }, { key: "opps:a.com", site: "a.com/x", action: "dismiss" },
      { key: "opps:a.com", site: "a.com", action: "snooze", days: 0 }, { key: "opps:a.com", site: "a.com", action: "snooze", days: 91 },
      { key: "opps:a.com", site: "a.com", action: "snooze", days: 1.5 }, { key: "opps:a.com", site: "a.com", action: "snooze", days: "7" },
      { key: "opps:a.com", site: "a.com", action: "delete" }, { key: "opps:a.com", site: "a.com" },
    ];
    for (const body of bad) assert.equal((await act(db, body)).status, 400, JSON.stringify(body));
    assert.deepEqual(rows(db), []);
    const raw = await call((await import("../functions/api/action.js")).onRequestPost, db, post("https://example.test/api/action", "{not json"));
    assert.equal(raw.status, 400);
  } finally { db.sql.close(); }
});

test("snooze sets 'until' (7 days by default), dismiss replaces it, restore deletes; each answer carries the active rows", async () => {
  const db = database(); try {
    const v0 = version(db);
    let r = await act(db, { key: "opps:frenchyfab.com", site: "frenchyfab.com", action: "snooze" });
    assert.equal(r.status, 200);
    const until = Date.parse(r.body.action_state[0].until);
    assert.ok(Math.abs(until - (Date.now() + 7 * DAY)) < 60000, "about 7 days ahead");
    assert.deepEqual(r.body.action_state.map((a) => [a.key, a.site, a.status]), [["opps:frenchyfab.com", "frenchyfab.com", "snoozed"]]);
    assert.ok(version(db) > v0, "the state version moved, so other devices reload at their next poll");
    r = await act(db, { key: "opps:frenchyfab.com", site: "frenchyfab.com", action: "snooze", days: 30 });
    assert.ok(Math.abs(Date.parse(r.body.action_state[0].until) - (Date.now() + 30 * DAY)) < 60000);
    r = await act(db, { key: "opps:frenchyfab.com", site: "frenchyfab.com", action: "dismiss" });
    assert.deepEqual(rows(db), [{ key: "opps:frenchyfab.com", site: "frenchyfab.com", status: "dismissed", until: null }]);
    r = await act(db, { key: "setup", site: null, action: "dismiss" });
    assert.equal(r.body.action_state.length, 2, "a portfolio-wide key without a site");
    r = await act(db, { key: "opps:frenchyfab.com", site: "frenchyfab.com", action: "restore" });
    assert.deepEqual(r.body.action_state.map((a) => a.key), ["setup"]);
    assert.deepEqual(rows(db).map((a) => a.key), ["setup"]);
    r = await act(db, { key: "opps:frenchyfab.com", action: "restore" });
    assert.equal(r.status, 200, "restoring what is not there is not an error");
    const url = "diagnose:frenchyfab.com:https://frenchyfab.com/a-b/?x=1&y=2#top";
    assert.equal((await act(db, { key: url, site: "frenchyfab.com", action: "dismiss" })).status, 200, "a key may carry a URL");
  } finally { db.sql.close(); }
});

test("/api/state returns the dismissed and still-snoozed rows, not the expired ones, and its ETag changes with them", async () => {
  const db = database(); try {
    const first = await state(db);
    assert.deepEqual(first.body.action_state, []);
    const etag = first.headers.get("ETag");
    assert.equal((await state(db, etag)).status, 304);
    await act(db, { key: "opps:frenchyfab.com", site: "frenchyfab.com", action: "snooze", days: 3 });
    db.sql.prepare("INSERT INTO action_state (key, site, status, until, updated_at) VALUES (?, ?, 'snoozed', ?, ?)")
      .run("gap:old.com", "old.com", iso(DAY), iso(8 * DAY));
    await act(db, { key: "conflicts:tenderatlas.shop", site: "tenderatlas.shop", action: "dismiss" });
    const second = await state(db, etag);
    assert.equal(second.status, 200, "a new version, so a full answer");
    assert.notEqual(second.headers.get("ETag"), etag);
    assert.deepEqual(second.body.action_state.map((a) => [a.key, a.status]).sort(),
      [["conflicts:tenderatlas.shop", "dismissed"], ["opps:frenchyfab.com", "snoozed"]], "the expired snooze is left out");
    assert.deepEqual(Object.keys(second.body.action_state[0]).sort(), ["key", "site", "status", "until", "updated_at"]);
  } finally { db.sql.close(); }
});

test("WD-P2: past 2000 kept rows, a fresh dismissal is in /api/state and in /api/action's answer (newest first)", async () => {
  const db = database(); try {
    const add = db.sql.prepare("INSERT INTO action_state (key, site, status, until, updated_at) VALUES (?, ?, 'dismissed', NULL, ?)");
    for (let i = 0; i < 2000; i++) add.run(`opps:old${i}.com`, `old${i}.com`, iso(30 * DAY - i * 1000));   // a month old
    const r = await act(db, { key: "conflicts:tenderatlas.shop", site: "tenderatlas.shop", action: "dismiss" });
    assert.equal(r.status, 200);
    assert.equal(r.body.action_state.length, 2000);
    assert.equal(r.body.action_state[0].key, "conflicts:tenderatlas.shop", "the answer carries the dismissal just made");
    const s = await state(db);
    assert.equal(s.body.action_state.length, 2000);
    assert.equal(s.body.action_state[0].key, "conflicts:tenderatlas.shop", "and so does /api/state, so the card stays hidden");
    assert.ok(!s.body.action_state.some((a) => a.key === "opps:old0.com"), "the oldest row is the one left out");
  } finally { db.sql.close(); }
});

test("401 without a session, 403 from another origin: the same wall as every owner write", async () => {
  const { onRequest } = await import("../functions/_middleware.js");
  const env = { DASHBOARD_PASSWORD: "correct horse", SESSION_SECRET: "s".repeat(32), ENGINE_TOKEN: "t".repeat(40) };
  let reached = false;
  const next = async () => { reached = true; return new Response("ok"); };
  const res = await onRequest({ request: post("https://dash.example.test/api/action", { key: "setup", action: "dismiss" }), env, next });
  assert.deepEqual([res.status, reached], [401, false]);
  const { makeSessionCookie } = await import("../lib/auth.js");
  const cookie = (await makeSessionCookie(env)).split(";")[0];
  const cross = await onRequest({ request: post("https://dash.example.test/api/action", { key: "setup", action: "dismiss" },
    { Cookie: cookie, Origin: "https://evil.example" }), env, next });
  assert.deepEqual([cross.status, reached], [403, false]);
  const ok = await onRequest({ request: post("https://dash.example.test/api/action", { key: "setup", action: "dismiss" }, { Cookie: cookie }), env, next });
  assert.deepEqual([ok.status, reached], [200, true]);
});
