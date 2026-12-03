"use strict";
// public/diagnosis-ui.js: the diagnosis line, the evidence list and the freshness row a page shows on Pages (urlDetail)
// and on a site's page (siteRow). panels.js and diagnosis-ui.js load in a fresh context with no document; ctx.h is a
// stand-in that records what would be built, and loadSite is a stub returning a part in the contract shape
// (shared contracts 3b: {site, generated_at, schema_version, part:'diagnosis', rows:{url:{e:[[src, at, dir, fact]], f}}}).
const test = require("node:test"), assert = require("node:assert/strict");
const fs = require("node:fs"), vm = require("node:vm"), path = require("node:path");
const pub = (f) => fs.readFileSync(path.join(__dirname, "../public", f), "utf8");

function load() {
  const ctx = vm.createContext({ console, URL });
  vm.runInContext(pub("panels.js"), ctx, { filename: "panels.js" });
  vm.runInContext(pub("diagnosis-ui.js"), ctx, { filename: "diagnosis-ui.js" });
  return { P: ctx.IEPanels, D: ctx.IEDiagnosis };
}
// A node: {tag, attrs, kids}; strings among kids are text nodes, exactly as app.js's h appends them.
const h = (tag, attrs = {}, ...kids) => ({ tag, attrs: attrs || {}, kids: kids.flat().filter((k) => k !== null && k !== undefined && k !== false),
  replaceChildren(...k) { this.kids = k; } });
const text = (n) => (typeof n === "string" ? n : [n.attrs.text || "", ...n.kids.map(text)].join(""));
const all = (n, pred, out = []) => { if (n && typeof n === "object") { if (pred(n)) out.push(n); n.kids.forEach((k) => all(k, pred, out)); } return out; };
const URL1 = "https://one.example/tent/";
const PART = { site: "one.example", generated_at: "2026-12-03T10:00:00Z", schema_version: 2, part: "diagnosis", rows: {
  [URL1]: { e: [["audit", "2026-12-01T08:00:00", "+", "Live page: HTTP 200, noindex (meta), not in any sitemap"],
                ["google_inspection", "2026-11-20T09:00:00", "+", "Google: Excluded by 'noindex' tag; last crawl 2026-11-18"],
                ["crawler", "2026-12-02", "0", "No verified Googlebot request in the 35 days read, up to 2026-12-02"],
                ["bing_search", "2026-12-02T06:00:00", "-", "3 clicks, 40 impressions on Bing"]],
            f: { audit: "2026-12-01T08:00:00Z", inspection: "2026-11-20T09:00:00Z", google_search: null,
                 bing_search: "2026-12-02T06:00:00Z", crawler: "2026-12-02", bing_crawl: null } } } };
const NOW = Date.parse("2026-12-03T10:00:00Z");
const row = (extra = {}) => ({ url: URL1, site: "one.example", cls: "intentional", cause: "STANDING_NOINDEX", confidence: "low",
  cause_action: "Confirm it should stay out: it still earns 3 clicks.", meta: { site: "one.example", table_at: "2026-12-03T10:00:00Z" }, ...extra });
function stub(part) {
  const calls = [];
  return { calls, loadSite: (site, which) => { calls.push([site, which]); return Promise.resolve(part); } };
}
async function urlDetail(P, r, part) {
  const s = stub(part);
  const nodes = [...P.render("urlDetail", { site: r.site, row: r, h, loadSite: s.loadSite })];
  await Promise.all(nodes.map((n) => n.ready).filter(Boolean));
  return { nodes, calls: s.calls };
}

test("the line names the class, the cause and the confidence in plain words", async () => {
  const { P } = load();
  const { nodes } = await urlDetail(P, row(), PART);
  assert.equal(text(nodes[0]), "Excluded on purpose · kept out of Google (noindex) for a long time · confidence low");
});

test("the evidence list renders from the part: source, date and fact per item", async () => {
  const { P } = load();
  const { nodes, calls } = await urlDetail(P, row(), PART);
  assert.deepEqual(calls, [["one.example", "diagnosis"]]);
  const items = all(nodes[nodes.length - 1], (n) => n.tag === "li");
  assert.equal(items.length, 4);
  assert.equal(text(items[0]), "Our check, 1 Dec 2026: Live page: HTTP 200, noindex (meta), not in any sitemap");
  assert.equal(text(items[1]), "Google inspection, 20 Nov 2026: Google: Excluded by 'noindex' tag; last crawl 2026-11-18");
  assert.equal(items[2].attrs.class, "muted", "a context item is muted");
  assert.match(text(nodes[nodes.length - 1]), /^Evidence/);
});

