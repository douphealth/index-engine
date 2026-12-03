"use strict";
// /api/state answers an unchanged poll with an empty 304 and /api/status is the cheap poll; the alert list keeps every
// open urgent alert however many warnings and good news came after it; alerts clear and are acknowledged in groups.
const test = require("node:test"), assert = require("node:assert/strict");
const { database, kv, setting, call, post, iso, MIN, HOUR, DAY } = require("./d1-shim.cjs");

async function state(db, etag) {
  const { onRequestGet } = await import("../functions/api/state.js");
  return call(onRequestGet, db, new Request("https://example.test/api/state", { headers: etag ? { "If-None-Match": etag } : {} }));
}
async function status(db) {
  const { onRequestGet } = await import("../functions/api/status.js");
  return call(onRequestGet, db, new Request("https://example.test/api/status"));
}
async function postTo(db, route, body, headers) {
  const { onRequestPost } = await import(`../functions/api/${route}.js`);
  return call(onRequestPost, db, post(`https://example.test/api/${route}`, body, headers));
}
function link(db, id, status = "proposed", site = "example.com") {
  db.sql.prepare(`INSERT INTO link_proposals (id, site, source, target, anchor, status, created_at, updated_at)
                  VALUES (?, ?, 'https://example.com/s/', 'https://example.com/t/', 'w', ?, ?, ?)`).run(id, site, status, iso(), iso());
}
function alert(db, at, severity, extra = {}) {
  const r = db.sql.prepare(`INSERT INTO alerts (engine_key, at, site, kind, severity, message, acked, resolved_at)
                            VALUES (?, ?, 'example.com', ?, ?, 'm', ?, ?)`)
    .run(extra.key || null, at, extra.kind || "became_blocked", severity, extra.acked || 0, extra.resolved_at || null);
  return Number(r.lastInsertRowid);
}
const ID = "0123456789abcdef";
const totalChanges = (db) => Number(db.sql.prepare("SELECT total_changes() AS n").get().n);

test("two polls with no write in between: the second is an empty 304", async () => {
  const db = database(); try {
    link(db, ID);
    const first = await state(db);
    assert.equal(first.status, 200);
    const etag = first.headers.get("ETag");
    assert.ok(etag);
    assert.equal(first.headers.get("Cache-Control"), "private, no-cache");
    const again = await state(db, etag);
    assert.equal(again.status, 304);
    assert.equal(again.body, "");
    assert.equal(again.headers.get("ETag"), etag);
    assert.equal((await state(db, `W/${etag}`)).status, 304, "a weak validator from the edge matches too");
  } finally { db.sql.close(); }
});

test("GET /api/state writes nothing, even with an expired command and week-old good news waiting", async () => {
  const db = database(); try {
    link(db, ID);
    db.sql.prepare("INSERT INTO commands (created_at, kind, options) VALUES (?, 'run', '{}')").run(iso(25 * HOUR));
    db.sql.prepare("INSERT INTO commands (created_at, kind, options, status, picked_at) VALUES (?, 'run', '{}', 'running', ?)")
      .run(iso(5 * HOUR), iso(4 * HOUR));
    const good = alert(db, iso(8 * DAY), "good");
    const before = totalChanges(db);
    const full = await state(db);
    assert.equal(full.status, 200);
    assert.equal(totalChanges(db), before, "a full answer changes no row");
    assert.equal((await state(db, full.headers.get("ETag"))).status, 304);
    assert.equal(totalChanges(db), before, "a 304 changes no row");
    assert.deepEqual(full.body.commands.map((c) => c.status).sort(), ["pending", "running"], "listed as they are");
    assert.equal(full.body.alerts.find((a) => a.id === good).acked, 0, "acknowledged by the watchdog, not by a read");
  } finally { db.sql.close(); }
});

test("after an approval the next poll gets the new state", async () => {
  const db = database(); try {
    link(db, ID);
    const etag = (await state(db)).headers.get("ETag");
    assert.equal((await postTo(db, "link", { id: ID, action: "approve" })).body.changed, 1);
    const next = await state(db, etag);
    assert.equal(next.status, 200);
    assert.notEqual(next.headers.get("ETag"), etag);
    assert.equal(next.body.links[0].status, "approved");
  } finally { db.sql.close(); }
});

