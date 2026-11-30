"use strict";
// The engine's heartbeat: stored health, the busy flag, type checks, the uptime strip.
const test = require("node:test"), assert = require("node:assert/strict");
const { database, call, post, iso, MIN, HOUR, DAY } = require("./d1-shim.cjs");

const HEADERS = { "X-Engine-Host": "OWNER-PC", "X-Engine-Version": "8ec026b", "X-Engine-Capabilities": "run,doctor" };

function body(extra = {}) {
  return {
    at: "2026-11-30T12:00:00+00:00",
    busy: null,
    last_tick: { at: "2026-11-30T12:00:00+00:00", outcome: "idle", ms: 812, error: null },
    consecutive_errors: 0,
    last_ok_full_run_at: "2026-11-30T08:58:00+00:00",
    runs_7d: { ok: 6, failed: 1, killed: 0, interrupted: 0 },
    pending_retries: { google_inspections: 12 },
    update: { version: "8ec026b", last_result: "up to date", blocked: null },
    pc: { utc_offset_min: 120, boot_at: "2026-11-30T06:01:00+00:00", unexpected_shutdowns_7d: 0, db_mb: 412.5, disk_free_gb: 88.1,
      task_action: "python.exe", task_logon: "Interactive" },
    ...extra,
  };
}

async function beat(db, payload, headers = HEADERS) {
  const { onRequestPost } = await import("../functions/api/engine/heartbeat.js");
  const req = typeof payload === "string"
    ? new Request("https://example.test/api/engine/heartbeat", { method: "POST", body: payload, headers: { "Content-Type": "application/json", ...headers } })
    : post("https://example.test/api/engine/heartbeat", payload, headers);
  return call(onRequestPost, db, req);
}
const read = (db, key) => {
  const r = db.sql.prepare("SELECT value FROM settings WHERE key = ?").get(key);
  return r ? JSON.parse(r.value) : null;
};

test("a valid heartbeat is stored as the engine's health and refreshes engine_last_seen", async () => {
  const db = database(); try {
    const r = await beat(db, body());
    assert.equal(r.status, 200);
    const health = read(db, "engine_health");
    assert.equal(health.consecutive_errors, 0);
    assert.equal(health.pc.task_action, "python.exe");
    assert.ok(health.received_at);
    const seen = read(db, "engine_last_seen");
    assert.equal(seen.host, "OWNER-PC");
    assert.equal(seen.version, "8ec026b");
    assert.deepEqual(seen.capabilities, ["run", "doctor"]);
    assert.equal(seen.busy, null);
    assert.ok(Date.now() - Date.parse(seen.at) < 60000, "at is the server's time");
    const rows = db.sql.prepare("SELECT outcome, busy FROM heartbeats").all();
    assert.deepEqual(rows.map((x) => ({ ...x })), [{ outcome: "idle", busy: 0 }]);
  } finally { db.sql.close(); }
});

test("a busy heartbeat (a run holds the lock) sets engine_last_seen.busy", async () => {
  const db = database(); try {
    const busy = { trigger: "schedule", started_at: "2026-11-30T10:30:03+00:00", stage: "Google inspection", pid: 4242 };
    assert.equal((await beat(db, { at: "2026-11-30T10:45:00+00:00", busy })).status, 200, "a light heartbeat with only the busy part");
    assert.deepEqual(read(db, "engine_last_seen").busy, busy);
    assert.equal(db.sql.prepare("SELECT busy FROM heartbeats").get().busy, 1);
  } finally { db.sql.close(); }
});

test("a body that is not an object, has the wrong types or is too large gets 400", async () => {
  const db = database(); try {
    for (const bad of ["[]", "null", '"text"', "42", "{not json"]) assert.equal((await beat(db, bad)).status, 400, bad);
    for (const extra of [{ busy: "yes" }, { busy: { pid: "1" } }, { consecutive_errors: 1.5 }, { last_tick: { ms: "fast" } },
      { pc: { db_mb: "big" } }, { pc: { task_action: "cmd /c del" } }, { runs_7d: [] }, { at: "yesterday" },
      { last_ok_full_run_at: 5 }, { update: { blocked: 3 } }]) {
      assert.equal((await beat(db, body(extra))).status, 400, JSON.stringify(extra));
    }
    assert.equal((await beat(db, body({ update: { version: null, last_result: "x".repeat(17 * 1024), blocked: null } }))).status, 400);
    assert.equal(db.sql.prepare("SELECT COUNT(*) AS n FROM heartbeats").get().n, 0, "nothing stored");
    assert.equal(read(db, "engine_health"), null);
  } finally { db.sql.close(); }
});

