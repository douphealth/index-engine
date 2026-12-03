"use strict";
// public/value-ui.js: the ranked work (money per currency, kept apart from 'Revenue unknown (clicks)') and the revenue
// data panels on Growth, and the value line on a site's page. Loaded with panels.js in a fresh context with a stand-in h
// that builds plain objects, so the drawn text can be read back.
const test = require("node:test"), assert = require("node:assert/strict");
const fs = require("node:fs"), vm = require("node:vm"), path = require("node:path");
const pub = (f) => fs.readFileSync(path.join(__dirname, "../public", f), "utf8");

function load() {
  const ctx = vm.createContext({ console });
  vm.runInContext(pub("panels.js"), ctx, { filename: "panels.js" });
  vm.runInContext(pub("value-ui.js"), ctx, { filename: "value-ui.js" });
  return ctx.IEPanels;
}
const h = (tag, attrs = {}, ...kids) => ({ tag, ...attrs, kids: kids.flat().filter((k) => k !== null && k !== undefined && k !== false) });
const text = (n) => (n === null || n === undefined ? "" : typeof n !== "object" ? String(n)
  : Array.isArray(n) ? n.map(text).join(" ") : [n.text || "", ...(n.kids || []).map(text)].join(" "));
const all = (n, pred, out = []) => {
  if (n && typeof n === "object") {
    if (Array.isArray(n)) n.forEach((k) => all(k, pred, out));
    else { if (pred(n)) out.push(n); (n.kids || []).forEach((k) => all(k, pred, out)); }
  }
  return out;
};
const growth = (P, summary) => P.render("growth", { summary, sites: [], h, loadSite: () => null });
const MONEY_MARK = /[$€£¥₹]|\bUSD\b|\bEUR\b|\bGBP\b/;

const METHOD = { value_days: 90, k_page: 50, k_index_pages: 30, z: 1.645, risk_bands: [10, 30], effort_min: {} };
const item = (over) => ({ id: "v0", site: "example.com", kind: "close_to_top", src: "google", url: "https://example.com/a",
  title: "A page", query: "a query", pos: 6.2, impr: 4000, gain: 120, clicks_lo: 80, clicks_hi: 160, p_reach: null,
  calibrated: false, effort_min: 30, risk: "low", at_stake: { clicks: 4, money: null }, strict: false, value: null,
  money: null, money_lo: null, money_hi: null, list: "clicks", rank: 1, ...over });
const unknownSites = {
  "example.com": { state: "unknown", currency: null, per_click: null, lo: null, hi: null, revenue: null, orders: null,
    clicks: 5000, window: { start: "2026-09-02", end: "2026-12-01", days: 90 }, sources: [], rho: null,
    why: "Google Analytics records no revenue for this site and no revenue file covers it" },
  "gearuptofit.com": { state: "unknown", why: "no Google Analytics property found and no revenue file covers it", sources: [] },
};
const revenue = (over) => ({
  folder: "Index-Engine-Revenue",
  imports: [{ id: 3, origin: "folder", name: "affiliate-nov.csv", source: "import", rows: 412, rejected: 2, sites: ["example.com"],
    day_start: "2026-11-01", day_end: "2026-11-30", status: "imported", error: null, replaced: null, imported_at: "2026-12-02T06:10:00Z" },
  { id: 2, origin: "folder", name: "bad.csv", source: "import", rows: 0, rejected: 0, sites: [], day_start: null, day_end: null,
    status: "rejected", error: "row 2: currency must be a 3-letter code", replaced: null, imported_at: "2026-12-01T06:10:00Z" }],
  ga4: { "example.com": { state: "ok", name: "Example", currency: "USD", revenue_tracked: false, why: null, at: "2026-12-02T06:00:00Z" },
    "gearuptofit.com": { state: "no_property", name: null, currency: null, revenue_tracked: null, why: "no property lists this site", at: "2026-12-02T06:00:00Z" } },
  sites: unknownSites, ...over });