test("a page whose address Pages normalized still finds its evidence", () => {
  const { D } = load();
  const raw = "https://one.example/γεια/";
  const part = { ...PART, rows: { [raw]: PART.rows[URL1] } };
  const out = D.evidence(h, part, new URL(raw).href);
  assert.equal(all(out[0], (n) => n.tag === "li").length, 4);
  assert.equal(text(D.evidence(h, part, "https://one.example/other/")[0]), "Evidence not uploaded yet");
});

test("an item that argues against the cause carries 'against'", async () => {
  const { P } = load();
  const { nodes } = await urlDetail(P, row(), PART);
  const items = all(nodes[nodes.length - 1], (n) => n.tag === "li");
  const against = items.filter((li) => li.attrs["data-dir"] === "against");
  assert.equal(against.length, 1);
  assert.equal(text(against[0]), "againstBing search, 2 Dec 2026: 3 clicks, 40 impressions on Bing");
  assert.deepEqual(all(against[0], (n) => n.attrs.text === "against").map((n) => n.attrs.class), ["chip s-warn"]);
  assert.equal(items.filter((li) => text(li).startsWith("against")).length, 1, "only the '-' item");
});

test("a missing part says the evidence is not uploaded yet and invents nothing", async () => {
  const { P } = load();
  for (const part of [null, { site: "one.example", cols: ["url"], rows: [[URL1]] }, { ...PART, rows: {} }]) {
    const { nodes } = await urlDetail(P, row(), part);
    const box = nodes[nodes.length - 1];
    assert.equal(text(box), "Evidence not uploaded yet");
    assert.equal(all(box, (n) => n.tag === "li").length, 0);
    assert.match(text(nodes[0]), /^Excluded on purpose/, "the line still comes from the table's own columns");
  }
});

test("text from the part is text: a <script> in a fact is never markup", async () => {
  const { P } = load();
  const evil = "<script>alert(1)</script><img src=x onerror=alert(2)>";
  const part = { ...PART, rows: { [URL1]: { e: [["audit", "2026-12-01", "+", evil]], f: {} } } };
  const { nodes } = await urlDetail(P, row(), part);
  const li = all(nodes[nodes.length - 1], (n) => n.tag === "li")[0];
  assert.ok(li.kids.includes(evil), "the fact is a text child, as written");
  assert.equal(all(nodes[nodes.length - 1], (n) => n.tag === "script" || n.tag === "img").length, 0);
  assert.doesNotMatch(pub("diagnosis-ui.js"), /innerHTML|outerHTML|insertAdjacentHTML|document\.write/);
});

test("the freshness row names the oldest cited source and its age, flagged when the engine found it out of date", async () => {
  const { D } = load();
  const { e, f } = PART.rows[URL1];
  assert.deepEqual([D.freshness(h, { ...f, bing_crawl: "2026-10-01T00:00:00Z" }, e, NOW)].map((n) => [n.attrs.class, n.attrs.text]),
    [["small muted", "Oldest evidence: Google inspection, 13 days old."]], "a source the evidence does not cite is not named");
  const old = D.freshness(h, { audit: "2026-11-11T20:00:00Z", inspection: "2026-11-30T10:00:00Z", crawler: null },
    [["audit", "2026-11-11", "+", "Live page: HTTP 200"], ["google_inspection", "2026-12-01", "+", "Google: indexed"],
     ["audit", "2026-11-11", "-", "Stale: over 8 days old"]], NOW);
  assert.equal(old.attrs.class, "small warn");
  assert.equal(old.attrs.text, "Oldest evidence: Our check, 22 days old. The main evidence is out of date, so this is less certain until it is read again.");
  assert.equal(D.freshness(h, { audit: null }, []).attrs.text, "Evidence dates were not recorded.");
});

test("ages are computed here from when each source was read, so an unchanged upload never needs sending again", () => {
  const { D } = load();
  const f = { audit: "2026-12-01T08:00:00Z", crawler: "2026-12-02", inspection: "2026-11-20T09:00:00" };
  const e = [["audit", "x", "+", ""], ["crawler", "x", "0", ""], ["google_inspection", "x", "+", ""]];
  assert.equal(D.freshness(h, f, e, NOW).attrs.text, "Oldest evidence: Google inspection, 13 days old.");
  assert.equal(D.freshness(h, f, e, NOW + 5 * 86400000).attrs.text, "Oldest evidence: Google inspection, 18 days old.",
    "the same upload read five days later is five days older");
  assert.equal(D.ageDays("2026-12-02", NOW), 1 + 10 / 24, "a bare day is that day's start, UTC");
  assert.equal(D.ageDays("2026-12-03T09:00:00", NOW), 1 / 24, "a time without a zone is UTC, as the engine stores it");
  assert.equal(D.ageDays("2026-12-03T09:00:00+00:00", NOW), 1 / 24);
  assert.equal(D.ageDays("2026-12-03T10:30:00Z", NOW), 0, "a clock a little ahead is now, not the future");
  assert.equal(D.ageDays("2026-12-05T10:00:00Z", NOW), null);
  assert.equal(D.ageDays(4.5, NOW), 4.5, "an older upload's age in days still reads");
  for (const bad of [null, undefined, "", "soon", -1, NaN, {}]) assert.equal(D.ageDays(bad, NOW), null, String(bad));
  assert.equal(D.freshness(h, { audit: "nonsense" }, [["audit", "x", "+", ""]], NOW).attrs.text, "Evidence dates were not recorded.");
});

