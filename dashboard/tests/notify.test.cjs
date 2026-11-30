"use strict";
// The watchdog cron: PC silent / back, the daily run, failed runs, urgent alerts, the digest, quiet hours, and the
// housekeeping it does on D1 (system alert, stuck runs, old good news).
const test = require("node:test"), assert = require("node:assert/strict");
const { database, kv, setting, iso, MIN, HOUR, DAY } = require("./d1-shim.cjs");

const lib = () => import("../lib/notify.js");

// A digest time that is never due during the test: the most recent one was almost a day ago.
const notDue = (now = Date.now()) => new Date(now + 2 * MIN).toISOString().slice(11, 16);
const env = (db, extra = {}) => ({ DB: db.DB, DATA: kv(), ...extra });
const rows = (db, sql, ...args) => db.sql.prepare(sql).all(...args).map((r) => ({ ...r }));
const version = (db) => db.sql.prepare("SELECT n FROM state_version").get().n;

function seen(db, msAgo, busy = null) {
  setting(db, "engine_last_seen", { at: iso(msAgo), host: "OWNER-PC", version: "8ec026b", capabilities: ["run"], busy });
}

test("a heartbeat 45 minutes old gives exactly one engine_silent and one engine_offline alert; a second run gives none", async () => {
  const { runWatchdog } = await lib();
  const db = database(); try {
    setting(db, "notify_digest_time", notDue());
    seen(db, 45 * MIN);
    const first = await runWatchdog(env(db));
    assert.deepEqual(first.errors, []);
    const sent = rows(db, "SELECT kind, severity, title, url, dedupe_key, sent_at, channels FROM notifications");
    assert.equal(sent.length, 1);
    assert.equal(sent[0].kind, "engine_silent");
    assert.equal(sent[0].severity, "high");
    assert.equal(sent[0].url, "/#/");
    assert.ok(sent[0].sent_at, "marked sent");
    assert.equal(sent[0].channels, "", "no phone and no ntfy topic set up");
    const alerts = rows(db, "SELECT engine_key, kind, severity, resolved_at FROM alerts");
    assert.equal(alerts.length, 1);
    assert.equal(alerts[0].kind, "engine_offline");
    assert.equal(alerts[0].severity, "high");
    assert.match(alerts[0].engine_key, /^sys:engine_offline@\d{4}-\d\d-\d\dT/);
    assert.equal(alerts[0].resolved_at, null);

    const second = await runWatchdog(env(db));
    assert.deepEqual(second.notifications, []);
    assert.equal(rows(db, "SELECT id FROM notifications").length, 1);
    assert.equal(rows(db, "SELECT id FROM alerts").length, 1);
  } finally { db.sql.close(); }
});

test("a new heartbeat gives engine_back and the engine_offline alert is resolved", async () => {
  const { runWatchdog } = await lib();
  const db = database(); try {
    setting(db, "notify_digest_time", notDue());
    seen(db, 2 * HOUR);
    await runWatchdog(env(db));
    seen(db, 0);
    const r = await runWatchdog(env(db));
    assert.deepEqual(r.notifications.map((n) => n.kind), ["engine_back"]);
    const back = rows(db, "SELECT title, body, severity FROM notifications WHERE kind = 'engine_back'")[0];
    assert.equal(back.severity, "good");
    assert.match(back.body, /after 2 h of silence/);
    const alert = rows(db, "SELECT resolved_at, resolved_reason FROM alerts WHERE kind = 'engine_offline'")[0];
    assert.ok(alert.resolved_at);
    assert.match(alert.resolved_reason, /Heartbeats resumed/);
    assert.deepEqual((await runWatchdog(env(db))).notifications, [], "back once");
  } finally { db.sql.close(); }
});

test("the watchdog's own state is not a change to the owner's state (no new /api/state version)", async () => {
  const { runWatchdog } = await lib();
  const db = database(); try {
    setting(db, "notify_digest_time", notDue());
    seen(db, 5 * MIN);
    await runWatchdog(env(db));
    const before = version(db);
    seen(db, 1 * MIN);
    await runWatchdog(env(db));
    assert.equal(version(db), before);
    const state = JSON.parse(db.sql.prepare("SELECT value FROM settings WHERE key = 'notify_state'").get().value);
    assert.ok(Number.isInteger(state.alert_id) && Number.isInteger(state.run_base));
  } finally { db.sql.close(); }
});

