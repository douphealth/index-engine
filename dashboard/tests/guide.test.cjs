"use strict";
const test = require("node:test");
const assert = require("node:assert/strict");
// The browser script assigns IndexGuide on globalThis. This package uses
// `"type": "module"`, so requiring the .js file yields no CommonJS exports.
require("../public/guide.js");
const G = globalThis.IndexGuide;
const { derive } = G;
const { nov30: nov30Raw, MIN, NOW30 } = require("./today.test.cjs").fixtures;
// The 30 Nov data, with the crawler check time its summary had (a check without one counts as stale, D5).
const nov30 = () => {
  const f = nov30Raw();
  for (const s of f.summary.sites) if (s.ai_access && !s.ai_access.checked_at) s.ai_access.checked_at = "2026-11-30T08:35:00Z";
  return f;
};

const NOW = Date.parse("2026-10-27T12:00:00Z");
const ago = (min, now = NOW) => new Date(now - min * 60000).toISOString();
const sample = () => ({
  summary: {
    generated_at: "2026-10-27T11:50:00Z",
    sites: [
      { site: "one.example", urls: 100,
        counts: { INDEXED: 35, CRAWLED_NOT_INDEXED: 24, DISCOVERED_NOT_INDEXED: 10, UNKNOWN_TO_GOOGLE: 4, NOINDEX: 7, BROKEN: 2, NOT_INSPECTED: 18 },
        conflicts: 4, gsc_property: "sc-domain:one.example", bing_site: "https://one.example" },
      { site: "two.example", urls: 12, counts: { INDEXED: 2, BROKEN: 3, NOT_CHECKED: 7 }, conflicts: 1, gsc_property: null },
    ],
    requests: [{ url: "https://one.example/a", site: "one.example" },
      { url: "https://one.example/b", site: "one.example" },
      { url: "https://two.example/c", site: "two.example" }],
    actions: [{ site: "one.example", action: "add_links" }, { site: "two.example", action: "request" }],
    impact: { gained: 3, lost: 1 },
  },
  state: {
    settings: { engine_last_seen: { value: { at: "2026-10-27T11:55:00Z" } },
      submit_paused: { value: false }, sites_disabled: { value: [] } },
    runs: [{ status: "ok", trigger: "schedule", started_at: "2026-10-27T10:30:00Z", finished_at: "2026-10-27T11:50:00Z" }],
    links: [{ site: "one.example", status: "proposed" }, { site: "two.example", status: "approved" }],
    alerts: [{ site: "one.example", severity: "high", acked: 0 }],
    commands: [],
    url_state: [{ url: "https://one.example/a", ignored: 1 },
      { url: "https://one.example/b", requested_at: "2026-10-26T12:00:00Z" }],
  },
});

/* ---------------------------------------------------------------- portfolio summary (derive) */
test("shows real counts and counts only broken pages as problems", () => {
  const { summary, state } = sample();
  const d = derive(summary, state, { now: NOW });
  assert.equal(d.totalSites, 2);
  assert.equal(d.urls, 112);
  assert.equal(d.indexed, 37);
  assert.equal(d.problems, 5); // 2 + 3 broken; the 7 noindexed pages are kept out on purpose
  assert.equal(d.excluded, 7);
  assert.equal(d.toImprove, 38);
  assert.equal(d.requests, 1); // ignored and recently marked are excluded
  assert.equal(d.proposed, 1);
  assert.equal(d.steps.length, 5);
  assert.equal(d.steps[1].href, "#/site/two.example?bucket=BROKEN"); // the site with the most broken pages
});

test("disable a site removes its work and URLs but preserves total portfolio count", () => {
  const { summary, state } = sample();
  state.settings.sites_disabled.value = ["one.example"];
  const d = derive(summary, state, { now: NOW });
  assert.equal(d.totalSites, 2);
  assert.equal(d.activeSites, 1);
  assert.equal(d.urls, 12);
  assert.equal(d.proposed, 0);
  assert.equal(d.requests, 1);
  assert.equal(d.highAlerts, 0);
  assert.equal(d.sites[0].enabled, false);
});