test("no ranked and no revenue: nothing is drawn, on Growth or on a site's page", () => {
  const P = load();
  assert.deepEqual([...growth(P, {})], []);
  assert.deepEqual([...growth(P, null)], []);
  assert.deepEqual([...P.render("site", { site: "example.com", s: {}, summary: {}, h })], []);
});

test("clicks only: the revenue unknown list with intervals, and no currency anywhere in the panel", () => {
  const P = load();
  const clicks = [item({ id: "v1" }), item({ id: "v2", kind: "low_ctr", clicks_lo: 12.5, clicks_hi: 30, gain: 20, rank: 2, risk: "high",
    at_stake: { clicks: 45, money: null } }),
  item({ id: "v3", kind: "index_request", src: "google", query: null, p_now: 0.2, p_after: 0.6, gain: 3, clicks_lo: 1.2, clicks_hi: 5, rank: 3,
    effort_min: 1 })];
  const out = growth(P, { ranked: { money: {}, clicks, no_estimate: 7, listed: { clicks: 76, money: {} }, method: METHOD }, revenue: revenue() });
  assert.equal(out.length, 2, "ranked work and revenue data");
  const t = text(out);
  assert.doesNotMatch(t, MONEY_MARK);
  assert.match(t, /Ranked work/);
  assert.match(t, /Revenue unknown \(clicks\)/);
  assert.match(t, /3 of 76 items/);
  assert.match(t, /\+80–160 clicks \/ 4 wks if it reaches the top 3/);
  assert.match(t, /about \+120/);
  assert.match(t, /Risk high: 45 clicks a month at stake/);
  assert.match(t, /Chance Google indexes it: 20% now, 60% after/);
  assert.match(t, /Revenue unknown: Google Analytics records no revenue for this site/);
  assert.match(t, /7 other items/);
  assert.doesNotMatch(t, /Worth money/);
  assert.equal(all(out[0], (n) => n["data-list"]).length, 1);
});

test("money in USD and clicks: two lists, no item in both, money only on the money list", () => {
  const P = load();
  const value = { basis: "page", per_click: 0.62, lo: 0.41, hi: 0.9, currency: "USD", sources: [{ source: "ga4", property: "properties/1" }] };
  const usd = [item({ id: "m1", value, money: 74.4, money_lo: 32.8, money_hi: 144, currency: "USD", list: "money" }),
    item({ id: "m2", value: { ...value, basis: "site_avg", sources: [{ source: "import", import_id: 3 }] }, money: 12.4, money_lo: 5.1,
      money_hi: 20.2, currency: "USD", list: "money", rank: 2 })];
  const clicks = [item({ id: "c1", site: "gearuptofit.com", url: "https://gearuptofit.com/x", strict: true }),
    item({ id: "c2", site: "gearuptofit.com", url: "https://gearuptofit.com/y", strict: true, rank: 2 })];
  const sites = { ...unknownSites, "example.com": { state: "ok", currency: "USD", per_click: 0.5, lo: 0.33, hi: 0.73, revenue: 500, orders: 20,
    clicks: 1000, window: { start: "2026-09-02", end: "2026-12-01", days: 90 }, sources: [{ source: "ga4", property: "properties/1" }], rho: 1.1, why: null } };
  const out = growth(P, { ranked: { money: { USD: usd }, clicks, no_estimate: 0, listed: { clicks: 2, money: { USD: 2 } }, method: METHOD },
    revenue: revenue({ sites }) });
  const lists = all(out[0], (n) => n["data-list"]);
  assert.deepEqual(lists.map((n) => n["data-list"]), ["money:USD", "clicks"]);
  const ids = lists.map((l) => all(l, (n) => n.tag === "article").map((a) => a["data-id"]));
  assert.deepEqual(ids, [["m1", "m2"], ["c1", "c2"]]);
  assert.equal(ids[0].filter((id) => ids[1].includes(id)).length, 0, "no item id in both lists");
  const [moneyText, clickText] = lists.map(text);
  assert.match(moneyText, /Worth money \(USD\)/);
  assert.match(moneyText, /\$33–\$144 \/ 4 wks/);
  assert.match(moneyText, /\$5–\$20 \/ 4 wks/, "both ends of a range read alike");
  assert.match(moneyText, /about \$74/);
  assert.match(moneyText, /GA4/);
  assert.match(moneyText, /import/);
  assert.match(moneyText, /site average/);
  assert.match(moneyText, /\+80–160 clicks/, "the click interval stays next to the money");
  assert.doesNotMatch(clickText, MONEY_MARK, "the clicks list never shows money");
  assert.match(text(out[1]), /\$500 from search in 90 days/, "the site's window total");
});