test("a run in progress keeps the PC from counting as silent: a busy heartbeat for 150 minutes, a run the engine opened", async () => {
  const { runWatchdog } = await lib();
  let db = database(); try {
    setting(db, "notify_digest_time", notDue());
    seen(db, 60 * MIN, { trigger: "schedule", started_at: iso(65 * MIN), stage: "audit", pid: 7 });
    assert.deepEqual((await runWatchdog(env(db))).notifications, []);
    seen(db, 100 * MIN, { trigger: "schedule", started_at: iso(155 * MIN), stage: "audit", pid: 7 });
    const r = await runWatchdog(env(db));
    assert.deepEqual(r.notifications.map((n) => n.kind), ["engine_silent"]);
  } finally { db.sql.close(); }
  db = database(); try {
    // An engine that sends no busy heartbeat: its run is 'running' in the run history, opened right after it was seen.
    setting(db, "notify_digest_time", notDue());
    seen(db, 70 * MIN);
    db.sql.prepare("INSERT INTO runs (started_at, status, trigger) VALUES (?, 'running', 'schedule')").run(iso(69 * MIN));
    assert.deepEqual((await runWatchdog(env(db))).notifications, []);
  } finally { db.sql.close(); }
});

test("the cron closes runs left running for 3 hours (and they count as failed runs) and acknowledges old good news", async () => {
  const { runWatchdog } = await lib();
  const db = database(); try {
    setting(db, "notify_digest_time", notDue());
    seen(db, 1 * MIN);
    await runWatchdog(env(db));                 // the first run takes its bearings: nothing old is reported
    db.sql.prepare("INSERT INTO runs (started_at, status, trigger) VALUES (?, 'running', 'schedule')").run(iso(3 * HOUR + 5 * MIN));
    db.sql.prepare("INSERT INTO runs (started_at, status, trigger) VALUES (?, 'running', 'fresh')").run(iso(20 * MIN));
    const add = db.sql.prepare("INSERT INTO alerts (at, kind, severity, message) VALUES (?, ?, ?, 'm')");
    add.run(iso(8 * DAY), "newly_indexed", "good");
    add.run(iso(2 * DAY), "newly_indexed", "good");
    add.run(iso(8 * DAY), "became_blocked", "warn");
    const r = await runWatchdog(env(db));
    const runs = rows(db, "SELECT trigger, status, error FROM runs ORDER BY id");
    assert.equal(runs[0].status, "failed");
    assert.match(runs[0].error, /stopped before finishing/);
    assert.equal(runs[1].status, "running", "a fresh check 20 minutes old is left alone");
    assert.deepEqual(r.notifications.map((n) => n.kind), ["run_failed"]);
    assert.deepEqual(rows(db, "SELECT kind, severity, acked FROM alerts ORDER BY id"), [
      { kind: "newly_indexed", severity: "good", acked: 1 },
      { kind: "newly_indexed", severity: "good", acked: 0 },
      { kind: "became_blocked", severity: "warn", acked: 0 },
    ]);
  } finally { db.sql.close(); }
});

test("new urgent alerts go out as one message; acknowledged, cleared and earlier ones do not", async () => {
  const { runWatchdog } = await lib();
  const db = database(); try {
    setting(db, "notify_digest_time", notDue());
    seen(db, 1 * MIN);
    const add = db.sql.prepare("INSERT INTO alerts (at, site, kind, severity, message, acked, resolved_at) VALUES (?, ?, ?, ?, ?, ?, ?)");
    add.run(iso(DAY), "old.com", "became_blocked", "high", "before the watchdog", 0, null);
    await runWatchdog(env(db));
    add.run(iso(), "a.com", "site_unavailable", "high", "a.com does not answer", 0, null);
    add.run(iso(), "b.com", "became_blocked", "high", "3 pages became blocked", 0, null);
    add.run(iso(), "c.com", "became_blocked", "high", "acknowledged at once", 1, null);
    add.run(iso(), "d.com", "became_blocked", "high", "cleared at once", 0, iso());
    add.run(iso(), "e.com", "content_shrank", "warn", "a warning", 0, null);
    const r = await runWatchdog(env(db));
    assert.deepEqual(r.notifications.map((n) => n.kind), ["high_alerts"]);
    const n = rows(db, "SELECT title, body, url FROM notifications")[0];
    assert.equal(n.title, "2 urgent alerts on 2 sites");
    assert.match(n.body, /a\.com: a\.com does not answer/);
    assert.match(n.body, /b\.com: 3 pages became blocked/);
    assert.doesNotMatch(n.body, /before the watchdog|acknowledged|cleared|warning/);
    assert.equal(n.url, "/#/alerts");
    assert.deepEqual((await runWatchdog(env(db))).notifications, []);
  } finally { db.sql.close(); }
});

