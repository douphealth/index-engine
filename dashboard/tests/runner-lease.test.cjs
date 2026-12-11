"use strict";
// The runner lease (lib/runner.js), the fenced engine API, command reclaim and retry, the shared quota ledger and the
// encrypted state snapshots: one runner at a time across the PC and a hosted runner, never a split brain.
const test = require("node:test"), assert = require("node:assert/strict");
const { database, kv, setting, post, call, iso, MIN, HOUR } = require("./d1-shim.cjs");

const TOKEN = "t".repeat(40);
const ORIGIN = "https://dash.example.test";
const runnerHeaders = (id, fence) => ({ Authorization: `Bearer ${TOKEN}`, "X-Runner-Id": id, "X-Runner-Fence": String(fence) });

async function lease(db, body) {
  const { onRequestPost } = await import("../functions/api/engine/lease.js");
  return call(onRequestPost, db, post(`${ORIGIN}/api/engine/lease`, body));
}
async function lib() { return import("../lib/runner.js"); }
async function through(db, request) {
  const { onRequest } = await import("../functions/_middleware.js");
  let reached = false;
  const res = await onRequest({ request, env: { ...db, ENGINE_TOKEN: TOKEN }, next: async () => { reached = true; return new Response("{}", { status: 200 }); } });
  return { status: res.status, reached, body: res.status === 200 ? null : await res.json() };
}
const ageLease = (db, ms) => db.sql.prepare("UPDATE runner_lease SET renewed_at = ?, expires_at = ?").run(iso(ms), iso(ms - 15 * MIN));

test("first acquire wins fence 1; a renewal keeps the fence; nobody takes a live lease", async () => {
  const db = database(); try {
    const a = await lease(db, { action: "acquire", runner_id: "OWNER-PC", kind: "pc" });
    assert.equal(a.status, 200);
    assert.equal(a.body.lease.fence, 1);
    const again = await lease(db, { action: "acquire", runner_id: "OWNER-PC", kind: "pc" });
    assert.equal(again.body.lease.fence, 1, "re-acquiring a live lease of our own is a renewal");
    setting(db, "runner_hosted", "standby");
    const h = await lease(db, { action: "acquire", runner_id: "gha-1", kind: "hosted" });
    assert.equal(h.status, 409);
    assert.equal(h.body.holder.runner_id, "OWNER-PC");
    const r = await lease(db, { action: "renew", runner_id: "OWNER-PC", fence: 1 });
    assert.equal(r.body.lease.fence, 1);
  } finally { db.sql.close(); }
});

test("runner_hosted off (the default) refuses every hosted runner, even with no PC", async () => {
  const db = database(); try {
    const h = await lease(db, { action: "acquire", runner_id: "gha-1", kind: "hosted" });
    assert.equal(h.status, 409);
    assert.match(h.body.why, /switched off/);
    assert.equal(db.sql.prepare("SELECT COUNT(*) AS n FROM runner_lease").get().n, 0);
  } finally { db.sql.close(); }
});

