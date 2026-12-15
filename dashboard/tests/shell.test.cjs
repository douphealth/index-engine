"use strict";
// The frame around every page: the phone tab bar and the side menu reach every page, "Search or jump" finds pages,
// websites and actions, the app installs on a phone, sign-in returns to the page that was asked for, and the service
// worker shows the dashboard's notifications.
const test = require("node:test"), assert = require("node:assert/strict");
const fs = require("node:fs"), vm = require("node:vm"), path = require("node:path");
const pub = (f) => fs.readFileSync(path.join(__dirname, "../public", f), "utf8");
vm.runInThisContext(pub("shell.js") + "\n;globalThis.ShellModel = ShellModel;");
const M = globalThis.ShellModel;
const html = pub("index.html"), app = pub("app.js") + pub("routes.js");   // views live in both
const SITES = ["micegoneguide.com", "gearuptofit.com", "gearuptogrow.com", "tenderatlas.shop"];
const labels = (text, sites = SITES) => M.match(M.entries(sites), text).map((e) => e.label);

test("the phone tab bar has the five sections, with the Today and Actions badges", () => {
  const bar = html.match(/<nav class="tabbar" id="tabbar"[^>]*>([\s\S]*?)<\/nav>/);
  assert.ok(bar, "index.html has <nav id='tabbar'>");
  const tabs = [...bar[1].matchAll(/<a href="([^"]+)" data-tab="([a-z]+)">/g)].map((m) => [m[1], m[2]]);
  assert.deepEqual(tabs, [["#/", "today"], ["#/sites", "sites"], ["#/growth", "growth"], ["#/actions", "actions"], ["#/activity", "activity"]]);
  assert.match(bar[1], /data-tab="actions">[\s\S]*?<span>Decisions<\/span><span class="badge soft" id="b-approvals">/, "the waiting count sits on Actions");
  assert.ok(bar[1].includes('id="b-today"') && bar[1].includes('id="b-approvals"'));
  assert.deepEqual(tabs, M.WORKSPACES.map(g => [g.href, g.key]));
  const desktop = html.match(/<nav class="cc-workspaces" id="primary-tabs"[^>]*>([\s\S]*?)<\/nav>/)[1];
  assert.deepEqual([...desktop.matchAll(/<a href="([^"]+)" data-workspace="([a-z]+)">/g)].map(m => [m[1], m[2]]), tabs);
  assert.match(html, /<details class="cc-tool-directory"><summary>All tools &amp; settings<\/summary>/);
});

test("the side menu has the same five groups, and links exactly the pages they list", () => {
  const groups = [...html.matchAll(/<section class="nav-group" data-g="([a-z]+)">\s*<button class="nav-label" type="button" aria-expanded="true" aria-controls="ng-([a-z]+)"><span>([^<]+)<\/span>/g)];
  assert.deepEqual(groups.map((g) => [g[1], g[3]]), M.GROUPS.map((g) => [g.key, g.label]));
  for (const [, g, ctl] of groups) assert.equal(g, ctl);
  const linked = [...html.matchAll(/<a href="([^"]+)" data-r="([a-z]*)">/g)].map((m) => [m[1], m[2]]);
  const want = M.GROUPS.flatMap((g) => g.items.map(([, href, r]) => [href.replace(/&/g, "&amp;"), r]));
  assert.deepEqual(linked, want);
  assert.equal(new Set(linked.map((x) => x[1])).size, linked.length, "a page is in the menu twice");
  for (const g of M.GROUPS) {
    const block = html.split(`<div class="nav-items" id="ng-${g.key}">`)[1].split("</div>")[0];
    for (const [label] of g.items) assert.ok(block.includes(`<span class="t">${label.replace("&", "&amp;")}</span>`), `${label} sits in ${g.label}`);
  }
});

test("every old route stays reachable from the menu, and the new ones are there", () => {
  const routed = (app.match(/const route = (\[[^\]]+\])\.includes\(asked\)/) || [])[1];
  const old = routed ? JSON.parse(routed) : ["site", "overview", "recovery", "revival", "growth", "results", "plan", "links", "alerts", "requests", "fixes",
    "runs", "connections", "settings", "prune", "crawl"];
  const menu = new Set(M.GROUPS.flatMap((g) => g.items.map(([, , r]) => r)));
  for (const r of old.filter((x) => x !== "site")) assert.ok(menu.has(r), `#/${r} is in the menu`);
  for (const r of ["actions", "cleanups", "sites", "activity", "pages"]) assert.ok(html.includes(`href="#/${r}"`), `#/${r} is linked`);
  assert.ok(menu.has("actions"), "the Decision Center is in the menu");
  assert.ok(M.PAGES.some(([label, href]) => label === "Approvals" && href === "#/approvals"), "#/approvals stays reachable from Search or jump");
  assert.ok(!html.includes('href="/workspace"'), "Pages replaces the old /workspace link");
});

