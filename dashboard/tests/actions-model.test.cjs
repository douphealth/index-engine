"use strict";
// ActionModel: one card per recommendation (guide items, queue groups, decisions, verification), on the 30 Nov fixture
// of tests/today.test.cjs plus decisions from diagnose, aeo and keywords, a ranked block and verification rows.
const test = require("node:test");
const assert = require("node:assert/strict");
require("../public/guide.js");
require("../public/actions-model.js");
const { fixtures } = require("./today.test.cjs");
const G = globalThis.IndexGuide, M = globalThis.ActionModel;
const { nov30, night, NOW30 } = fixtures;
const DAY = 86400000, H = 3600000;
const iso = (ms) => new Date(ms).toISOString();
const clone = (x) => JSON.parse(JSON.stringify(x));

const decision = (producer, site, slug, extra = {}) => ({
  id: `${producer}:${site}:${slug}`, producer, kind: "indexation", tier: 2, site, url: `https://${site}/${slug}/`, title: `Decision ${slug}`,
  why: "Because the evidence says so.", evidence: [{ label: "Google checked", value: "not indexed", source: "gsc_inspection", at: iso(NOW30 - 2 * DAY), href: null }],
  impact: { value: 2, unit: "pages_indexed", low: null, high: null, confidence: "medium", basis: "the model" }, revenue: null, effort_minutes: 10,
  risk: "low", reversible: true, execution: "manual", queue_ids: [], href: null, owner_only: false, ...extra });
const DECISIONS = () => [
  decision("diagnose", "frenchyfab.com", "thin-page", { kind: "indexation", tier: 1 }),
  decision("aeo", "plantastichaven.com", "faq", { kind: "aeo", impact: { value: 3, unit: "ai_citations_28d", confidence: "high", basis: "a guess", low: null, high: null } }),
  decision("keywords", "frenchyfab.com", "split", { kind: "keyword", impact: { value: 40, unit: "clicks_28d", confidence: "low", basis: "top 3", low: 20, high: 60 } }),
  decision("keywords", "frenchyfab.com", "cheap", { kind: "keyword", effort_minutes: 1, impact: { value: 5, unit: "clicks_28d", confidence: "low", basis: "top 3", low: null, high: null } }),
];
const VER_COLS = ["kind", "id", "site", "url", "applied_at", "status", "live", "inspected_at", "google"];

function world() {
  const { summary, state } = nov30();
  summary.decisions_schema = 1;
  summary.decisions = DECISIONS();
  summary.model = { quality: "fair", used_for_actions: true, trained_at: iso(NOW30 - 5 * H) };
  summary.sites.find((s) => s.site === "frenchyfab.com").opportunities = { close_to_top: 2, low_ctr: 1, long_tail: 0, gain: 60,
    top: [{ kind: "close_to_top", src: "google", url: "https://frenchyfab.com/b/", query: "french bulldog food", pos: 7, impr: 250, gain: 40 }] };
  summary.sites.find((s) => s.site === "signalroom.store").opportunities = { close_to_top: 1, low_ctr: 0, long_tail: 0, gain: 12,
    top: [{ kind: "close_to_top", src: "bing", url: "https://signalroom.store/c/", query: "signal room", pos: 6, impr: 150, gain: 12 }] };
  summary.ranked = { clicks: [{ site: "frenchyfab.com", url: "https://frenchyfab.com/b/", kind: "close_to_top", gain: 40, clicks_lo: 25, clicks_hi: 55 }],
    money: {}, no_estimate: 3, method: {} };
  summary.experiment = { cleanup: { treat: { n: 0 }, hold: { n: 0 }, next: "2026-12-28" } };
  return { summary, state };
}
const find = (m, key) => m.byKey.get(key) || m.cards.find((c) => c.aliases.includes(key));

