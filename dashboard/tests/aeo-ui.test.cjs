"use strict";
// public/aeo-ui.js: the AI answer readiness estimate and the observed-activity card on Growth, and a site's 'AI answers'
// section with the llms.txt check and preview. panels.js and aeo-ui.js load in a fresh context with no document; ctx.h
// is a stand-in that records what would be built, and loadSite returns a part in the contract shape (shared contracts
// 3c: {site, generated_at, schema_version, part:'aeo', aeo:{...}}; summary.sites[].aeo per 3e).
const test = require("node:test"), assert = require("node:assert/strict");
const fs = require("node:fs"), vm = require("node:vm"), path = require("node:path");
const pub = (f) => fs.readFileSync(path.join(__dirname, "../public", f), "utf8");

function load(extra = {}) {
  const ctx = vm.createContext({ console, URL, Promise, ...extra });
  vm.runInContext(pub("panels.js"), ctx, { filename: "panels.js" });
  vm.runInContext(pub("aeo-ui.js"), ctx, { filename: "aeo-ui.js" });
  return { P: ctx.IEPanels, A: ctx.IEAeo };
}
// A node: {tag, attrs, kids}; strings among kids are text nodes, exactly as app.js's h appends them.
const h = (tag, attrs = {}, ...kids) => ({ tag, attrs: attrs || {}, kids: kids.flat().filter((k) => k !== null && k !== undefined && k !== false),
  replaceChildren(...k) { this.kids = k; } });
const text = (n) => (typeof n === "string" ? n : [n.attrs.text || "", ...n.kids.map(text)].join(""));
const all = (n, pred, out = []) => { if (n && typeof n === "object") { if (pred(n)) out.push(n); n.kids.forEach((k) => all(k, pred, out)); } return out; };
const SITE = "one.example";

const summaryAeo = (extra = {}) => ({ version: "aeo-1", estimate: true, pages_scored: 120, pages_without_features: 30, median: 57,
  bands: { weak: 20, partial: 70, strong: 30 }, worth_a_look_n: 14,
  flags: { unsourced_stats: 12, future_schema_dates: 3, foreign_site_schema: 0, team_author: 0, trust_claims: 1 },
  llms: { kind: "file", fetched_at: "2026-12-03T06:00:00+00:00", noindex_listed: 4, broken_listed: 0, missing_top: 2 },
  observed: { measured: false, why: "No AI crawler or referral data is read yet" }, ...extra });

const PREVIEW = "# One\n\n- [Good](https://one.example/good/)\n\n## Most visited pages\n\n- [Top](https://one.example/top/): Top page.\n";
const part = (llms = {}) => ({ site: SITE, generated_at: "2026-12-03T10:00:00Z", schema_version: 2, part: "aeo", aeo: {
  version: "aeo-1", estimate: true, label: "Estimate from page HTML, not a measurement of AI citations",
  pages_scored: 2, pages_without_features: 1, median: 40, bands: { weak: 1, partial: 1, strong: 0 },
  signal_pass_rates: {}, flags: {},
  access: { robots_read: true, pages_checked: 3, pages_blocked: { PerplexityBot: 1 }, search_blocked: [] },
  worth_a_look: [{ url: "https://one.example/mouse-droppings/", title: "Mouse droppings", impr: 1023, score: 31, failed: ["A2", "C", "claims"],
    evidence: { A2: 'No sentence near the top says what the topic is ("X is a ...")', C: "Uses the words of 52% of its search impressions; missing: poop (331)",
      claims: "Claims to verify: phrases to verify: medical" },
    missing_terms: [["poop", 331], ["picture", 52]] }],
  pages: [], observed: { measured: false, why: "No AI crawler or referral data is read yet" },
  llms: { live: { kind: "file", status: 200, fetched_at: "2026-12-03T06:00:00+00:00", links: 3, sha: "abc" },
    issues: { noindex: ["https://one.example/hidden/"], broken: [], redirected: [["https://one.example/old/", "https://one.example/new/"]],
      canonical_other: [], unknown: 1 },
    missing: [{ url: "https://one.example/top/", title: "Top", clicks: 12 }], preview: PREVIEW, diff: "+## Most visited pages",
    note: "Preview only: the engine never publishes llms.txt. It is an optional, proposed convention; no search engine has said it uses it for ranking. A noindexed page listed here may be noindexed on purpose: remove it from llms.txt or reconsider the noindex yourself.",
    ...llms } } });

function growth(P, sites) {
  return P.render("growth", { summary: { sites }, sites, h, loadSite: () => { throw new Error("growth loads nothing"); } });
}
async function sitePanel(P, p) {
  const calls = [];
  const nodes = P.render("site", { site: SITE, s: {}, summary: {}, h, params: {}, loadSite: (site, which) => { calls.push([site, which]); return Promise.resolve(p); } });
  await Promise.all(nodes.map((n) => n.ready).filter(Boolean));
  return { nodes, calls };
}
const buttons = (nodes) => nodes.flatMap((n) => all(n, (x) => x.tag === "button" || x.tag === "a" || x.tag === "input"));

