"use strict";
// public/panels.js, the registry the v3 area modules (diagnosis-ui.js, aeo-ui.js, keywords-ui.js, value-ui.js,
// learning-ui.js) add their parts through, and the guarded slots in app.js and index.html that call it.
// Part 1 loads panels.js alone in a fresh context. Part 2 runs app.js in the stand-in browser of app-views.test.cjs
// (its setup, up to its first test) with panels.js loaded and one panel in every slot.
const test = require("node:test"), assert = require("node:assert/strict");
const fs = require("node:fs"), vm = require("node:vm"), path = require("node:path");
const pub = (f) => fs.readFileSync(path.join(__dirname, "../public", f), "utf8");
const SLOTS = ["growth", "site", "siteRow", "urlDetail", "plan", "results"];
const AREAS = ["diagnosis", "aeo", "keywords", "value", "learning"];

/* ------------------------------------------------------------------ part 1: the registry alone */
function fresh() {
  const errors = [];
  const ctx = vm.createContext({ console: { error: (...a) => errors.push(a) } });      // no document: nothing at load needs one
  vm.runInContext(pub("panels.js"), ctx, { filename: "panels.js" });
  return { P: ctx.IEPanels, errors };
}
const h = (tag, attrs = {}, ...kids) => ({ tag, ...attrs, kids: kids.flat() });

test("panels.js loads without a page and offers the six slots", () => {
  const { P } = fresh();
  assert.deepEqual([...P.SLOTS], SLOTS);
  assert.ok(Object.isFrozen(P) && Object.isFrozen(P.SLOTS));
  for (const slot of SLOTS) assert.deepEqual([...P.render(slot, { h })], [], `${slot} is empty until a module registers`);
});

test("panels render in id order, whatever the order they registered in", () => {
  const { P } = fresh();
  for (const id of ["b-second", "c-third", "a-first"]) P.register("site", id, (ctx) => ctx.h("div", { text: id }));
  P.register("site", "d-none", () => null);
  P.register("site", "e-two", (ctx) => [ctx.h("p", { text: "e1" }), null, ctx.h("p", { text: "e2" })]);
  assert.deepEqual(Array.from(P.render("site", { h }), (n) => n.text), ["a-first", "b-second", "c-third", "e1", "e2"]);
  assert.deepEqual([...P.render("plan", { h })], [], "other slots are untouched");
});

test("a panel that throws is one muted line and the others still render", () => {
  const { P, errors } = fresh();
  P.register("results", "a", (ctx) => ctx.h("div", { text: "before" }));
  P.register("results", "broken", () => { throw new Error("boom"); });
  P.register("results", "c", (ctx) => ctx.h("div", { text: "after" }));
  const out = P.render("results", { h });
  assert.equal(out.length, 3);
  assert.deepEqual(Array.from(out, (n) => n.text), ["before", "broken could not be shown", "after"]);
  assert.equal(out[1].class, "muted small");
  assert.equal(errors.length, 1);
  assert.match(String(errors[0][0]), /broken/);
});

test("an unknown slot, a duplicate id, a missing id or a non-function is refused", () => {
  const { P } = fresh();
  const fn = () => null;
  assert.throws(() => P.register("sidebar", "x", fn), /unknown slot/);
  P.register("growth", "x", fn);
  assert.throws(() => P.register("growth", "x", fn), /duplicate/);
  assert.throws(() => P.register("growth", "", fn), /id/);
  assert.throws(() => P.register("growth", "y", "not a function"), /function/);
  assert.deepEqual([...P.render("nowhere", { h })], [], "rendering an unknown slot draws nothing");
});

test("opportunity cards and kind labels", () => {
  const { P } = fresh();
  assert.equal(P.card("topic_gap", { kind: "topic_gap" }, { h }), null, "no renderer: the page's own card");
  P.registerCard("topic_gap", (item, ctx) => ctx.h("article", { text: `gap ${item.head}` }));
  assert.equal(P.card("topic_gap", { head: "tents" }, { h }).text, "gap tents");
  assert.throws(() => P.registerCard("topic_gap", () => null), /duplicate/);
  P.registerCard("fan_out", () => { throw new Error("bad item"); });
  assert.equal(P.card("fan_out", {}, { h }).text, "fan_out could not be shown");
  P.registerCard("nothing", () => undefined);
  assert.equal(P.card("nothing", {}, { h }), null, "a renderer that draws nothing leaves the page's own card");

  assert.equal(P.kindLabel("topic_gap"), null);
  P.registerKind("topic_gap", "Topics you do not cover", "Searches with demand and no page of yours.");
  assert.deepEqual([...P.kindLabel("topic_gap")], ["Topics you do not cover", "Searches with demand and no page of yours."]);
  P.registerKind("split_topic", "One topic, many pages");
  assert.deepEqual([...P.kindLabel("split_topic")], ["One topic, many pages", ""]);
  P.kindLabel("topic_gap")[0] = "changed";
  assert.equal(P.kindLabel("topic_gap")[0], "Topics you do not cover", "callers get a copy");
  assert.throws(() => P.registerKind("x", ""), /label/);
});