test("freshness: the day thresholds per source, and a card takes the worst of its evidence", () => {
  const at = (days) => iso(NOW30 - days * DAY);
  const st = (days, src) => M.freshness(at(days), src, NOW30).state;
  assert.deepEqual([st(7, "gsc_inspection"), st(7.01, "gsc_inspection"), st(14, "gsc_inspection"), st(14.01, "gsc_inspection")], ["fresh", "aging", "aging", "stale"]);
  assert.deepEqual([st(3, "gsc_search"), st(3.1, "bing"), st(7, "bing"), st(7.1, "gsc_search")], ["fresh", "aging", "aging", "stale"]);
  assert.deepEqual([st(2, "crawl_logs"), st(2.1, "crawl_logs"), st(7.1, "crawl_logs")], ["fresh", "aging", "stale"]);
  assert.deepEqual([st(7, "ai_access"), st(29, "ai_access"), st(31, "ai_access")], ["fresh", "aging", "stale"]);
  assert.deepEqual([st(1.5, "model"), st(1.6, "model"), st(1.6, "summary")], ["fresh", "stale", "stale"]);
  assert.equal(M.freshness(null, "audit", NOW30).state, "none");
  const w = M.worstFreshness([{ source: "gsc_search", at: at(1) }, { source: "audit", at: at(20) }, { source: "gsc_inspection", at: at(10) }], NOW30);
  assert.deepEqual([w.state, w.source], ["stale", "audit"]);
  assert.equal(M.freshText(w), "Audited 20 d ago");
});

test("requests: low with the assumed rate until 20 are measured, then the measured rate at medium", () => {
  const { summary, state } = world();
  let m = M.build(summary, state, NOW30);
  const r0 = m.byKey.get("requests");
  assert.equal(r0.impact.confidence, "low");
  assert.equal(r0.impact.basis, "assumed 10% success rate; not measured yet");
  assert.equal(r0.impact.unit, "pages_indexed");
  summary.impact = { requests: { measured: 20, indexed: 5 } };
  m = M.build(summary, state, NOW30);
  const r1 = m.byKey.get("requests");
  assert.equal(r1.impact.confidence, "medium");
  assert.match(r1.impact.basis, /measured 25% success rate \(5 of 20 requests\)/);
  assert.ok(r1.impact.value > r0.impact.value, "a 25% rate gains more than the assumed 10%");
});

test("opportunities: the ranked item's click range; 150 impressions is low, 250 medium; never high", () => {
  const { summary, state } = world();
  const m = M.build(summary, state, NOW30);
  const ff = m.byKey.get("opps:frenchyfab.com"), sr = m.byKey.get("opps:signalroom.store");
  assert.deepEqual([ff.impact.unit, ff.impact.low, ff.impact.high, ff.impact.confidence], ["clicks_28d", 25, 55, "medium"]);
  assert.match(ff.impact.basis, /if it reaches the top 3; success odds not measured/);
  assert.equal(M.impactText(ff.impact), "+25-55 clicks/4 wks · medium");
  assert.equal(sr.impact.confidence, "low");
  assert.ok(m.cards.every((c) => c.impact.confidence !== "high"), "no 'high' without a holdout of 30+ per arm");
  const aeo = m.byKey.get("aeo:plantastichaven.com:faq");
  assert.equal(aeo.impact.confidence, "medium", "a decision's 'high' without holdout evidence is downgraded");
});

test("every card has an impact (unit or 'not estimated'), an effort, a risk and a freshness state", () => {
  const { summary, state } = world();
  const m = M.build(summary, state, NOW30);
  for (const c of m.cards) {
    assert.ok(c.impact.unit || /^Not estimated/.test(c.impact.basis), c.key);
    assert.ok(c.effort.text && c.risk.text && c.freshness.state, c.key);
    assert.ok(["proposed", "approved", "applied", "verified", "closed"].includes(c.segment), c.key);
  }
  assert.equal(M.impactText(M.build(summary, state, NOW30).byKey.get("fix:md-3-noindex-in-sitemap").impact), "Impact not estimated");
});

test("money: 'Revenue unknown' without the owner's revenue; shown only from a ranked money item of an 'ok' site", () => {
  const { summary, state } = world();
  let m = M.build(summary, state, NOW30);
  assert.ok(m.cards.every((c) => c.money === null));
  assert.equal(M.moneyText(null), "Revenue unknown");
  summary.ranked.money = { EUR: [{ site: "frenchyfab.com", url: "https://frenchyfab.com/b/", kind: "close_to_top", money: 30, money_lo: 18, money_hi: 41 }] };
  m = M.build(summary, state, NOW30);
  assert.equal(m.byKey.get("opps:frenchyfab.com").money, null, "a money item without the site's value per click known shows no money");
  summary.revenue = { sites: { "frenchyfab.com": { state: "ok", currency: "EUR", per_click: 0.74 } } };
  m = M.build(summary, state, NOW30);
  const money = m.byKey.get("opps:frenchyfab.com").money;
  assert.deepEqual([money.value, money.low, money.high, money.currency], [30, 18, 41, "EUR"]);
  assert.match(M.moneyText(money), /^About €18-€41 \/ 4 wks/);
  assert.equal(m.byKey.get("opps:signalroom.store").money, null);
});