test("the readiness card says estimate and shows each site's median, bands and llms.txt state", () => {
  const { P } = load();
  const [card] = growth(P, [{ site: SITE, aeo: summaryAeo() }]);
  const t = text(card);
  assert.match(t, /AI answer readiness \(estimate\)/);
  assert.match(t, /Not a measurement of AI citations/);
  const cells = all(card, (n) => n.tag === "td").map(text);
  assert.deepEqual(cells.slice(0, 7), [SITE, "120 (+30 waiting)", "57", "20 / 70 / 30", "14",
    "numbers without a source 12 · a future date 3 · claims to verify 1", "Found; lists 4 noindexed pages; misses 2 well-visited pages"]);
});

test("a summary without aeo renders 'Not scored yet', site by site when others have data", () => {
  const { P } = load();
  const [card] = growth(P, [{ site: SITE }]);
  assert.match(text(card), /Not scored yet: pages are scored as the audit reads them \(within 7 days\)/);
  assert.equal(all(card, (n) => n.tag === "table").length, 0);
  const [mixed] = growth(P, [{ site: SITE, aeo: summaryAeo() }, { site: "two.example", aeo: null }]);
  const rows = all(mixed, (n) => n.tag === "tr");
  assert.match(text(rows[rows.length - 1]), /^two\.exampleNot scored yet/);
  assert.match(text(rows[rows.length - 1]), /Not checked yet$/, "no llms.txt state is invented");
});

test("observed AI activity says 'Not measured' and shows no numbers", () => {
  const { P } = load();
  const cards = growth(P, [{ site: SITE, aeo: summaryAeo() }]);
  assert.equal(cards.length, 2, "readiness first, then observed activity, as two separate cards");
  const obs = cards[1];
  assert.match(text(obs), /^Observed AI activity/);
  const [counts] = all(obs, (n) => n.attrs["data-counts"] === "observed");
  assert.match(text(counts), /Not measured: No AI crawler or referral data is read yet/);
  assert.doesNotMatch(text(counts), /\d/);
  const [none] = growth(P, []).slice(1);
  assert.match(text(none), /Not measured: No AI crawler or referral data is read yet/, "the reason holds without any site");
});

test("the site section loads its part lazily and lists the pages worth a look with evidence on each chip", async () => {
  const { P } = load();
  const { nodes, calls } = await sitePanel(P, part());
  assert.deepEqual(calls, [[SITE, "aeo"]]);
  const t = text(nodes[0]);
  assert.match(t, /^AI answers/);
  assert.match(t, /Estimate: median 40 of 100 across 2 pages \(1 weak, 1 partial, 0 strong\)/);
  const row = all(nodes[0], (n) => n.tag === "tbody")[0].kids[0];
  assert.deepEqual(row.kids.map(text), ["Mouse droppings", "1,023", "31", "Says what it isUses the searchers' wordsClaims to verify",
    "poop (331), picture (52)"]);
  const chips = all(row, (n) => n.attrs.class === "chip s-warn");
  assert.equal(chips[1].attrs.title, "Uses the words of 52% of its search impressions; missing: poop (331)");
  assert.match(t, /Crawler access: robots\.txt keeps PerplexityBot out of 1 page\./);
});

