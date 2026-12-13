"use strict";
// public/learning-ui.js: the model check inside "How estimates work" (plan slot) and "What each action did" (results
// slot). Loaded with panels.js in a fresh context; nodes are plain objects built by a stand-in ctx.h.
const test = require("node:test"), assert = require("node:assert/strict");
const fs = require("node:fs"), vm = require("node:vm"), path = require("node:path");
const pub = (f) => fs.readFileSync(path.join(__dirname, "../public", f), "utf8");

function load() {
  const errors = [];
  const ctx = vm.createContext({ console: { error: (...a) => errors.push(a) } });
  vm.runInContext(pub("panels.js"), ctx, { filename: "panels.js" });
  vm.runInContext(pub("learning-ui.js"), ctx, { filename: "learning-ui.js" });
  return { P: ctx.IEPanels, errors };
}
const h = (tag, attrs = {}, ...kids) => ({ tag, ...(attrs || {}), kids: kids.flat().filter((k) => k !== null && k !== undefined && k !== false) });
const text = (n) => (n === null || n === undefined ? "" : typeof n === "string" ? n
  : Array.isArray(n) ? n.map(text).join(" ") : [n.text || "", ...(n.kids || []).map(text)].join(" "));
const outside = (n, tag) => (typeof n === "string" ? n : !n || n.tag === tag ? ""
  : [n.text || "", ...(n.kids || []).map((k) => outside(k, tag))].join(" "));
const find = (n, pred, out = []) => {
  if (n && typeof n === "object") {
    if (pred(n)) out.push(n);
    for (const k of n.kids || []) find(k, pred, out);
  }
  return out;
};

const MODEL = {
  quality: "fair", auc: 0.795, forecast_quality: "no better than a flat guess", oof: { brier: 0.157, ece: 0.0431 },
  live: { name: "base-v1", since: "2026-12-05T16:00:00+00:00", calibrated: false, calibrator: null,
    why: "The model the engine has always used; no other model has forecast Google's later verdicts better yet." },
  forecast: { evaluated_at: "2026-12-05T16:00:00+00:00", cut: "2026-11-28", n: 6605, indexed: 1021, brier: 0.1426, ece: 0.1037,
    auc: 0.579, auc_within_site: 0.534, transition_auc: 0.72, base_rate_brier: 0.1377, skill: -0.0356 },
  shadow: [
    { name: "calib-v1", decision: "waiting", n: 412, cut: "2026-12-04", reason: "not enough later verdicts yet (412, 30 indexed, 9 site-days; needs 1000, 50 of each, 20 site-days)" },
    { name: "agepost-v1", decision: "rejected", n: 2400, cut: "2026-12-04", brier: 0.15, diff: 0.002, lo: -0.001, hi: 0.004, ece: 0.1, auc: 0.6, reason: "Brier not lower by 0.001 beyond noise" },
    { name: "agepost-calib-v1", decision: "passed_needs_owner", n: 2400, cut: "2026-12-04", brier: 0.12, diff: -0.02, lo: -0.03, hi: -0.01, ece: 0.02, auc: 0.6, reason: "passed: ..." },
    { name: "calib-v2", decision: "promoted", n: 2400, cut: "2026-12-04", evaluated_at: "2027-01-09T16:00:00+00:00" },
    { name: "agepost-v2", decision: "confirming", n: 2100, cut: "2026-12-04", brier: 0.13, diff: -0.004, lo: -0.007, hi: -0.001, ece: 0.05, auc: 0.6, reason: "passed on the verdicts from 2026-12-04 to 2026-12-15: ..." },
    { name: "agepost-v3", decision: "waiting", n: 5134, cut: "2026-12-15T16:00:00+00:00", one_site: true, reason: "most of the later verdicts come from one site (tenderatlas.shop: 70%), ..." },
  ],
};