test("'Reported indexed' only for the two indexed causes; indexed pages fetch no evidence", async () => {
  const { P, D } = load();
  for (const cause of ["INDEXED_CONFIRMED", "INDEXED_BY_IMPRESSIONS"]) {
    const { nodes, calls } = await urlDetail(P, row({ cls: "indexed_ok", cause, confidence: "high" }), PART);
    assert.match(text(nodes[0]), /^Reported indexed · /);
    assert.equal(nodes.length, 1);
    assert.deepEqual(calls, [], "the part never holds indexed pages");
  }
  assert.equal(D.classText("indexed_ok", "SOMETHING_ELSE"), "Indexed");
  for (const cls of ["technical", "intentional", "insufficient", "content"]) assert.notEqual(D.classText(cls, "INDEXED_CONFIRMED"), "Reported indexed");
  assert.equal(D.causeText("QUALITY_THIN"), "Google left it out; our checks find thin content");
});

test("rows from older tables, without the diagnosis columns, show nothing and fetch nothing", async () => {
  const { P } = load();
  const { nodes, calls } = await urlDetail(P, { url: URL1, site: "one.example", bucket: "NOINDEX", meta: {} }, PART);
  assert.deepEqual(nodes, []);
  assert.deepEqual(calls, []);
});

test("the part is fetched once per upload", async () => {
  const { P } = load();
  const s = stub(PART);
  const draw = async (r) => { const n = [...P.render("urlDetail", { site: "one.example", row: r, h, loadSite: s.loadSite })]; await n[n.length - 1].ready; };
  await draw(row());
  await draw(row({ url: "https://one.example/other/" }));
  assert.equal(s.calls.length, 1, "same table generated_at: the cached part");
  await draw(row({ meta: { site: "one.example", table_at: "2026-12-04T10:00:00Z" } }));
  assert.equal(s.calls.length, 2, "a new upload: fetched again");
});

test("a site's row shows the diagnosis's own advice, with 'none: intentional' in owner words", async () => {
  const { P } = load();
  const s = stub(PART);
  const r = { url: URL1, cls: "intentional", cause: "OWNER_NOINDEX", confidence: "high", cause_action: "none: intentional",
    action: "Remove it from the sitemap" };
  const nodes = [...P.render("siteRow", { site: "one.example", row: r, h, loadSite: s.loadSite })];
  await nodes[nodes.length - 1].ready;
  assert.equal(text(nodes[1]), "What the diagnosis suggests: No action: intentional");
  assert.equal(all(nodes[2], (n) => n.tag === "li").length, 4);
  const same = [...P.render("siteRow", { site: "one.example", row: { ...r, cause_action: "Fix it", action: "Fix it" }, h, loadSite: s.loadSite })];
  assert.equal(same.filter((n) => /What the diagnosis suggests/.test(text(n))).length, 0, "no repeat of the row's own action");
});

test("a failed fetch is one muted line", async () => {
  const { P } = load();
  const nodes = [...P.render("urlDetail", { site: "one.example", row: row(), h, loadSite: () => Promise.reject(new Error("HTTP 500")) })];
  await nodes[nodes.length - 1].ready;
  assert.equal(text(nodes[nodes.length - 1]), "Evidence could not be loaded. Reload the page to try again.");
});

test("index.html loads the module deferred, in the guide.js form, in its own slot line", () => {
  const lines = pub("index.html").split(/\r?\n/);
  const i = lines.indexOf('<script src="/diagnosis-ui.js" defer></script>');
  assert.ok(i > lines.indexOf('<script src="/panels.js" defer></script>') && i < lines.indexOf('<script src="/app.js" defer></script>'));
  assert.equal(lines[i - 1], "");
  assert.equal(lines[i + 1], "");
  assert.equal(lines.filter((l) => l === "<!-- slot:diagnosis-ui -->").length, 0);
});

