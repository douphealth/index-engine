"use strict";
// public/keywords-ui.js: the topic kinds' cards on Growth (split_topic, fan_out, topic_gap), the Topics table on a
// site's page and the "not enough Google clicks" note, against the contract shapes of the opportunities part
// (shared contracts 3d). Loaded with panels.js in a fresh context with a small stand-in DOM.
const test = require("node:test"), assert = require("node:assert/strict");
const fs = require("node:fs"), vm = require("node:vm"), path = require("node:path");
const pub = (f) => fs.readFileSync(path.join(__dirname, "../public", f), "utf8");
const n = (x) => Number(x).toLocaleString();          // the machine's own number format, as the page uses

class Node_ {
  constructor(tag) { this.tag = tag; this.kids = []; this.attrs = {}; this.parent = null; this.listeners = {}; this.text = ""; }
  get textContent() { return this.text + this.kids.map((k) => (typeof k === "string" ? k : k.textContent)).join(""); }
  set textContent(v) { this.kids = []; this.text = String(v); }
  append(...nodes) { for (const n of nodes) { if (n instanceof Node_) n.parent = this; this.kids.push(n); } }
  remove() { if (this.parent) this.parent.kids = this.parent.kids.filter((k) => k !== this); this.parent = null; }
  click() { for (const fn of this.listeners.click || []) fn({}); }
  all(pred) { const out = []; const walk = (n) => { if (!(n instanceof Node_)) return; if (pred(n)) out.push(n); n.kids.forEach(walk); }; walk(this); return out; }
}
// The same rules as app.js h(): text through textContent, never an unsafe href.
function h(tag, attrs = {}, ...kids) {
  const el = new Node_(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "text") el.textContent = v;
    else if (k.startsWith("on")) (el.listeners[k.slice(2)] ||= []).push(v);
    else if (k === "href" && !/^(https?:|#|\/)/i.test(String(v))) continue;
    else el.attrs[k] = v;
  }
  for (const c of kids.flat()) if (c !== null && c !== undefined && c !== false) el.append(c instanceof Node_ ? c : String(c));
  return el;
}

function load() {
  const errors = [];
  const ctx = vm.createContext({ console: { error: (...a) => errors.push(a) }, URL, Promise });
  vm.runInContext(pub("panels.js"), ctx, { filename: "panels.js" });
  vm.runInContext(pub("keywords-ui.js"), ctx, { filename: "keywords-ui.js" });
  return { P: ctx.IEPanels, errors };
}
const S = "plants.example", U = `https://${S}`;
const SPLIT = { kind: "split_topic", topic: "a1b2c3d4e5", head: "mouse droppings", impr: 898, gain: null, engines: { bing: 898 },
  pages: [{ url: `${U}/mouse-droppings/`, title: "Mouse Droppings", impr: 566, share: 0.63, pos: 6.2, n_queries: 14, clicks: 3 },
    { url: `${U}/how-to-remove-mice-droppings-safely/`, title: "", impr: 260, share: 0.29, pos: 8.9, n_queries: 6, clicks: 0 }],
  led: { [`${U}/mouse-droppings/`]: ["mouse droppings"] }, advice: "Pick one main page." };
const FAN = { kind: "fan_out", url: `${U}/monstera-yellow-leaves/`, title: "Monstera Yellow Leaves", topic: "f00", head: "monstera yellow leaves",
  impr: 167, pos: 7.4, gain: null, missing: [{ word: "snake", example_query: "snake plant yellow leaves", impr: 22 }],
  unheaded: [{ word: "watering", example_query: "monstera yellow leaves watering", impr: 18 }],
  questions: [{ query: "why are my monstera leaves turning yellow", impr: 9, pos: 8 }], text_read: true, advice: "Add headings." };
const GAP = { kind: "topic_gap", topic: "g00", head: "making diy terrariums", impr: 116, pos: 41.0, state: "no_page", engines: { google: 116 },
  closest: { url: `${U}/terrarium-building-for-beginners/`, title: "Terrarium Building for Beginners", pos: 41 }, section: null,
  queries: [{ query: "making diy terrariums", impr: 60, clicks: 0, pos: 41 }, { query: "diy terrariums for beginners", impr: 30, clicks: 0, pos: 38 },
    { query: "aking diy terrariums", impr: 14, clicks: 0, pos: 44 }, { query: "diy terrarium ideas", impr: 12, clicks: 0, pos: 44 }],
  gain: null, advice: "Decide between a section and a new page. Nothing is created automatically; a new page is your decision." };

test("the three kinds are named for the Growth filter", () => {
  const { P } = load();
  assert.equal(P.kindLabel("split_topic")[0], "Two pages share one topic");
  assert.equal(P.kindLabel("fan_out")[0], "Searchers ask what the page doesn't say");
  assert.equal(P.kindLabel("topic_gap")[0], "Topic without its own page");
});

test("split_topic: each page with its share, position and searches; impressions, never clicks", () => {
  const { P } = load();
  const card = P.card("split_topic", SPLIT, { h, site: S });
  const t = card.textContent;
  assert.match(t, /Topic “mouse droppings”/);
  assert.match(t, /63% of the topic · position 6 · 14 searches/);
  assert.match(t, /29% of the topic · position 9 · 6 searches/);
  assert.match(t, /898 impressions in about 4 weeks/);
  assert.match(t, /clicks not estimated/);
  assert.doesNotMatch(t, /≈ \+/, "no click estimate");
  const links = card.all((n) => n.tag === "a").map((a) => a.attrs.href);
  assert.deepEqual(links, SPLIT.pages.map((p) => p.url));
  assert.match(t, /\/how-to-remove-mice-droppings-safely\//, "a page without a title shows its path");
});

test("fan_out: missing words with an example, words under no heading, questions, and the text-not-read note", () => {
  const { P } = load();
  let t = P.card("fan_out", FAN, { h, site: S }).textContent;
  assert.match(t, /Words the page never says“snake”  as in “snake plant yellow leaves”, 22 impressions/);
  assert.match(t, /In the text but under no heading“watering”/);
  assert.match(t, /Questions searchers ask“why are my monstera leaves turning yellow”/);
  assert.doesNotMatch(t, /Text not read/);
  t = P.card("fan_out", { ...FAN, text_read: false, unheaded: [], questions: [] }, { h, site: S }).textContent;
  assert.match(t, /Words the title and main heading never say/);
  assert.match(t, /Text not read for this site: only the title and main heading were compared\./);
});

test("topic_gap: state chip, closest page, section, searches, and always the 'your decision' line", () => {
  const { P } = load();
  const line = "Nothing is created automatically; a new page is your decision.";
  const card = P.card("topic_gap", { ...GAP, advice: "" }, { h, site: S });
  const t = card.textContent;
  assert.match(t, /No page covers it/);
  assert.match(t, /Closest page: Terrarium Building for Beginners  position 41/);
  assert.match(t, /“making diy terrariums”  position 41, 60 impressions/);
  assert.match(t, /1 more search/);
  assert.ok(card.all((n) => n.textContent === line).length >= 1, "the fixed line, even without advice");
  const sec = P.card("topic_gap", { ...GAP, state: "section_only", section: { url: `${U}/mouse-life-cycle/`, heading: "What is the mouse gestation period?" } }, { h, site: S });
  assert.match(sec.textContent, /Only a section covers it/);
  assert.match(sec.textContent, /Section: “What is the mouse gestation period\?” on \/mouse-life-cycle\//);
  assert.ok(sec.textContent.includes(line));
});

const clusters = (n) => Array.from({ length: n }, (_, i) => ({ id: `c${i}`, head: `topic ${i}`, impr: 1000 - i, clicks: 0, n_queries: 3 + i,
  n_pages: 2, core: ["topic"], lead: `${U}/p${i}/`, lead_title: `Page ${i}`, lead_pos: 7.6, gain: 1.2,
  pages: [{ url: `${U}/p${i}/`, impr: 900, share: 0.9, pos: 7.6, n_queries: 3, clicks: 0 }], queries: [{ query: `topic ${i}`, impr: 500, clicks: 0, pos: 7.1, src: "google" }] }));
const flush = () => new Promise((r) => setImmediate(r));

test("site page: a collapsible Topics table from the opportunities part, 20 at a time", async () => {
  const { P } = load();
  const asked = [];
  const loadSite = (site, part) => { asked.push([site, part]); return Promise.resolve({ opportunities: { items: [], clusters: clusters(33) } }); };
  const s = { site: S, opportunities: { topics: 33, topics_impr: 12345 } };
  const [box] = P.render("site", { site: S, s, summary: {}, h, loadSite, params: {} });
  await flush();
  assert.deepEqual(asked, [[S, "opportunities"]]);
  const det = box.all((n) => n.tag === "details")[0];
  assert.ok(det, "collapsible");
  assert.ok(det.textContent.includes(`Topics: 33 groups of related searches (${n(12345)} impressions in about 4 weeks)`));
  const rows = () => box.all((n) => n.tag === "tbody")[0].kids.length;
  assert.equal(rows(), 20);
  const head = box.all((n) => n.tag === "th").map((n) => n.textContent);
  assert.deepEqual(head, ["Topic", "Searches", "Impressions", "Leading page", "Its position", "Pages"]);
  const first = box.all((n) => n.tag === "tbody")[0].kids[0].textContent;
  assert.equal(first, `topic 03${n(1000)}Page 082`);
  const more = box.all((n) => n.tag === "button")[0];
  assert.equal(more.textContent, "Show 13 more");
  more.click();
  assert.equal(rows(), 33);
  assert.equal(box.all((n) => n.tag === "button").length, 0, "the button goes once everything is shown");
});

test("an old part without topics renders nothing new and fetches nothing", async () => {
  const { P } = load();
  let asked = 0;
  const loadSite = () => { asked++; return Promise.resolve({ opportunities: { items: [] } }); };
  assert.deepEqual([...P.render("site", { site: S, s: { site: S, opportunities: { close_to_top: 3 } }, h, loadSite })], []);
  assert.equal(asked, 0);
  const [box] = P.render("site", { site: S, s: { site: S, opportunities: { topics: 4 } }, h, loadSite });
  await flush();
  assert.equal(box.kids.length, 0, "the part has no clusters: nothing drawn");
  assert.deepEqual([...P.render("growth", { sites: [{ site: S, opportunities: { close_to_top: 1 } }], h })], []);
});

test("Growth: sites whose Google clicks are too few to judge click-through", () => {
  const { P } = load();
  const sites = [{ site: "a.example", opportunities: { ctr_insufficient: ["google"], ctr_clicks: { google: 12 }, topics: 7 } },
    { site: "b.example", opportunities: { ctr_insufficient: ["bing"], ctr_clicks: { google: 400, bing: 3 }, topics: 2 } },
    { site: "c.example", opportunities: { ctr_insufficient: ["google", "bing"], ctr_clicks: { google: 1, bing: 0 } } }];
  const [card] = P.render("growth", { summary: {}, sites, h, loadSite: () => null });
  const t = card.textContent;
  assert.match(t, /a\.example: Not enough Google clicks to judge click-through \(12 clicks in 4 weeks\) · 7 topics/);
  assert.match(t, /c\.example: Not enough Google clicks to judge click-through \(1 click in 4 weeks\) · no topics yet/);
  assert.doesNotMatch(t, /b\.example/);
});

test("what searchers typed is text, never markup", async () => {
  const { P } = load();
  const evil = "<script>alert(1)</script>";
  const card = P.card("fan_out", { ...FAN, head: evil, missing: [{ word: evil, example_query: evil, impr: 5 }], questions: [{ query: evil, impr: 5, pos: 3 }] }, { h, site: S });
  assert.ok(card.textContent.includes(`“${evil}”`));
  assert.equal(card.all((n) => n.tag === "script").length, 0);
  const gap = P.card("topic_gap", { ...GAP, head: evil, closest: { url: "javascript:alert(1)", title: evil, pos: 3 } }, { h, site: S });
  assert.equal(gap.all((n) => n.tag === "a").length, 0, "no link for a non-https address");
  const loadSite = () => Promise.resolve({ opportunities: { clusters: [{ ...clusters(1)[0], head: evil, lead_title: evil }] } });
  const [box] = P.render("site", { site: S, s: { opportunities: { topics: 1 } }, h, loadSite });
  await flush();
  assert.ok(box.textContent.includes(evil));
  assert.equal(box.all((n) => n.tag === "script").length, 0);
});

test("a broken item is one muted line, not a broken page", () => {
  const { P, errors } = load();
  const card = P.card("split_topic", { kind: "split_topic", pages: [null] }, { h, site: S });
  assert.equal(card.textContent, "split_topic could not be shown");
  assert.equal(errors.length, 1);
});

test("index.html loads keywords-ui.js in its slot, deferred", () => {
  const lines = pub("index.html").split(/\r?\n/);
  assert.equal(lines.filter((l) => l === '<script src="/keywords-ui.js" defer></script>').length, 1);
  const i = lines.indexOf('<script src="/keywords-ui.js" defer></script>');
  assert.ok(i > lines.indexOf('<script src="/panels.js" defer></script>') && i < lines.indexOf('<script src="/app.js" defer></script>'));
});
