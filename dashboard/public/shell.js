// The frame around every page: the side menu (a drawer on tablets), the phone tab bar, the light/dark switch, and
// "Search or jump" (Ctrl+K or /), which opens any page, any website's pages, or an action such as Run now.
// ShellModel is plain data and functions (tested in tests/shell.test.cjs); everything under it touches the page.

const ShellModel = {
  // Primary workspaces are deliberately separate from the complete tool index and its old deep links.
  WORKSPACES: [{"key":"today","href":"#/","label":"Command center","short":"Home"},{"key":"sites","href":"#/sites","label":"Websites","short":"Sites"},{"key":"growth","href":"#/growth","label":"Growth engine","short":"Growth"},{"key":"actions","href":"#/actions","label":"Decisions","short":"Decisions"},{"key":"activity","href":"#/activity","label":"Autopilot & results","short":"Results"}],
  /* Complete tool directory (all old routes): [label, href, data-r, search words]. */
  GROUPS: [
    { key: "today", label: "Today", hub: "#/", items: [["Today", "#/", "", "home needs you status what the engine did overview"]] },
    { key: "actions", label: "Actions", hub: "#/actions", items: [
      ["Actions", "#/actions", "actions", "decisions recommendations to do approve dismiss snooze evidence impact verified"],
      ["Prune queue", "#/prune", "prune", "noindex redirect 301 approve thin pages"],
      ["Cleanups", "#/cleanups", "cleanups", "cleanup scaffolding template sections boilerplate approve"],
      ["Links", "#/links", "links", "internal links approvals proposals link gaps"],
      ["Request indexing", "#/requests", "requests", "requests search console manual"],
      ["Fixes", "#/fixes", "fixes", "technical fix list"]] },
    { key: "sites", label: "Sites", hub: "#/sites", items: [
      ["All sites", "#/sites", "sites", "websites health list"],
      ["Pages", "#/pages", "pages", "issues workspace queue urls"],
      ["Growth", "#/growth", "growth", "search opportunities prospects rankings clicks"],
      ["Recovery", "#/recovery", "recovery", "drop lost visibility collapse"],
      ["Revival", "#/revival", "revival", "lost clicks traffic"],
      ["Crawlers", "#/crawl", "crawl", "googlebot bingbot crawl fetches 404 errors cloudflare"],
      ["Plan", "#/plan", "plan", "internal link plan pages to work on"]] },
    { key: "activity", label: "Activity", hub: "#/activity", items: [
      ["Runs & logs", "#/runs", "runs", "history log engine runs"],
      ["Alerts", "#/alerts", "alerts", "warnings problems"],
      ["Results", "#/results", "results", "measured impact what worked experiment holdout control"],
      ["Analytics", "#/overview", "overview", "overview indexed coverage trend portfolio"]] },
    { key: "settings", label: "Settings", hub: "#/settings", items: [
      ["Settings", "#/settings", "settings", "websites schedule autopilot pause add site theme sign out"],
      ["Connections", "#/connections", "connections", "google bing wordpress access check setup"],
      ["Notifications", "#/settings?section=notifications", "notifications", "push phone notify alerts"]] },
  ],
  /* Hub pages reached from the tab bar; the side menu lists their sub-pages instead. */
  HUBS: [["Approvals", "#/approvals", "inbox waiting queues"], ["Activity", "#/activity", "what the engine did history"]],
  /* Which tab a route belongs to (anything the router does not know is Today). */
  TAB_OF: { "": "today", actions: "actions", approvals: "actions", prune: "actions", cleanups: "actions", links: "actions", requests: "actions", fixes: "actions",
    sites: "sites", site: "sites", pages: "sites", growth: "growth", recovery: "growth", revival: "growth", crawl: "growth", plan: "growth",
    activity: "activity", runs: "activity", alerts: "activity", results: "activity", overview: "activity",
    settings: "activity", connections: "activity", notifications: "activity" },
  SITE_PAGES: [["overview", "site"], ["growth", "growth"], ["links", "links"], ["cleanups", "cleanups"], ["recovery", "recovery"], ["revival", "revival"],
    ["plan", "plan"], ["pages", "pages"], ["requests", "requests"], ["prune queue", "prune"], ["crawlers", "crawl"]],

  get PAGES() {
    const out = [], seen = new Set();
    for (const g of ShellModel.GROUPS) for (const [label, href, , words] of g.items) if (!seen.has(href)) { seen.add(href); out.push([label, href, words]); }
    for (const [label, href, words] of ShellModel.HUBS) out.push([label, href, words]);
    return out;
  },

  /** "#/prune?site=a.com" -> {route: "prune", arg: "", params}. */
  routeOf(hash) {
    const [path, query] = String(hash || "").replace(/^#\/?/, "").split("?");
    const [route, arg] = path.split("/");
    return { route: route || "", arg: arg || "", params: new URLSearchParams(query || "") };
  },
  tabFor: (route) => ShellModel.TAB_OF[route] || "today",
  /** The side-menu entry (its data-r) to mark for a route. */
  sideFor(route, params) {
    if (route === "site") return "sites";
    if (route === "settings" && params && params.get("section") === "notifications") return "notifications";
    return Object.prototype.hasOwnProperty.call(ShellModel.TAB_OF, route) ? route : "";
  },

  /** Everything the box can open: pages, each website's pages, and actions. `sites` is a list of host names. */
  entries(sites) {
    const out = ShellModel.PAGES.map(([label, href, words]) => ({ kind: "page", label, href, words }));
    out.push({ kind: "action", label: "Run now for all websites", action: "run", site: "", words: "run the engine measure submit" });
    for (const site of sites || []) {
      for (const [name, route] of ShellModel.SITE_PAGES) {
        const href = route === "site" ? `#/site/${encodeURIComponent(site)}` : `#/${route}?site=${encodeURIComponent(site)}`;
        out.push({ kind: "site", label: `${site}: ${name}`, href, words: `website ${site.replace(/[.-]/g, " ")}`, site });
      }
      out.push({ kind: "action", label: `Run now for ${site}`, action: "run", site, words: "run the engine measure submit" });
    }
    out.push({ kind: "action", label: "Switch theme (light, dark, auto)", action: "theme", words: "dark mode light appearance" });
    out.push({ kind: "action", label: "Sign out", action: "logout", words: "log out exit" });
    return out;
  },

  /** The entries matching what was typed, best first. Every typed word must appear in the label or its keywords.
      A label that starts with the text ranks first, then one with a word starting with it, then the rest; ties keep
      the menu's order. An empty box shows the pages and the general actions. */
  match(entries, text, limit = 12) {
    const words = String(text || "").toLowerCase().split(/\s+/).filter(Boolean);
    if (!words.length) return entries.filter((e) => e.kind === "page" || (e.kind === "action" && !e.site)).slice(0, limit);
    const scored = [];
    entries.forEach((e, i) => {
      const label = e.label.toLowerCase();
      const hay = `${label} ${e.words || ""}`;
      if (!words.every((w) => hay.includes(w))) return;
      const first = words[0];
      const score = label.startsWith(first) ? 0 : new RegExp(`(^|[^a-z0-9])${first.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")}`).test(label) ? 1 : label.includes(first) ? 2 : 3;
      scored.push([score, i, e]);
    });
    return scored.sort((a, b) => a[0] - b[0] || a[1] - b[1]).slice(0, limit).map((x) => x[2]);
  },

  /** Menu groups to show collapsed: the saved ones, except the group holding the open page. */
  collapsed(saved, activeGroup) { return (Array.isArray(saved) ? saved : []).filter((g) => g && g !== activeGroup); },

  /** light -> dark -> auto -> light. */
  nextTheme: (now) => (now === "light" ? "dark" : now === "dark" ? "auto" : "light"),
};

if (typeof document !== "undefined") (() => {
  const $ = (id) => document.getElementById(id);
  const el = (tag, cls, text) => { const n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n; };
  const phone = window.matchMedia("(max-width: 767.98px)");

  /* ---------------------------------------------------------------- navigation drawer (tablets; phones use the tab bar) */
  const side = $("side"), shade = $("side-shade"), menu = $("menu-btn");
  const drawer = (open) => {
    side.classList.toggle("open", open);
    shade.hidden = !open;
    menu.setAttribute("aria-expanded", String(open));
  };
  menu.addEventListener("click", () => drawer(!side.classList.contains("open")));
  shade.addEventListener("click", () => drawer(false));
  side.addEventListener("click", (e) => { if (e.target.closest("a")) drawer(false); });
  phone.addEventListener("change", (e) => { if (e.matches) drawer(false); });

  /* ---------------------------------------------------------------- collapsible menu groups (remembered per browser) */
  const readCollapsed = () => { try { return JSON.parse(localStorage.getItem("ie-nav-collapsed") || "[]"); } catch { return []; } };
  const groupOf = () => { const on = document.querySelector("#tabs a.on"); const g = on && on.closest(".nav-group"); return g ? g.dataset.g : ""; };
  const paintGroups = () => {
    const shut = new Set(ShellModel.collapsed(readCollapsed(), groupOf()));
    for (const g of document.querySelectorAll("#tabs .nav-group")) {
      const c = shut.has(g.dataset.g);
      g.classList.toggle("collapsed", c);
      g.querySelector(".nav-label").setAttribute("aria-expanded", String(!c));
    }
  };
  for (const btn of document.querySelectorAll("#tabs .nav-label")) btn.addEventListener("click", () => {
    const group = btn.closest(".nav-group");
    const saved = new Set(readCollapsed());
    const shut = group.classList.contains("collapsed");
    if (shut) saved.delete(group.dataset.g); else saved.add(group.dataset.g);
    try { localStorage.setItem("ie-nav-collapsed", JSON.stringify([...saved])); } catch { /* a preference only */ }
    group.classList.toggle("collapsed", !shut);       // the open page's own group may be folded by hand, too
    btn.setAttribute("aria-expanded", String(shut));
  });

  /* ---------------------------------------------------------------- where am I: tab bar and side menu */
  const mark = (links, on) => {
    for (const a of links) {
      a.classList.toggle("on", on(a));
      if (on(a)) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
    }
  };
  const paintNav = () => {
    const { route, params } = ShellModel.routeOf(location.hash);
    const tab = ShellModel.tabFor(route), entry = ShellModel.sideFor(route, params);
    mark(document.querySelectorAll("#tabbar a"), (a) => a.dataset.tab === tab);
    mark(document.querySelectorAll("#primary-tabs a"), (a) => a.dataset.workspace === tab);
    mark(document.querySelectorAll("#tabs a"), (a) => a.dataset.r === entry);
    paintGroups();
  };
  // A link such as #/settings?section=notifications opens the page, then scrolls to that part once it is drawn.
  let seek = 0;
  const scrollToSection = () => {
    const { params } = ShellModel.routeOf(location.hash);
    const id = params.get("section");
    const mine = ++seek;
    if (!id || !/^[a-z0-9-]{1,40}$/.test(id)) return;
    const started = Date.now();
    const look = () => {
      if (mine !== seek) return;
      const target = document.getElementById(id);
      if (target) target.scrollIntoView({ block: "start", behavior: window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
      else if (Date.now() - started < 5000) setTimeout(look, 120);
    };
    setTimeout(look, 60);
  };
  // After app.js's own listener (registered first), so this marking is the one that stays.
  window.addEventListener("hashchange", () => { paintNav(); scrollToSection(); });
  paintNav();
  scrollToSection();

  /* ---------------------------------------------------------------- theme */
  const themeBtn = $("theme-btn");
  const savedTheme = () => { try { return localStorage.getItem("ie-theme") || "auto"; } catch { return "auto"; } };
  const showTheme = (t) => { themeBtn.textContent = `Theme: ${t}`; };
  const setTheme = (t) => {
    if (t === "auto") document.documentElement.removeAttribute("data-theme"); else document.documentElement.setAttribute("data-theme", t);
    try { if (t === "auto") localStorage.removeItem("ie-theme"); else localStorage.setItem("ie-theme", t); } catch { /* a preference only */ }
    showTheme(t);
    if (typeof toast === "function") toast(`Theme: ${t}`);
  };
  showTheme(savedTheme());
  themeBtn.addEventListener("click", () => setTheme(ShellModel.nextTheme(savedTheme())));

  /* ---------------------------------------------------------------- search or jump */
  const dlg = $("jump-dlg"), input = $("jump-input"), list = $("jump-list");
  let shown = [], active = 0;
  const siteNames = () => {            // app.js keeps the loaded data in S (same page, so the name is in scope once it has run)
    try { return (S.summary && S.summary.sites ? S.summary.sites : []).map((s) => s.site); } catch { return []; }
  };
  const KIND = { page: "Page", site: "Website", action: "Action" };
  const paint = () => {
    shown = ShellModel.match(ShellModel.entries(siteNames()), input.value);
    active = Math.min(active, Math.max(0, shown.length - 1));
    list.replaceChildren(...(shown.length ? shown.map((e, i) => {
      const li = el("li", i === active ? "on" : "");
      li.setAttribute("role", "option");
      li.setAttribute("aria-selected", String(i === active));
      li.id = `jump-${i}`;
      li.append(el("span", "jump-kind", KIND[e.kind]), el("span", "jump-label", e.label));
      li.addEventListener("click", () => go(e));
      li.addEventListener("mousemove", () => { if (active !== i) { active = i; paint(); } });
      return li;
    }) : [el("li", "none muted", "Nothing matches. Try a page name or part of a website's address.")]));
    input.setAttribute("aria-activedescendant", shown.length ? `jump-${active}` : "");
    const on = list.querySelector("li.on");
    if (on) on.scrollIntoView({ block: "nearest" });
  };
  const go = (e) => {
    dlg.close();
    if (e.action === "run") { if (typeof openRunDialog === "function") openRunDialog(e.site || ""); }
    else if (e.action === "theme") setTheme(ShellModel.nextTheme(savedTheme()));
    else if (e.action === "logout") $("logout").click();
    else if (e.href.startsWith("#")) { if (location.hash === e.href && typeof render === "function") render(); else location.hash = e.href; }
    else location.assign(e.href);
  };
  const openJump = () => { if (dlg.open) return; input.value = ""; active = 0; dlg.showModal(); paint(); input.focus(); };
  $("jump-btn").addEventListener("click", openJump);
  $("jump-btn-top").addEventListener("click", openJump);
  input.addEventListener("input", () => { active = 0; paint(); });
  input.addEventListener("keydown", (e) => {
    if (e.key === "ArrowDown") { e.preventDefault(); active = (active + 1) % Math.max(1, shown.length); paint(); }
    else if (e.key === "ArrowUp") { e.preventDefault(); active = (active - 1 + shown.length) % Math.max(1, shown.length); paint(); }
    else if (e.key === "Enter") { e.preventDefault(); if (shown[active]) go(shown[active]); }
  });
  dlg.addEventListener("click", (e) => { if (e.target === dlg) dlg.close(); });       // a click on the backdrop
  document.addEventListener("keydown", (e) => {
    const typing = /^(INPUT|TEXTAREA|SELECT)$/.test((document.activeElement || {}).tagName || "") || (document.activeElement || {}).isContentEditable;
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") { e.preventDefault(); openJump(); }
    else if (e.key === "/" && !typing && !document.querySelector("dialog[open]")) { e.preventDefault(); openJump(); }
    else if (e.key === "Escape" && side.classList.contains("open")) drawer(false);
  });
  if (/Mac|iPhone|iPad/.test(navigator.platform || "")) for (const k of document.querySelectorAll(".jump kbd")) k.textContent = "⌘K";
})();

if (typeof module !== "undefined") module.exports = ShellModel;
