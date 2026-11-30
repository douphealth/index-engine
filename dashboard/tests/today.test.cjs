"use strict";
// Today: the inbox cards, the verdict, "What the engine did" and the prune sheet's plan. The 30 Nov fixture below is a
// trimmed copy of that day's real summary and state; tests/guide.test.cjs uses it too (it requires this file, which then
// registers no tests of its own).
const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs"), vm = require("node:vm"), path = require("node:path");
require("../public/guide.js");
const G = globalThis.IndexGuide;

const NOW30 = Date.parse("2026-11-30T15:00:00Z");
const MIN = 60000;
const iso = (ms) => new Date(ms).toISOString();
const PRUNES = { "efficientgptprompts.com": 282, "mysticaldigits.com": 198, "affiliatemarketingforsuccess.com": 69, "gearuptogrow.com": 30,
  "frenchyfab.com": 8, "micegoneguide.com": 3 };
const prunes = () => Object.entries(PRUNES).flatMap(([site, n]) => Array.from({ length: n }, (_, i) => ({
  id: `${site}-${i}`, site, url: `https://${site}/p${i}/`, action: "noindex", status: "proposed",
  evidence: { bucket: "UNKNOWN_TO_GOOGLE", google_impr_90d: i % 10, bing_impr: 3, words: 900, age_days: 130 + i, inbound_links: 0 } })));
const site = (name, urls, counts, extra = {}) => ({ site: name, urls, counts, conflicts: 0, gsc_property: `sc-domain:${name}`, bing_site: `https://${name}/`, ...extra });
const traffic = (g, b) => ({ google: g, bing: b });
const t = (verdict, pct, prev, now, confidence = "high") => ({ clicks: { verdict, pct, confidence }, clicks_prev: prev, clicks_now: now });

