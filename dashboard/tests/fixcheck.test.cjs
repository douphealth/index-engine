"use strict";
// Fixes that close themselves: the checks seeded by migration 0008, evaluate(), and the cron's two-pass rule over the
// engine's gzipped uploads in KV.
const test = require("node:test"), assert = require("node:assert/strict");
const zlib = require("node:zlib");
const { database, iso, MIN, DAY } = require("./d1-shim.cjs");

const lib = () => import("../lib/fixcheck.js");

const MGG = "https://micegoneguide.com/rodent-proofing-for-new-constructions/";
const EGP = "https://efficientgptprompts.com/shop/";
const COLS = ["url", "bucket", "flags", "reason", "action", "value", "google", "bing", "kind", "in_sitemap", "words", "title"];
const table = (site, rows) => ({ site, generated_at: iso(), schema_version: 2, cols: COLS,
  rows: rows.map(([url, inSitemap]) => [url, "INDEXED", "", "", "", 1, "", "", "post", inSitemap, 900, "t"]) });

// KV as the engine fills it: gzipped JSON with {updated_at, gzip} metadata. reads counts the bodies actually read.
function gzipKv(values, at = iso()) {
  const entries = {}, reads = {};
  const set = (key, value, when = at) => { entries[key] = { bytes: zlib.gzipSync(JSON.stringify(value)), metadata: { updated_at: when, gzip: true } }; };
  for (const [k, v] of Object.entries(values)) set(k, v);
  return {
    reads, set,
    async getWithMetadata(key) {
      const e = entries[key];
      if (!e) return { value: null, metadata: null };
      let pulled = false;
      const value = new ReadableStream({
        pull(c) { if (!pulled) { pulled = true; reads[key] = (reads[key] || 0) + 1; c.enqueue(new Uint8Array(e.bytes)); } else c.close(); },
      }, { highWaterMark: 0 });
      return { value, metadata: e.metadata };
    },
  };
}

const fixes = (db) => Object.fromEntries(db.sql.prepare("SELECT id, status, check_passes, verified_at, verified_note FROM fixes").all()
  .map((r) => [r.id, { ...r }]));

test("migration 0008 seeds the checks; the stale-origin purge on gearuptofit stays manual", () => {
  const db = database(); try {
    const checks = Object.fromEntries(db.sql.prepare("SELECT id, check_json FROM fixes").all().map((r) => [r.id, r.check_json && JSON.parse(r.check_json)]));
    assert.deepEqual(checks, {
      "md-3-noindex-in-sitemap": { site: "mysticaldigits.com", expect: { conflicts: 0 } },
      "ff-redirect-tag-author": { site: "frenchyfab.com", expect: { conflicts: 0 } },
      "mgg-rodent-proofing-consolidation": { url: MGG, expect: { in_sitemap: 0 } },
      "egp-shop-noindex": { url: EGP, expect: { in_sitemap: 0 } },
      "gutf-stale-origin-sitemap": null,
    });
    assert.ok(Object.values(fixes(db)).every((f) => f.check_passes === 0 && f.verified_at === null));
  } finally { db.sql.close(); }
});

test("evaluate: a summary with conflicts=0 passes md-3; conflicts left fail it; a missing site is no evidence", async () => {
  const { evaluate } = await lib();
  const check = { site: "mysticaldigits.com", expect: { conflicts: 0 } };
  const pass = evaluate(check, { sites: [{ site: "mysticaldigits.com", conflicts: 0 }] }, null);
  assert.deepEqual(pass, { pass: true, evidence: "mysticaldigits.com has no sitemap conflicts left" });
  const fail = evaluate(check, { sites: [{ site: "mysticaldigits.com", conflicts: 3 }] }, null);
  assert.deepEqual(fail, { pass: false, evidence: "mysticaldigits.com still has 3 sitemap conflicts" });
  assert.equal(evaluate(check, { sites: [{ site: "frenchyfab.com", conflicts: 0 }] }, null).pass, null);
  assert.equal(evaluate(check, null, null).pass, null);
  assert.equal(evaluate({ site: "mysticaldigits.com" }, { sites: [] }, null).pass, null, "no expectation, no verdict");
});