test("GR7: moneyText shows the cents below 10, so a known small amount never reads as 0", () => {
  const m = (value, low, high, currency = "EUR") => M.moneyText({ value, low, high, currency, basis: "b" });
  assert.equal(m(0.3, 0.1, 0.45), "About €0.10-€0.45 / 4 wks · b");
  assert.equal(m(4.5, null, null, "USD"), "About $4.50 / 4 wks · b");
  assert.equal(m(9.99, null, null), "About €9.99 / 4 wks · b");
  assert.equal(m(12.4, null, null), "About €12 / 4 wks · b");
  assert.equal(m(9, 3.2, 14.6), "About €3-€15 / 4 wks · b", "a range whose top is 10 or more: whole amounts at both ends");
  assert.match(m(0.3, null, null, "ZZZ"), /^About ZZZ\s0\.30 \/ 4 wks · b$/, "a currency without a symbol keeps its cents too");
  assert.equal(m(5, 0.3, 15), "About €0.30-€15.00 / 4 wks · b", "a low end under 0.50 keeps its cents, as value-ui shows it");
  assert.equal(m(0.004, null, null), "About €0.004 / 4 wks · b", "an amount under one cent is never €0.00");
});

test("lifecycle and verification: a PASS before the change stays applied, after it is verified; undone is reverted", () => {
  const applied = "2026-11-20T10:00:00Z";
  const row = { status: "applied", applied_at: applied };
  assert.equal(M.lifecycle("link", row, { google: "indexed", inspected_at: "2026-11-19T10:00:00Z" }), "applied");
  assert.equal(M.lifecycle("link", row, { google: "indexed", inspected_at: "2026-11-21T10:00:00Z" }), "verified");
  assert.equal(M.lifecycle("prune", row, { google: "indexed", inspected_at: "2026-11-21T10:00:00Z" }), "applied");
  assert.equal(M.lifecycle("prune", row, { google: "noindex", inspected_at: "2026-11-21T10:00:00Z" }), "verified");
  assert.equal(M.lifecycle("link", { status: "undone" }, null), "reverted");
  assert.equal(M.lifecycle("link", { status: "rejected" }, null), "dismissed");
  assert.equal(M.lifecycle("cleanup", { status: "undo_failed" }, null), "failed");
  const v = M.verificationOf("link", row, { live: 1, google: "indexed", inspected_at: "2026-11-21T10:00:00Z" }, NOW30);
  assert.equal(v.label, "Live on the page · Indexed in a later inspection; causation unproven");
  assert.equal(M.verificationOf("link", row, { live: 1, google: null, inspected_at: null }, Date.parse(applied) + 3 * DAY).google, "awaiting");
  assert.equal(M.verificationOf("link", row, { live: 1, google: null, inspected_at: null }, Date.parse(applied) + 14 * DAY).google, "overdue");
  const req = M.verificationOf("request", { applied_at: applied }, { google: null, live: null }, NOW30);
  assert.match(req.label, /^Submitted/);
  assert.doesNotMatch(req.label, /indexed/i, "'submitted' is never shown as indexed");
});