test("every kind of write moves the version: settings, URL decisions, fixes, commands, alerts, ingest deletes", async () => {
  const db = database(); try {
    link(db, ID);
    let etag = (await state(db)).headers.get("ETag");
    const changed = async (what) => {
      const r = await state(db, etag);
      assert.equal(r.status, 200, what);
      etag = r.headers.get("ETag");
    };
    await postTo(db, "settings", { submit_paused: true }); await changed("settings");
    await postTo(db, "url", { url: "https://example.com/x/", site: "example.com", action: "ignore" }); await changed("url");
    await postTo(db, "fix", { id: "egp-shop-noindex", status: "done" }); await changed("fix");
    await postTo(db, "command", { kind: "run" }); await changed("command");
    await postTo(db, "engine/alerts", { alerts: [{ engine_id: 1, at: iso(), kind: "x", severity: "warn", message: "m" }] }); await changed("alert");
    await postTo(db, "engine/links", { proposals: [], sites: ["example.com"] }); await changed("ingest delete");
    assert.equal((await state(db, etag)).status, 304);
  } finally { db.sql.close(); }
});

test("a heartbeat-only change keeps /api/state at 304, while /api/status shows the new heartbeat", async () => {
  const db = database(); try {
    link(db, ID);
    const etag = (await state(db)).headers.get("ETag");
    const before = await status(db);
    assert.equal(before.body.state_etag, etag);
    assert.equal(before.body.engine_last_seen, null);
    await postTo(db, "engine/heartbeat", { busy: { trigger: "schedule", started_at: iso(10 * MIN), stage: "audit", pid: 3 } },
      { "X-Engine-Host": "OWNER-PC", "X-Engine-Capabilities": "run,doctor" });
    const { onRequestGet: pull } = await import("../functions/api/engine/state.js");
    await call(pull, db, new Request("https://example.test/api/engine/state"));     // the engine's pull is a heartbeat too
    await postTo(db, "engine/heartbeat", { busy: { trigger: "schedule", started_at: iso(10 * MIN), stage: "audit", pid: 3 } },
      { "X-Engine-Host": "OWNER-PC" });
    assert.equal((await state(db, etag)).status, 304);
    const after = await status(db);
    assert.equal(after.body.state_etag, etag);
    assert.equal(after.body.engine_last_seen.host, "OWNER-PC");
    assert.equal(after.body.engine_last_seen.busy.stage, "audit");
    assert.equal(after.body.engine_health.busy.pid, 3);
    assert.ok(JSON.stringify(after.body).length < 2048, "about 1 KB");
  } finally { db.sql.close(); }
});

test("/api/status counts what waits for the owner, and its cache follows every change", async () => {
  const db = database(); try {
    alert(db, iso(HOUR), "high");
    alert(db, iso(HOUR), "high", { acked: 1 });
    alert(db, iso(HOUR), "high", { resolved_at: iso() });
    alert(db, iso(HOUR), "warn");
    alert(db, iso(HOUR), "good");
    link(db, "1".repeat(16));
    link(db, "2".repeat(16), "proposed", "gearuptofit.com");
    link(db, "3".repeat(16), "undo_failed");
    db.sql.prepare(`INSERT INTO cleanup_proposals (id, site, url, sections, words, owner_only, status, created_at, updated_at)
                    VALUES ('aaaaaaaaaaaaaaaa', 'example.com', 'https://example.com/c/', '[]', 10, 1, 'proposed', ?, ?)`).run(iso(), iso());
    db.sql.prepare(`INSERT INTO prune_proposals (id, site, url, action, status, created_at, updated_at)
                    VALUES ('bbbbbbbbbbbbbbbb', 'example.com', 'https://example.com/p/', 'noindex', 'proposed', ?, ?)`).run(iso(), iso());
    const first = (await status(db)).body;
    assert.deepEqual(first.counts, { alerts_high: 1, alerts_warn: 1, prunes_proposed: 1, cleanups_proposed: 1, cleanups_owner_only: 1,
      links_proposed: 2, strict_waiting: 1, undo_failed: 1, fixes_open: 5 });
    assert.deepEqual((await status(db)).body.counts, first.counts, "served from the cache");
    await postTo(db, "prune", { id: "bbbbbbbbbbbbbbbb", action: "approve" });
    const next = (await status(db)).body;
    assert.equal(next.counts.prunes_proposed, 0);
    assert.notEqual(next.state_etag, first.state_etag);
  } finally { db.sql.close(); }
});