test("evaluate: a table row with in_sitemap=1 fails mgg; in_sitemap=0 or a URL gone from the table passes", async () => {
  const { evaluate } = await lib();
  const check = { url: MGG, expect: { in_sitemap: 0 } };
  assert.deepEqual(evaluate(check, null, table("micegoneguide.com", [[MGG, 1]])), { pass: false, evidence: `${MGG} is still in the sitemap` });
  assert.deepEqual(evaluate(check, null, table("micegoneguide.com", [[MGG, 0]])), { pass: true, evidence: `${MGG} is no longer in the sitemap` });
  assert.deepEqual(evaluate(check, null, table("micegoneguide.com", [["https://micegoneguide.com/other/", 1]])),
    { pass: true, evidence: `${MGG} is no longer among the site's URLs` });
  assert.equal(evaluate(check, null, table("micegoneguide.com", [[MGG.slice(0, -1), 1]])).pass, false, "the same page without its trailing slash");
  assert.equal(evaluate(check, null, null).pass, null, "no table, no verdict");
});

test("the cron needs 2 passes in a row before 'done'; a fail resets the count; it only reads", async () => {
  const { runFixChecks } = await lib();
  const db = database(); try {
    const kv = gzipKv({
      summary: { sites: [{ site: "mysticaldigits.com", conflicts: 0 }, { site: "frenchyfab.com", conflicts: 0 }] },
      "site:micegoneguide.com": table("micegoneguide.com", [[MGG, 0]]),
      "site:efficientgptprompts.com": table("efficientgptprompts.com", [[EGP, 1]]),
    }, iso(2 * MIN));
    const env = { DB: db.DB, DATA: kv };
    const now = Date.now();
    const first = await runFixChecks(env, now, {});
    assert.equal(first.checked, 4);
    assert.deepEqual(first.closed, []);
    let f = fixes(db);
    assert.deepEqual(["md-3-noindex-in-sitemap", "ff-redirect-tag-author", "mgg-rodent-proofing-consolidation", "egp-shop-noindex"]
      .map((id) => [f[id].status, f[id].check_passes]), [["open", 1], ["open", 1], ["open", 1], ["open", 0]]);

    const second = await runFixChecks(env, now + 15 * MIN, first.seen);
    assert.deepEqual(second.closed.map((c) => c.id).sort(), ["ff-redirect-tag-author", "md-3-noindex-in-sitemap", "mgg-rodent-proofing-consolidation"]);
    f = fixes(db);
    assert.equal(f["md-3-noindex-in-sitemap"].status, "done");
    assert.ok(f["md-3-noindex-in-sitemap"].verified_at);
    assert.match(f["md-3-noindex-in-sitemap"].verified_note, /^Verified automatically \d{1,2} [A-Z][a-z]{2} \d{4}: mysticaldigits\.com has no sitemap conflicts left \(engine data of .+ UTC\)\.$/);
    assert.match(f["mgg-rodent-proofing-consolidation"].verified_note, /is no longer in the sitemap/);
    assert.equal(f["egp-shop-noindex"].status, "open");
    assert.equal(f["gutf-stale-origin-sitemap"].status, "open");
    assert.equal(kv.reads["site:efficientgptprompts.com"], 1, "a failing fix whose data did not change is not downloaded again");

    // egp: a pass, then a fail resets it, so one more pass does not close it.
    kv.set("site:efficientgptprompts.com", table("efficientgptprompts.com", [[EGP, 0]]), iso(MIN));
    let r = await runFixChecks(env, now + 30 * MIN, second.seen);
    assert.equal(fixes(db)["egp-shop-noindex"].check_passes, 1);
    kv.set("site:efficientgptprompts.com", table("efficientgptprompts.com", [[EGP, 1]]), iso(30 * 1000));
    r = await runFixChecks(env, now + 45 * MIN, r.seen);
    assert.equal(fixes(db)["egp-shop-noindex"].check_passes, 0);
    kv.set("site:efficientgptprompts.com", table("efficientgptprompts.com", [[EGP, 0]]), iso());
    r = await runFixChecks(env, now + 60 * MIN, r.seen);
    assert.equal(fixes(db)["egp-shop-noindex"].status, "open");
    r = await runFixChecks(env, now + 75 * MIN, r.seen);
    assert.equal(fixes(db)["egp-shop-noindex"].status, "done");
    assert.deepEqual(r.closed.map((c) => c.id), ["egp-shop-noindex"]);
    // Nothing left with a check: nothing is read.
    const before = { ...kv.reads };
    assert.deepEqual(await runFixChecks(env, now + 90 * MIN, r.seen), { seen: {}, closed: [], checked: 0 });
    assert.deepEqual(kv.reads, before);
  } finally { db.sql.close(); }
});

