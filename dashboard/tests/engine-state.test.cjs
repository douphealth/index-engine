"use strict";
// The engine's state endpoint against the real D1 schema (all migrations, in order) on node:sqlite.
const test = require("node:test"), assert = require("node:assert/strict");
const { database, setting, call, iso, HOUR } = require("./d1-shim.cjs");

function proposal(db, id, site, status, gain = 1) {
  const t = new Date().toISOString();
  db.sql.prepare(`INSERT INTO link_proposals (id, site, source, target, anchor, status, created_at, updated_at, gain, why)
                  VALUES (?, ?, ?, ?, 'anchor words', ?, ?, ?, ?, 'test')`)
    .run(id, site, `https://${site}/source/`, `https://${site}/target-${id}/`, status, t, t, gain);
}

async function state(db, headers = {}) {
  const { onRequestGet } = await import("../functions/api/engine/state.js");
  return (await call(onRequestGet, db, new Request("https://example.test/api/engine/state", { headers }))).body;
}

const hex = (n) => n.toString(16).padStart(16, "0");

test("link autopilot is OFF when never set, and on only for sites opted out of strict treatment by name", async () => {
  const db = database();
  try {
    proposal(db, "a".repeat(16), "plantastichaven.com", "proposed");
    proposal(db, "b".repeat(16), "gearuptofit.com", "proposed");
    proposal(db, "c".repeat(16), "gearuptofit.com", "approved");
    let s = await state(db);
    assert.equal(s.settings.link_autopilot, false);
    assert.deepEqual(s.links.map((l) => l.id), ["c".repeat(16)]);
    setting(db, "link_autopilot", true);
    s = await state(db);
    assert.deepEqual(s.links.map((l) => l.id), ["c".repeat(16)], "every site is strict until named");
    setting(db, "strict_opt_out", ["plantastichaven.com"]);
    s = await state(db);
    assert.deepEqual(s.links.map((l) => l.id).sort(), ["a".repeat(16), "c".repeat(16)]);
  } finally { db.sql.close(); }
});

test("the owner's off switch is honoured", async () => {
  const db = database();
  try {
    setting(db, "link_autopilot", false);
    proposal(db, "a".repeat(16), "plantastichaven.com", "proposed");
    proposal(db, "d".repeat(16), "plantastichaven.com", "approved");
    const s = await state(db);
    assert.equal(s.settings.link_autopilot, false);
    assert.deepEqual(s.links.map((l) => l.id), ["d".repeat(16)]);
  } finally { db.sql.close(); }
});

test("run_hidden is on when never set, so the PC's engine (which reads `run_hidden is True`) starts without a console", async () => {
  const db = database();
  try {
    assert.equal((await state(db)).settings.run_hidden, true);
    assert.equal(db.sql.prepare("SELECT COUNT(*) AS n FROM settings WHERE key = 'run_hidden'").get().n, 0, "the default is never written");
    setting(db, "run_hidden", false);
    assert.equal((await state(db)).settings.run_hidden, false, "the owner's off switch is honoured");
    setting(db, "run_hidden", true);
    assert.equal((await state(db)).settings.run_hidden, true);
  } finally { db.sql.close(); }
});

test("run_hidden_at says when the owner last saved run_hidden, so off-and-on between two ticks still retries (review PC-3)", async () => {
  const db = database();
  try {
    assert.equal("run_hidden_at" in (await state(db)).settings, false, "never saved: no time");
    setting(db, "run_hidden", false, "2026-12-01T09:00:00Z");
    setting(db, "run_hidden", true, "2026-12-01T09:01:00Z");
    const s = (await state(db)).settings;
    assert.deepEqual([s.run_hidden, s.run_hidden_at], [true, "2026-12-01T09:01:00Z"]);
  } finally { db.sql.close(); }
});

test("the heartbeat records a valid engine version and drops anything else; busy is null", async () => {
  const db = database();
  try {
    await state(db, { "X-Engine-Version": "381ef37", "X-Engine-Host": "OWNER-PC", "X-Engine-Capabilities": "run,doctor,evil" });
    let seen = JSON.parse(db.sql.prepare("SELECT value FROM settings WHERE key='engine_last_seen'").get().value);
    assert.equal(seen.version, "381ef37");
    assert.equal(seen.host, "OWNER-PC");
    assert.deepEqual(seen.capabilities, ["run", "doctor"]);
    assert.equal(seen.busy, null);
    await state(db, { "X-Engine-Version": "<script>" });
    seen = JSON.parse(db.sql.prepare("SELECT value FROM settings WHERE key='engine_last_seen'").get().value);
    assert.equal(seen.version, null);
  } finally { db.sql.close(); }
});

test("the engine does not get its own health report back in the settings", async () => {
  const db = database();
  try {
    setting(db, "engine_health", { consecutive_errors: 0 });
    setting(db, "submit_paused", true);
    const s = await state(db);
    assert.equal(s.settings.engine_health, undefined);
    assert.equal(s.settings.submit_paused, true);
  } finally { db.sql.close(); }
});