test("focus filter narrows work to one enabled website", () => {
  const { summary, state } = sample();
  const d = derive(summary, state, { now: NOW, focus: "one.example" });
  assert.equal(d.totalSites, 1);
  assert.equal(d.urls, 100);
  assert.equal(d.requests, 0);
  assert.equal(d.proposed, 1);
  assert.equal(d.actions, 1);
});

test("reports offline and stale data honestly", () => {
  const { summary, state } = sample();
  state.settings.engine_last_seen.value.at = "2026-10-25T00:00:00Z";
  summary.generated_at = "2026-10-24T11:00:00Z";
  const d = derive(summary, state, { now: NOW });
  assert.equal(d.connected, false);
  assert.equal(d.fresh, false);
  assert.equal(d.steps[0].status, "attention");
  assert.match(d.steps[0].detail, /PC/);
});

test("keeps indexing submissions separate from observed outcomes", () => {
  const { summary, state } = sample();
  const d = derive(summary, state, { now: NOW });
  assert.equal(d.impact.gained, 3);
  assert.match(d.steps[4].detail, /not proof/);
  assert.equal(d.steps[4].href, "#/results");
});

test("does not crash while a first run is pending or data are empty", () => {
  const d = derive(null, null, { now: NOW });
  assert.equal(d.urls, 0);
  assert.equal(d.activeSites, 0);
  assert.equal(d.steps[0].status, "attention");
  assert.equal(d.steps[4].status, "attention");
  assert.deepEqual(G.priorities(null, null, NOW).map((p) => p.key), ["engine:silent"]);
  assert.equal(G.siteHealth(null, null, NOW).length, 0);
  assert.equal(G.verdict(null, null, NOW).level, "bad");
});

test("a heartbeat counts as connected for 30 minutes", () => {
  const { summary, state } = sample();
  assert.equal(derive(summary, state, { now: NOW }).connected, true);
  state.settings.engine_last_seen.value.at = "2026-10-27T11:34:00Z";      // 26 min
  assert.equal(derive(summary, state, { now: NOW }).connected, true);
  state.settings.engine_last_seen.value.at = "2026-10-27T11:29:00Z";      // 31 min
  assert.equal(derive(summary, state, { now: NOW }).connected, false);
});

test("Google indexed share is withheld for a small sample", () => {
  const { summary, state } = sample();
  const d = derive(summary, state, { now: NOW });
  assert.equal(d.sites[0].share, 35 / 73);
  assert.equal(d.sites[1].share, null);
});

const withTraffic = (verdicts) => {
  const { summary, state } = sample();
  summary.sites[0].traffic = {
    bing: { clicks: { verdict: verdicts.bing, pct: -33, confidence: "high" }, clicks_prev: 1037, clicks_now: 695, end: "2026-10-25" },
    google: { clicks: { verdict: verdicts.google, pct: 5, confidence: null }, clicks_prev: 40, clicks_now: 42, end: "2026-10-25" },
  };
  return { summary, state };
};

test("a clear traffic drop becomes the step that points at Revival", () => {
  const { summary, state } = withTraffic({ bing: "declining", google: "stable" });
  const d = derive(summary, state, { now: NOW });
  assert.equal(d.drops.length, 1);
  assert.deepEqual([d.drops[0].site, d.drops[0].src, d.drops[0].prev, d.drops[0].now], ["one.example", "bing", 1037, 695]);
  const step = d.steps[2];
  assert.equal(step.title, "Recover lost search traffic");
  assert.equal(step.status, "attention");
  assert.equal(step.href, "#/revival?site=one.example");
  assert.match(step.detail, /Bing clicks fell 33% \(1,037 to 695\)/);
});

test("traffic that is only noisy or small is never called a drop", () => {
  const { summary, state } = withTraffic({ bing: "stable", google: "too_little_data" });
  const d = derive(summary, state, { now: NOW });
  assert.equal(d.drops.length, 0);
  assert.equal(d.steps[2].status, "clear");
  assert.equal(d.steps[2].metric, "No clear traffic drop");
});

test("without any traffic history the step says so instead of reporting good news", () => {
  const { summary, state } = sample();
  const d = derive(summary, state, { now: NOW });
  assert.equal(d.hasTraffic, false);
  assert.equal(d.steps[2].metric, "No traffic history yet");
  assert.equal(d.steps[2].status, "ready");
});