function nov30() {
  const summary = {
    generated_at: "2026-11-30T14:50:00+00:00", full_run_at: "2026-11-30T08:58:00+00:00",
    sites: [
      site("gearuptofit.com", 1414, { INDEXED: 1, CRAWLED_NOT_INDEXED: 300, DISCOVERED_NOT_INDEXED: 100, UNKNOWN_TO_GOOGLE: 135, NOINDEX: 832, REDIRECTS: 34, NOT_INSPECTED: 12 },
        { recovery: { state: "collapsed", engine: "google", headline: "Google now shows the site once a day against its usual 86.", totals: { fix: 5, noindex: 300, merge: 10 } },
          traffic: traffic(t("too_little_data", -9, 600, 550), t("stable", -15, 34, 29)) }),
      site("affiliatemarketingforsuccess.com", 343, { INDEXED: 1, CRAWLED_NOT_INDEXED: 16, DISCOVERED_NOT_INDEXED: 1, UNKNOWN_TO_GOOGLE: 103, GOOGLE_STALE: 5, NOINDEX: 200, REDIRECTS: 17 },
        { recovery: { state: "collapsed", engine: "bing", headline: "Bing now shows the site 68 times a day against its usual 557.", totals: { fix: 2, noindex: 69, merge: 1 } },
          traffic: traffic(t("too_little_data", 0, 25, 21), t("too_little_data", -40, 21, 4)) }),
      site("outdoormisting.com", 21, { INDEXED: 8, CRAWLED_NOT_INDEXED: 3, DISCOVERED_NOT_INDEXED: 2, UNKNOWN_TO_GOOGLE: 8 },
        { recovery: { state: "severe_drop", engine: "bing", headline: "Bing shows the site far less than usual.", totals: {} } }),
      site("plantastichaven.com", 173, { INDEXED: 154, CRAWLED_NOT_INDEXED: 9, DISCOVERED_NOT_INDEXED: 1, GOOGLE_STALE: 8, NOINDEX: 1 },
        { recovery: { state: "declining", engine: "google" }, traffic: traffic(t("declining", -51, 332, 163), t("too_little_data", 10, 22, 16)) }),
      site("micegoneguide.com", 50, { INDEXED: 32, CRAWLED_NOT_INDEXED: 10, UNKNOWN_TO_GOOGLE: 4, NOINDEX: 4 },
        { traffic: traffic(t("too_little_data", 0, 1, 1), t("declining", -29, 353, 250, "medium")) }),
      site("openclaw-skillshub.com", 99, { INDEXED: 86, CRAWLED_NOT_INDEXED: 5, DISCOVERED_NOT_INDEXED: 3, UNKNOWN_TO_GOOGLE: 5 },
        { ai_access: { search_blocked: ["PerplexityBot"] } }),
      site("tenderatlas.shop", 5033, { INDEXED: 925, CRAWLED_NOT_INDEXED: 3, DISCOVERED_NOT_INDEXED: 239, UNKNOWN_TO_GOOGLE: 2239, GOOGLE_STALE: 251, BROKEN: 1229, SERVER_ERROR: 67, NOT_INSPECTED: 80 },
        { conflicts: 1326 }),
      site("efficientgptprompts.com", 523, { INDEXED: 88, CRAWLED_NOT_INDEXED: 124, DISCOVERED_NOT_INDEXED: 55, UNKNOWN_TO_GOOGLE: 92, GOOGLE_STALE: 134, NOINDEX: 4, BROKEN: 1, NOT_INSPECTED: 25 }),
      site("mysticaldigits.com", 588, { INDEXED: 52, CRAWLED_NOT_INDEXED: 231, DISCOVERED_NOT_INDEXED: 59, UNKNOWN_TO_GOOGLE: 130, NOINDEX: 114, NOT_INSPECTED: 2 },
        { recovery: { state: "declining", engine: "bing" } }),
      site("gearuptogrow.com", 120, { INDEXED: 38, CRAWLED_NOT_INDEXED: 17, DISCOVERED_NOT_INDEXED: 18, UNKNOWN_TO_GOOGLE: 35, NOINDEX: 11, NOT_INSPECTED: 1 }),
      site("frenchyfab.com", 171, { INDEXED: 33, CRAWLED_NOT_INDEXED: 34, DISCOVERED_NOT_INDEXED: 32, UNKNOWN_TO_GOOGLE: 63, NOINDEX: 4, GOOGLE_STALE: 5 }),
      site("signalroom.store", 142, { INDEXED: 86, DISCOVERED_NOT_INDEXED: 7, UNKNOWN_TO_GOOGLE: 49 }),
      site("newsite.shop", 6, { NOT_INSPECTED: 6 }),
    ],
    requests: [
      { site: "gearuptofit.com", url: "https://gearuptofit.com/a/", title: "A", bucket: "UNKNOWN_TO_GOOGLE", odds: 0.1 },
      { site: "frenchyfab.com", url: "https://frenchyfab.com/b/", title: "B", bucket: "UNKNOWN_TO_GOOGLE", odds: 0.2 },
      { site: "signalroom.store", url: "https://signalroom.store/c/", title: "C", bucket: "GOOGLE_STALE", odds: "" },
    ],
  };
  const sections = (...heads) => heads.map((heading) => ({ heading, kind: "boilerplate", words: 120, excerpt: "…" }));
  const state = {
    settings: {
      engine_last_seen: { value: { at: iso(NOW30 - 4 * MIN), version: "8ec026b" }, updated_at: iso(NOW30 - 4 * MIN) },
      daily_run_time: { value: "10:30" }, submit_paused: { value: false, updated_at: "2026-11-20T10:00:00Z" },
    },
    runs: [
      { id: 9, trigger: "fresh", status: "ok", started_at: iso(NOW30 - 10 * MIN), finished_at: iso(NOW30 - 9 * MIN) },
      { id: 8, trigger: "schedule", status: "ok", started_at: "2026-11-30T08:30:00Z", finished_at: "2026-11-30T08:58:00Z" },
    ],
    commands: [],
    url_state: [],
    alerts: [
      { id: 1, site: "mysticaldigits.com", kind: "became_blocked", severity: "high", acked: 0, at: "2026-11-30T12:35:42Z", message: "Was indexable, now noindex (meta). It earns clicks or is indexed." },
      { id: 2, site: "plantastichaven.com", kind: "traffic_drop_google", severity: "high", acked: 0, at: "2026-11-30T12:48:54Z", message: "Google clicks fell 51% (332 to 163)." },
      { id: 3, site: "openclaw-skillshub.com", kind: "ai_search_blocked", severity: "high", acked: 0, at: "2026-11-09T08:33:30Z", message: "PerplexityBot blocked." },
      { id: 4, site: "mysticaldigits.com", kind: "googlebot_errors", severity: "high", acked: 0, at: "2026-11-29T10:32:28Z", message: "Googlebot got a server error on 5 of 27 fetches." },
      { id: 5, site: "tenderatlas.shop", kind: "content_shrank", severity: "warn", acked: 0, at: "2026-11-29T10:22:36Z", message: "Main content dropped from 1860 to 386 words." },
      { id: 6, site: "gearuptofit.com", kind: "bing_index_bloat", severity: "warn", acked: 0, at: "2026-11-28T08:29:53Z", message: "Bing holds 70 times as many pages." },
      { id: 7, site: "mysticaldigits.com", kind: "newly_indexed", severity: "good", acked: 0, at: "2026-11-30T15:00:00Z", message: "Google indexed this page." },
    ],
    links: [
      ...[1, 2, 3].map((i) => ({ id: `g${i}`, site: "gearuptofit.com", status: "proposed", target: `https://gearuptofit.com/t${i}/` })),
      { id: "f1", site: "frenchyfab.com", status: "proposed", target: "https://frenchyfab.com/t/" },
      { id: "f2", site: "frenchyfab.com", status: "applied", applied_at: iso(NOW30 - 2 * 60 * MIN), target: "https://frenchyfab.com/u/" },
    ],
    cleanups: [
      { id: "m1", site: "mysticaldigits.com", status: "proposed", words: 300, sections: sections("A grounded way to view it", "Responsible method") },
      { id: "m2", site: "mysticaldigits.com", status: "proposed", words: 200, sections: sections("Use-case notes #1") },
      { id: "e1", site: "efficientgptprompts.com", status: "proposed", words: 500, sections: sections("Prompt template #3") },
      { id: "g1", site: "gearuptofit.com", status: "proposed", words: 1127, sections: sections("Use-case notes for 5K training plan #1") },
      { id: "g2", site: "gearuptofit.com", status: "proposed", words: 800, sections: sections("Use-case notes #2") },
    ],
    prunes: prunes(),
    fixes: ["md-3-noindex-in-sitemap", "ff-redirect-tag-author", "egp-shop-noindex", "gutf-stale-origin-sitemap", "mgg-rodent-proofing-consolidation"]
      .map((id, i) => ({ id, site: "mysticaldigits.com", title: `Fix ${i + 1}`, detail: "Do the thing.", status: "open" })),
  };
  return { summary, state };
}
const fixtures = { nov30, NOW30, MIN };
module.exports = { fixtures };