test("each route lights up its tab and its menu entry", () => {
  const cases = { "": "today", actions: "actions", prune: "actions", cleanups: "actions", links: "actions", requests: "actions", fixes: "actions", approvals: "actions",
    sites: "sites", site: "sites", pages: "sites", growth: "growth", recovery: "growth", revival: "growth", crawl: "growth", plan: "growth",
    activity: "activity", runs: "activity", alerts: "activity", results: "activity", overview: "activity",
    settings: "activity", connections: "activity", "no-such-page": "today" };
  for (const [route, tab] of Object.entries(cases)) assert.equal(M.tabFor(route), tab, route);
  const r = M.routeOf("#/prune?site=mysticaldigits.com");
  assert.deepEqual([r.route, r.params.get("site")], ["prune", "mysticaldigits.com"]);
  assert.deepEqual([M.routeOf("#/site/a.com").route, M.routeOf("#/site/a.com").arg, M.routeOf("").route], ["site", "a.com", ""]);
  assert.equal(M.sideFor("site", new URLSearchParams()), "sites");
  assert.equal(M.sideFor("settings", new URLSearchParams("section=notifications")), "notifications");
  assert.equal(M.sideFor("settings", new URLSearchParams()), "settings");
  assert.equal(M.sideFor("nonsense", new URLSearchParams()), "");
  assert.equal(M.sideFor("actions", new URLSearchParams("key=prune:a.com")), "actions");
});

test("the ids the views look up are all in the page, once", () => {
  for (const id of ["tabs", "tabbar", "status-chip", "b-today", "b-approvals", "b-alerts", "b-links", "b-prune", "b-crawl", "logout", "app", "run-dlg",
    "run-form", "run-site", "run-nosubmit", "run-force", "run-dry", "run-cancel", "page-title", "side", "side-shade", "side-status", "menu-btn", "theme-btn",
    "jump-btn", "jump-btn-top", "jump-dlg", "jump-input", "jump-list"]) {
    assert.equal(html.split(`id="${id}"`).length - 1, 1, `id="${id}" must be in index.html exactly once`);
  }
  const header = html.match(/<header class="top">([\s\S]*?)<\/header>/)[1];
  assert.match(header, /<a id="status-chip" class="status-chip" href="#\/"/, "the status chip links to Today");
  assert.ok(!/<button[^>]*id="run-btn"(?![^>]*hidden)/.test(header), "Run now is not a header button any more");
});

test("the page keeps to the content security policy and loads its scripts in order", () => {
  for (const page of [html, pub("login.html")]) {
    assert.equal(/<script(?![^>]*\bsrc=)[^>]*>/.test(page), false, "inline <script>");
    assert.equal(/<style[\s>]/.test(page), false, "inline <style>");
    assert.equal(/\sstyle=/.test(page), false, "style attribute");
    assert.equal(/\son[a-z]+=/.test(page), false, "inline event handler");
  }
  const at = (f) => { const re = new RegExp(`src="/${f.replaceAll(".", "\\.")}(?:\\?[^"]*)?"`); const m = re.exec(html); assert.ok(m, `Missing script: ${f}`); return m.index; };
  assert.ok(at("theme.js") < at("app.js"), "the theme is applied before the app draws");
  assert.ok(at("guide.js") < at("app.js") && at("ops.js") < at("app.js"));
  assert.ok(at("app.js") < at("today.js") && at("today.js") < at("notify.js") && at("notify.js") < at("shell.js"), "today.js and notify.js load after app.js");
});