test("GR6: a prune reads 'Still in Google' only when Google still indexes it; a redirect prune is verified by its redirect", () => {
  const applied = "2026-11-20T10:00:00Z", later_ = "2026-11-25T10:00:00Z";
  const noindex = { status: "applied", applied_at: applied, action: "noindex" }, redirect = { status: "applied", applied_at: applied, action: "redirect" };
  const ver = (google) => ({ live: 1, google, inspected_at: later_ });
  const label = (row, google) => M.verificationOf("prune", row, ver(google), NOW30).label;
  // The states engine/actioncards.py gives: indexed, noindex, unknown, discovered, crawled, other (redirect, 404, ...), or none.
  for (const g of ["crawled", "discovered", "unknown", "other", null]) {
    assert.doesNotMatch(label(noindex, g), /Still in Google/, `noindex prune, ${g}`);
    assert.match(label(noindex, g), /Google has not shown the noindex yet$/, `noindex prune, ${g}`);
    assert.equal(M.lifecycle("prune", noindex, ver(g)), "applied", `noindex prune, ${g}: not verified`);
  }
  assert.match(label(noindex, "crawled"), /^Rule served on the live page · Not indexed in a later inspection; /);
  assert.match(label(noindex, null), / · Inspected again; /, "no state is not called 'not indexed'");
  assert.match(label(noindex, "indexed"), /Still in Google at a later inspection$/);
  assert.match(label(noindex, "noindex"), /Out of Google in a later inspection; causation unproven$/);
  assert.equal(M.lifecycle("prune", noindex, ver("noindex")), "verified");
  // A redirect prune: Google files "Page with redirect" under 'other'; that verifies it, and a noindex state does not.
  assert.equal(M.lifecycle("prune", redirect, ver("other")), "verified");
  assert.match(label(redirect, "other"), /Out of Google in a later inspection; causation unproven$/);
  for (const g of ["crawled", "discovered", "unknown", "noindex"]) {
    assert.match(label(redirect, g), /Google has not shown the redirect yet$/, `redirect prune, ${g}`);
    assert.equal(M.lifecycle("prune", redirect, ver(g)), "applied");
  }
  assert.match(label(redirect, "indexed"), /Still in Google at a later inspection$/);
  // A group: one line per outcome, 'still in Google' only for the indexed one.
  const rows = [noindex, noindex, noindex, redirect], vers = [ver("noindex"), ver("indexed"), ver("crawled"), ver("discovered")];
  assert.equal(M.groupVerification("prune", rows, vers, NOW30).label,
    "4 of 4 served on the live page · 1 out of Google in a later inspection (causation unproven) · 1 still in Google at a later inspection · " +
    "2 where Google has not shown the rule yet");
  // Links and cleanups keep their labels.
  assert.match(M.verificationOf("link", { status: "applied", applied_at: applied }, ver("crawled"), NOW30).label, /Not indexed in a later inspection$/);
  // In the queue: a redirect prune inspected as 'other' after it was applied is under Verified.
  const { summary, state } = world();
  state.prunes = [{ id: "r1", site: "frenchyfab.com", status: "applied", action: "redirect", target: "https://frenchyfab.com/b/", url: "https://frenchyfab.com/r1/",
    applied_at: applied, updated_at: applied }];
  summary.verification = { at: iso(NOW30 - H), cols: VER_COLS, rows: [["prune", "r1", "frenchyfab.com", "https://frenchyfab.com/r1/", applied, "applied", 1, later_, "other"]] };
  assert.equal(M.build(summary, state, NOW30).byKey.get("prune:frenchyfab.com:verified").segment, "verified");
});

test("verification rows group applied, verified and requested work by site, with honest labels", () => {
  const { summary, state } = world();
  state.links.push({ id: "f3", site: "frenchyfab.com", status: "applied", applied_at: "2026-11-20T10:00:00Z", target: "https://frenchyfab.com/v/" });
  state.links.push({ id: "f4", site: "frenchyfab.com", status: "undone", applied_at: "2026-11-20T10:00:00Z", target: "https://frenchyfab.com/w/" });
  summary.verification = { at: iso(NOW30 - H), cols: VER_COLS, rows: [
    ["link", "f2", "frenchyfab.com", "https://frenchyfab.com/s/", iso(NOW30 - 2 * H), "applied", 1, null, null],
    ["link", "f3", "frenchyfab.com", "https://frenchyfab.com/v/", "2026-11-20T10:00:00Z", "applied", 1, "2026-11-25T10:00:00Z", "indexed"],
    ["request", null, "frenchyfab.com", "https://frenchyfab.com/r/", "2026-11-22T10:00:00Z", null, null, "2026-11-26T10:00:00Z", "indexed"],
    ["request", null, "frenchyfab.com", "https://frenchyfab.com/q/", "2026-11-28T10:00:00Z", null, null, null, null]] };
  const m = M.build(summary, state, NOW30);
  const applied = m.byKey.get("link:frenchyfab.com:applied"), verified = m.byKey.get("link:frenchyfab.com:verified");
  assert.deepEqual([applied.segment, applied.count, verified.segment, verified.count], ["applied", 1, "verified", 1]);
  assert.match(verified.why, /does not prove the change caused it/);
  assert.match(verified.verification.label, /1 indexed in a later inspection \(causation unproven\)/);
  assert.equal(m.byKey.get("link:frenchyfab.com:undone").segment, "closed");
  const rq = m.byKey.get("request:frenchyfab.com:applied"), rv = m.byKey.get("request:frenchyfab.com:verified");
  assert.match(rq.verification.label, /^1 page submitted · 1 awaiting/);
  assert.equal(rv.segment, "verified");
  assert.deepEqual(Object.keys(m.counts), ["proposed", "approved", "applied", "verified", "closed"]);
  assert.equal(m.counts.verified, 2);
});