test("notifications switched off: nothing is sent, but the system alert is still raised", async () => {
  const { runWatchdog } = await lib();
  const db = database(); try {
    setting(db, "notify_enabled", false);
    seen(db, 50 * MIN);
    await runWatchdog(env(db));
    assert.equal(rows(db, "SELECT id FROM notifications").length, 0);
    assert.equal(rows(db, "SELECT id FROM alerts WHERE kind = 'engine_offline'").length, 1);
  } finally { db.sql.close(); }
});

test("the digest lists what waits: prunes per site, owner-only cleanups, gearuptofit items, the request list, open fixes", async () => {
  const { runWatchdog } = await lib();
  const db = database(); try {
    const now = Date.now();
    setting(db, "notify_digest_time", new Date(now - 5 * MIN).toISOString().slice(11, 16));
    setting(db, "engine_health", { pc: { utc_offset_min: 0 } });
    seen(db, 1 * MIN);
    db.sql.prepare("INSERT INTO runs (started_at, finished_at, status, trigger) VALUES (?, ?, 'ok', 'schedule')").run(iso(MIN), iso());
    const prune = db.sql.prepare(`INSERT INTO prune_proposals (id, site, url, action, status, created_at, updated_at)
                                  VALUES (?, ?, ?, 'noindex', ?, ?, ?)`);
    ["1", "2", "3"].forEach((i) => prune.run(`p${i}`, "a.com", `https://a.com/${i}/`, "proposed", iso(), iso()));
    prune.run("p4", "b.com", "https://b.com/4/", "proposed", iso(), iso());
    prune.run("p5", "b.com", "https://b.com/5/", "applied", iso(), iso());
    const cleanup = db.sql.prepare(`INSERT INTO cleanup_proposals (id, site, url, sections, status, owner_only, created_at, updated_at)
                                    VALUES (?, ?, ?, '[]', 'proposed', ?, ?, ?)`);
    cleanup.run("c1", "a.com", "https://a.com/c1/", 1, iso(), iso());
    cleanup.run("c2", "gearuptofit.com", "https://gearuptofit.com/c2/", 0, iso(), iso());
    db.sql.prepare(`INSERT INTO link_proposals (id, site, source, target, anchor, status, created_at, updated_at)
                    VALUES ('l1', 'gearuptofit.com', 'https://gearuptofit.com/s/', 'https://gearuptofit.com/t/', 'w', 'proposed', ?, ?)`).run(iso(), iso());
    db.sql.prepare("INSERT INTO url_state (url, site, requested_at, updated_at) VALUES ('https://a.com/r2/', 'a.com', ?, ?)").run(iso(DAY), iso());
    const data = kv();
    await data.put("summary", JSON.stringify({ requests: [{ url: "https://a.com/r1/" }, { url: "https://a.com/r2/" }, { url: "https://a.com/r3/" }] }),
      { metadata: { updated_at: iso(), gzip: false } });
    const r = await runWatchdog({ DB: db.DB, DATA: data }, now);
    assert.deepEqual(r.errors, []);
    assert.deepEqual(r.notifications.map((n) => n.kind), ["digest"]);
    const d = rows(db, "SELECT title, body, severity FROM notifications")[0];
    assert.equal(d.severity, "info");
    assert.match(d.title, /^Daily summary: 5 things wait for you$/);
    assert.match(d.body, /Last 24 h: /);
    assert.match(d.body, /4 prunes to approve \(a\.com 3, b\.com 1\)/);
    assert.match(d.body, /1 cleanup only you can approve/);
    assert.match(d.body, /2 changes on gearuptofit\.com waiting for your click/);
    assert.match(d.body, /2 pages to request in Search Console/);
    assert.match(d.body, /5 open fixes/);
    assert.deepEqual((await runWatchdog({ DB: db.DB, DATA: data }, now + 15 * MIN)).notifications, [], "once a day");
  } finally { db.sql.close(); }
});