test("with 400 alerts, every open urgent one is listed, however old", async () => {
  const db = database(); try {
    for (let i = 0; i < 16; i++) alert(db, iso(20 * DAY + i * MIN), "high");          // old urgent ones
    for (let i = 0; i < 250; i++) alert(db, iso(i * MIN), "warn");
    for (let i = 0; i < 120; i++) alert(db, iso(i * MIN), "good");
    for (let i = 0; i < 14; i++) alert(db, iso(i * HOUR), "warn", { acked: 1 });
    const s = (await state(db)).body;
    assert.equal(s.alerts.filter((a) => a.severity === "high").length, 16);
    assert.equal(s.alerts.filter((a) => a.severity === "warn" && !a.acked).length, 200);
    assert.equal(s.alerts.filter((a) => a.severity === "good").length, 50);
    assert.equal(s.alerts.filter((a) => a.acked).length, 14);
    assert.ok("resolved_at" in s.alerts[0] && "resolved_reason" in s.alerts[0]);
    assert.equal(new Set(s.alerts.map((a) => a.id)).size, s.alerts.length, "no alert twice");
  } finally { db.sql.close(); }
});

test("good news older than 7 days comes back acknowledged; urgent alerts never are", async () => {
  const db = database(); try {
    const oldGood = alert(db, iso(8 * DAY), "good");
    const oldInfo = alert(db, iso(9 * DAY), "info");
    const newGood = alert(db, iso(DAY), "good");
    const oldHigh = alert(db, iso(30 * DAY), "high");
    const { runWatchdog } = await import("../lib/notify.js");
    await runWatchdog({ DB: db.DB, DATA: kv() }, Date.now());      // the 15-minute cron acknowledges it, not the read
    const s = (await state(db)).body;
    const by = (id) => s.alerts.find((a) => a.id === id);
    assert.equal(by(oldGood).acked, 1);
    assert.equal(by(oldInfo).acked, 1);
    assert.equal(by(newGood).acked, 0);
    assert.equal(by(oldHigh).acked, 0);
  } finally { db.sql.close(); }
});

test("the engine closes alerts that cleared; they leave the open list and the counts", async () => {
  const db = database(); try {
    const at = "2026-11-26T12:57:00+00:00";
    await postTo(db, "engine/alerts", { alerts: [
      { engine_id: 279, at, site: "tenderatlas.shop", kind: "site_unavailable", severity: "high", message: "down" },
      { engine_id: 280, at, site: "tenderatlas.shop", kind: "fetch_errors", severity: "warn", message: "errors" },
    ] });
    assert.equal((await status(db)).body.counts.alerts_high, 1);
    const r = await postTo(db, "engine/alerts", { alerts: [], resolved: [
      { engine_id: 279, at, resolved_at: "2026-11-29T10:00:00+00:00", reason: "2,500 fetches answered 200 since" },
      { engine_id: 999, at, resolved_at: "2026-11-29T10:00:00+00:00", reason: "unknown alert" },
    ] });
    assert.equal(r.body.resolved, 1);
    const row = db.sql.prepare("SELECT resolved_at, resolved_reason, acked FROM alerts WHERE engine_key = ?").get(`279@${at}`);
    assert.equal(row.resolved_at, "2026-11-29T10:00:00+00:00");
    assert.equal(row.resolved_reason, "2,500 fetches answered 200 since");
    assert.equal(row.acked, 0);
    assert.equal((await status(db)).body.counts.alerts_high, 0);
    const again = await postTo(db, "engine/alerts", { resolved: [{ engine_id: 279, at, resolved_at: iso(), reason: "later" }] });
    assert.equal(again.body.resolved, 0, "a resolution is recorded once");
    const s = (await state(db)).body;
    const cleared = s.alerts.find((a) => a.kind === "site_unavailable");
    assert.equal(cleared.resolved_reason, "2,500 fetches answered 200 since", "listed in the recent history");
    assert.equal((await postTo(db, "engine/alerts", { resolved: "x" })).status, 400);
    assert.equal((await postTo(db, "engine/alerts", { resolved: Array.from({ length: 501 }, () => ({})) })).status, 400);
  } finally { db.sql.close(); }
});

