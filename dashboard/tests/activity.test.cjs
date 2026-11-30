"use strict";
// /api/activity: what the engine changed in the last 24 hours or 7 days, per site, from D1 only.
const test = require("node:test"), assert = require("node:assert/strict");
const { database, call, iso, HOUR, DAY } = require("./d1-shim.cjs");

async function activity(db, query) {
  const { onRequestGet } = await import("../functions/api/activity.js");
  return call(onRequestGet, db, new Request(`https://example.test/api/activity${query}`));
}

function link(db, id, site, status, appliedAgo, updatedAgo = appliedAgo, auto = null) {
  db.sql.prepare(`INSERT INTO link_proposals (id, site, source, target, anchor, status, created_at, updated_at, applied_at, auto, result)
                  VALUES (?, ?, ?, ?, 'w', ?, ?, ?, ?, ?, 'linked')`)
    .run(id, site, `https://${site}/src-${id}/`, `https://${site}/t/`, status, iso(10 * DAY), iso(updatedAgo),
      appliedAgo === null ? null : iso(appliedAgo), auto);
}
function prune(db, id, site, status, appliedAgo, updatedAgo = appliedAgo) {
  db.sql.prepare(`INSERT INTO prune_proposals (id, site, url, action, status, created_at, updated_at, applied_at, result)
                  VALUES (?, ?, ?, 'noindex', ?, ?, ?, ?, 'rule set')`)
    .run(id, site, `https://${site}/p-${id}/`, status, iso(10 * DAY), iso(updatedAgo), appliedAgo === null ? null : iso(appliedAgo));
}
function run(db, startedAgo, status, summary) {
  db.sql.prepare("INSERT INTO runs (started_at, finished_at, status, trigger, summary) VALUES (?, ?, ?, 'schedule', ?)")
    .run(iso(startedAgo), iso(startedAgo - HOUR / 2), status, summary ? JSON.stringify(summary) : null);
}
const hex = (n) => n.toString(16).padStart(16, "0");

test("applied changes at -2 h, -3 d and -9 d: 1 in the last day, 2 in the last week", async () => {
  const db = database(); try {
    link(db, hex(1), "a.com", "applied", 2 * HOUR, 2 * HOUR, 1);
    link(db, hex(2), "a.com", "applied", 3 * DAY);
    link(db, hex(3), "a.com", "applied", 9 * DAY);
    const day = await activity(db, "?days=1");
    assert.equal(day.status, 200);
    assert.equal(day.body.days, 1);
    assert.equal(day.body.totals.links.applied, 1);
    const week = await activity(db, "?days=7");
    assert.equal(week.body.totals.links.applied, 2);
    const a = week.body.sites.find((s) => s.site === "a.com");
    assert.equal(a.links.applied, 2);
    assert.deepEqual(a.items.map((i) => i.id), [hex(1), hex(2)], "newest first");
    assert.deepEqual({ ...a.items[0], at: undefined }, { kind: "link", id: hex(1), url: `https://a.com/src-${hex(1)}/`, status: "applied",
      at: undefined, auto: true, result: "linked" });
    assert.equal(a.items[1].auto, null, "unknown for changes from before the auto column");
  } finally { db.sql.close(); }
});

test("undone, failed and undo_failed are counted when they happened; prunes are never automatic", async () => {
  const db = database(); try {
    prune(db, hex(1), "b.com", "undone", 2 * DAY, 3 * HOUR);        // applied 2 days ago, undone 3 hours ago
    prune(db, hex(2), "b.com", "undo_failed", 5 * DAY, 2 * HOUR);
    prune(db, hex(3), "b.com", "failed", null, 4 * HOUR);
    const day = (await activity(db, "?days=1")).body;
    assert.deepEqual(day.totals.prunes, { applied: 0, undone: 1, failed: 1, undo_failed: 1 });
    const week = (await activity(db, "?days=7")).body;
    assert.deepEqual(week.totals.prunes, { applied: 2, undone: 1, failed: 1, undo_failed: 1 });
    const b = week.sites.find((s) => s.site === "b.com");
    assert.equal(b.items.length, 3, "one item per row");
    assert.deepEqual(b.items.map((i) => i.status), ["undo_failed", "undone", "failed"]);
    assert.ok(b.items.every((i) => i.auto === false && i.kind === "prune"));
  } finally { db.sql.close(); }
});

test("the site filter keeps only that site", async () => {
  const db = database(); try {
    link(db, hex(1), "a.com", "applied", 2 * HOUR);
    link(db, hex(2), "b.com", "applied", 2 * HOUR);
    const r = (await activity(db, "?days=1&site=b.com")).body;
    assert.deepEqual(r.sites.map((s) => s.site), ["b.com"]);
    assert.equal(r.totals.links.applied, 1);
  } finally { db.sql.close(); }
});

test("missing run summaries give null, not 0", async () => {
  const db = database(); try {
    link(db, hex(1), "a.com", "applied", 2 * HOUR);
    run(db, 3 * HOUR, "ok", null);
    run(db, 2 * HOUR, "failed", null);
    const r = (await activity(db, "?days=1")).body;
    assert.equal(r.totals.submitted, null);
    assert.equal(r.totals.indexed_delta, null);
    assert.deepEqual(r.totals.runs, { ok: 1, failed: 1 });
    assert.equal(r.sites[0].submitted, null);
    assert.equal(r.sites[0].indexed_delta, null);
  } finally { db.sql.close(); }
});

test("submissions add up across runs; the indexed change compares the first and last ok run", async () => {
  const db = database(); try {
    run(db, 20 * HOUR, "ok", { totals: { indexed: 100 }, sites: { "a.com": { indexed: 60 }, "b.com": { indexed: 40 } },
      submitted_by_site: { "a.com": { indexnow: 3, bing: 2 } } });
    run(db, 10 * HOUR, "failed", null);
    run(db, 2 * HOUR, "ok", { totals: { indexed: 107 }, sites: { "a.com": { indexed: 66 }, "b.com": { indexed: 41 } },
      submitted_by_site: { "a.com": { indexnow: 1 }, "b.com": { google_sitemap: 4 } } });
    run(db, 30 * HOUR, "ok", { totals: { indexed: 1 }, sites: { "a.com": { indexed: 1 } }, submitted_by_site: { "a.com": { x: 99 } } });  // outside the day
    const r = (await activity(db, "?days=1")).body;
    assert.equal(r.totals.submitted, 10);
    assert.equal(r.totals.indexed_delta, 7);
    const a = r.sites.find((s) => s.site === "a.com"), b = r.sites.find((s) => s.site === "b.com");
    assert.equal(a.submitted, 6);
    assert.equal(a.indexed_delta, 6);
    assert.equal(b.submitted, 4);
    assert.equal(b.indexed_delta, 1);
    const one = (await activity(db, "?days=1&site=b.com")).body;
    assert.equal(one.totals.submitted, 4);
    assert.equal(one.totals.indexed_delta, 1);
  } finally { db.sql.close(); }
});

test("only 1 or 7 days, and a valid site", async () => {
  const db = database(); try {
    for (const q of ["?days=3", "?days=x", "?days=7&site=Bad Site"]) assert.equal((await activity(db, q)).status, 400, q);
    assert.equal((await activity(db, "")).body.days, 1);
  } finally { db.sql.close(); }
});