// ---- decide(): the rules on their own ---------------------------------------------------------------------------

const T = Date.parse("2026-11-30T12:00:00Z");           // 14:00 on the PC (UTC+2)
const health = { pc: { utc_offset_min: 120 } };
const known = { alert_id: 0, run_base: 0, failed_ids: [], utc_offset_min: 120 };
const quiet = { notify_quiet_hours: { from: "22:00", to: "07:00" } };
const kinds = (r) => r.notifications.map((n) => n.kind);
const digest = { activity: { links: { applied: 3 }, cleanups: { applied: 1 }, prunes: { applied: 0 }, submitted: 40,
  indexed_delta: 12, runs: { ok: 5, failed: 0 } }, pending: { prunes: [], owner_only_cleanups: 0, strict_waiting: 0, requests: 0, fixes_open: 0 } };

// A snapshot whose PC was seen 5 minutes before `now`.
function snap(extra = {}, now = T) {
  return { engine_last_seen: { at: new Date(now - 5 * MIN).toISOString(), busy: null }, engine_health: health, runs: [],
    high_alerts: [], max_alert_id: 0, digest: null, ...extra };
}
const run = (id, startedAt, status, trigger = "schedule", error = null) => ({ id, started_at: new Date(startedAt).toISOString(), status, trigger, error });

test("daily_run_missing: no ok daily run by daily_run_time + 2 h (the PC's local time) gives one message", async () => {
  const { decide } = await lib();
  const due = Date.parse("2026-11-30T08:30:00Z");       // 10:30 on the PC
  // Before the deadline: nothing.
  assert.deepEqual(kinds(decide(snap(), due + 2 * HOUR - MIN, known, {})), []);
  // Past it with no run at all.
  let r = decide(snap(), due + 2 * HOUR + 5 * MIN, known, {});
  assert.deepEqual(kinds(r), ["daily_run_missing"]);
  assert.match(r.notifications[0].body, /due at 10:30; no run has started since/);
  assert.equal(r.state.missing_date, "2026-11-30");
  assert.deepEqual(kinds(decide(snap(), due + 3 * HOUR, r.state, {})), [], "once a day");
  // A failed attempt is not a done run; a fresh check is not one either.
  r = decide(snap({ runs: [run(9, due + 10 * MIN, "failed"), run(10, due + 50 * MIN, "ok", "fresh")] }),
    due + 2 * HOUR + 5 * MIN, { ...known, run_base: 10 }, {});
  assert.deepEqual(kinds(r), ["daily_run_missing"]);
  assert.match(r.notifications[0].body, /1 attempt failed since/);
  // An ok run (the schedule's, or one the owner started) after the set time: nothing.
  assert.deepEqual(kinds(decide(snap({ runs: [run(9, due + 3 * MIN, "ok")] }), due + 2 * HOUR + 5 * MIN, known, {})), []);
  assert.deepEqual(kinds(decide(snap({ runs: [run(9, due + 3 * MIN, "ok", "dashboard")] }), due + 2 * HOUR + 5 * MIN, known, {})), []);
  // Still running: wait for it.
  assert.deepEqual(kinds(decide(snap({ runs: [run(9, due + 60 * MIN, "running")] }), due + 2 * HOUR + 5 * MIN, known, {})), []);
  // The setting moves the deadline: 13:00 on the PC.
  assert.deepEqual(kinds(decide(snap(), due + 2 * HOUR + 5 * MIN, known, { daily_run_time: "13:00" })), []);
  // Without the PC's clock it cannot tell.
  assert.deepEqual(kinds(decide(snap({ engine_health: null }), due + 2 * HOUR + 5 * MIN, { ...known, utc_offset_min: undefined }, {})), []);
});