/* ------------------------------------------------------------------ the page: slot lines and guarded calls */
test("index.html loads panels.js just before guide.js and keeps one slot per area module, open or filled, apart", () => {
  const html = pub("index.html");
  const lines = html.split(/\r?\n/);
  const at = (needle) => lines.findIndex((l) => l === needle);
  const panels = at('<script src="/panels.js" defer></script>');
  assert.ok(panels > 0, "the panels.js tag, deferred");
  assert.equal(lines[panels + 1], '<script src="/guide.js" defer></script>');
  const app = at('<script src="/app.js" defer></script>');
  let open = 0;
  for (const area of AREAS) {
    // Open: the slot line F placed. Filled: the area package replaced it with its deferred script tag, in the same place.
    const slot = `<!-- slot:${area}-ui -->`, tag = `<script src="/${area}-ui.js" defer></script>`;
    const count = lines.filter((l) => l === slot).length + lines.filter((l) => l === tag).length;
    assert.equal(count, 1, `${area}: one slot line or one script tag`);
    const line = lines.includes(slot) ? slot : tag;
    if (line === slot) open += 1;
    const i = at(line);
    assert.ok(i > panels && i < app, `${line} sits after panels.js and before app.js, so a module registers before the first view`);
    assert.equal(lines[i - 1], "", `${line} has a blank line before it`);
    assert.equal(lines[i + 1], "", `${line} has a blank line after it`);
  }
  assert.equal((html.match(/<!-- slot:/g) || []).length, open, "no other slot lines");
});

test("app.js asks each slot once, always behind the IEPanels guard", () => {
  const src = pub("app.js");
  for (const slot of SLOTS) {
    assert.equal(src.split(`globalThis.IEPanels ? IEPanels.render("${slot}", `).length - 1, 1, slot);
  }
  assert.equal(src.split("const c = globalThis.IEPanels && IEPanels.card(x.kind, x, ctx); if (c) return c;").length - 1, 1);
  const bare = src.split("\n").filter((l) => /IEPanels\./.test(l) && !/globalThis\.IEPanels (\?|&&) /.test(l));
  assert.deepEqual(bare, [], "every call is guarded");
});

/* ------------------------------------------------------------------ part 2: app.js with panels in every slot */
function harness() {
  const src = fs.readFileSync(path.join(__dirname, "app-views.test.cjs"), "utf8");
  const end = src.indexOf('\ntest("');
  assert.ok(end > 0, "app-views.test.cjs still sets up its stand-in browser before its first test");
  return new Function("require", "__dirname", `${src.slice(0, end)}
return { A, NET, app, text, go, reload, settle, button, siteTable };`)(require, __dirname);
}
const B = harness();
vm.runInThisContext(pub("panels.js"), { filename: "panels.js" });
const seen = Object.fromEntries(SLOTS.map((s) => [s, []]));
for (const slot of SLOTS) {
  IEPanels.register(slot, "zz-probe", (ctx) => {
    seen[slot].push(ctx);
    return ctx.h("div", { class: "card", text: `probe:${slot}` });
  });
}
IEPanels.register("results", "aa-broken", () => { throw new Error("boom"); });
IEPanels.registerKind("topic_gap", "Topics you do not cover", "Searches with demand and no page of yours.");
IEPanels.registerKind("fan_out", "One page, many questions", "");
IEPanels.registerCard("topic_gap", (x, ctx) => ctx.h("article", { class: "qcard", text: `gap card ${x.head} on ${ctx.site}` }));
const SITE = "frenchyfab.com";
const realError = console.error;