// Loaded by tests/guide.test.cjs for the fixture only: register the tests when this file is the one being run.
if (require.main === module) {
  const src = fs.readFileSync(path.join(__dirname, "../public/today.js"), "utf8");
  vm.runInThisContext(`${src}\n;globalThis.TodayModel = TodayModel; globalThis.viewToday = viewToday;`);
  const M = globalThis.TodayModel;
  const healthy = () => ({ settings: { engine_last_seen: { value: { at: iso(NOW30 - 3 * MIN), version: "x" } } },
    runs: [{ trigger: "schedule", status: "ok", started_at: "2026-11-30T08:30:00Z", finished_at: "2026-11-30T08:50:00Z" }] });

  test("today.js loads without a page and defines the router's entry point", () => {
    assert.equal(typeof globalThis.viewToday, "function");
    assert.equal(globalThis.viewToday.constructor.name, "AsyncFunction");
    assert.equal(M.BULK_LIMIT, 50);
  });

  test("the inbox on the 30 Nov data: problems first, then approvals, with short titles and one action each", () => {
    const { summary, state } = nov30();
    const cards = G.needsYou(summary, state, null, NOW30);
    assert.deepEqual(cards.slice(0, 4).map((c) => c.title), [
      "Search has nearly stopped showing 3 sites",
      "A page became blocked on mysticaldigits.com",
      "Google clicks fell 51% on plantastichaven.com",
      "Noindex 282 pages on efficientgptprompts.com"]);
    assert.ok(cards.slice(0, 3).every((c) => c.severity === "bad"));
    const collapse = cards[0];
    assert.equal(collapse.why.split(". ")[0], "gearuptofit.com (Google), affiliatemarketingforsuccess.com (Bing), outdoormisting.com (Bing, sharp cut)");
    assert.deepEqual([collapse.cta, collapse.sites.length], [{ label: "Open Recovery", href: "#/recovery" }, 3]);
    const kinds = cards.map((c) => c.kind);
    assert.deepEqual(kinds.slice(3, 9), Array(6).fill("prune"));
    assert.ok(kinds.indexOf("cleanup") > kinds.lastIndexOf("prune"), "prunes, then cleanups, then gearuptofit's own card, then links");
    assert.ok(kinds.indexOf("strict") > kinds.lastIndexOf("cleanup"));
    assert.ok(kinds.indexOf("requests") > kinds.indexOf("strict"));
    assert.ok(kinds.indexOf("fixes") > kinds.indexOf("requests"));
    const prune = cards.find((c) => c.key === "prune:efficientgptprompts.com");
    assert.equal(prune.title, "Noindex 282 pages on efficientgptprompts.com");
    assert.match(prune.why, /^0 clicks in 90 days, under 20 impressions, 120\+ days old, no inbound links\. Applied 25 a day, about 12 days\. Undo any time\.$/);
    assert.deepEqual(prune.cta, { label: "Approve all", action: "approve_prunes" });
    assert.deepEqual(prune.secondary, { label: "Review", href: "#/prune?site=efficientgptprompts.com" });
    assert.equal(cards.find((c) => c.kind === "strict").title, "gearuptofit.com needs your click: 3 links, 2 cleanups");
    const owner = cards.find((c) => c.key === "cleanup:mysticaldigits.com");
    assert.equal(owner.title, "Approve 2 cleanups on mysticaldigits.com");
    assert.match(owner.why, /words of numbered template sections/);
    const req = cards.find((c) => c.kind === "requests");
    assert.deepEqual([req.optional, req.count, req.items.map((r) => r.site)], [true, 2, ["frenchyfab.com", "signalroom.store"]],
      "a site Google demoted as a whole gets no request");
    assert.equal(cards.find((c) => c.kind === "fixes").title, "5 fixes on your sites wait for you");
    assert.ok(cards.some((c) => c.key === "alert:tenderatlas.shop:content_shrank" && c.severity === "warn"));
    assert.ok(!cards.some((c) => /PerplexityBot|Bing holds|googlebot/i.test(c.title)), "summary-covered alerts make no card");
    for (const c of cards) {
      assert.ok(c.title.length <= 60, `title at most 60 chars: ${c.title}`);
      assert.ok(c.cta && c.cta.label && (c.cta.href || c.cta.action), `${c.key} has one primary action`);
      assert.equal(typeof c.why, "string");
    }
    assert.equal(new Set(cards.map((c) => c.key)).size, cards.length, "keys are unique");
  });

  test("one collapsed site keeps its own card with its own Recovery link", () => {
    const { summary, state } = nov30();
    summary.sites = summary.sites.filter((s) => !["affiliatemarketingforsuccess.com", "outdoormisting.com"].includes(s.site));
    const first = G.needsYou(summary, state, null, NOW30)[0];
    assert.deepEqual([first.title, first.cta.href, first.secondary.href], ["Google has almost stopped showing gearuptofit.com",
      "#/recovery?site=gearuptofit.com", "#/prune?site=gearuptofit.com"]);
  });

  test("with Autonomous mode on, only owner-only cleanups and the strict site wait", () => {
    const { summary, state } = nov30();
    state.settings.autonomous = { value: true };
    const cards = G.needsYou(summary, state, null, NOW30);
    const owner = cards.find((c) => c.key === "cleanup:mysticaldigits.com");
    assert.equal(owner.title, "Review 1 owner-only cleanup on mysticaldigits.com");
    assert.equal(owner.why, "They cut sections only you may remove: “A grounded way to view it”, “Responsible method”.");
    assert.ok(!cards.some((c) => c.key === "cleanup:efficientgptprompts.com"));
    assert.ok(cards.some((c) => c.kind === "strict"), "gearuptofit still needs the owner's click");
    state.settings.autonomous_strict_sites = { value: true };
    assert.ok(!G.needsYou(summary, state, null, NOW30).some((c) => c.kind === "strict"));
    // an explicit owner_only flag from the engine wins over the headings
    state.cleanups[1].owner_only = 1;
    assert.equal(G.needsYou(summary, state, null, NOW30).find((c) => c.key === "cleanup:mysticaldigits.com").count, 2);
  });

  test("590 prunes, a warning and 5 open fixes each get a card; a quiet portfolio gets none", () => {
    const sites = Object.keys(PRUNES).map((s) => site(s, 100, { INDEXED: 90, CRAWLED_NOT_INDEXED: 10 }));
    const state = { ...healthy(), prunes: prunes(), alerts: [{ id: 1, site: "frenchyfab.com", kind: "content_shrank", severity: "warn", acked: 0, at: "2026-11-30T10:00:00Z", message: "Shrank." }],
      fixes: Array.from({ length: 5 }, (_, i) => ({ id: `f${i}`, site: "frenchyfab.com", title: `Fix ${i}`, status: "open" })) };
    const cards = G.needsYou({ sites }, state, null, NOW30);
    assert.equal(cards.filter((c) => c.kind === "prune").reduce((n, c) => n + c.count, 0), 590);
    assert.equal(cards.filter((c) => c.kind === "alert").length, 1);
    assert.equal(cards.find((c) => c.kind === "fixes").count, 5);
    assert.equal(G.badges({ sites }, state, NOW30, cards).approvals, 590);
    assert.deepEqual(G.needsYou({ sites }, healthy(), null, NOW30), []);
    assert.deepEqual(G.verdict({ sites }, healthy(), NOW30).text, "All good. Nothing needs you.");
  });

  test("undo that failed, setup gaps, paused changes and fixes that look resolved", () => {
    const sites = [site("a.com", 10, { INDEXED: 10 }, { setup: [{ kind: "wp_login", status: "failed", detail: "401" }, { kind: "cache_purge", status: "missing", fix: "Add Zone > Cache Purge" }, { kind: "gsc_access", status: "ok" }] }),
      site("b.com", 10, { INDEXED: 10 }, { gsc_property: null })];
    const state = { ...healthy(), links: [{ id: "l1", site: "a.com", status: "undo_failed" }], prunes: [{ id: "p1", site: "a.com", status: "undo_failed" }],
      settings: { ...healthy().settings, submit_paused: { value: true } },
      fixes: [{ id: "x", site: "a.com", title: "Noindex in sitemap", status: "open", check_passes: 1 }, { id: "y", site: "a.com", title: "Done", status: "done", verified_note: "ok" }] };
    const activity = { sites: [{ site: "a.com", items: [{ kind: "cleanup", id: "c9", status: "undo_failed" }, { kind: "link", id: "l1", status: "undo_failed" }] }] };
    const cards = G.needsYou({ sites }, state, activity, NOW30);
    const byKind = (k) => cards.find((c) => c.kind === k);
    assert.deepEqual([byKind("engine").title, byKind("engine").cta], ["Everything is paused", { label: "Resume", action: "resume" }]);
    assert.equal(byKind("engine").severity, "warn");
    const undo = byKind("undo_failed");
    assert.equal(undo.title, "Undo failed on 3 changes: still live");
    assert.deepEqual(undo.groups, { link: ["l1"], cleanup: ["c9"], prune: ["p1"] });
    assert.equal(undo.cta.action, "retry_undo");
    const setup = byKind("setup");
    assert.equal(setup.title, "Setup: 3 one-time steps");
    assert.match(setup.why, /WordPress login failed on a\.com · Cache purge missing on a\.com · Add b\.com to Search Console/);
    const resolved = byKind("resolved");
    assert.deepEqual([resolved.title, resolved.optional, resolved.cta.action, resolved.id], ["Looks resolved: Noindex in sitemap", true, "confirm_fix", "x"]);
    assert.ok(!cards.some((c) => c.kind === "fixes"), "a fix whose check passes is offered for confirmation, not as open work");
    assert.equal(G.badges({ sites }, state, NOW30, cards).approvals, 2);
  });

  test("What the engine did: rebuilt from the queues and runs when /api/activity is not there", () => {
    const now = NOW30;
    const st = {
      links: [{ id: 1, site: "a.com", status: "applied", applied_at: iso(now - 2 * 60 * MIN) }, { id: 2, site: "a.com", status: "applied", applied_at: iso(now - 3 * 1440 * MIN) },
        { id: 3, site: "b.com", status: "applied", applied_at: iso(now - 9 * 1440 * MIN) }, { id: 4, site: "b.com", status: "undone", applied_at: iso(now - 5 * 60 * MIN), updated_at: iso(now - 60 * MIN) }],
      cleanups: [{ id: 5, site: "a.com", status: "failed", updated_at: iso(now - 30 * MIN) }],
      prunes: [{ id: 6, site: "a.com", status: "applied", applied_at: iso(now - 4 * 60 * MIN) }],
      runs: [{ trigger: "fresh", status: "ok", started_at: iso(now - 10 * MIN), summary: { totals: { submitted: 3, indexed: 110 } } },
        { trigger: "schedule", status: "ok", started_at: iso(now - 6 * 60 * MIN), summary: { totals: { submitted: 40, indexed: 104 } } },
        { trigger: "schedule", status: "failed", started_at: iso(now - 30 * 60 * MIN) },
        { trigger: "schedule", status: "ok", started_at: iso(now - 50 * 60 * MIN), summary: { totals: { submitted: 12, indexed: 90 } } }],
    };
    const day = M.activityFromState(st, 1, now), week = M.activityFromState(st, 7, now);
    assert.deepEqual([day.totals.links.applied, week.totals.links.applied], [2, 3], "applied at -2 h, -5 h (undone later) in a day; -3 d too in a week; -9 d in neither");
    assert.deepEqual([day.totals.links.undone, day.totals.cleanups.failed, day.totals.prunes.applied], [1, 1, 1]);
    assert.deepEqual([day.totals.submitted, day.totals.indexed_delta, day.totals.runs], [43, 6, { ok: 1, failed: 0 }]);
    assert.deepEqual([week.totals.submitted, week.totals.indexed_delta, week.totals.runs], [55, 20, { ok: 2, failed: 1 }]);
    assert.equal(day.sites.find((s) => s.site === "a.com").items.length, 3);
    assert.equal(day.source, "state");
    const tiles = M.tiles(day, { pending_retries: { google_inspections: 12 } });
    assert.deepEqual(tiles.map((x) => [x.label, x.value]), [["Submitted", "43"], ["Inspected by Google", "–"], ["Links added", "2"],
      ["Cleanups applied", "0"], ["Indexed, net change", "+6"], ["Runs ok", "1"]]);
    assert.equal(tiles[1].sub, "12 waiting for retry");
    assert.equal(tiles[3].sub, "and 1 page pruned");
    assert.ok(tiles.every((x) => x.href.startsWith("#/")), "each number opens its detail");
    const none = M.tiles({ totals: { indexed_delta: -3, runs: { ok: 0, failed: 2 } } }, null);
    assert.deepEqual([none[0].value, none[4].value, none[4].tone, none[5].sub], ["–", "−3", "bad", "2 failed"]);
  });

  test("approving a site's prunes is two taps: the card opens the sheet on that site, which approves in chunks of 200", () => {
    const { summary, state } = nov30();
    const card = G.needsYou(summary, state, null, NOW30).find((c) => c.key === "prune:efficientgptprompts.com");
    assert.deepEqual([card.cta.action, card.site], ["approve_prunes", "efficientgptprompts.com"]);
    const rows = M.pruneSites(state.prunes, summary.sites.map((s) => s.site), 25);
    assert.deepEqual(rows.map((r) => [r.site, r.count]), Object.entries(PRUNES));
    const mine = rows.find((r) => r.site === card.site);
    assert.equal(mine.ids.length, 282);
    assert.match(mine.evidence, /about 12 days/);
    assert.ok(rows.reduce((n, r) => n + r.count, 0) > M.BULK_LIMIT, "so the sheet asks for one site at a time");
    assert.deepEqual(M.chunks(mine.ids, 200).map((c) => c.length), [200, 82]);
    assert.deepEqual(M.pruneSites(state.prunes, ["frenchyfab.com"], 0).map((r) => r.evidence), [
      "0 clicks in 90 days, under 20 impressions, 120+ days old, no inbound links. Prunes are paused in Settings (0 a day). Undo any time."]);
  });

  test("prune evidence states only what the rows show", () => {
    const rows = [{ action: "noindex", evidence: { google_impr_90d: 30, bing_impr: 0, age_days: 90, inbound_links: 0 } },
      { action: "redirect", evidence: { google_impr_90d: 1, bing_impr: 1, age_days: 400, inbound_links: 3 } }];
    assert.equal(G.pruneEvidence(rows, 10), "0 clicks in 90 days, at most 30 impressions, at least 90 days old, no inbound links. " +
      "1 page other sites link to gets a 301 instead. Applied 10 a day, about 1 day. Undo any time.");
    const sites = [site("x.com", 10, { INDEXED: 10 })];
    const card = G.needsYou({ sites }, { ...healthy(), prunes: rows.map((r, i) => ({ ...r, id: i, site: "x.com", status: "proposed" })) }, null, NOW30)[0];
    assert.equal(card.title, "Prune 2 pages on x.com");
  });

  test("the sparkline path fits 64x20 and marks a fall", () => {
    assert.equal(M.sparkPath([5]), null);
    const p = M.sparkPath([634, 579]);
    assert.equal(p.line, "M0.0,2.0L64.0,3.4");
    assert.equal(p.area, "M0.0,2.0L64.0,3.4L64,20L0,20Z");
    assert.equal(p.down, false);
    assert.equal(M.sparkPath([100, 10]).down, true);
    assert.equal(M.sparkPath([0, 0, 0]).line, "M0.0,18.0L32.0,18.0L64.0,18.0");
  });

  test("every card kind has an icon", () => {
    const { summary, state } = nov30();
    for (const c of G.needsYou(summary, state, null, NOW30)) assert.ok(M.ICONS[c.kind], c.kind);
    for (const k of ["engine", "undo_failed", "setup", "resolved", "check"]) assert.ok(M.ICONS[k], k);
  });
}
