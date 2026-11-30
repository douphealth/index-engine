"use strict";
// Settings: a page posts only what it changed, with the version it was drawn from; a stale page gets 409 and writes
// nothing, so a pause made on the phone is never undone by an old tab. Every setting is validated.
const test = require("node:test"), assert = require("node:assert/strict");
const { database, setting, call, post } = require("./d1-shim.cjs");

const T0 = "2026-11-30T08:00:00.000Z", T1 = "2026-11-30T09:00:00.000Z";

async function save(db, body) {
  const { onRequestPost } = await import("../functions/api/settings.js");
  return call(onRequestPost, db, post("https://example.test/api/settings", body));
}
const value = (db, k) => {
  const r = db.sql.prepare("SELECT value, updated_at FROM settings WHERE key = ?").get(k);
  return r ? { value: JSON.parse(r.value), updated_at: r.updated_at } : null;
};

test("saving one changed key leaves a pause made elsewhere in place", async () => {
  const db = database(); try {
    setting(db, "links_per_site_per_day", 5, T0);
    setting(db, "submit_paused", true, T1);                      // paused on the phone after the tab was drawn
    const r = await save(db, { links_per_site_per_day: 3, _expected: { links_per_site_per_day: T0 } });
    assert.equal(r.status, 200);
    assert.equal(r.body.ok, true);
    assert.equal(r.body.saved, 1);
    assert.ok(r.body.updated_at);
    assert.deepEqual(value(db, "submit_paused"), { value: true, updated_at: T1 });
    assert.deepEqual(value(db, "links_per_site_per_day"), { value: 3, updated_at: r.body.updated_at });
  } finally { db.sql.close(); }
});

test("a stale _expected gets 409 with the current values and writes nothing", async () => {
  const db = database(); try {
    setting(db, "submit_paused", true, T1);
    setting(db, "links_per_site_per_day", 5, T0);
    const r = await save(db, { submit_paused: false, links_per_site_per_day: 2,
      _expected: { submit_paused: T0, links_per_site_per_day: T0 } });
    assert.equal(r.status, 409);
    assert.equal(r.body.error, "changed elsewhere");
    assert.deepEqual(r.body.current.submit_paused, { value: true, updated_at: T1 });
    assert.deepEqual(value(db, "submit_paused"), { value: true, updated_at: T1 });
    assert.deepEqual(value(db, "links_per_site_per_day"), { value: 5, updated_at: T0 }, "nothing written");
  } finally { db.sql.close(); }
});

test("expecting a key to be unset fails once someone set it; several expected keys are all checked", async () => {
  const db = database(); try {
    assert.equal((await save(db, { autonomous: true, _expected: { autonomous: null } })).status, 200);
    const again = await save(db, { autonomous: false, _expected: { autonomous: null } });
    assert.equal(again.status, 409);
    assert.equal(again.body.current.autonomous.value, true);
    const t = value(db, "autonomous").updated_at;
    // Both keys expected and both written in one statement: the check sees the versions before the write.
    const both = await save(db, { autonomous: false, fresh_check: false, _expected: { autonomous: t, fresh_check: null } });
    assert.equal(both.status, 200);
    assert.equal(value(db, "autonomous").value, false);
    assert.equal(value(db, "fresh_check").value, false);
  } finally { db.sql.close(); }
});

test("a post without _expected still saves (older pages), and an empty post saves nothing", async () => {
  const db = database(); try {
    assert.equal((await save(db, { submit_paused: true, daily_run_time: "10:30" })).body.saved, 2);
    assert.equal((await save(db, {})).body.saved, 0);
  } finally { db.sql.close(); }
});

test("every new key validates and rejects bad values", async () => {
  const db = database(); try {
    const good = {
      writes_paused_sites: [["a.com", "b.example.org"], []],
      run_hidden: [true, false],
      google_retry: [true, false],
      notify_enabled: [true, false],
      notify_quiet_hours: [{ from: "22:30", to: "07:00" }, null],
      notify_digest_time: ["19:00", "00:05"],
      notify_kinds: [["engine_silent", "engine_back", "daily_run_missing", "run_failed", "high_alerts", "digest"], []],
    };
    const bad = {
      writes_paused_sites: ["a.com", ["Bad Site"], [1], Array.from({ length: 51 }, (_, i) => `s${i}.com`)],
      run_hidden: ["true", 1, null],
      google_retry: ["yes", 0],
      notify_enabled: [null, "false"],
      notify_quiet_hours: [{ from: "22:30" }, { from: "25:00", to: "07:00" }, { from: "22:30", to: "7:00" }, "22:30-07:00",
        { from: "22:30", to: "07:00", tz: "UTC" }, []],
      notify_digest_time: ["7pm", "24:00", null, 1900],
      notify_kinds: [["engine_silent", "sms"], "digest", ["digest", "digest"], null],
    };
    for (const [k, vals] of Object.entries(good)) {
      for (const v of vals) assert.equal((await save(db, { [k]: v })).status, 200, `${k}=${JSON.stringify(v)}`);
    }
    for (const [k, vals] of Object.entries(bad)) {
      for (const v of vals) assert.equal((await save(db, { [k]: v })).status, 400, `${k}=${JSON.stringify(v)}`);
    }
  } finally { db.sql.close(); }
});

test("unknown settings and malformed _expected are refused", async () => {
  const db = database(); try {
    for (const body of [{ evil: 1 }, { submit_paused: true, _expected: "x" }, { submit_paused: true, _expected: { evil: null } },
      { submit_paused: true, _expected: { submit_paused: 5 } }, [], null, { engine_last_seen: {} }]) {
      assert.equal((await save(db, body)).status, 400, JSON.stringify(body));
    }
  } finally { db.sql.close(); }
});
