"use strict";
// The command queue: one active command across devices, the doctor's heartbeat rule, the offline note for a run,
// expiry of commands the PC never picked up, and an idempotent claim by the engine.
const test = require("node:test"), assert = require("node:assert/strict");
const { database, setting, post, call, iso, MIN, HOUR } = require("./d1-shim.cjs");

async function owner(db, body) {
  const { onRequestPost } = await import("../functions/api/command.js");
  return call(onRequestPost, db, post("https://example.test/api/command", body));
}
async function claim(db, id, host, status = "running") {
  const { onRequestPost } = await import("../functions/api/engine/command.js");
  return call(onRequestPost, db, post("https://example.test/api/engine/command", { id, status }, host ? { "X-Engine-Host": host } : {}));
}
const count = (db) => db.sql.prepare("SELECT COUNT(*) AS n FROM commands").get().n;
const seen = (db, value) => db.sql.prepare("INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES ('engine_last_seen', ?, ?)").run(JSON.stringify(value), iso());

test("concurrent queue requests create exactly one command", async () => {
  const db = database(); try {
    const results = await Promise.all(Array.from({ length: 12 }, () => owner(db, { kind: "run", options: { no_submit: true } })));
    assert.equal(count(db), 1);
    assert.equal(results.filter(r => r.body.id).length, 1);
    assert.equal(results.filter(r => r.body.command).length, 11);
  } finally { db.sql.close(); }
});

test("measure-only options survive queue persistence", async () => {
  const db = database(); try {
    await owner(db, { kind: "run", options: { site: "example.com", no_submit: true, force_audit: true } });
    const row = db.sql.prepare("SELECT options FROM commands").get();
    assert.deepEqual(JSON.parse(row.options), { site: "example.com", no_submit: true, force_audit: true });
  } finally { db.sql.close(); }
});

test("paused website is rejected before insertion", async () => {
  const db = database(); try {
    setting(db, "sites_disabled", ["example.com"]);
    const r = await owner(db, { kind: "run", options: { site: "example.com" } });
    assert.equal(r.status, 409);
    assert.equal(count(db), 0);
  } finally { db.sql.close(); }
});

test("malformed bodies and unsafe boolean types return 400", async () => {
  const db = database(); try {
    for (const body of [null, [], { kind: "run", options: null }, { kind: "run", options: { no_submit: "true" } }, { cancel: -1 }])
      assert.equal((await owner(db, body)).status, 400);
  } finally { db.sql.close(); }
});

test("doctor requires recent capability evidence, including when fields are malformed", async () => {
  const db = database(); try {
    for (const v of [{}, null, { at: iso(), capabilities: "doctor" }, { at: "broken", capabilities: ["doctor"] },
      { at: "2020-01-01T00:00:00Z", capabilities: ["doctor"] }, { at: iso(40 * MIN), capabilities: ["doctor"], busy: null },
      { at: iso(3 * HOUR), capabilities: ["doctor"], busy: { trigger: "schedule", started_at: iso(4 * HOUR), stage: "audit", pid: 1 } }]) {
      seen(db, v);
      assert.equal((await owner(db, { kind: "doctor" })).status, 409, JSON.stringify(v));
    }
  } finally { db.sql.close(); }
});

test("doctor may queue for a recently compatible engine", async () => {
  const db = database(); try {
    seen(db, { at: iso(), capabilities: ["doctor"] });
    const r = await owner(db, { kind: "doctor" });
    assert.equal(r.status, 200);
    assert.equal(r.body.kind, "doctor");
    assert.equal(r.body.status, "pending");
  } finally { db.sql.close(); }
});

test("doctor is accepted while a long run keeps the PC busy (busy heartbeat under 150 minutes)", async () => {
  const db = database(); try {
    seen(db, { at: iso(40 * MIN), capabilities: ["run", "doctor"], busy: { trigger: "schedule", started_at: iso(45 * MIN), stage: "audit", pid: 7 } });
    const r = await owner(db, { kind: "doctor" });
    assert.equal(r.status, 200);
    assert.equal(r.body.status, "pending");
  } finally { db.sql.close(); }
});