function cleanupRow(db, id, site, status, words = 100, ownerOnly = 0) {
  const t = new Date().toISOString();
  db.sql.prepare(`INSERT INTO cleanup_proposals (id, site, url, title, sections, words, owner_only, status, created_at, updated_at)
                  VALUES (?, ?, ?, 't', '[]', ?, ?, ?, ?, ?)`).run(id, site, `https://${site}/p-${id}/`, words, ownerOnly, status, t, t);
}

test("cleanups: only approved ones reach the engine until Autonomous mode is switched on", async () => {
  const db = database();
  try {
    cleanupRow(db, "1".repeat(16), "plantastichaven.com", "proposed");
    cleanupRow(db, "2".repeat(16), "gearuptofit.com", "proposed");
    cleanupRow(db, "3".repeat(16), "gearuptofit.com", "approved");
    let s = await state(db);
    assert.equal(s.settings.autonomous, false);
    assert.deepEqual(s.cleanups.map((c) => c.id), ["3".repeat(16)]);
    setting(db, "autonomous", true);
    s = await state(db);
    assert.deepEqual(s.cleanups.map((c) => c.id), ["3".repeat(16)]);                          // every site strict
    setting(db, "strict_opt_out", ["plantastichaven.com"]);
    s = await state(db);
    assert.deepEqual(s.cleanups.map((c) => c.id).sort(), ["1".repeat(16), "3".repeat(16)]);   // gearuptofit not named
  } finally { db.sql.close(); }
});

test("Autonomous mode implies the link autopilot and includes a site only when the owner names it", async () => {
  const db = database();
  try {
    setting(db, "link_autopilot", false);
    setting(db, "autonomous", true);
    setting(db, "strict_opt_out", ["plantastichaven.com"]);
    proposal(db, "a".repeat(16), "plantastichaven.com", "proposed");
    proposal(db, "b".repeat(16), "gearuptofit.com", "proposed");
    cleanupRow(db, "2".repeat(16), "gearuptofit.com", "proposed");
    let s = await state(db);
    assert.equal(s.settings.link_autopilot, true);
    assert.deepEqual(s.links.map((l) => l.id), ["a".repeat(16)]);
    setting(db, "autonomous_strict_sites", true);                       // the old switch no longer opts anything out
    s = await state(db);
    assert.deepEqual(s.links.map((l) => l.id), ["a".repeat(16)]);
    setting(db, "strict_opt_out", ["plantastichaven.com", "gearuptofit.com"]);
    s = await state(db);
    assert.deepEqual(s.links.map((l) => l.id).sort(), ["a".repeat(16), "b".repeat(16)]);
    assert.deepEqual(s.cleanups.map((c) => c.id), ["2".repeat(16)]);
  } finally { db.sql.close(); }
});

test("autonomous cleanups come in per-site windows: a big site cannot crowd out a small one", async () => {
  const db = database();
  try {
    setting(db, "autonomous", true);
    setting(db, "sites_disabled", ["paused.example"]);
    setting(db, "strict_opt_out", ["big.example", "small.example", "owner.example", "paused.example"]);
    let n = 0;
    for (let i = 0; i < 99; i++) cleanupRow(db, hex(++n), "big.example", "proposed", 5000 + i);                // site A
    for (let i = 0; i < 7; i++) cleanupRow(db, hex(++n), "small.example", "proposed", 10 + i);                // site B
    for (let i = 0; i < 30; i++) cleanupRow(db, hex(++n), "owner.example", "proposed", 9000 + i, 1);          // site C: owner-only
    for (let i = 0; i < 5; i++) cleanupRow(db, hex(++n), "paused.example", "proposed", 8000 + i);             // site D: paused
    for (let i = 0; i < 4; i++) cleanupRow(db, hex(++n), "gearuptofit.com", "proposed", 7000 + i);
    const s = await state(db);
    const by = (site) => s.cleanups.filter((c) => c.site === site);
    assert.equal(by("small.example").length, 7);
    assert.equal(by("owner.example").length, 0);
    assert.equal(by("paused.example").length, 0);
    assert.equal(by("gearuptofit.com").length, 0);
    assert.ok(by("big.example").length <= 30 && by("big.example").length > 0);
    const words = (id) => db.sql.prepare("SELECT words FROM cleanup_proposals WHERE id = ?").get(id).words;
    assert.equal(Math.min(...by("big.example").map((c) => words(c.id))), 5000 + 99 - 30, "the site's 30 biggest");
    setting(db, "strict_opt_out", ["big.example", "gearuptofit.com"]);
    assert.equal((await state(db)).cleanups.filter((c) => c.site === "gearuptofit.com").length, 4);
  } finally { db.sql.close(); }
});

test("an approved owner-only cleanup and undo requests still reach the engine", async () => {
  const db = database();
  try {
    cleanupRow(db, "a".repeat(16), "owner.example", "approved", 100, 1);
    cleanupRow(db, "b".repeat(16), "paused.example", "undo", 100);
    setting(db, "sites_disabled", ["paused.example"]);
    const s = await state(db);
    assert.deepEqual(s.cleanups.map((c) => c.id).sort(), ["a".repeat(16), "b".repeat(16)]);
  } finally { db.sql.close(); }
});