test("every slot draws its panels where the contract says, with the contract's context", async () => {
  const errors = [];
  console.error = (...a) => errors.push(a.map(String).join(" "));
  try {
    await B.reload((summary) => {
      const s = summary.sites.find((x) => x.site === SITE);
      s.opportunities = { pairs: 12, searches: 3, gain: 40, close_to_top: 1, coverage: {} };
      delete s.table_at;                            // the opportunities come with the full table
    });
    const items = [
      { kind: "close_to_top", src: "google", url: `https://${SITE}/ok/`, title: "OK", pos: 6, impr: 300, clicks: 4, gain: 12, advice: "Answer it.", queries: [] },
      { kind: "topic_gap", src: "google", head: "tents", gain: null, impr: 90 },
      { kind: "fan_out", src: "bing", url: `https://${SITE}/new/`, title: "New", pos: 9, impr: 50, clicks: 1, gain: 3, advice: "Split it.", queries: [] },
      { kind: "mystery", src: "google", url: `https://${SITE}/x/`, title: "X", pos: 9, impr: 5, clicks: 0, gain: 1, advice: "", queries: [] },
    ];
    B.NET.override[`GET /api/data/site/${SITE}`] = async () => ({ status: 200, ok: true,
      headers: { get: (k) => ({ "content-type": "application/json", etag: '"t-opp"' })[k.toLowerCase()] || null },
      json: async () => ({ ...B.siteTable(SITE), opportunities: { items } }) });

    let t = await B.go(`#/growth?site=${SITE}`);
    assert.match(t, /probe:growth/);
    assert.ok(t.indexOf("probe:growth") > t.indexOf("Crawler access evidence"), "after the crawler-access card");
    const g = seen.growth.at(-1);
    assert.deepEqual(Object.keys(g).sort(), ["h", "loadSite", "site", "sites", "summary"]);
    assert.equal(typeof g.h, "function");
    assert.match(t, /gap card tents on frenchyfab\.com/, "a module's card replaces the page's own for its kind");
    assert.match(t, /Topics you do not cover 1/, "a module's kind gets a filter with its label");
    assert.match(t, /One page, many questions/, "a named kind without a card is drawn by the page with its label");
    assert.doesNotMatch(t, /mystery/, "a kind nobody names has no filter of its own");

    t = await B.go(`#/site/${SITE}`);
    assert.match(t, /probe:site/);
    assert.ok(t.indexOf("probe:site") > t.indexOf("Internal links to add") || !/Internal links to add/.test(t), "after the existing sections");
    const s = seen.site.at(-1);
    assert.equal(s.site, SITE);
    assert.equal(s.s.site, SITE);
    assert.ok(s.summary && s.params && typeof s.loadSite === "function");
    const row = B.app().querySelectorAll("tr.click")[0];
    await row.click(); await B.settle();
    assert.match(B.text(), /probe:siteRow/);
    const r = seen.siteRow.at(-1);
    assert.equal(r.site, SITE);
    assert.equal(r.row.url, row.querySelector(".u").textContent, "row is keyed by the table's columns");
    assert.ok("bucket" in r.row && "checked_at" in r.row);

    await B.go(`#/pages?site=${SITE}`);
    const head = B.app().querySelectorAll("article.qcard button")[0];
    await head.click(); await B.settle();
    t = B.text();
    assert.match(t, /probe:urlDetail/);
    assert.ok(t.indexOf("probe:urlDetail") > t.indexOf("Bing clicks / pulled") && t.indexOf("probe:urlDetail") < t.indexOf("Follow-up:"), "at the end of the facts");
    assert.equal(seen.urlDetail.at(-1).site, SITE);
    assert.equal(typeof seen.urlDetail.at(-1).row.url, "string");

    await B.go("#/plan");
    const how = B.app().querySelectorAll("details").find((d) => /How estimates work/.test(d.textContent));
    assert.ok(how && /probe:plan/.test(how.textContent), "inside 'How estimates work'");
    assert.deepEqual(Object.keys(seen.plan.at(-1)).sort(), ["h", "summary"]);

    t = await B.go("#/results");
    assert.match(t, /aa-broken could not be shown/);
    assert.match(t, /probe:results/, "a panel that throws leaves the others and the page");
    assert.match(t, /Links to pages that already rank/);
    assert.ok(t.trimEnd().endsWith("probe:results"), "at the end of Results");
    assert.equal(errors.filter((e) => /aa-broken/.test(e)).length, 1);
  } finally {
    console.error = realError;
    delete B.NET.override[`GET /api/data/site/${SITE}`];
  }
});