test("the llms.txt panel lists what is wrong and shows the preview with a Copy button and the note", async () => {
  const copied = [];
  const { P } = load({ navigator: { clipboard: { writeText: (s) => { copied.push(s); return Promise.resolve(); } } } });
  const { nodes } = await sitePanel(P, part());
  const t = text(nodes[0]);
  assert.match(t, /Found, checked 2026-12-03; lists 3 pages of this site/);
  assert.match(t, /Listed but set to noindex \(1\)\/hidden\//);
  assert.match(t, /Listed but redirected \(1\)\/old\/ → \/new\//);
  assert.match(t, /Well-visited pages it leaves out \(1\)\/top\/ \(12 clicks\)/);
  const pre = all(nodes[0], (n) => n.tag === "pre" && n.attrs["data-preview"] === SITE);
  assert.equal(pre[0].attrs.text, PREVIEW);
  const [copy] = all(nodes[0], (n) => n.tag === "button");
  assert.equal(text(copy), "Copy");
  assert.match(t, /Preview only: the engine never publishes llms\.txt/);
  const btn = { textContent: "Copy" };
  copy.attrs.onclick({ currentTarget: btn });
  await new Promise((r) => setImmediate(r));
  assert.deepEqual(copied, [PREVIEW]);
  assert.equal(btn.textContent, "Copied");
});

test("Copy appears only when there is a preview", async () => {
  const { P } = load();
  const { nodes } = await sitePanel(P, part({ preview: "", diff: "", live: { kind: "error", status: 500, fetched_at: null, links: 0, sha: null } }));
  assert.equal(all(nodes[0], (n) => n.tag === "button").length, 0);
  assert.equal(all(nodes[0], (n) => n.tag === "pre").length, 0);
  assert.match(text(nodes[0]), /Could not be read/);
  const draft = await sitePanel(P, part({ live: { kind: "missing", status: 404, fetched_at: "2026-12-03T06:00:00+00:00", links: 0, sha: null },
    issues: { noindex: [], broken: [], redirected: [], canonical_other: [], unknown: 0 }, diff: "" }));
  assert.match(text(draft.nodes[0]), /None on the site, checked 2026-12-03A draft to start from/);
  assert.equal(all(draft.nodes[0], (n) => n.tag === "button").length, 1);
});

test("no element offers to publish anything", async () => {
  const { P } = load();
  const { nodes } = await sitePanel(P, part());
  const cards = growth(P, [{ site: SITE, aeo: summaryAeo() }]);
  const controls = buttons([...nodes, ...cards]);
  assert.ok(controls.length >= 2);
  for (const c of controls) assert.doesNotMatch(`${text(c)} ${c.attrs.title || ""} ${c.attrs.href || ""}`, /publish|upload|deploy|send|apply|write/i);
  assert.ok(controls.every((c) => c.tag !== "a" || String(c.attrs.href).startsWith("#/site/")), "links stay inside the dashboard");
});

test("a site without its part says it is not scored yet; a failed load says so", async () => {
  const { P } = load();
  assert.match(text((await sitePanel(P, null)).nodes[0]), /Not scored yet/);
  const nodes = P.render("site", { site: SITE, s: {}, summary: {}, h, params: {}, loadSite: () => Promise.reject(new Error("HTTP 500")) });
  await nodes[0].ready;
  assert.match(text(nodes[0]), /Could not be loaded/);
});

test("the full site table carries the same aeo block and is read the same way", async () => {
  const { P } = load();
  const full = { site: SITE, cols: [], rows: [], aeo: part().aeo };
  assert.match(text((await sitePanel(P, full)).nodes[0]), /Pages worth a look/);
});

/* ------------------------------------------------------------------ in the app: app.js in the stand-in browser */
// The stand-in browser of app-views.test.cjs (its setup, up to its first test), as panels.test.cjs uses it, with
// panels.js and aeo-ui.js loaded in page order.
function harness() {
  const src = fs.readFileSync(path.join(__dirname, "app-views.test.cjs"), "utf8");
  const end = src.indexOf('\ntest("');
  assert.ok(end > 0, "app-views.test.cjs still sets up its stand-in browser before its first test");
  return new Function("require", "__dirname", `${src.slice(0, end)}
return { A, NET, app, text, go, reload, settle, button, siteTable };`)(require, __dirname);
}

test("in the app: Growth shows both cards and a site's page the AI answers section, with no console error", async () => {
  const B = harness();
  vm.runInThisContext(pub("panels.js"), { filename: "panels.js" });
  vm.runInThisContext(pub("aeo-ui.js"), { filename: "aeo-ui.js" });
  const site = "frenchyfab.com";
  const errors = [], realError = console.error;
  console.error = (...a) => errors.push(a.map(String).join(" "));
  try {
    await B.reload((summary) => { summary.sites.find((x) => x.site === site).aeo = summaryAeo(); });
    const body = (b) => ({ status: 200, ok: true, headers: { get: (k) => ({ "content-type": "application/json", etag: '"t-aeo"' })[k.toLowerCase()] || null },
      json: async () => b });
    const aeo = { ...part().aeo, worth_a_look: part().aeo.worth_a_look.map((w) => ({ ...w, url: `https://${site}/mouse-droppings/` })) };
    // The full table carries the same aeo block as the part (engine/publish.py), so either answer serves the section.
    B.NET.override[`GET /api/data/site/${site}`] = async (_b, url) => body(String(url).includes("part=aeo")
      ? { site, generated_at: "2026-12-03T10:00:00Z", schema_version: 2, part: "aeo", aeo } : { ...B.siteTable(site), aeo });
    let t = await B.go("#/growth");
    assert.match(t, /AI answer readiness \(estimate\)/);
    assert.match(t, /Observed AI activity/);
    assert.match(t, /AI crawler visits: Not measured: No AI crawler or referral data is read yet/);
    assert.ok(t.indexOf("AI answer readiness") > t.indexOf("Crawler access evidence"), "after the crawler-access card");
    assert.match(t, /frenchyfab\.com120 \(\+30 waiting\)5720 \/ 70 \/ 3014/);
    t = await B.go(`#/site/${site}`);
    await B.settle();
    t = B.text();
    assert.match(t, /AI answersAn estimate from each page's HTML/);
    assert.match(t, /Pages worth a look/);
    assert.match(t, /Mouse droppings1,02331Says what it is/);
    assert.match(t, /Corrected copyCopyPreview only: the engine never publishes llms\.txt/);
    assert.ok(t.includes(PREVIEW), "the preview text, whole");
    assert.ok(B.button("Copy"), "the Copy button");
    assert.equal(B.button("Publish"), undefined);
    assert.deepEqual(errors, []);
  } finally {
    console.error = realError;
    delete B.NET.override[`GET /api/data/site/${site}`];
  }
});