/* ------------------------------------------------------------------ inside app.js (the app-views stand-in browser) */
function harness() {
  const src = fs.readFileSync(path.join(__dirname, "app-views.test.cjs"), "utf8");
  const end = src.indexOf('\ntest("');
  assert.ok(end > 0, "app-views.test.cjs still sets up its stand-in browser before its first test");
  return new Function("require", "__dirname", `${src.slice(0, end)}
return { NET, app, text, go, reload, settle, siteTable };`)(require, __dirname);
}

// The site's page and Pages both load the full table first; app.js's loadSite answers the other parts from it, but the
// diagnosis part is the one part the full table does not carry (shared contracts 3a), so it is always fetched itself.
const B = harness();
vm.runInThisContext(pub("panels.js"), { filename: "panels.js" });
vm.runInThisContext(pub("diagnosis-ui.js"), { filename: "diagnosis-ui.js" });
const SITE = "frenchyfab.com", AT = "2026-12-03T10:00:00Z";
const HIDDEN = `https://${SITE}/hidden/`, FRESH = `https://${SITE}/new/`;
async function openPages() {
  const table = B.siteTable(SITE, AT);
  table.cols = [...table.cols, "cls", "cause", "confidence", "cause_action"];
  const diag = { [HIDDEN]: ["intentional", "STANDING_NOINDEX", "medium", "none: intentional"],
    [FRESH]: ["insufficient", "VERDICT_OUTDATED", "medium", "Re-inspect it: Googlebot fetched it after Google's last answer."] };
  table.rows = table.rows.map((r) => [...r, ...(diag[r[0]] || ["", "", "", ""])]);
  const part = { site: SITE, generated_at: AT, schema_version: 2, part: "diagnosis", rows: {
    [HIDDEN]: { e: [["audit", "2026-12-02T08:00:00", "+", "Live page: HTTP 200, noindex (meta), not in any sitemap"],
                    ["google_inspection", "2026-11-28T08:00:00", "+", "Google: Excluded by 'noindex' tag"]],
                f: { audit: 1.1, inspection: 5.1 } } } };
  B.NET.override[`GET /api/data/site/${SITE}`] = async (_, url) => {
    const body = String(url).includes("part=diagnosis") ? part : String(url).includes("part=") ? null : table;
    return { status: body ? 200 : 404, ok: Boolean(body), headers: { get: (k) => ({ "content-type": "application/json", etag: `"${url}"` })[k.toLowerCase()] || null },
      json: async () => body || { error: "not found" } };
  };
  await B.reload((summary) => { summary.sites.find((x) => x.site === SITE).table_at = AT; });
  await B.go(`#/pages?site=${SITE}`);
  const urls = B.app().querySelectorAll("article.qcard").map((a) => a.getAttribute("data-url"));
  await B.go(`#/pages?site=${SITE}&mode=all`);
  const card = B.app().querySelectorAll("article.qcard").find((a) => a.getAttribute("data-url") === HIDDEN);
  await card.querySelector("button").click(); await B.settle(10);
  return { urls, t: B.text() };
}

test("in the app: Pages leaves a confident exclusion out of the work list and shows its diagnosis", async () => {
  const { urls, t } = await openPages();
  assert.ok(urls.length > 0);
  assert.ok(!urls.includes(HIDDEN), "excluded on purpose, with confidence: not work");
  assert.ok(urls.includes(FRESH), "Google's outdated answer is work");
  assert.match(t, /Next action: No action: intentional/);
  assert.match(t, /Excluded on purpose · kept out of Google \(noindex\) for a long time · confidence medium/);
  assert.doesNotMatch(t, /Loading evidence/);
});

test("in the app: the opened page's evidence comes from the diagnosis part, fetched once", async () => {
  const { t } = await openPages();
  assert.match(t, /Our check, 2 Dec 2026: Live page: HTTP 200, noindex \(meta\), not in any sitemap/);
  assert.match(t, /Oldest evidence: Google inspection, 5 days old\./);
  assert.equal(B.NET.calls.filter((c) => c.url === `/api/data/site/${SITE}?part=diagnosis`).length, 1, "the part, fetched once");
});

test("in the app: the out-of-date answers tile filters Pages to Google's outdated verdicts", async () => {
  await openPages();
  await B.go(`#/pages?site=${SITE}&mode=all&focus=contradictions`);
  const urls = B.app().querySelectorAll("article.qcard").map((a) => a.getAttribute("data-url"));
  assert.deepEqual(urls, [FRESH], "only the page whose Google answer is older than what we see now");
  assert.match(B.text(), /Showing: Out-of-date answers/);
  const tiles = B.app().querySelectorAll("button.kpi-tile").map((b) => b.textContent);
  assert.ok(tiles.some((t) => /^1Out-of-date answers/.test(t)), "the tile shows while there are some");
});