test("an item of a strict site carries the owner's-click chip; others do not", () => {
  const P = load();
  const clicks = [item({ id: "g1", site: "gearuptofit.com", strict: true }), item({ id: "e1", rank: 2 })];
  const out = growth(P, { ranked: { money: {}, clicks, no_estimate: 0, listed: { clicks: 2, money: {} }, method: METHOD } });
  const cards = all(out, (n) => n.tag === "article");
  assert.match(text(cards[0]), /Owner's click only/);
  assert.doesNotMatch(text(cards[1]), /Owner's click only/);
});

test("revenue data: GA4 state per site, the last imports with status and rows, the folder, and no amounts", () => {
  const P = load();
  const out = growth(P, { revenue: revenue() });
  assert.equal(out.length, 1, "revenue data alone");
  const t = text(out);
  assert.match(t, /Index-Engine-Revenue folder/);
  assert.match(t, /affiliate-nov\.csv\s+Imported/);
  assert.match(t, /412 rows · 2 rejected · 2026-11-01 to 2026-11-30/);
  assert.match(t, /bad\.csv\s+Rejected/);
  assert.match(t, /currency must be a 3-letter code/);
  assert.match(t, /Connected/);
  assert.match(t, /no revenue recorded/);
  assert.match(t, /No property found/);
  assert.match(t, /Revenue unknown/);
  assert.doesNotMatch(t, MONEY_MARK, "an import row shows no amount");
});

test("an import a newer file replaced whole reads so, in plain words", () => {
  const P = load();
  const imports = [{ id: "a", origin: "folder", name: "amazon-nov.csv", source: "amazon", rows: 30, rejected: 0, sites: ["example.com"],
    day_start: "2026-11-01", day_end: "2026-11-30", status: "replaced", error: null, replaced: 0, imported_at: "2026-12-01T06:10:00Z" }];
  const t = text(growth(P, { revenue: revenue({ imports }) }));
  assert.match(t, /amazon-nov\.csv\s+Replaced by a newer file/);
});

test("a site's page: the value line in plain words", () => {
  const P = load();
  const line = (V) => text(P.render("site", { site: "example.com", s: {}, summary: { revenue: { sites: { "example.com": V } } }, h }));
  assert.match(line(unknownSites["example.com"]), /^Revenue unknown: Google Analytics records no revenue/);
  assert.match(line({ state: "ok", currency: "EUR", per_click: 0.5, lo: 0.33, hi: 0.73, window: { days: 90 }, sources: [{ source: "import", import_id: 1 }] }),
    /about €0\.50 per search click \(90% range €0\.33 to €0\.73\), from your revenue files over 90 days\./);
  assert.match(line({ state: "zero", sources: [{ source: "ga4" }] }), /none came from search visitors/);
  assert.match(line({ state: "too_little_traffic", why: "only 99 search clicks in 90 days" }), /only 99 search clicks/);
  assert.equal(text(P.render("site", { site: "other.com", s: {}, summary: { revenue: { sites: {} } }, h })), "");
});

test("revenue from files that cover part of the 90 days never reads as 90 days of revenue", () => {
  const P = load();
  const V = { state: "ok", currency: "EUR", per_click: 0.5, lo: 0.33, hi: 0.73, revenue: 150, clicks: 900,
    window: { start: "2026-09-03", end: "2026-12-01", days: 90 }, sources: [{ source: "amazon", import_id: "i1" }], coverage: { amazon: 30 } };
  const line = text(P.render("site", { site: "example.com", s: {}, summary: { revenue: { sites: { "example.com": V } } }, h }));
  assert.match(line, /from your revenue files over the days the data covers \(revenue files: amazon 30 of 90 days\)\./);
  assert.doesNotMatch(line, /over 90 days/);
  const t = text(growth(P, { revenue: revenue({ sites: { "example.com": V } }) }));
  assert.match(t, /€150 from search on the days your data covers \(revenue files: amazon 30 of 90 days\)/);
  assert.doesNotMatch(t, /in 90 days/);
  const whole = { ...V, coverage: { amazon: 90 } };
  assert.match(text(growth(P, { revenue: revenue({ sites: { "example.com": whole } }) })), /€150 from search in 90 days/);
});

test("a known small amount never reads as zero", () => {
  const P = load();
  const value = { basis: "site_avg", per_click: 0.004, lo: 0.002, hi: 0.009, currency: "EUR", sources: [{ source: "import", import_id: 1 }] };
  const usd = [item({ id: "s1", value, money: 0.45, money_lo: 0.1, money_hi: 0.45, currency: "EUR", list: "money" }),
    item({ id: "s2", value, money: 4.1, money_lo: 0.3, money_hi: 12.4, currency: "EUR", list: "money", rank: 2 }),
    item({ id: "s3", value, money: 0.004, money_lo: 0.001, money_hi: 0.008, currency: "EUR", list: "money", rank: 3 })];
  const t = text(growth(P, { ranked: { money: { EUR: usd }, clicks: [], no_estimate: 0, listed: { clicks: 0, money: { EUR: 3 } }, method: METHOD } }));
  assert.match(t, /€0\.10–€0\.45 \/ 4 wks/);
  assert.match(t, /about €0\.45/);
  assert.match(t, /€0\.30–€12\.40 \/ 4 wks/, "a range whose top is 10 or more keeps the cents of a bottom below 1");
  assert.match(t, /€0\.001–€0\.008 \/ 4 wks/);
  assert.match(t, /about €0\.004/);
  assert.doesNotMatch(t, /€0(?![.\d])/, "no known amount shows as €0");
  const line = text(P.render("site", { site: "example.com", s: {}, summary: { revenue: { sites: { "example.com": {
    state: "ok", currency: "EUR", per_click: 0.004, lo: 0.0021, hi: 0.0093, window: { days: 90 }, sources: [{ source: "import", import_id: 1 }] } } } }, h }));
  assert.match(line, /about €0\.004 per search click \(90% range €0\.0021 to €0\.0093\)/);
});

test("an item with money but a missing currency is never shown as money", () => {
  const P = load();
  const odd = item({ id: "x1", money: 10, money_lo: 5, money_hi: 15, value: { basis: "page", sources: [] } });
  const out = growth(P, { ranked: { money: { usd: [odd] }, clicks: [odd], no_estimate: 0, method: METHOD } });
  assert.doesNotMatch(text(out), MONEY_MARK);
  assert.deepEqual(all(out, (n) => n["data-list"]).map((n) => n["data-list"]), ["clicks"], "a malformed currency key draws no list");
});

test("index.html loads value-ui.js after panels.js and before app.js", () => {
  const html = pub("index.html");
  const at = (s) => html.indexOf(s);
  assert.ok(at('<script src="/value-ui.js" defer></script>') > at('<script src="/panels.js" defer></script>'));
  assert.ok(at('<script src="/value-ui.js" defer></script>') < at('<script src="/app.js" defer></script>'));
  assert.equal(at("<!-- slot:value-ui -->"), -1);
});