test("the app can be installed: manifest, theme colour, icons", () => {
  assert.ok(html.includes('<link rel="manifest" href="/manifest.webmanifest" crossorigin="use-credentials">'));
  assert.ok(html.includes('<meta name="theme-color"'));
  assert.ok(html.includes('<link rel="apple-touch-icon" href="/apple-touch-icon.png">'));
  assert.match(html, /<meta name="viewport" content="[^"]*viewport-fit=cover/);
  const m = JSON.parse(pub("manifest.webmanifest"));
  assert.deepEqual([m.name, m.start_url, m.display, m.scope], ["Index Engine", "/#/", "standalone", "/"]);
  assert.ok(m.theme_color && m.background_color);
  const size = (f) => { const b = fs.readFileSync(path.join(__dirname, "../public", f)); assert.equal(b.toString("ascii", 1, 4), "PNG", f); return [b.readUInt32BE(16), b.readUInt32BE(20)]; };
  for (const icon of m.icons) assert.deepEqual(size(icon.src.slice(1)), icon.sizes.split("x").map(Number), icon.src);
  assert.ok(m.icons.some((i) => i.sizes === "192x192" && i.purpose === "any"));
  assert.ok(m.icons.some((i) => i.sizes === "512x512" && i.purpose === "any"));
  assert.ok(m.icons.some((i) => i.purpose === "maskable"));
  assert.deepEqual(size("apple-touch-icon.png"), [180, 180]);
});

test("after signing in, the owner lands on the page asked for, never on another site", () => {
  const ctx = { URLSearchParams, URL };
  vm.runInNewContext(pub("login.js") + "\n;this.nextTarget = nextTarget;", ctx);
  const next = (search, hash = "") => ctx.nextTarget(search, hash, "https://dash.example");
  assert.equal(next("", "#/prune?site=mysticaldigits.com"), "/#/prune?site=mysticaldigits.com");
  assert.equal(next("?next=%2F", "#/prune?site=mysticaldigits.com"), "/#/prune?site=mysticaldigits.com");
  assert.equal(next("?next=%2Fworkspace%3Fsite%3Da.com"), "/workspace?site=a.com");
  for (const bad of ["//evil.com", "https://evil.com/", "/\\evil.com", "javascript:alert(1)", "/\t/evil.com", "http:evil.com", "/login",
    "/.//evil.com", "/..//evil.com", "/a/..//evil.com", "/%2e//evil.com"]) {
    assert.equal(next(`?next=${encodeURIComponent(bad)}`, "#/runs"), "/#/runs", bad);
  }
  assert.equal(next("?next=//evil.com"), "/");
  for (const bad of ["/.//evil.example/x", "/a/..//evil.example", "/%2e//evil.example"]) {
    const to = new URL(next(`?next=${encodeURIComponent(bad)}`), "https://dash.example");
    assert.equal(to.origin, "https://dash.example", `${bad} -> ${to.href}`);
  }
  assert.equal(next("", "not-a-hash"), "/");
});