test("guard rails: gearuptofit is owner-only and never in bulk; prunes always need a click; a paused site cannot be approved", () => {
  const { summary, state } = world();
  state.settings.sites_disabled = { value: ["frenchyfab.com"] };
  const m = M.build(summary, state, NOW30);
  const strict = m.cards.filter((c) => c.site === "gearuptofit.com" && c.queue);
  assert.ok(strict.length >= 2, "its links and its cleanups");
  for (const c of strict) {
    assert.deepEqual([c.gate.ownerOnly, c.gate.inBulk, c.gate.approvalOnly], [true, false, true], c.key);
    assert.ok(c.aliases.includes("strict:gearuptofit.com"));
    assert.equal(c.controls[0].id, "review", "no bulk approve on the strict site");
    assert.match(c.title, /^gearuptofit\.com needs your click: /);
  }
  assert.ok(m.cards.filter((c) => c.kind === "prune").every((c) => c.gate.approvalOnly));
  const paused = m.byKey.get("link:frenchyfab.com");
  const approve = paused.controls.find((x) => x.action === "approve");
  assert.equal(approve.disabled, true);
  assert.match(approve.reason, /frenchyfab\.com is paused in Settings/);
  assert.equal(paused.gate.inBulk, false);
  assert.deepEqual(M.bulkIds(m.cards, "link"), [], "neither the strict site's links nor a paused site's are in bulk");
  const big = m.byKey.get("prune:efficientgptprompts.com");
  assert.deepEqual(big.controls.slice(0, 2).map((x) => [x.id, x.label]), [["sheet", "Approve all 282…"], ["reject", "Keep all 282"]]);
  assert.equal(m.byKey.get("prune:micegoneguide.com").controls[0].label, "Approve all 3");
});

test("every Today card and every guide item maps to a card; queue groups keep their row ids", () => {
  for (const make of [world, night]) {
    const { summary, state } = make();
    const m = M.build(summary, state, NOW30);
    for (const n of G.needsYou(summary, state, null, NOW30)) assert.ok(M.cardFor(m, n), n.key);
    for (const p of G.priorities(summary, state, NOW30)) assert.ok(find(m, p.key), p.key);
  }
  const { summary, state } = world();
  const m = M.build(summary, state, NOW30);
  assert.equal(m.byKey.get("prune:efficientgptprompts.com").queue.ids.length, 282);
  assert.deepEqual(m.byKey.get("cleanup:mysticaldigits.com").queue.ids, ["m1", "m2"]);
});

test("order: the guide's order, decisions by tier after it, impact per minute only within one unit", () => {
  const { summary, state } = world();
  const m = M.build(summary, state, NOW30);
  const keys = m.cards.map((c) => c.key);
  const tiers = m.cards.filter((c) => c.segment === "proposed").map((c) => c.tier);
  assert.deepEqual(tiers, [...tiers].sort((a, b) => a - b), "tiers ascend");
  const g = G.priorities(summary, state, NOW30).filter((p) => !["prune", "cleanup", "links", "strict"].includes(p.kind)).map((p) => p.key);
  assert.deepEqual(keys.filter((k) => g.includes(k)), g, "guide items keep the guide's order");
  assert.ok(keys.indexOf("diagnose:frenchyfab.com:thin-page") > keys.indexOf("opps:frenchyfab.com"), "a tier-1 decision after the guide's tier-1 items");
  // clicks: 'cheap' (5 clicks in 1 min) before 'split' (40 clicks in 10 min); pages and AI citations are never compared with clicks.
  assert.ok(keys.indexOf("keywords:frenchyfab.com:cheap") < keys.indexOf("keywords:frenchyfab.com:split"));
});