test("PC outage: the standby waits the grace after the PC's last renewal, then takes over with a new fence", async () => {
  const db = database(); try {
    setting(db, "runner_hosted", "standby");
    await lease(db, { action: "acquire", runner_id: "OWNER-PC", kind: "pc" });
    await lease(db, { action: "release", runner_id: "OWNER-PC", fence: 1 });
    // Released between two ticks: the PC is healthy, the standby must not jump in.
    assert.equal((await lease(db, { action: "acquire", runner_id: "gha-1", kind: "hosted" })).status, 409);
    ageLease(db, 20 * MIN);
    assert.equal((await lease(db, { action: "acquire", runner_id: "gha-1", kind: "hosted" })).status, 409, "20 min: still inside the grace");
    ageLease(db, 31 * MIN);
    const h = await lease(db, { action: "acquire", runner_id: "gha-1", kind: "hosted" });
    assert.equal(h.status, 200);
    assert.equal(h.body.lease.fence, 2);
    // The grant names the holder before it, so the engine can check its state is that runner's last word.
    assert.equal(h.body.previous.runner_id, "OWNER-PC");
    assert.equal(h.body.previous.fence, 1);
    assert.ok(h.body.previous.renewed_at);
    const ev = db.sql.prepare("SELECT event, runner_id FROM runner_events ORDER BY id").all();
    assert.deepEqual(ev.map((e) => e.event), ["acquired", "took_over"]);
    // The next hosted job (another runner id) follows once this one's lease ends, without the grace.
    await lease(db, { action: "release", runner_id: "gha-1", fence: 2 });
    const next = await lease(db, { action: "acquire", runner_id: "gha-2", kind: "hosted" });
    assert.equal(next.status, 200);
    assert.equal(next.body.lease.fence, 3);
    // The PC comes back while the hosted runner holds it: refused.
    assert.equal((await lease(db, { action: "acquire", runner_id: "OWNER-PC", kind: "pc" })).status, 409);
    // The primary takes it back as soon as the standby's lease ends (no grace for the primary).
    await lease(db, { action: "release", runner_id: "gha-2", fence: 3 });
    const back = await lease(db, { action: "acquire", runner_id: "OWNER-PC", kind: "pc" });
    assert.equal(back.status, 200);
    assert.equal(back.body.lease.fence, 4);
    assert.deepEqual([back.body.previous.runner_id, back.body.previous.fence], ["gha-2", 3]);
    // A renewal through acquire (same runner, same fence) names no previous holder.
    assert.equal((await lease(db, { action: "acquire", runner_id: "OWNER-PC", kind: "pc" })).body.previous, null);
  } finally { db.sql.close(); }
});

test("a stale lease cannot be renewed or released by its old holder once taken over", async () => {
  const db = database(); try {
    setting(db, "runner_hosted", "standby");
    await lease(db, { action: "acquire", runner_id: "OWNER-PC", kind: "pc" });
    ageLease(db, 40 * MIN);
    assert.equal((await lease(db, { action: "acquire", runner_id: "gha-1", kind: "hosted" })).status, 200);
    assert.equal((await lease(db, { action: "renew", runner_id: "OWNER-PC", fence: 1 })).status, 409);
    assert.equal((await lease(db, { action: "release", runner_id: "OWNER-PC", fence: 1 })).body.ok, false);
    assert.equal(db.sql.prepare("SELECT runner_id FROM runner_lease").get().runner_id, "gha-1");
  } finally { db.sql.close(); }
});

test("an expired lease cannot be renewed, even by its holder: it must be taken again under a new fence", async () => {
  const db = database(); try {
    await lease(db, { action: "acquire", runner_id: "OWNER-PC", kind: "pc" });
    ageLease(db, 20 * MIN);
    assert.equal((await lease(db, { action: "renew", runner_id: "OWNER-PC", fence: 1 })).status, 409);
    assert.equal((await lease(db, { action: "acquire", runner_id: "OWNER-PC", kind: "pc" })).body.lease.fence, 2);
  } finally { db.sql.close(); }
});

test("concurrent acquires by two runners: exactly one wins", async () => {
  const db = database(); try {
    setting(db, "runner_hosted", "primary");
    const { acquire } = await lib();
    const env = db;
    const results = await Promise.all([
      ...Array.from({ length: 6 }, (_, i) => acquire(env, { runner_id: `gha-${i}`, kind: "hosted" })),
      ...Array.from({ length: 6 }, (_, i) => acquire(env, { runner_id: `PC-${i}`, kind: "pc" })),
    ]);
    assert.equal(results.filter((r) => r.ok).length, 1);
    assert.equal(db.sql.prepare("SELECT fence FROM runner_lease").get().fence, 1);
  } finally { db.sql.close(); }
});