test("the service worker shows each new notification with its link, and a tap opens it", async () => {
  const handlers = {}, shown = [], opened = [], store = new Map(), fetched = [];
  let items = [{ id: 1, at: "2026-11-30T10:00:00Z", kind: "engine_silent", title: "Your PC is silent", body: "Since 22:12", url: "/#/runs" },
    { id: 2, at: "2026-11-30T10:05:00Z", kind: "high_alerts", title: "2 urgent alerts", body: "…", url: "https://evil.example/#/x" }];
  const self = {
    location: { origin: "https://dash.example" },
    addEventListener: (type, fn) => { handlers[type] = fn; },
    skipWaiting() {}, clients: { claim: async () => {}, matchAll: async () => [], openWindow: async (u) => { opened.push(u); } },
    registration: { showNotification: async (title, opts) => { shown.push({ title, ...opts }); } },
  };
  const ctx = { self, URL, Response: class { constructor(t) { this.t = t; } async text() { return this.t; } },
    caches: { open: async () => ({ match: async (k) => store.get(k), put: async (k, v) => { store.set(k, v); } }) },
    fetch: async (u, opts) => { fetched.push([u, opts.credentials]); return { ok: true, headers: { get: () => "application/json" }, json: async () => ({ items }) }; } };
  vm.runInNewContext(pub("sw.js"), ctx);
  const fire = async (type, extra = {}) => { let p; handlers[type]({ waitUntil: (x) => { p = x; }, ...extra }); await p; };
  await fire("push");
  assert.deepEqual(fetched[0], ["/api/notifications", "include"]);
  assert.deepEqual(shown.map((s) => [s.title, s.data.url]), [["Your PC is silent", "https://dash.example/#/runs"], ["2 urgent alerts", "https://dash.example/#/"]],
    "a link to another site opens the dashboard's home instead");
  items = [];
  await fire("push");
  assert.equal(fetched[1][0], `/api/notifications?since=${encodeURIComponent("2026-11-30T10:05:00Z")}`);
  assert.equal(shown[2].title, "Index Engine", "a push with nothing new still shows one notification");
  await fire("notificationclick", { notification: { data: { url: "https://dash.example/#/runs" }, close() {} } });
  assert.deepEqual(opened, ["https://dash.example/#/runs"]);
  const focused = [];
  self.clients.matchAll = async () => [{ url: "https://dash.example/#/", focus: async () => focused.push("focus"), navigate: async (u) => { focused.push(u); return {}; } }];
  await fire("notificationclick", { notification: { data: { url: "https://dash.example/#/prune" }, close() {} } });
  assert.deepEqual(focused, ["focus", "https://dash.example/#/prune"], "an open dashboard window is focused and sent to the page");
});

test("an empty box lists the pages and the general actions, never one row per website", () => {
  const got = M.match(M.entries(SITES), "", 50);
  assert.equal(got.filter((e) => e.kind === "page").length, M.PAGES.length);
  assert.deepEqual(got.filter((e) => e.kind !== "page").map((e) => e.label),
    ["Run now for all websites", "Switch theme (light, dark, auto)", "Sign out"]);
});

test("Run now is in Search or jump, for every website and for all of them", () => {
  assert.equal(labels("run now")[0], "Run now for all websites");
  assert.ok(labels("run now").includes("Run now for gearuptofit.com"));
  assert.equal(labels("run mice")[0], "Run now for micegoneguide.com");
  const e = M.match(M.entries(SITES), "run now all")[0];
  assert.deepEqual([e.kind, e.action, e.site], ["action", "run", ""]);
});

test("a few letters of a website and a page find that website's page", () => {
  assert.equal(labels("mice gr")[0], "micegoneguide.com: growth");
  assert.equal(labels("tender links")[0], "tenderatlas.shop: links");
  const e = M.match(M.entries(SITES), "gearuptofit recovery")[0];
  assert.deepEqual([e.kind, e.href], ["site", "#/recovery?site=gearuptofit.com"]);
  assert.equal(M.match(M.entries(SITES), "gearuptofit overview")[0].href, "#/site/gearuptofit.com");
  assert.equal(M.match(M.entries(SITES), "gearuptofit cleanups")[0].href, "#/cleanups?site=gearuptofit.com");
});

test("every typed word must match, in any order, and keywords count", () => {
  assert.deepEqual(labels("growth mice"), ["micegoneguide.com: growth"]);
  assert.deepEqual(labels("zzz"), []);
  assert.equal(labels("runs")[0], "Runs & logs");
  assert.equal(labels("dark")[0], "Switch theme (light, dark, auto)");            // found by a keyword
  assert.equal(labels("request indexing")[0], "Request indexing");
  assert.equal(labels("notify")[0], "Notifications");
  assert.equal(labels("inbox")[0], "Approvals");
});