test("the connection check can be queued during a long run: a busy heartbeat 40 minutes old counts, a plain one does not", async () => {
  const { onRequestPost } = await import("../functions/api/command.js");
  const age = (db, ms) => db.sql.prepare("UPDATE settings SET value = json_set(value, '$.at', ?) WHERE key = 'engine_last_seen'").run(iso(ms));
  const doctor = (db) => call(onRequestPost, db, post("https://example.test/api/command", { kind: "doctor" }));
  let db = database(); try {
    await beat(db, { busy: { trigger: "schedule", started_at: iso(45 * MIN), stage: "audit", pid: 9 } });
    age(db, 40 * MIN);
    assert.equal((await doctor(db)).status, 200);
  } finally { db.sql.close(); }
  db = database(); try {
    await beat(db, body());
    age(db, 40 * MIN);
    assert.equal((await doctor(db)).status, 409);
  } finally { db.sql.close(); }
});

test("heartbeats older than 14 days are deleted", async () => {
  const db = database(); try {
    db.sql.prepare("INSERT INTO heartbeats (at, outcome, busy) VALUES (?, 'idle', 0)").run(iso(15 * DAY));
    db.sql.prepare("INSERT INTO heartbeats (at, outcome, busy) VALUES (?, 'idle', 0)").run(iso(13 * DAY));
    await beat(db, body());
    assert.equal(db.sql.prepare("SELECT COUNT(*) AS n FROM heartbeats").get().n, 2);
  } finally { db.sql.close(); }
});

test("the heartbeat is not a change to the owner's state (no new /api/state version)", async () => {
  const db = database(); try {
    const v = () => db.sql.prepare("SELECT n FROM state_version").get().n;
    const before = v();
    await beat(db, body());
    assert.equal(v(), before);
  } finally { db.sql.close(); }
});

test("uptime counts heartbeats per hour, with empty hours as 0", async () => {
  const db = database(); try {
    const hourStart = Math.floor(Date.now() / HOUR) * HOUR;
    const at = (h, m) => new Date(hourStart - h * HOUR + m * MIN).toISOString();
    for (const m of [0, 10, 20]) db.sql.prepare("INSERT INTO heartbeats (at, outcome, busy) VALUES (?, 'idle', 0)").run(at(2, m));
    for (const m of [5, 35]) db.sql.prepare("INSERT INTO heartbeats (at, outcome, busy) VALUES (?, 'locked', 1)").run(at(1, m));
    db.sql.prepare("INSERT INTO heartbeats (at, outcome, busy) VALUES (?, 'run', 0)").run(at(1, 50));
    const { onRequestGet } = await import("../functions/api/uptime.js");
    const r = await call(onRequestGet, db, new Request("https://example.test/api/uptime?days=14"));
    assert.equal(r.status, 200);
    const b = r.body.buckets;
    assert.equal(b.length, 14 * 24);
    assert.equal(b[b.length - 1].start, new Date(hourStart).toISOString());
    assert.deepEqual(b[b.length - 3], { start: new Date(hourStart - 2 * HOUR).toISOString(), ticks: 3, busy: 0 });
    assert.deepEqual(b[b.length - 2], { start: new Date(hourStart - HOUR).toISOString(), ticks: 3, busy: 2 });
    assert.deepEqual(b[b.length - 1], { start: new Date(hourStart).toISOString(), ticks: 0, busy: 0 });
    const one = await call(onRequestGet, db, new Request("https://example.test/api/uptime?days=1"));
    assert.equal(one.body.buckets.length, 24);
  } finally { db.sql.close(); }
});