test("run_failed: a daily or owner-started run that failed, including one that stopped before finishing; not a fresh check", async () => {
  const { decide } = await lib();
  const r = decide(snap({ runs: [run(12, T - 30 * MIN, "failed", "fresh", "boom"),
    run(11, T - 2 * HOUR, "failed", "schedule", "The engine stopped before finishing (window closed, PC shut down or process killed).")] }),
  T, { ...known, run_base: 10 }, { daily_run_time: "16:00" });
  assert.deepEqual(kinds(r), ["run_failed"]);
  assert.equal(r.notifications[0].title, "Today's daily run failed");
  assert.match(r.notifications[0].body, /stopped before finishing/);
  assert.equal(r.notifications[0].url, "/#/runs");
  assert.deepEqual(kinds(decide(snap({ runs: [run(11, T - 2 * HOUR, "failed")] }), T + 15 * MIN, r.state, { daily_run_time: "16:00" })), []);
});

test("quiet hours hold back the digest until they end; it goes out once a day", async () => {
  const { decide } = await lib();
  // The day's run is set late, so only the digest is due in these evenings.
  const settings = { ...quiet, notify_digest_time: "21:30", daily_run_time: "23:59" };
  const at = (hhmm, day = "2026-11-30") => Date.parse(`${day}T${hhmm}:00+02:00`);
  const d = (now, state, s) => decide(snap({ digest }, now), now, state, s);
  // 21:45: due and not quiet yet.
  let r = d(at("21:45"), known, settings);
  assert.deepEqual(kinds(r), ["digest"]);
  assert.match(r.notifications[0].body, /Last 24 h: 5 runs \(all ok\); 3 links, 1 cleanup, 0 prunes applied; 40 pages submitted; \+12 indexed\./);
  assert.match(r.notifications[0].body, /Nothing waits for you\./);
  assert.equal(r.notifications[0].title, "Daily summary: all quiet");
  assert.deepEqual(kinds(d(at("22:00"), r.state, settings)), [], "once a day");
  // A digest time inside the quiet hours: held, then sent when they end.
  const late = { ...settings, notify_digest_time: "23:00" };
  r = d(at("23:05"), known, late);
  assert.deepEqual(kinds(r), []);
  assert.equal(r.state.digest_slot, undefined);
  r = d(at("06:45", "2026-12-01"), r.state, late);
  assert.deepEqual(kinds(r), [], "still quiet");
  r = d(at("07:00", "2026-12-01"), r.state, late);
  assert.deepEqual(kinds(r), ["digest"]);
  assert.equal(r.notifications[0].dedupe_key, "digest:2026-11-30");
  assert.deepEqual(kinds(d(at("07:15", "2026-12-01"), r.state, late)), []);
  // The next evening's digest.
  assert.deepEqual(kinds(d(at("23:00", "2026-12-01"), r.state, { ...late, notify_quiet_hours: null })), ["digest"]);
  // Switched off: never.
  assert.deepEqual(kinds(d(at("21:45"), known, { ...settings, notify_kinds: ["engine_silent"] })), []);
  assert.deepEqual(kinds(d(at("21:45"), known, { ...settings, notify_enabled: false })), []);
});

test("quiet hours hold back the first silent message but not the 3-hour one; engine_back waits for the morning", async () => {
  const { decide } = await lib();
  const at = (hhmm, day = "2026-11-30") => Date.parse(`${day}T${hhmm}:00+02:00`);
  const lastBeat = at("22:30");
  const s = (now, beat = lastBeat) => snap({ engine_last_seen: { at: new Date(beat).toISOString(), busy: null } });
  let r = decide(s(at("23:15")), at("23:15"), known, quiet);
  assert.deepEqual(kinds(r), [], "held in quiet hours");
  assert.ok(r.system.open, "the system alert is raised all the same");
  r = decide(s(at("01:35", "2026-12-01")), at("01:35", "2026-12-01"), r.state, quiet);
  assert.deepEqual(kinds(r), ["engine_silent"], "3 hours: it goes out");
  assert.match(r.notifications[0].title, /still silent after 3 h 5 min/);
  assert.equal(r.notifications[0].urgency, "high");
  assert.equal(r.system.open, null, "the alert was raised before");
  r = decide(s(at("02:00", "2026-12-01")), at("02:00", "2026-12-01"), r.state, quiet);
  assert.deepEqual(kinds(r), [], "escalated once");
  // Back at 05:00: the alert closes now, the message waits for 07:00.
  const back = at("05:00", "2026-12-01");
  r = decide(s(back + 5 * MIN, back), back + 5 * MIN, r.state, quiet);
  assert.deepEqual(kinds(r), []);
  assert.equal(r.system.resolve.length, 1);
  r = decide(s(at("07:00", "2026-12-01"), at("06:55", "2026-12-01")), at("07:00", "2026-12-01"), r.state, quiet);
  assert.deepEqual(kinds(r), ["engine_back"]);
  assert.match(r.notifications[0].body, /resumed at 05:00 after 6 h 30 min of silence \(from 30 Nov 22:30\)/);
});