const cellOf = (n, treated, control, effect, ci, extra = {}) => ({ n, treated, control, effect, median: effect, ci, sites: 3, reconstructed: 0, ...extra });
const LEDGER = {
  at: "2026-12-03T16:10:02+00:00",
  counts: { link: { rows: 357, leads: 157 }, cleanup: { rows: 136, leads: 136 }, request: { rows: 3, leads: 3 } },
  kinds: {
    link: {
      "7": { index: cellOf(98, 0.0102, 0.0087, 0.0015, [-0.0113, 0.0221], { reconstructed: 98 }),
        refetch: cellOf(120, 0.0583, 0.0783, -0.0199, [-0.0455, 0.0082], { reconstructed: 120 }) },
      "28": { index: cellOf(9, 0.222, 0.043, 0.179, [0.0, 0.36], { reconstructed: 9 }),
        google_impr: cellOf(18, null, null, 0.12, [0.02, 0.25], { site_swing: 1 }) },
    },
    request: { "28": { index: cellOf(16, 0.5, 0.2, 0.3, [0.1, 0.5]) }, "7": { refetch: cellOf(16, 0.9, 0.4, 0.5, [0.3, 0.7]) } },
  },
  next_due: { cleanup: { "28": { index: "2027-01-03T07:45:35+00:00", google: "2026-12-28T07:45:35+00:00" } } },
  submissions: { sent: 10363, pages: 11426, share: 0.907 },
  rows: [],
};
const EXPERIMENT = {
  link: { enrolled: { treat: 155, hold: 21 }, compliance: { treat: 0.087, hold: 0 }, cace: null, cace_ci: null,
    cace_reason: "too few offered pages got the change", ready: false, next: "2027-01-06" },
  cleanup: { enrolled: { treat: 228, hold: 26 }, compliance: { treat: 0.43, hold: 0 }, cace: 0.12, cace_ci: [0.02, 0.2], ready: true },
  _meta: { min_arm: 15 },
};

const plan = (model) => { const { P } = load(); return P.render("plan", { summary: { model }, h }); };
const results = (summary) => { const { P } = load(); return P.render("results", { summary, h }); };

test("the plan panel names the live model, why, the later-verdict check and every candidate", () => {
  const out = plan(MODEL), t = text(out);
  assert.match(t, /Live model: Standard since 5 Dec 2026\. The model the engine has always used/);
  assert.match(t, /Checked against 6,605 pages Google judged after 28 Nov 2026: no better than a flat guess for every page \(the share of all pages indexed before then\), 4% worse\./);
  assert.match(t, /Standard, calibrated on the last 7 days of Google verdicts: waiting \(412 later verdicts so far\)/);
  assert.match(t, /Age by page type: rejected/);
  assert.match(t, /Age by page type, calibrated: passed, waiting for your approval of the new odds meaning/);
  assert.match(t, /promoted on 9 Jan 2027/);
  assert.match(t, /a newer model: passed a first check; it must pass again on later verdicts before it may replace the live model\./);
  assert.match(t, /a newer model: waiting \(5,134 later verdicts so far, most of them from one site, so it waits for more days of verdicts\)\./);
  assert.match(t, /agepost-v3 \(from 15 Dec 2026\)/, "a stretch starting mid-day shows its day");
  assert.match(t, /Standard, calibrated on the last 7 days of Google verdicts: waiting \(412 later verdicts so far\)\./, "no one-site words without the flag");
});