test("fencing: observe records a stale fence but lets it through; enforce refuses it and requests with no fence", async () => {
  const db = database(); try {
    await lease(db, { action: "acquire", runner_id: "OWNER-PC", kind: "pc" });
    const write = (h) => post(`${ORIGIN}/api/engine/alerts`, { items: [] }, h);
    // No fence at all (an engine from before the lease): accepted in observe mode, and not recorded.
    assert.equal((await through(db, write({ Authorization: `Bearer ${TOKEN}` }))).reached, true);
    assert.equal((await through(db, write(runnerHeaders("OWNER-PC", 1)))).reached, true);
    const stale = await through(db, write(runnerHeaders("OWNER-PC", 0)));
    assert.equal(stale.reached, true, "observe: through");
    assert.equal(db.sql.prepare("SELECT COUNT(*) AS n FROM runner_events WHERE event = 'fence_observed'").get().n, 1);
    setting(db, "runner_fencing", "enforce");
    const refused = await through(db, write(runnerHeaders("gha-1", 1)));
    assert.equal(refused.status, 409);
    assert.equal(refused.reached, false);
    assert.equal((await through(db, write({ Authorization: `Bearer ${TOKEN}` }))).status, 409, "enforce: a fence is required");
    assert.equal((await through(db, write(runnerHeaders("OWNER-PC", 1)))).reached, true);
    // Heartbeats, the lease itself and reads never need a fence: a fenced-out runner still reports it is alive.
    assert.equal((await through(db, post(`${ORIGIN}/api/engine/heartbeat`, {}, { Authorization: `Bearer ${TOKEN}` }))).reached, true);
    assert.equal((await through(db, post(`${ORIGIN}/api/engine/lease`, {}, { Authorization: `Bearer ${TOKEN}` }))).reached, true);
    assert.equal((await through(db, new Request(`${ORIGIN}/api/engine/state`, { headers: { Authorization: `Bearer ${TOKEN}` } }))).reached, true);
    // An expired lease fences its own holder too.
    ageLease(db, 20 * MIN);
    assert.equal((await through(db, write(runnerHeaders("OWNER-PC", 1)))).status, 409);
  } finally { db.sql.close(); }
});

async function claim(db, id, headers, status = "running", result) {
  const { onRequestPost } = await import("../functions/api/engine/command.js");
  return call(onRequestPost, db, post(`${ORIGIN}/api/engine/command`, { id, status, result }, headers));
}
const cmd = (db) => db.sql.prepare("SELECT * FROM commands WHERE id = 1").get();

test("duplicate claims: one runner wins; the loser and a stale fence cannot close it", async () => {
  const db = database(); try {
    db.sql.prepare("INSERT INTO commands (created_at, kind, options) VALUES (?, 'run', '{}')").run(iso());
    const [a, b] = await Promise.all([claim(db, 1, runnerHeaders("OWNER-PC", 3)), claim(db, 1, runnerHeaders("gha-1", 4))]);
    assert.equal([a, b].filter((r) => r.body.ok).length, 1);
    const winner = a.body.ok ? ["OWNER-PC", 3] : ["gha-1", 4];
    const loser = a.body.ok ? ["gha-1", 4] : ["OWNER-PC", 3];
    assert.equal(cmd(db).attempts, 1);
    assert.ok(cmd(db).lease_until > iso());
    assert.equal((await claim(db, 1, runnerHeaders(...winner))).body.ok, true, "a retried claim after a lost answer");
    assert.equal((await claim(db, 1, runnerHeaders(...loser), "done", "x")).body.ok, false);
    assert.equal((await claim(db, 1, runnerHeaders(winner[0], winner[1] - 1), "done", "x")).body.ok, false, "old fence");
    assert.equal((await claim(db, 1, runnerHeaders(...winner), "done", "ok")).body.ok, true);
    assert.equal(cmd(db).status, "done");
  } finally { db.sql.close(); }
});

test("a claim whose runner died goes back to pending once, then fails; older engines keep the 3-hour rule", async () => {
  const db = database(); try {
    const { sweepStuckCommands } = await import("../lib/http.js");
    db.sql.prepare("INSERT INTO commands (created_at, kind, options) VALUES (?, 'run', '{}')").run(iso());
    await claim(db, 1, runnerHeaders("OWNER-PC", 1));
    db.sql.prepare("UPDATE commands SET lease_until = ? WHERE id = 1").run(iso(MIN));
    await sweepStuckCommands(db).run();
    assert.equal(cmd(db).status, "pending");
    assert.match(cmd(db).result, /^retry/);
    await claim(db, 1, runnerHeaders("gha-1", 2));
    assert.equal(cmd(db).attempts, 2);
    db.sql.prepare("UPDATE commands SET lease_until = ? WHERE id = 1").run(iso(MIN));
    await sweepStuckCommands(db).run();
    assert.equal(cmd(db).status, "failed");
    assert.match(cmd(db).result, /2 attempts/);
    // An engine without the lease (no lease_until): failed only after 3 hours, as before.
    db.sql.prepare("INSERT INTO commands (created_at, kind, options, status, picked_at, picked_by) VALUES (?, 'run', '{}', 'running', ?, 'OLD-PC')").run(iso(), iso(2 * HOUR));
    await sweepStuckCommands(db).run();
    assert.equal(db.sql.prepare("SELECT status FROM commands WHERE id = 2").get().status, "running");
    db.sql.prepare("UPDATE commands SET picked_at = ? WHERE id = 2").run(iso(4 * HOUR));
    await sweepStuckCommands(db).run();
    assert.equal(db.sql.prepare("SELECT status FROM commands WHERE id = 2").get().status, "failed");
  } finally { db.sql.close(); }
});