test("a label that starts with the text ranks above one that only contains it", () => {
  const got = labels("gear", SITES);
  assert.ok(got.every((l) => l.includes("gear")));
  assert.ok(got[0].startsWith("gearuptofit.com"), "the first website in the list comes first among equals");
  assert.equal(labels("rec")[0], "Recovery");                                     // pages before websites' pages
  assert.equal(labels("links")[0], "Links");
});

test("typed text is matched literally, whatever characters it has", () => {
  for (const text of ["(", "[a-z", ".*", "\\", "a+b?", "$^"]) assert.doesNotThrow(() => M.match(M.entries(SITES), text));
  assert.deepEqual(labels(".*"), []);
});

test("a website's address is encoded into the link", () => {
  const e = M.entries(["a b.example/x"]).find((x) => x.kind === "site" && x.label.endsWith(": growth"));
  assert.equal(e.href, "#/growth?site=a%20b.example%2Fx");
});

test("the result list is capped", () => {
  assert.equal(M.match(M.entries(SITES), "e", 12).length, 12);
  assert.equal(M.match(M.entries(SITES), "e", 5).length, 5);
});

test("the theme button goes light, dark, auto, light", () => {
  assert.deepEqual(["auto", "light", "dark"].map(M.nextTheme), ["light", "dark", "auto"]);
  assert.equal(M.nextTheme(undefined), "light");
});

test("the growth page names and counts the grouped small searches", () => {
  assert.ok(/long_tail: \["Many small searches, one topic"/.test(app));
  assert.ok(app.includes("(o.close_to_top || 0) + (o.low_ctr || 0) + (o.long_tail || 0)"));
});

test("a folded menu group never hides the page that is open", () => {
  assert.deepEqual(M.collapsed(["sites", "approvals", "activity"], "approvals"), ["sites", "activity"]);
  assert.deepEqual(M.collapsed(null, "today"), []);
  assert.deepEqual(M.collapsed(["", "settings"], ""), ["settings"]);
});

test("the prune queue and crawler views exist for their menu entries", () => {
  const ops = pub("ops.js");
  for (const fn of ["function viewPrune", "async function viewCrawl", "function experimentCard", "function crawlAfterCard"]) assert.ok(ops.includes(fn), fn);
  for (const r of ["prune", "crawl"]) assert.ok(app.includes(`"${r}"`), `app.js routes #/${r}`);
  assert.ok(html.indexOf('src="/ops.js"') < html.indexOf('src="/app.js"'), "ops.js loads before app.js renders");
});

test("touch screens get 44px targets and no keyboard hints; the phone layout has the tab bar and no drawer", () => {
  const css = pub("app.css");
  const coarse = css.match(/@media \(pointer: coarse\) \{([\s\S]*?)\n\}/)[1];
  assert.match(coarse, /\.btn[^{]*\{ min-height: var\(--tap\); \}/);
  assert.match(coarse, /kbd \{ display: none; \}/);
  assert.match(css, /--tap: 44px/);
  const phone = css.match(/@media \(max-width: 767\.98px\) \{([\s\S]*?)\n\}/)[1];
  assert.match(phone, /\.side, \.side-shade, #menu-btn \{ display: none !important; \}/);
  assert.match(phone, /\.tabbar \{ display: grid;/);
  assert.match(phone, /main \{ padding: 16px 16px calc\(var\(--tabbar-h\) \+ env\(safe-area-inset-bottom\) \+ 28px\); \}/, "content clears the tab bar");
  assert.match(css, /\.card, \.card \*, ul\.diag li \{ overflow-wrap: anywhere; \}/);
  assert.match(css, /\.seg-ctl \{[^}]*flex-wrap: wrap/);
  for (const c of [".qcard", ".qcard-head", ".qcard-why", ".qcard-actions", ".chip.s-ok", ".chip.s-warn", ".chip.s-bad", ".chip.s-busy", ".list-row", ".seg",
    "dialog.sheet", ".pager", "details.why", ".kpi", ".skeleton", ".banner.stale", ".tabbar", ".empty-state"]) assert.ok(css.includes(`${c} `) || css.includes(`${c},`), c);
});