test("malformed decisions are dropped, valid ones kept", () => {
  const { summary } = world();
  const bad = [
    { ...decision("x", "frenchyfab.com", "a"), producer: "X!" },
    decision("diagnose", "unknown.site", "b"),
    { ...decision("diagnose", "frenchyfab.com", "c"), id: "aeo:frenchyfab.com:c" },
    decision("diagnose", "frenchyfab.com", "d", { url: "https://evil.example/d/" }),
    decision("diagnose", "frenchyfab.com", "e", { tier: 0 }),
    decision("diagnose", "frenchyfab.com", "f", { title: "x".repeat(121) }),
    decision("diagnose", "frenchyfab.com", "g", { evidence: [] }),
    decision("diagnose", "frenchyfab.com", "h", { evidence: [{ label: "x", value: "y", source: "rumour", at: null }] }),
    decision("diagnose", "frenchyfab.com", "i", { impact: { value: 3, unit: "dollars", confidence: "low", basis: "x" } }),
    decision("diagnose", "frenchyfab.com", "j", { impact: { value: -1, unit: "pages_indexed", confidence: "low", basis: "x" } }),
    decision("diagnose", "frenchyfab.com", "k", { href: "javascript:alert(1)" }),
    decision("diagnose", "frenchyfab.com", "l", { queue_ids: ["ok", "no spaces"] }),
    decision("diagnose", "frenchyfab.com", "m", { execution: "delete_site" }),
    null, "text", 7,
  ];
  summary.decisions = [...bad, decision("diagnose", "frenchyfab.com", "ok"), decision("diagnose", "frenchyfab.com", "ok")];
  const clean = M.cleanDecisions(summary);
  assert.deepEqual(clean.map((d) => d.id), ["diagnose:frenchyfab.com:ok"]);
  const withRev = decision("diagnose", "frenchyfab.com", "rev", { revenue: { value: 9, currency: "EUR", period: "28d", basis: "x" } });
  assert.equal(M.cleanDecisions({ sites: summary.sites, decisions: [withRev] })[0].revenue, null, "revenue without an owner_revenue evidence item is dropped");
});

test("dismiss and snooze: hidden under 'Reverted & closed' until 'until' passes; a tier-0 card ignores both", () => {
  const { summary, state } = world();
  state.action_state = [
    { key: "opps:frenchyfab.com", site: "frenchyfab.com", status: "snoozed", until: iso(NOW30 + 2 * DAY), updated_at: iso(NOW30 - H) },
    { key: "conflicts:tenderatlas.shop", site: "tenderatlas.shop", status: "dismissed", until: null, updated_at: iso(NOW30 - H) },
    { key: "opps:signalroom.store", site: "signalroom.store", status: "snoozed", until: iso(NOW30 - H), updated_at: iso(NOW30 - 8 * DAY) },
    { key: "site:traffic:google:plantastichaven.com", site: "plantastichaven.com", status: "dismissed", until: null, updated_at: iso(NOW30 - H) },
  ];
  const m = M.build(summary, state, NOW30);
  const snoozed = m.byKey.get("opps:frenchyfab.com"), dismissed = m.byKey.get("conflicts:tenderatlas.shop");
  assert.deepEqual([snoozed.segment, snoozed.hidden.status, dismissed.segment, dismissed.hidden.status], ["closed", "snoozed", "closed", "dismissed"]);
  assert.ok(snoozed.controls.some((x) => x.id === "restore"));
  assert.equal(m.byKey.get("opps:signalroom.store").hidden, null, "an expired snooze returns");
  const urgent = m.byKey.get("site:traffic:google:plantastichaven.com");
  assert.deepEqual([urgent.tier, urgent.hidden, urgent.segment], [0, null, "proposed"]);
  assert.ok(!urgent.controls.some((x) => ["dismiss", "snooze"].includes(x.id)), "urgent cards offer no dismiss");
  const open = m.byKey.get("opps:signalroom.store").controls.map((x) => x.id);
  assert.ok(open.includes("dismiss") && open.includes("snooze") && open.includes("evidence"));
  // GR4: a decision about one page is dismissed by its key (/api/action), never by ignoring the page.
  const page = m.byKey.get("diagnose:frenchyfab.com:thin-page");
  assert.deepEqual(page.controls.filter((x) => ["dismiss", "snooze"].includes(x.id)).map((x) => [x.id, x.label, x.via]),
    [["snooze", "Snooze 7 days", "action"], ["dismiss", "Dismiss", "action"]]);
  assert.ok(m.cards.every((c) => c.dismiss === null || c.dismiss === "action"), "no card is dismissed through the page");
  // A page the owner ignored in Pages still hides its decision, and says that bringing it back un-ignores the page.
  state.url_state = [{ url: page.url, site: "frenchyfab.com", ignored: 1 }];
  const ignored = M.build(summary, state, NOW30).byKey.get(page.key);
  assert.equal(ignored.hidden.via, "url");
  assert.deepEqual(ignored.controls.filter((x) => x.id === "restore").map((x) => [x.label, x.via]), [["Stop ignoring the page", "url"]]);
});