test("renewing the runner lease extends the claims it holds", async () => {
  const db = database(); try {
    await lease(db, { action: "acquire", runner_id: "OWNER-PC", kind: "pc" });
    db.sql.prepare("INSERT INTO commands (created_at, kind, options) VALUES (?, 'run', '{}')").run(iso());
    await claim(db, 1, runnerHeaders("OWNER-PC", 1));
    db.sql.prepare("UPDATE commands SET lease_until = ? WHERE id = 1").run(iso(-MIN));
    const before = cmd(db).lease_until;
    await lease(db, { action: "renew", runner_id: "OWNER-PC", fence: 1 });
    assert.ok(cmd(db).lease_until > before);
  } finally { db.sql.close(); }
});

async function quota(db, body, headers = runnerHeaders("OWNER-PC", 1)) {
  const { onRequestPost } = await import("../functions/api/engine/quota.js");
  return call(onRequestPost, db, post(`${ORIGIN}/api/engine/quota`, body, headers));
}
const Q = { op: "inspect", property: "sc-domain:example.com", day: "2026-12-11", limit: 1950 };

test("quota: grants never exceed the day's limit across runners and sibling usage; a retried id is not double-counted", async () => {
  const db = database(); try {
    assert.equal((await quota(db, { action: "external", ...Q, n: 300 })).body.ok, true);
    const a = await quota(db, { action: "reserve", id: "aaaaaaaa1", want: 1000, ...Q });
    assert.equal(a.body.granted, 1000);
    const again = await quota(db, { action: "reserve", id: "aaaaaaaa1", want: 1000, ...Q });
    assert.equal(again.body.granted, 1000, "same id: same grant");
    assert.equal(again.body.day_total.reserved, 1000, "and reserved once");
    const b = await quota(db, { action: "reserve", id: "bbbbbbbb1", want: 1000, ...Q }, runnerHeaders("gha-1", 2));
    assert.equal(b.body.granted, 650, "1950 - 1000 reserved - 300 external");
    assert.equal((await quota(db, { action: "settle", id: "aaaaaaaa1", used: 400 })).body.ok, true);
    assert.equal((await quota(db, { action: "settle", id: "aaaaaaaa1", used: 400 })).body.ok, false, "settled once");
    const c = await quota(db, { action: "reserve", id: "cccccccc1", want: 1000, ...Q });
    assert.equal(c.body.granted, 600, "1950 - 400 used - 650 reserved - 300 external");
    const row = db.sql.prepare("SELECT used, reserved, external FROM quota_ledger").get();
    assert.deepEqual({ ...row }, { used: 400, reserved: 1250, external: 300 });
  } finally { db.sql.close(); }
});

test("quota: a reservation its runner never settled expires as fully used", async () => {
  const db = database(); try {
    await quota(db, { action: "reserve", id: "dddddddd1", want: 500, ttl_s: 60, ...Q });
    db.sql.prepare("UPDATE quota_reservations SET expires_at = ?").run(iso(MIN));
    const r = await quota(db, { action: "reserve", id: "eeeeeeee1", want: 2000, ...Q });
    assert.equal(r.body.granted, 1450);
    assert.equal(db.sql.prepare("SELECT status FROM quota_reservations WHERE id = 'dddddddd1'").get().status, "expired");
    assert.equal((await quota(db, { action: "settle", id: "dddddddd1", used: 10 })).body.ok, false);
  } finally { db.sql.close(); }
});