test("the link autopilot takes at most 10 per site, best gain first, and skips paused sites", async () => {
  const db = database();
  try {
    setting(db, "sites_disabled", ["paused.example"]);
    setting(db, "writes_paused_sites", ["hold.example"]);
    setting(db, "link_autopilot", true);
    setting(db, "strict_opt_out", ["big.example", "small.example", "paused.example", "hold.example"]);
    let n = 0;
    for (let i = 0; i < 25; i++) proposal(db, hex(++n), "big.example", "proposed", 100 + i);
    for (let i = 0; i < 3; i++) proposal(db, hex(++n), "small.example", "proposed", 1 + i);
    for (let i = 0; i < 3; i++) proposal(db, hex(++n), "paused.example", "proposed", 500 + i);
    for (let i = 0; i < 3; i++) proposal(db, hex(++n), "hold.example", "proposed", 500 + i);
    proposal(db, hex(++n), "paused.example", "approved");
    const s = await state(db);
    const by = (site) => s.links.filter((l) => l.site === site);
    assert.equal(by("big.example").length, 10);
    assert.equal(by("small.example").length, 3);
    assert.equal(by("paused.example").length, 0, "not even the approved one: a paused site gets no work (SEC-3)");
    assert.equal(by("hold.example").length, 0);
    const gain = (id) => db.sql.prepare("SELECT gain FROM link_proposals WHERE id = ?").get(id).gain;
    assert.equal(Math.min(...by("big.example").map((l) => gain(l.id))), 115);
  } finally { db.sql.close(); }
});

test("a site whose changes are paused gets no approved link, cleanup or prune, whatever the engine's version", async () => {
  // SEC-3 / BE-1: the engine from before writes_paused_sites filters only sites_disabled and runs for up to an hour
  // after a deploy, so the dashboard holds the approved work of a paused site back itself. Undo requests still go.
  const db = database();
  try {
    const t = new Date().toISOString();
    const prune = (id, site, status) => db.sql.prepare(`INSERT INTO prune_proposals (id, site, url, action, status, created_at, updated_at)
                                                        VALUES (?, ?, ?, 'noindex', ?, ?, ?)`).run(id, site, `https://${site}/${id}/`, status, t, t);
    setting(db, "writes_paused_sites", ["plantastichaven.com"]);
    setting(db, "sites_disabled", ["off.example"]);
    for (const site of ["plantastichaven.com", "off.example", "live.example"]) {
      proposal(db, hex(site.length) + site[0], site, "approved");
      cleanupRow(db, ("c" + site).slice(0, 16).padEnd(16, "0"), site, "approved");
      prune(("p" + site).slice(0, 16).padEnd(16, "0"), site, "approved");
    }
    prune("u".repeat(16), "plantastichaven.com", "undo");
    const s = await state(db);
    const sites = (rows) => rows.map((r) => `${r.site}:${r.status}`).sort();
    assert.deepEqual(sites(s.links), ["live.example:approved"]);
    assert.deepEqual(sites(s.cleanups), ["live.example:approved"]);
    assert.deepEqual(sites(s.prunes), ["live.example:approved", "plantastichaven.com:undo"]);
  } finally { db.sql.close(); }
});

test("a pending command older than 24 hours is not handed to the engine", async () => {
  const db = database();
  try {
    db.sql.prepare("INSERT INTO commands (created_at, kind, options) VALUES (?, 'run', '{}')").run(iso(25 * HOUR));
    db.sql.prepare("INSERT INTO commands (created_at, kind, options) VALUES (?, 'run', '{}')").run(iso(23 * HOUR));
    const s = await state(db);
    assert.deepEqual(s.commands.map((c) => c.id), [2]);
  } finally { db.sql.close(); }
});

test("the pull writes only the heartbeat: no command is swept, no version moves", async () => {
  const db = database();
  try {
    db.sql.prepare("INSERT INTO commands (created_at, kind, options) VALUES (?, 'run', '{}')").run(iso(25 * HOUR));
    db.sql.prepare("INSERT INTO commands (created_at, kind, options, status, picked_at) VALUES (?, 'run', '{}', 'running', ?)")
      .run(iso(5 * HOUR), iso(4 * HOUR));
    proposal(db, "a".repeat(16), "plantastichaven.com", "proposed");
    setting(db, "autonomous", true);
    const changes = () => Number(db.sql.prepare("SELECT total_changes() AS n").get().n);
    const version = () => db.sql.prepare("SELECT n FROM state_version").get().n;
    for (const round of [1, 2]) {                 // the first pull inserts the heartbeat row, the next ones update it
      const [c0, v0] = [changes(), version()];
      await state(db, { "X-Engine-Host": "OWNER-PC" });
      // The heartbeat upsert is one row; its state_version trigger skips engine_last_seen, so it adds none.
      assert.equal(changes() - c0, 1, `round ${round}`);
      assert.equal(version(), v0);
    }
    const rows = db.sql.prepare("SELECT status FROM commands ORDER BY id").all().map((r) => r.status);
    assert.deepEqual(rows, ["pending", "running"], "left for the watchdog cron");
  } finally { db.sql.close(); }
});