test("cancelling a pending command releases the queue", async () => {
  const db = database(); try {
    const first = await owner(db, { kind: "run" });
    assert.equal((await owner(db, { cancel: first.body.id })).body.ok, true);
    assert.ok((await owner(db, { kind: "run" })).body.id);
  } finally { db.sql.close(); }
});

test("a run queued while the PC is offline says when it was last seen; a fresh heartbeat gives no note", async () => {
  const db = database(); try {
    seen(db, { at: iso(3 * HOUR), capabilities: ["run", "doctor"] });
    const late = await owner(db, { kind: "run" });
    assert.equal(late.status, 200);
    assert.equal(late.body.note, "Your PC was last seen 3 h ago; the run starts when it is back");
    await owner(db, { cancel: late.body.id });
    seen(db, { at: iso(5 * MIN), capabilities: ["run", "doctor"] });
    const fresh = await owner(db, { kind: "run" });
    assert.equal(fresh.status, 200);
    assert.equal(fresh.body.note, undefined);
  } finally { db.sql.close(); }
});

test("a PC that never checked in gets the offline note too", async () => {
  const db = database(); try {
    const r = await owner(db, { kind: "run" });
    assert.match(r.body.note, /has not checked in yet/);
  } finally { db.sql.close(); }
});

test("a pending command older than 24 hours expires, and a new one can be queued", async () => {
  const db = database(); try {
    db.sql.prepare("INSERT INTO commands (created_at, kind, options) VALUES (?, 'run', '{}')").run(iso(25 * HOUR));
    const r = await owner(db, { kind: "run" });
    assert.ok(r.body.id, "a new command was created");
    const old = db.sql.prepare("SELECT status, result, finished_at FROM commands WHERE id = 1").get();
    assert.equal(old.status, "failed");
    assert.equal(old.result, "expired: PC offline");
    assert.ok(old.finished_at);
  } finally { db.sql.close(); }
});

test("the engine's state pull expires a stale command instead of running it", async () => {
  const db = database(); try {
    db.sql.prepare("INSERT INTO commands (created_at, kind, options) VALUES (?, 'run', '{}')").run(iso(25 * HOUR));
    db.sql.prepare("INSERT INTO commands (created_at, kind, options) VALUES (?, 'run', '{}')").run(iso(HOUR));
    const { onRequestGet } = await import("../functions/api/engine/state.js");
    const s = await call(onRequestGet, db, new Request("https://example.test/api/engine/state"));
    assert.deepEqual(s.body.commands.map((c) => c.id), [2]);
  } finally { db.sql.close(); }
});

test("claiming twice from the same PC is ok both times; another PC is refused", async () => {
  const db = database(); try {
    const q = await owner(db, { kind: "run" });
    const id = q.body.id;
    assert.equal((await claim(db, id, "OWNER-PC")).body.ok, true);
    assert.equal((await claim(db, id, "OWNER-PC")).body.ok, true, "a retried claim after a lost response");
    assert.equal((await claim(db, id, "OTHER-PC")).body.ok, false);
    assert.equal(db.sql.prepare("SELECT picked_by FROM commands WHERE id = ?").get(id).picked_by, "OWNER-PC");
  } finally { db.sql.close(); }
});

test("a repeat claim is refused after 2 minutes, and without a host name", async () => {
  const db = database(); try {
    const id = (await owner(db, { kind: "run" })).body.id;
    assert.equal((await claim(db, id, null)).body.ok, true, "the first claim always counts");
    assert.equal((await claim(db, id, null)).body.ok, false, "no host: a repeat cannot be recognised");
    db.sql.prepare("UPDATE commands SET picked_by = 'OWNER-PC', picked_at = ? WHERE id = ?").run(iso(3 * MIN), id);
    assert.equal((await claim(db, id, "OWNER-PC")).body.ok, false);
  } finally { db.sql.close(); }
});

test("the engine closes a claimed command once", async () => {
  const db = database(); try {
    const id = (await owner(db, { kind: "run" })).body.id;
    await claim(db, id, "OWNER-PC");
    assert.equal((await claim(db, id, "OWNER-PC", "done")).body.ok, true);
    assert.equal((await claim(db, id, "OWNER-PC", "failed")).body.ok, false);
    assert.equal(db.sql.prepare("SELECT status FROM commands WHERE id = ?").get(id).status, "done");
  } finally { db.sql.close(); }
});