test("a paused site's traffic drop is not raised", () => {
  const { summary, state } = withTraffic({ bing: "declining", google: "stable" });
  state.settings.sites_disabled = { value: ["one.example"] };
  assert.equal(derive(summary, state, { now: NOW }).drops.length, 0);
});

test("a site a search engine has nearly stopped showing outranks a 28-day verdict of stable", () => {
  const { summary, state } = withTraffic({ bing: "stable", google: "stable" });
  summary.sites[0].recovery = { state: "collapsed", engine: "google", totals: { fix: 2, noindex: 40, merge: 3 } };
  const d = derive(summary, state, { now: NOW });
  assert.deepEqual(d.collapsed, ["one.example"]);
  assert.equal(d.steps[2].status, "attention");
  assert.match(d.steps[2].detail, /almost stopped showing/);
  assert.match(d.steps[2].href, /^#\/recovery\?site=one\.example$/);
  state.settings.sites_disabled = { value: ["one.example"] };
  assert.deepEqual(derive(summary, state, { now: NOW }).collapsed, []);
});

/* ---------------------------------------------------------------- engine status: one rule everywhere */
const seen = (min, busy) => ({ settings: { engine_last_seen: { value: { at: ago(min), version: "abc", ...(busy ? { busy } : {}) } } } });

test("a busy heartbeat 35 minutes old is a run in progress, not an outage", () => {
  const es = G.engineStatus(seen(35, { trigger: "schedule", started_at: ago(47), stage: "Google inspection", pid: 7 }), NOW);
  assert.equal(es.level, "busy");
  assert.equal(es.text, "Working: daily run · Google inspection · 47 min");
  assert.match(es.detail, /No heartbeat for 35 min/);
  assert.equal(G.engineStatus(seen(5, { trigger: "schedule", started_at: ago(12), stage: "audit" }), NOW).text, "Working: daily run · reading pages · 12 min");
  assert.equal(G.engineStatus(seen(151, { trigger: "schedule", started_at: ago(160) }), NOW).level, "bad", "busy for longer than 150 minutes counts as silent");
});

test("35 minutes of silence is bad; from 60 minutes it says to turn on the PC", () => {
  const es = G.engineStatus(seen(35), NOW);
  assert.equal(es.level, "bad");
  assert.equal(es.urgent, false);
  assert.match(es.text, /^Your PC has been silent since \d\d:\d\d \(35 min\)\. Nothing runs until it is back\.$/);
  assert.equal(G.engineStatus(seen(29), NOW).level, "ok");
  const late = G.engineStatus(seen(8 * 60), NOW);
  assert.equal(late.urgent, true);
  assert.equal(late.short, "PC silent 8 h");
  assert.equal(G.priorities(null, seen(8 * 60), NOW)[0].title, "Turn on your PC");
  assert.equal(G.priorities(null, seen(40), NOW)[0].title, "Your PC has been silent for 40 min");
});

test("engine health from the heartbeat turns repeated failing checks into a warning", () => {
  const st = seen(4);
  st.settings.engine_health = { value: { consecutive_errors: 4, last_tick: { at: ago(4), outcome: "error", error: "SSLError: EOF" } } };
  const es = G.engineStatus(st, NOW);
  assert.equal(es.level, "warn");
  assert.match(es.detail, /SSLError/);
});

test("a run queued from the dashboard shows as busy", () => {
  const st = seen(3);
  st.commands = [{ status: "running", picked_at: ago(6) }];
  assert.equal(G.engineStatus(st, NOW).level, "busy");
});

/* ---------------------------------------------------------------- the daily run */
test("the daily run status ignores the 10-minute fresh checks", () => {
  const runs = [{ trigger: "fresh", status: "ok" }, { trigger: "schedule", status: "failed" }];
  assert.equal(G.dailyRunStatus(runs, {}, NOW).status, "failed");
  const settings = { daily_run_time: { value: "10:30" }, engine_health: { value: { pc: { utc_offset_min: 0 } } } };
  const done = G.dailyRunStatus([{ trigger: "fresh", status: "ok", started_at: ago(5) },
    { trigger: "schedule", status: "ok", started_at: "2026-10-27T10:30:00Z", finished_at: "2026-10-27T10:52:00Z" }], settings, NOW);
  assert.deepEqual([done.status, done.text], ["done", "Done 10:52"]);
  const stuck = G.dailyRunStatus([{ trigger: "schedule", status: "running", started_at: ago(130) }], settings, NOW);
  assert.equal(stuck.status, "stopped");
  assert.equal(G.dailyRunStatus([{ trigger: "schedule", status: "killed", started_at: ago(90), error: "window closed" }], settings, NOW).status, "stopped");
  const yesterday = [{ trigger: "schedule", status: "ok", started_at: "2026-10-26T10:30:00Z", finished_at: "2026-10-26T10:50:00Z" }];
  assert.equal(G.dailyRunStatus(yesterday, settings, Date.parse("2026-10-27T09:00:00Z")).status, "waiting");
  assert.equal(G.dailyRunStatus(yesterday, settings, Date.parse("2026-10-27T13:00:00Z")).status, "late");
});

test("a daily run that failed today makes the verdict red, a fresh check never does", () => {
  const st = seen(3);
  st.runs = [{ trigger: "fresh", status: "failed", started_at: ago(10) }];
  assert.notEqual(G.verdict(null, st, NOW).level, "bad");
  st.runs.push({ trigger: "schedule", status: "failed", started_at: ago(60), error: "boom" });
  const vd = G.verdict(null, st, NOW);
  assert.deepEqual([vd.level, vd.text], ["bad", "Today's daily run failed."]);
  assert.equal(G.priorities(null, st, NOW)[0].title, "The last daily run failed");
});

/* ---------------------------------------------------------------- freshness, alerts, totals, blockers */
test("results are out of date when the last full run is old, whatever the fresh checks uploaded", () => {
  const f = G.dataFreshness({ generated_at: new Date(NOW).toISOString(), full_run_at: ago(3 * 1440) }, NOW);
  assert.equal(f.state, "out of date");
  assert.equal(f.basis, "full_run_at");
  assert.equal(G.dataFreshness({ generated_at: ago(30) }, NOW).state, "fresh");
  const st = seen(3);
  assert.ok(G.priorities({ generated_at: ago(1), full_run_at: ago(3 * 1440), sites: [] }, st, NOW).some((p) => p.title === "The results are out of date"));
});

test("open alerts are unacknowledged, unresolved, high or warn: one count for badge, home and Alerts", () => {
  const st = { alerts: [
    { id: 1, severity: "high", acked: 0, at: "2026-10-27T10:00:00Z" },
    { id: 2, severity: "high", acked: 0, at: "2026-10-27T11:00:00Z", resolved_at: "2026-10-27T11:30:00Z" },
    { id: 3, severity: "warn", acked: 0, at: "2026-10-27T09:00:00Z" },
    { id: 4, severity: "high", acked: 1, at: "2026-10-27T08:00:00Z" },
    ...Array.from({ length: 50 }, (_, i) => ({ id: 100 + i, severity: "good", acked: 0, at: "2026-10-27T07:00:00Z" })),
  ] };
  assert.deepEqual(G.openAlerts(st).map((a) => a.id), [1, 3]);
  assert.equal(G.badges(null, st, NOW).alerts, 2);
  const groups = G.groupAlerts([{ id: 1, site: "a", kind: "became_blocked", severity: "warn", at: "1" }, { id: 2, site: "a", kind: "became_blocked", severity: "high", at: "2" }]);
  assert.deepEqual([groups.length, groups[0].severity, groups[0].ids], [1, "high", [1, 2]]);
});

test("with one site paused, every page's totals agree and add up", () => {
  const { summary, state } = sample();
  state.settings.sites_disabled.value = ["two.example"];
  const t = G.portfolioTotals(summary, { state });
  const d = derive(summary, state, { now: NOW });
  assert.deepEqual([t.urls, t.indexed, t.broken], [d.urls, d.indexed, d.broken]);
  assert.equal(t.indexed + t.notIndexed + t.noData + t.broken + t.excluded, t.urls, "the columns add up to the URLs");
  assert.deepEqual(t.excludedSites, [{ site: "two.example", urls: 12 }]);
  assert.equal(t.footnote, "Excludes 1 paused site (12 URLs).");
  const all = G.portfolioTotals(summary, { state, scope: "all" });
  assert.equal(all.urls, 112);
  assert.deepEqual(all.excludedSites, []);
  // without settings, the summary's own record of paused sites is used
  summary.sites[1].disabled = true;
  assert.equal(G.portfolioTotals(summary).urls, 100);
  // stale and "Google picked another URL" count as not indexed
  const s2 = { sites: [{ site: "x", urls: 10, counts: { INDEXED: 4, GOOGLE_STALE: 3, GOOGLE_PICKED_OTHER: 3 } }] };
  assert.equal(G.portfolioTotals(s2).notIndexed, 6);
});

test("pages kept out on purpose are never counted as broken", () => {
  const summary = { sites: [{ site: "a.example", urls: 50, counts: { INDEXED: 20, NOINDEX: 25, REDIRECTS: 5 } }] };
  const b = G.blockers(summary);
  assert.deepEqual([b.broken, b.excluded, b.worst], [0, 30, null]);
  assert.equal(derive(summary, seen(2), { now: NOW }).steps[1].status, "clear");
  summary.sites.push({ site: "b.example", urls: 10, counts: { BROKEN: 4, INDEXED: 6 } });
  assert.equal(G.blockers(summary).href, "#/site/b.example?bucket=BROKEN");
  assert.equal(derive(summary, seen(2), { now: NOW }).steps[1].href, "#/site/b.example?bucket=BROKEN");
});

/* ---------------------------------------------------------------- the ranked to-do list on the 30 Nov data */
test("on the 30 Nov data the first priority is the gearuptofit collapse, and urgent means urgent", () => {
  const { summary, state } = nov30();
  const list = G.priorities(summary, state, NOW30);
  assert.equal(list[0].title, "Google has almost stopped showing gearuptofit.com");
  assert.equal(list.filter((p) => /urgent alert/i.test(p.title)).length, 0);
  const urgent = list.filter((p) => p.tier === 0);
  assert.deepEqual(urgent.map((p) => p.key), ["site:collapse:gearuptofit.com", "site:collapse:affiliatemarketingforsuccess.com",
    "site:collapse:outdoormisting.com", "alert:mysticaldigits.com:became_blocked", "site:traffic:google:plantastichaven.com"]);
  assert.ok(!urgent.some((p) => p.kind === "cleanup" || /cleanup/i.test(p.title)), "no cleanup approval is urgent");
  assert.ok(!urgent.some((p) => /PerplexityBot/.test(p.title)), "an AI crawler block is not urgent");
  const ai = list.find((p) => p.key === "site:ai:openclaw-skillshub.com");
  assert.deepEqual([ai.tier, ai.title], [2, "PerplexityBot is blocked on openclaw-skillshub.com"]);
  assert.equal(list.find((p) => p.key === "site:traffic:bing:micegoneguide.com").tier, 2, "a 29% drop the engine rates warn is not urgent");
  for (let i = 1; i < list.length; i++) {
    const a = list[i - 1], b = list[i];
    assert.ok(a.tier < b.tier || (a.tier === b.tier && a.rank <= b.rank), `sorted by tier then rank at ${i}`);
  }
});

test("alerts become items only from per-event kinds, one per site and kind", () => {
  const { summary, state } = nov30();
  const keys = G.priorities(summary, state, NOW30).map((p) => p.key);
  for (const k of keys.filter((x) => x.startsWith("alert:"))) assert.doesNotMatch(k, /traffic_|bing_|revival_duplicate_urls|ai_search_|googlebot_/);
  assert.equal(keys.filter((k) => k === "alert:mysticaldigits.com:became_blocked").length, 1);
  assert.ok(keys.includes("alert:tenderatlas.shop:content_shrank"));
});

test("Googlebot or Bingbot blocked is urgent with the bot's name", () => {
  const { summary, state } = nov30();
  summary.sites.find((s) => s.site === "openclaw-skillshub.com").ai_access = { search_blocked: ["Googlebot", "PerplexityBot"], checked_at: "2026-11-30T08:35:00Z" };
  const list = G.priorities(summary, state, NOW30);
  const bots = list.find((p) => p.key === "site:bots:openclaw-skillshub.com");
  assert.deepEqual([bots.tier, bots.rank, bots.title], [0, 3, "Googlebot is blocked on openclaw-skillshub.com"]);
});

test("the prune queue is one approval per site, biggest first", () => {
  const { summary, state } = nov30();
  const prunes = G.priorities(summary, state, NOW30).filter((p) => p.kind === "prune");
  assert.deepEqual(prunes.map((p) => [p.site, p.count]), [["efficientgptprompts.com", 282], ["mysticaldigits.com", 198],
    ["affiliatemarketingforsuccess.com", 69], ["gearuptogrow.com", 30], ["frenchyfab.com", 8], ["micegoneguide.com", 3]]);
  assert.ok(prunes.every((p) => p.tier === 1 && p.label === "Approval"));
  assert.equal(prunes[0].title, "Noindex 282 pages on efficientgptprompts.com");
  assert.equal(prunes[0].why, "0 clicks in 90 days, under 20 impressions, 120+ days old, no inbound links. Applied 25 a day, about 12 days. Undo any time.");
});

test("siteHealth puts the collapsed site first, red, with its next step", () => {
  const { summary, state } = nov30();
  const rows = G.siteHealth(summary, state, NOW30);
  assert.deepEqual([rows[0].site, rows[0].state, rows[0].chip, rows[0].next.label], ["gearuptofit.com", "bad", "Collapsed on Google", "Open Recovery"]);
  const plant = rows.find((r) => r.site === "plantastichaven.com");
  assert.deepEqual([plant.state, plant.chip], ["warn", "Dropping -51% clicks"]);
  assert.equal(rows.find((r) => r.site === "tenderatlas.shop").chip, "26% of pages broken");
  assert.equal(rows.find((r) => r.site === "signalroom.store").chip, "Healthy · 61% indexed");
  assert.equal(rows.find((r) => r.site === "newsite.shop").chip, "New · too little data");
  state.settings.sites_disabled = { value: ["signalroom.store"] };
  const paused = G.siteHealth(summary, state, NOW30);
  assert.deepEqual([paused[paused.length - 1].site, paused[paused.length - 1].chip], ["signalroom.store", "Paused"]);
  assert.deepEqual(rows[0].spark, [634, 579], "two 28-day totals without a daily series");
  assert.deepEqual(G.siteHealth(summary, state, NOW30, { tables: { "gearuptofit.com": { traffic_series: [["d1", 1, 0, 2, 0], ["d2", 3, 0, 4, 0]] } } })[0].spark, [3, 7]);
});

test("the verdict: red for a high alert, amber for waiting work, green when nothing needs you", () => {
  const { summary, state } = nov30();
  const vd = G.verdict(summary, state, NOW30);
  assert.equal(vd.level, "bad");
  assert.match(vd.text, /^\d+ things need you\.$/);
  assert.equal(vd.detail, "4 alerts the engine rated urgent are open.");
  state.alerts = [];
  assert.equal(G.verdict(summary, state, NOW30).level, "warn");
  assert.deepEqual(G.verdict({ sites: [] }, seen(4), NOW), { level: "ok", text: "All good. Nothing needs you.", short: "All good · 4 min ago", detail: "" });
  const busy = seen(2, { trigger: "schedule", started_at: ago(12), stage: "Google inspection" });
  assert.deepEqual([G.verdict({ sites: [] }, busy, NOW).level, G.verdict({ sites: [] }, busy, NOW).text], ["busy", "Working: daily run · Google inspection · 12 min"]);
});

test("SIG-4: one urgent alert never makes 88 warnings of the same site and kind read as urgent", () => {
  const now = Date.parse("2026-11-30T19:00:00Z");
  const iso = (m) => new Date(now - m * 60e3).toISOString();
  const alerts = [{ id: 243, at: iso(9000), site: "gearuptofit.com", kind: "became_blocked", severity: "high", acked: 0,
    message: "Was indexable, now noindex (meta). It earns clicks or is indexed." }];
  for (let i = 0; i < 88; i++) alerts.push({ id: 100 + i, at: iso(9100), site: "gearuptofit.com", kind: "became_blocked", severity: "warn", acked: 0,
    message: "Was indexable, now noindex (meta)." });
  const state = { settings: { engine_last_seen: { value: { at: iso(3), version: "x" } } }, runs: [], alerts, prunes: [], cleanups: [], links: [], fixes: [] };
  const summary = { generated_at: iso(60), full_run_at: iso(60), sites: [{ site: "gearuptofit.com", urls: 1414, counts: { INDEXED: 100 } }] };
  const items = G.priorities(summary, state, now).filter((p) => p.kind === "alert");
  const urgent = items.filter((p) => p.tier === 0), warn = items.filter((p) => p.tier === 2);
  assert.deepEqual(urgent.map((p) => [p.count, p.ids]), [[1, [243]]]);
  assert.ok(!/more like it/.test(urgent[0].why));
  assert.deepEqual(warn.map((p) => p.count), [88]);
  assert.ok(!/earns clicks/.test(warn[0].why), "the warnings keep their own words");
});

test("SIG-8: a 'publish' re-upload after a failed scheduled run is not the daily run", () => {
  const now = Date.parse("2026-11-30T16:05:00Z");
  const settings = { daily_run_time: { value: "10:30" } };
  const runs = [{ id: 2, trigger: "publish", status: "ok", started_at: "2026-11-30T14:00:00Z", finished_at: "2026-11-30T14:01:00Z" },
    { id: 1, trigger: "schedule", status: "failed", started_at: "2026-11-30T08:30:00Z", finished_at: "2026-11-30T08:40:00Z", error: "TypeError: x" }];
  const d = G.dailyRunStatus(runs, settings, now);
  assert.equal(d.status, "failed");
  assert.equal(d.run.id, 1);
  assert.equal(G.dailyRunStatus([{ trigger: "fresh", status: "ok", started_at: "2026-11-30T15:00:00Z" }, runs[1]], settings, now).status, "failed");
});

/* ---------------------------------------------------------------- D5: honest labels */
// Opportunities on tenderatlas.shop as the summary sends them (the 30 Nov fixture has none above the bar).
const withOpps = (summary) => {
  summary.sites.find((s) => s.site === "tenderatlas.shop").opportunities = { gain: 24, close_to_top: 2, long_tail: 1, low_ctr: 3, engine_gap: 0,
    top: [{ kind: "close_to_top", query: "tender atlas", src: "google", pos: 7, impr: 900, gain: 12, url: "https://tenderatlas.shop/a/" },
      { kind: "low_ctr", query: "atlas tenders", src: "bing", pos: 3, impr: 400, gain: 4, url: "https://tenderatlas.shop/b/" }] };
  return summary;
};
test("D5: a crawler check 49 h old makes no blocked-bot task; one 47 h old does (the Growth card's 48 h rule)", () => {
  const at = (h) => {
    const { summary, state } = nov30();
    summary.sites.find((s) => s.site === "openclaw-skillshub.com").ai_access =
      { search_blocked: ["Googlebot", "PerplexityBot"], checked_at: new Date(NOW30 - h * 3600000).toISOString() };
    return G.priorities(summary, state, NOW30).filter((p) => p.site === "openclaw-skillshub.com" && ["bots", "ai"].includes(p.kind)).map((p) => p.key);
  };
  assert.deepEqual(at(49), []);
  assert.deepEqual(at(47), ["site:bots:openclaw-skillshub.com", "site:ai:openclaw-skillshub.com"]);
  const { summary, state } = nov30();
  summary.sites.find((s) => s.site === "openclaw-skillshub.com").ai_access = { search_blocked: ["Googlebot"] };
  assert.ok(!G.priorities(summary, state, NOW30).some((p) => p.kind === "bots"), "no check time: no task");
});

test("D5: a currency shows only on an item that carries money", () => {
  const { summary, state } = nov30();
  withOpps(summary);
  const text = (list) => list.map((p) => `${p.title} ${p.why || ""}`).join("\n");
  const before = G.priorities(summary, state, NOW30);
  assert.doesNotMatch(text(before), /[$€£]|\b(USD|EUR|GBP)\b/, "no money on the 30 Nov data");
  const opp = before.find((p) => p.kind === "opportunities");
  const site = summary.sites.find((s) => s.site === opp.site);
  const top = site.opportunities.top.find((x) => x.kind !== "split");
  Object.assign(top, { money: null, money_lo: null, money_hi: null, currency: "EUR" });
  assert.doesNotMatch(G.priorities(summary, state, NOW30).find((p) => p.key === opp.key).why, /EUR/, "money null: no amount");
  Object.assign(top, { money: 12.4, money_lo: 8.2, money_hi: 20.6 });
  assert.match(G.priorities(summary, state, NOW30).find((p) => p.key === opp.key).why, /clicks\) \(about EUR 8-21\)\.$/);
});