test("a skill at or below zero reads 'no better than a flat guess'; a positive one says how much better", () => {
  const worse = text(plan({ ...MODEL, forecast: { ...MODEL.forecast, skill: -0.03 } }));
  assert.match(worse, /no better than a flat guess for every page \(the share of all pages indexed before then\), 3% worse\./);
  const better = text(plan({ ...MODEL, forecast: { ...MODEL.forecast, skill: 0.051 } }));
  assert.match(better, /: 5% better than a flat guess for every page \(the share of all pages indexed before then\)\./);
  assert.doesNotMatch(better, /no better/);
  const same = text(plan({ ...MODEL, forecast: { ...MODEL.forecast, skill: 0 } }));
  assert.match(same, /no better than a flat guess for every page \(the share of all pages indexed before then\)\./);
  // ST4: the comparison is ONE rate for all sites, so no line may claim a per-site average
  for (const t of [worse, better, same]) assert.doesNotMatch(t, /site's average|site average/);
  assert.match(worse, /for one flat rate for all sites/);
});

test("without a forecast the panel says it was not checked yet", () => {
  const t = text(plan({ ...MODEL, forecast: null, shadow: [] }));
  assert.match(t, /Not checked against later verdicts yet\./);
  assert.match(t, /Live model: Standard since/);
  assert.deepEqual([...plan({})], [], "no model meta at all: nothing drawn");
});

test("AUC, Brier and ECE appear only inside the technical details", () => {
  const out = plan(MODEL);
  const all = text(out), bare = out.map((n) => outside(n, "details")).join(" ");
  assert.match(all, /Brier/);
  assert.match(all, /AUC/);
  assert.match(all, /ECE/);
  assert.doesNotMatch(bare, /AUC|Brier|ECE/);
});

test("results: n under 15 reads 'not enough data yet', a measured cell gives both rates and the 90% range", () => {
  const out = results({ results: { ledger: LEDGER }, experiment: EXPERIMENT }), t = text(out);
  assert.match(t, /What each action did/);
  assert.match(t, /not enough data yet \(9 of 15\)/);
  assert.match(t, /indexed at Google's first look after 7 days: 1% against 1% for similar pages; difference 0 points \(90% range -1 points to \+2 points\) \(98 pages\)/);
  assert.match(t, /Googlebot came back within 7 days: 6% against 8% for similar pages; difference -2 points/);
  assert.match(t, /Google impressions: \+12% for the typical page, beyond similar pages \(90% range \+2% to \+25%\) \(18 pages\); 1 more left out: measured during a site-wide swing/);
  assert.match(t, /98 with a reconstructed baseline/);
  assert.match(t, /not enough data yet \(0 of 15\).*first readings from 28 Dec 2026/);
  const past = text(results({ results: { ledger: { ...LEDGER, next_due: { cleanup: { "28": { google: "2026-11-24T06:00:10+00:00" } } } } } }));
  assert.doesNotMatch(past, /first readings from 24 Nov/, "a due date already passed is not announced as a future reading");
  assert.match(t, /sent \(no comparison possible: 91% of pages were sent\)/);
  assert.match(t, /not proof that the change caused it/);
});

test("request rows never say indexed without requested", () => {
  const out = results({ results: { ledger: LEDGER }, experiment: EXPERIMENT });
  const rows = find(out[0], (n) => n.tag === "tr" && /Manual indexing requests/.test(text(n)));
  assert.equal(rows.length, 1);
  const lines = find(rows[0], (n) => n.tag === "div").map(text).filter((t) => /indexed/.test(t));
  assert.ok(lines.length >= 1);
  for (const line of lines) assert.match(line, /requested → indexed at Google's first look after 28 days/);
});

test("compliance 0.087 gives the low-compliance sentence; a CACE gives its effect and range", () => {
  const t = text(results({ results: { ledger: LEDGER }, experiment: EXPERIMENT }));
  assert.match(t, /Internal links: 9% of the offered pages got the change \(held back: 0%\); too few offered pages got the change \(9%\)/);
  assert.match(t, /Content cleanups: 43% of the offered pages got the change \(held back: 0%\); effect on the pages that got it: \+12 points \(90% range \+2 points to \+20 points\)/);
  const early = { link: { enrolled: { treat: 155, hold: 21 }, compliance: { treat: 0.065, hold: 0 }, cace: null,
    cace_reason: "not measured yet", next: "2027-01-06" }, cleanup: { compliance: { treat: 0.42, hold: 0 }, cace: null,
    cace_reason: "not measured yet", next: "2027-01-06" }, _meta: { min_compliance: 0.2 } };
  const e = text(results({ results: { ledger: LEDGER }, experiment: early }));
  assert.match(e, /Internal links: 7% of the offered pages got the change \(held back: 0%\); too few offered pages got the change \(7%\)/,
    "known low compliance is said before any outcome is measured");
  assert.match(e, /Content cleanups: 42% .*; not measured yet; first pages measurable from 6 Jan 2027/);
});

test("an impossible or too uncertain effect is not shown as a result, and the measured share is said when it differs", () => {
  const exp = {
    link: { enrolled: { treat: 155, hold: 21 }, compliance: { treat: 0.3, hold: 0 }, compliance_measured: { treat: 0.25, hold: 0 },
      cace: 0.75, cace_ci: [-0.33, 1.5], cace_reason: "its 90% range is still too wide to use", ready: false },
    cleanup: { enrolled: { treat: 228, hold: 26 }, compliance: { treat: 0.423, hold: 0 }, compliance_measured: { treat: 0.423, hold: 0 },
      cace: null, cace_ci: null, ready: false,
      cace_reason: "the two groups differ by +93 points, more than the change could explain when only 42% more of the offered pages got it, so the comparison is not used" },
    _meta: { min_compliance: 0.2 },
  };
  const t = text(results({ results: { ledger: LEDGER }, experiment: exp }));
  assert.match(t, /Internal links: 30% of the offered pages got the change \(held back: 0%\); of the pages measured so far, 25% \(held back: 0%\); effect on the pages that got it: \+75 points \(90% range -33 points to \+150 points\); not used yet: its 90% range is still too wide to use\./);
  assert.match(t, /Content cleanups: 42% of the offered pages got the change \(held back: 0%\); the two groups differ by \+93 points, more than the change could explain .*so the comparison is not used\./);
  assert.doesNotMatch(t, /Content cleanups[^.]*of the pages measured so far/, "equal shares are said once");
  assert.doesNotMatch(t, /\+219 points|not measured yet; first/);
});

test("an empty or missing ledger reads 'No action measured yet'", () => {
  assert.match(text(results({ results: { ledger: { kinds: {}, counts: {} } } })), /No action measured yet\./);
  assert.match(text(results({})), /No action measured yet\./);
});

test("no NaN or undefined anywhere, also with sparse data", () => {
  const sparse = {
    model: { live: {}, forecast: { cut: null, n: null, skill: null }, shadow: [{ decision: "waiting" }, { name: "x", decision: "odd" }],
      oof: {} },
    results: { ledger: { counts: { link: { rows: 2 }, prune_noindex: { rows: 1 } },
      kinds: { link: { "28": { index: { n: 20 }, google_impr: { n: 20, effect: null, ci: [null, 1] } } },
        prune_noindex: { "7": { refetch: { n: 30, treated: 0.5, control: 0.4, effect: 0.1, ci: null } } } }, next_due: {} } },
    experiment: { link: { compliance: { treat: null, hold: null } }, cleanup: { compliance: {} } },
  };
  const { P, errors } = load();
  const all = [...P.render("plan", { summary: sparse, h }), ...P.render("results", { summary: sparse, h }),
    ...P.render("plan", { summary: { model: MODEL }, h }), ...P.render("results", { summary: { results: { ledger: LEDGER }, experiment: EXPERIMENT }, h })];
  const t = text(all);
  assert.doesNotMatch(t, /NaN|undefined|null/);
  assert.deepEqual(errors, [], "no panel threw");
  assert.match(t, /noindex: Googlebot came back within 7 days/);
});

test("a drifting forecast says so; ok or too little history adds nothing", () => {
  const why = "forecast skill fell from +0.120 to +0.030 (median of daily evaluations)";
  const drift = text(plan({ ...MODEL, forecast: { ...MODEL.forecast, skill: 0.03, drift: { state: "drift", why } } }));
  assert.match(drift, /Warning: forecast skill fell from \+0\.120 to \+0\.030 \(median of daily evaluations\)\./);
  for (const state of ["ok", "insufficient"]) {
    const t = text(plan({ ...MODEL, forecast: { ...MODEL.forecast, skill: 0.03, drift: { state, why: "x" } } }));
    assert.doesNotMatch(t, /Warning:/);
  }
});