test("quota: concurrent reserves for one property never over-grant", async () => {
  const db = database(); try {
    const rs = await Promise.all(Array.from({ length: 10 }, (_, i) => quota(db, { action: "reserve", id: `ffffffff${i}`, want: 400, ...Q })));
    assert.equal(rs.reduce((s, r) => s + r.body.granted, 0), 1950);
  } finally { db.sql.close(); }
});

async function backup(env, method, query, body) {
  const mod = await import("../functions/api/engine/backup.js");
  const url = `${ORIGIN}/api/engine/backup${query || ""}`;
  const handler = { GET: mod.onRequestGet, POST: mod.onRequestPost, PUT: mod.onRequestPut }[method];
  const request = method === "GET" ? new Request(url) : method === "PUT"
    ? new Request(url, { method, body, headers: { "Content-Type": "text/plain", ...runnerHeaders("OWNER-PC", 1) } })
    : post(url, body, runnerHeaders("OWNER-PC", 1));
  return call(handler, env, request);
}

test("state snapshots: begin, parts, complete; generations grow; incomplete uploads are never the latest; retention", async () => {
  const db = database(); const env = { ...db, DATA: kv() }; try {
    const sha = "a".repeat(64);
    const b1 = await backup(env, "POST", "", { action: "begin", id: "snap00001", taken_at: iso(), bytes: 10, parts: 2, sha256: sha });
    assert.equal(b1.body.generation, 1);
    await backup(env, "PUT", "?id=snap00001&part=0", "QUJD");
    assert.equal((await backup(env, "POST", "", { action: "complete", id: "snap00001" })).status, 409, "part 1 missing");
    assert.equal((await backup(env, "GET")).body.latest, null);
    assert.equal((await backup(env, "PUT", "?id=snap00001&part=1", "not base64!")).status, 400);
    await backup(env, "PUT", "?id=snap00001&part=1", "REVG");
    assert.equal((await backup(env, "POST", "", { action: "complete", id: "snap00001" })).body.ok, true);
    const latest = (await backup(env, "GET")).body.latest;
    assert.equal(latest.id, "snap00001");
    assert.equal((await backup(env, "GET", "?id=snap00001&part=1")).body, "REVG");
    for (let i = 2; i <= 9; i++) {
      const id = `snap0000${i}`;
      assert.equal((await backup(env, "POST", "", { action: "begin", id, taken_at: iso(), bytes: 3, parts: 1, sha256: sha })).body.generation, i);
      await backup(env, "PUT", `?id=${id}&part=0`, "QUJD");
      await backup(env, "POST", "", { action: "complete", id });
    }
    const all = (await backup(env, "GET")).body;
    assert.equal(all.latest.generation, 9);
    assert.equal(all.recent.length, 7);
    assert.equal(env.DATA.entries["backup:snap00001:0"], undefined, "the oldest was deleted from KV");
    assert.equal((await backup(env, "POST", "", { action: "begin", id: "snap00009", taken_at: iso(), bytes: 3, parts: 1, sha256: sha })).status, 409);
  } finally { db.sql.close(); }
});

test("owner view: policy, lease, events and quota, read-only", async () => {
  const db = database(); try {
    setting(db, "runner_hosted", "standby");
    await lease(db, { action: "acquire", runner_id: "OWNER-PC", kind: "pc" });
    const { onRequestGet } = await import("../functions/api/runner.js");
    const r = await call(onRequestGet, db, new Request(`${ORIGIN}/api/runner`));
    assert.equal(r.body.policy.hosted, "standby");
    assert.equal(r.body.policy.fencing, "observe");
    assert.equal(r.body.lease.runner_id, "OWNER-PC");
    assert.equal(r.body.lease.live, true);
  } finally { db.sql.close(); }
});

test("settings accept the runner switches and nothing else for them", async () => {
  const db = database(); try {
    const { onRequestPost } = await import("../functions/api/settings.js");
    const ok = await call(onRequestPost, db, post(`${ORIGIN}/api/settings`, { runner_hosted: "standby", runner_fencing: "enforce" }));
    assert.equal(ok.status, 200);
    for (const bad of [{ runner_hosted: "on" }, { runner_fencing: true }])
      assert.equal((await call(onRequestPost, db, post(`${ORIGIN}/api/settings`, bad))).status, 400);
  } finally { db.sql.close(); }
});