test("GR7: a small known amount shows its cents, never 'about EUR 0-0'", () => {
  const { summary, state } = nov30();
  withOpps(summary);
  const opp = G.priorities(summary, state, NOW30).find((p) => p.kind === "opportunities");
  const top = summary.sites.find((s) => s.site === opp.site).opportunities.top.find((x) => x.kind !== "split");
  const why = (money) => { Object.assign(top, { currency: "EUR", ...money }); return G.priorities(summary, state, NOW30).find((p) => p.key === opp.key).why; };
  assert.match(why({ money: 0.3, money_lo: 0.1, money_hi: 0.45 }), /\(about EUR 0\.10-0\.45\)\.$/);
  assert.match(why({ money: 4.5, money_lo: null, money_hi: null }), /\(about EUR 4\.50\)\.$/);
  assert.match(why({ money: 9, money_lo: 3.2, money_hi: 14.6 }), /\(about EUR 3-15\)\.$/, "from a top of 10 up, whole amounts as before");
  assert.match(why({ money: 5, money_lo: 0.3, money_hi: 15 }), /\(about EUR 0\.30-15\.00\)\.$/, "a low end under 0.50 keeps its cents");
  assert.match(why({ money: 0.004, money_lo: null, money_hi: null }), /\(about EUR 0\.004\)\.$/, "under one cent is never 0.00");
  assert.match(why({ money: 1500, money_lo: 1200, money_hi: 2400 }), /\(about EUR 1,200-2,400\)\.$/, "thousands keep their separators");
});