test("WD4: a dismissed or snoozed action_state row never hides an approval-queue card", () => {
  const { summary, state } = world();
  state.settings.link_autopilot = { value: true };                    // off by default since the P0 pacing fix
  state.settings.strict_opt_out = { value: ["frenchyfab.com"] };
  // The review's example: an engine decision whose id equals a group key (producer 'link', id 'link:<site>:auto').
  const keys = ["prune:frenchyfab.com", "cleanup:mysticaldigits.com", "link:frenchyfab.com:auto", "link:frenchyfab.com:applied"];
  const before = M.build(summary, state, NOW30);
  const segments = keys.map((k) => before.byKey.get(k).segment);
  assert.deepEqual(segments, ["proposed", "proposed", "approved", "applied"]);
  state.action_state = keys.map((key, i) => ({ key, site: key.split(":")[1], status: i % 2 ? "snoozed" : "dismissed",
    until: i % 2 ? iso(NOW30 + 3 * DAY) : null, updated_at: iso(NOW30 - H) }));
  const m = M.build(summary, state, NOW30);
  for (const [i, k] of keys.entries()) {
    const c = m.byKey.get(k);
    assert.deepEqual([c.segment, c.hidden], [segments[i], null], k);
    assert.ok(!c.controls.some((x) => x.id === "restore"), `${k}: nothing to restore`);
  }
});

test("WD3: a page ignored under the URL /api/url stores hides its decision, however the decision writes that URL", () => {
  const { summary, state } = world();
  const raws = ["https://frenchyfab.com/café/", "https://FrenchyFab.com/upper/", "https://frenchyfab.com/a b/", "https://frenchyfab.com/plain/"];
  summary.decisions = raws.map((url, i) => decision("aeo", "frenchyfab.com", `p${i}`, { kind: "aeo", url }));
  assert.equal(M.cleanDecisions(summary).length, raws.length, "every URL keeps the contract");
  state.url_state = raws.map((url) => ({ url: new URL(url).toString(), site: "frenchyfab.com", ignored: 1 }));   // as the server keeps it
  const m = M.build(summary, state, NOW30);
  for (const [i, url] of raws.entries()) {
    const c = m.byKey.get(`aeo:frenchyfab.com:p${i}`);
    assert.deepEqual([c.segment, c.hidden && c.hidden.via], ["closed", "url"], url);
  }
});

test("windowRange: the drawn slice covers the viewport plus the overscan, at both ends", () => {
  const offsets = M.offsetsOf([], 100, 100);
  assert.equal(offsets[100], 10000);
  assert.deepEqual(M.windowRange(0, 500, offsets, 6), [0, 11]);
  assert.deepEqual(M.windowRange(1050, 500, offsets, 6), [4, 22]);
  assert.deepEqual(M.windowRange(9600, 500, offsets, 6), [90, 100]);
  assert.deepEqual(M.windowRange(99999, 500, offsets, 0), [99, 100]);
  assert.deepEqual(M.windowRange(0, 500, [0], 6), [0, 0]);
  const mixed = M.offsetsOf([50, undefined, 300], 3, 100);
  assert.deepEqual(mixed, [0, 50, 150, 450]);
  assert.deepEqual(M.windowRange(160, 10, mixed, 0), [2, 3]);
});