test("a group of alerts is acknowledged in one request", async () => {
  const db = database(); try {
    const ids = Array.from({ length: 7 }, (_, i) => alert(db, iso(i * MIN), "warn"));
    const other = alert(db, iso(), "warn");
    const r = await postTo(db, "alert", { ids });
    assert.equal(r.body.changed, 7);
    assert.equal(db.sql.prepare("SELECT acked FROM alerts WHERE id = ?").get(other).acked, 0);
    assert.equal((await postTo(db, "alert", { ids: Array.from({ length: 501 }, (_, i) => i + 1) })).status, 400);
    assert.equal((await postTo(db, "alert", { ids: ["1; DROP TABLE alerts"] })).status, 400);
    assert.equal((await postTo(db, "alert", { id: other })).body.changed, 1);
    alert(db, iso(), "high");
    assert.equal((await postTo(db, "alert", { all: true })).body.changed, 1);
  } finally { db.sql.close(); }
});

test("run summaries are sent in full for the newest 5 runs only; older ones keep their totals", async () => {
  const db = database(); try {
    for (let i = 0; i < 8; i++) {
      db.sql.prepare("INSERT INTO runs (started_at, status, trigger, summary) VALUES (?, 'ok', 'schedule', ?)")
        .run(iso((8 - i) * HOUR), JSON.stringify({ totals: { indexed: i, known: 10 }, sites: { "a.com": { indexed: i } } }));
    }
    const runs = (await state(db)).body.runs;
    assert.equal(runs.length, 8);
    assert.ok(runs.slice(0, 5).every((r) => r.summary.sites));
    assert.ok(runs.slice(5).every((r) => r.summary.totals && !r.summary.sites));
  } finally { db.sql.close(); }
});

test("undo_failed rows are listed with the in-flight ones", async () => {
  const db = database(); try {
    db.sql.prepare(`INSERT INTO prune_proposals (id, site, url, action, status, created_at, updated_at)
                    VALUES ('aaaaaaaaaaaaaaaa', 'a.com', 'https://a.com/1/', 'noindex', 'applied', ?, ?)`).run(iso(), iso());
    db.sql.prepare(`INSERT INTO prune_proposals (id, site, url, action, status, created_at, updated_at)
                    VALUES ('bbbbbbbbbbbbbbbb', 'a.com', 'https://a.com/2/', 'noindex', 'proposed', ?, ?)`).run(iso(), iso());
    db.sql.prepare(`INSERT INTO prune_proposals (id, site, url, action, status, created_at, updated_at)
                    VALUES ('cccccccccccccccc', 'z.com', 'https://z.com/3/', 'noindex', 'undo_failed', ?, ?)`).run(iso(), iso());
    link(db, ID, "undo_failed");
    const s = (await state(db)).body;
    assert.equal(s.prunes[0].status, "undo_failed");
    assert.equal(s.links[0].status, "undo_failed");
  } finally { db.sql.close(); }
});

test("settings carry their version for the Settings page's _expected", async () => {
  const db = database(); try {
    setting(db, "submit_paused", true, "2026-11-30T09:00:00.000Z");
    const s = (await state(db)).body;
    assert.deepEqual(s.settings.submit_paused, { value: true, updated_at: "2026-11-30T09:00:00.000Z" });
  } finally { db.sql.close(); }
});