test("engine_silent can be switched off; a stuck run (heartbeats coming, one run for 2.5 h) is reported as such", async () => {
  const { decide } = await lib();
  const off = decide(snap({ engine_last_seen: { at: new Date(T - 50 * MIN).toISOString(), busy: null } }), T, known,
    { notify_kinds: ["engine_back", "digest"] });
  assert.deepEqual(kinds(off), []);
  assert.ok(off.system.open);
  const stuck = decide(snap({ engine_last_seen: { at: new Date(T - 3 * MIN).toISOString(),
    busy: { trigger: "schedule", started_at: new Date(T - 155 * MIN).toISOString(), stage: "Google inspection", pid: 4 } } }), T, known, {});
  assert.deepEqual(kinds(stuck), ["engine_silent"]);
  assert.equal(stuck.notifications[0].title, "A run seems stuck");
  assert.match(stuck.notifications[0].body, /Google inspection/);
});

test("BE-4: a daily run stamped a few seconds before its due time is today's run", async () => {
  const { decide } = await import("../lib/notify.js");
  const due = Date.parse("2026-11-30T08:30:00Z");                 // 10:30 on a UTC+2 PC
  const now = due + 2 * 3600e3 + 5 * 60e3;
  const snapshot = {
    engine_last_seen: { at: new Date(now - 5 * 60e3).toISOString(), busy: null }, engine_health: { pc: { utc_offset_min: 120 } },
    runs: [{ id: 9, started_at: new Date(due - 2000).toISOString(), finished_at: new Date(due + 20 * 60e3).toISOString(), status: "ok", trigger: "schedule", error: null }],
    high_alerts: [], max_alert_id: 0, digest: null,
  };
  const r = decide(snapshot, now, { alert_id: 0, run_base: 9, failed_ids: [], utc_offset_min: 120 }, {});
  assert.deepEqual(r.notifications.map((n) => n.kind), []);
});

test("BE-5: the engine's placeholder pc block (offset 0, no database facts) never replaces the PC's real offset", async () => {
  const { decide, utcOffset } = await import("../lib/notify.js");
  const now = Date.parse("2026-11-30T21:30:00Z");                 // 23:30 on the PC (UTC+2): inside quiet hours 22:00-07:00
  const settings = { notify_quiet_hours: { from: "22:00", to: "07:00" }, daily_run_time: "10:30", notify_digest_time: "19:00" };
  const state = { alert_id: 4, run_base: 0, failed_ids: [], utc_offset_min: 120, digest_slot: "2026-11-30", missing_date: "2026-11-30" };
  const placeholder = { utc_offset_min: 0, boot_at: null, unexpected_shutdowns_7d: null, db_mb: 0.0, disk_free_gb: 0.0,
    task_action: "unknown", task_logon: "unknown" };
  const base = { engine_last_seen: { at: new Date(now - 5 * 60e3).toISOString(), busy: null }, runs: [],
    high_alerts: [{ id: 5, at: new Date(now - 60e3).toISOString(), site: "a.example", kind: "drop", message: "x" }], max_alert_id: 5, digest: null };
  const r = decide({ ...base, engine_health: { pc: placeholder } }, now, state, settings);
  assert.deepEqual(r.notifications.map((n) => n.kind), [], "held: still quiet hours on the PC");
  assert.equal(r.state.utc_offset_min, 120);
  assert.equal(utcOffset({ pc: { ...placeholder, db_mb: 210.4, disk_free_gb: 80 } }, state), 0, "a real UTC PC is believed");
});