test("D5: effort_min is read when the engine sends it; with the same minutes the order is unchanged", () => {
  const { summary, state } = nov30();
  withOpps(summary);
  const keys = (list) => list.map((p) => p.key);
  const plain = G.priorities(summary, state, NOW30);
  // The same minutes as the constants: nothing moves.
  const same = nov30();
  withOpps(same.summary);
  for (const s of same.summary.sites) {
    for (const t of (s.opportunities && s.opportunities.top) || []) t.effort_min = { close_to_top: 30, long_tail: 30, low_ctr: 10, engine_gap: 15 }[t.kind];
    for (const [action, p] of Object.entries(s.potential || {})) p.effort_min = { add_links: 3, fix_trust: 10, differentiate: 30, expand: 45 }[action];
  }
  for (const r of same.summary.requests || []) r.effort_min = 1;
  const again = G.priorities(same.summary, same.state, NOW30);
  assert.deepEqual(keys(again), keys(plain));
  assert.deepEqual(again.map((p) => p.minutes), plain.map((p) => p.minutes));
  // Different minutes are used as sent.
  const opp = plain.find((p) => p.kind === "opportunities");
  const o = summary.sites.find((s) => s.site === opp.site).opportunities;
  for (const t of o.top) t.effort_min = 5;
  const kinds = new Set(o.top.map((t) => t.kind));
  const want = ["close_to_top", "long_tail", "low_ctr"].reduce((m, k) => m + (Number(o[k]) || 0) * (kinds.has(k) ? 5 : { close_to_top: 30, long_tail: 30, low_ctr: 10 }[k]), 0);
  assert.equal(G.priorities(summary, state, NOW30).find((p) => p.key === opp.key).minutes, want);
  const content = plain.find((p) => p.kind === "content");
  if (content) {
    const [, action] = content.key.split(":");
    summary.sites.find((s) => s.site === content.site).potential[action].effort_min = 1;
    assert.ok(G.priorities(summary, state, NOW30).find((p) => p.key === content.key).minutes < content.minutes);
  }
});