test("week-old data is no evidence, and a fix the owner reopened after it was verified is left alone", async () => {
  const { runFixChecks } = await lib();
  const db = database(); try {
    const kv = gzipKv({ summary: { sites: [{ site: "mysticaldigits.com", conflicts: 0 }, { site: "frenchyfab.com", conflicts: 0 }] } }, iso(8 * DAY));
    const env = { DB: db.DB, DATA: kv };
    const r = await runFixChecks(env, Date.now(), {});
    assert.equal(r.checked, 0);
    assert.equal(fixes(db)["md-3-noindex-in-sitemap"].check_passes, 0);
    db.sql.prepare("UPDATE fixes SET verified_at = ?, check_passes = 2 WHERE id = 'md-3-noindex-in-sitemap'").run(iso(DAY));
    kv.set("summary", { sites: [{ site: "mysticaldigits.com", conflicts: 0 }, { site: "frenchyfab.com", conflicts: 0 }] }, iso());
    await runFixChecks(env, Date.now(), r.seen);
    await runFixChecks(env, Date.now() + 15 * MIN, {});
    const f = fixes(db);
    assert.equal(f["md-3-noindex-in-sitemap"].status, "open", "reopened by the owner: stays open");
    assert.equal(f["ff-redirect-tag-author"].status, "done");
  } finally { db.sql.close(); }
});

test("Reopen on a fix the watchdog verified (through /api/fix) keeps it open after more uploads and cron runs", async () => {
  // BE-2: /api/fix cleared verified_at on reopen, so the next upload plus two cron runs closed it again, every time.
  const { runFixChecks } = await lib();
  const { onRequestPost } = await import("../functions/api/fix.js");
  const { call } = require("./d1-shim.cjs");
  const db = database(); try {
    const sites = { sites: [{ site: "mysticaldigits.com", conflicts: 0 }, { site: "frenchyfab.com", conflicts: 0 }] };
    const kv = gzipKv({ summary: sites });
    const env = { DB: db.DB, DATA: kv };
    let seen = (await runFixChecks(env, Date.now(), {})).seen;
    kv.set("summary", sites, iso());
    await runFixChecks(env, Date.now() + 15 * 60 * 1000, seen);
    assert.equal(fixes(db)["md-3-noindex-in-sitemap"].status, "done", "verified automatically");
    const post = (body) => call(onRequestPost, db, new Request("https://example.test/api/fix", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }));
    await post({ id: "md-3-noindex-in-sitemap", status: "open" });
    assert.equal(fixes(db)["md-3-noindex-in-sitemap"].status, "open");
    seen = {};
    for (let i = 0; i < 3; i++) {
      kv.set("summary", sites, new Date(Date.now() + i * 60000).toISOString());
      seen = (await runFixChecks(env, Date.now() + (i + 2) * 15 * 60 * 1000, seen)).seen;
    }
    assert.equal(fixes(db)["md-3-noindex-in-sitemap"].status, "open", "the owner's reopen stands");
  } finally { db.sql.close(); }
});
