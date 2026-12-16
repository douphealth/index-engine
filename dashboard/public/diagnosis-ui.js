// diagnosis-ui.js: why a page is (or is not) in Google, in plain words, from engine/diagnose.py. It adds to a page
// opened on Pages (urlDetail) and to a URL's opened row on a site's page (siteRow):
//   * one line: what kind of reason, the reason, and how sure the engine is;
//   * the evidence behind it, fetched once per upload from the site's 'diagnosis' part (ctx.loadSite), each item with
//     its source, its date and what it says; an item that argues against the reason is marked 'against';
//   * how old the oldest evidence is (computed here, from when each source was read), flagged when it needs refreshing.
// The full table carries only the line's columns (cls, cause, confidence, cause_action); the evidence lives in the
// part, which holds only pages not confirmed indexed. Rows from tables without these columns show nothing.
// Everything is built through ctx.h with text as text (never HTML); no timers, no polling.
(function () {
  "use strict";
  const CLASS = {
    technical: "Technical problem",
    intentional: "Excluded on purpose",
    insufficient: "Not enough evidence yet",
    content: "Google's choice about the content",
  };
  const INDEXED = ["INDEXED_CONFIRMED", "INDEXED_BY_IMPRESSIONS"];   // the only causes called 'Reported indexed'
  const CAUSE = {
    INDEXED_CONFIRMED: "Google's inspection says it is indexed",
    INDEXED_BY_IMPRESSIONS: "it shows in Google search results",
    PRUNED_WITH_APPROVAL: "removed from Google with your approval",
    OWNER_NOINDEX: "hidden by your own prune",
    STANDING_NOINDEX: "kept out of Google (noindex) for a long time",
    NOINDEX_UNATTESTED: "noindexed with nothing on record saying why",
    DOCUMENTED_REDIRECT: "a planned redirect",
    MERGED_BY_REDIRECT: "merged into another page",
    CANONICAL_ELSEWHERE: "points to another page as the main copy",
    ROBOTS_BLOCKED: "blocked in robots.txt",
    NOT_HTML: "a file, not a web page",
    PAGE_FAILS: "the page fails to load",
    TRANSIENT_FAILURE: "a brief failure that has passed",
    NOINDEX_IN_SITEMAP: "hidden from Google but listed in the sitemap",
    NOINDEX_RECENT_CHANGE: "recently hidden from Google (noindex)",
    SITEMAP_LISTS_REDIRECT: "the sitemap lists an address that redirects",
    REDIRECT_TO_HOME: "redirects to the home page",
    CANONICAL_ELSEWHERE_IN_SITEMAP: "listed in the sitemap but points to another page as the main copy",
    ROBOTS_BLOCKED_IN_SITEMAP: "listed in the sitemap but blocked in robots.txt",
    NOT_HTML_IN_SITEMAP: "the sitemap lists a file that is not a web page",
    FAILURE_FIXED_RECRAWLED: "fixed, and Googlebot has read it again since",
    FAILURE_FIXED_NOT_RECRAWLED: "fixed, but Googlebot has not read it again yet",
    NOT_IN_SITEMAP: "not in any sitemap",
    SITEMAP_NOT_READ: "Google has not read the sitemap lately",
    WEAK_INTERNAL_LINKS: "few links point to it",
    NO_GOOGLE_VERDICT: "Google has not been asked about it yet",
    NOT_AUDITED: "not checked by the engine yet",
    VERDICT_OUTDATED: "Google's answer is older than what we see now",
    TOO_NEW: "too new to judge",
    AGE_UNKNOWN: "its age is unknown",
    CANONICAL_CHANGED_SINCE: "its main-copy setting changed since Google looked",
    DROPPED_FROM_INDEX: "dropped out of Google",
    SITE_WIDE_JUDGMENT: "Google passes over most of this site",
    GOOGLE_DECLINED: "Google read it and left it out",
    LOW_PRIORITY: "Google has not got round to it",
    GOOGLE_CHOSE_OTHER_COPY: "Google prefers another copy",
  };
  const FLAG = { CANNIBAL: "it competes with a page Google already indexes", SOFT_404: "reads like an error page", THIN: "thin content", NEAR_DUPLICATE: "a near-copy of another page",
    TEMPLATE_ARTIFACT: "templated leftovers", TRUST_RISK: "claims to verify", DUPLICATE_TITLE: "a duplicate title", HEAVY_PAGE: "a very heavy page" };
  const SOURCE = {
    audit: "Our check", google_inspection: "Google inspection", google_history: "Earlier Google inspections",
    crawler: "Googlebot visits", google_search: "Google search", bing_search: "Bing search", bing_crawl: "Bing",
    content: "Content check", owner: "Your records",
  };
  // The engine's fresh dict (when each source was last read: an ISO time or day; an older upload held the age in days
  // at its run) and the evidence source each key stands for.
  const FRESH = {
    audit: ["Our check", "audit"], inspection: ["Google inspection", "google_inspection"],
    google_search: ["Google search data", "google_search"], bing_search: ["Bing search data", "bing_search"],
    crawler: ["Googlebot visits", "crawler"], bing_crawl: ["Bing's page check", "bing_crawl"],
  };
  const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

  const str = (v) => (v === null || v === undefined ? "" : String(v));
  const words = (code) => str(code).toLowerCase().replace(/_/g, " ");
  function causeText(cause) {
    const c = str(cause);
    if (CAUSE[c]) return CAUSE[c];
    const m = /^(QUALITY|LOW_PRIORITY)_([A-Z0-9_]+)$/.exec(c);
    if (m) return (m[1] === "QUALITY" ? "Google left it out; our checks find " : "Google has not got round to it; our checks find ")
      + (FLAG[m[2]] || words(m[2]));
    return words(c);
  }
  function classText(cls, cause) {
    if (cls === "indexed_ok") return INDEXED.includes(cause) ? "Reported indexed" : "Indexed";
    return CLASS[cls] || words(cls);
  }
  const level = (v) => (["high", "medium", "low"].includes(v) ? v : "not known");
  /** 'none: intentional' in owner words; anything else as written. */
  const nextText = (v) => (str(v) === "none: intentional" ? "No action: intentional" : str(v));
  /** '23 Nov 2026' from an ISO date or time, or null. */
  function day(at) {
    const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(str(at));
    return m && +m[2] >= 1 && +m[2] <= 12 ? `${+m[3]} ${MONTHS[+m[2] - 1]} ${m[1]}` : null;
  }
  const ago = (d) => (d < 1 ? "under a day" : `${Math.round(d)} ${Math.round(d) === 1 ? "day" : "days"}`);
  const DAY_MS = 86400000;
  /** Days from when a source was read to now: v is an ISO time (UTC when it names no zone) or day, or, from an older
      upload, the age in days the engine computed then. null when unknown or in the future. */
  function ageDays(v, now) {
    if (typeof v === "number") return Number.isFinite(v) && v >= 0 ? v : null;
    const s = str(v).trim();
    if (!/^\d{4}-\d{2}-\d{2}/.test(s)) return null;
    const t = Date.parse(/T\d{2}:\d{2}(:\d{2}(\.\d+)?)?$/.test(s) ? `${s}Z` : s);
    const d = (now - t) / DAY_MS;
    return Number.isFinite(d) && d >= -1 / 24 ? Math.max(0, d) : null;    // a clock an hour apart is not the future
  }

  /** The one-line diagnosis, or null for a row without one (an older table). */
  function line(h, row) {
    if (!row || !row.cls || !row.cause) return null;
    return h("div", { class: "small" }, h("b", { text: classText(row.cls, row.cause) }),
      ` · ${causeText(row.cause)} · confidence ${level(row.confidence)}`);
  }

  // Pages keys a row by its normalized address (new URL().href); the part by the engine's own. Matched both ways.
  const hrefs = new WeakMap();
  function lookup(rows, url) {
    if (Object.prototype.hasOwnProperty.call(rows, url)) return rows[url];
    let m = hrefs.get(rows);
    if (!m) {
      m = new Map();
      for (const k of Object.keys(rows)) { try { m.set(new URL(k).href, k); } catch { /* not an address */ } }
      hrefs.set(rows, m);
    }
    return m.has(url) ? rows[m.get(url)] : null;
  }

  /** The evidence list for one page from the diagnosis part, or the reason there is none. */
  function evidence(h, part, url) {
    const rows = part && part.part === "diagnosis" && part.rows && typeof part.rows === "object" && !Array.isArray(part.rows) ? part.rows : null;
    const rec = rows ? lookup(rows, str(url)) : null;
    const items = rec && Array.isArray(rec.e) ? rec.e.filter((e) => Array.isArray(e)) : [];
    if (!items.length) return [h("div", { class: "small muted", text: "Evidence not uploaded yet" })];
    const lis = items.map(([src, at, dir, fact]) => {
      const against = dir === "-";
      return h("li", { class: dir === "0" ? "muted" : null, "data-dir": against ? "against" : dir === "0" ? "context" : "for" },
        against ? h("span", { class: "chip s-warn", text: "against" }) : null,
        h("span", { class: "muted", text: `${SOURCE[src] || words(src) || "Unknown source"}, ${day(at) || "date unknown"}: ` }),
        str(fact));
    });
    return [h("div", { class: "small" }, h("b", { text: "Evidence" }), h("ul", { class: "small" }, ...lis)), freshness(h, rec.f, items)];
  }

  /** The oldest of the sources the evidence cites, with its age now; flagged (the warn class the page uses for old
      evidence) when the engine found the source the diagnosis rests on out of date (its 'Stale:' item). */
  function freshness(h, f, items, now = Date.now()) {
    if (!f || typeof f !== "object") return null;
    const cited = new Set((Array.isArray(items) ? items : []).map((e) => Array.isArray(e) && e[0]));
    const keys = Object.keys(FRESH).filter((k) => cited.has(FRESH[k][1]));
    let oldest = null;
    for (const k of keys.length ? keys : Object.keys(FRESH)) {
      const d = ageDays(f[k], now);
      if (d === null) continue;
      if (!oldest || d > oldest.d) oldest = { name: FRESH[k][0], d };
    }
    const stale = (Array.isArray(items) ? items : []).some((e) => Array.isArray(e) && e[2] === "-" && /^Stale:/.test(str(e[3])));
    if (!oldest) return h("div", { class: stale ? "small warn" : "small muted", text: "Evidence dates were not recorded." });
    return h("div", { class: stale ? "small warn" : "small muted",
      text: `Oldest evidence: ${oldest.name}, ${ago(oldest.d)} old.${stale ? " The main evidence is out of date, so this is less certain until it is read again." : ""}` });
  }

  // One fetch of a site's part per upload: keyed by the site and the generated_at of the table the row came from
  // (row.meta.table_at on Pages). Without that date (a site's page), loadSite's own copy per upload answers.
  const cache = new Map();
  function part(ctx) {
    const at = str(ctx.row && ctx.row.meta && ctx.row.meta.table_at);
    if (!at) return Promise.resolve().then(() => ctx.loadSite(ctx.site, "diagnosis"));
    const key = `${ctx.site}\n${at}`;
    if (!cache.has(key)) {
      for (const k of cache.keys()) if (k.startsWith(`${ctx.site}\n`)) cache.delete(k);    // an older upload
      const p = Promise.resolve().then(() => ctx.loadSite(ctx.site, "diagnosis"));
      p.catch(() => cache.delete(key));
      cache.set(key, p);
    }
    return cache.get(key);
  }

  function panel(ctx, withNext) {
    const row = ctx && ctx.row;
    const head = line(ctx.h, row);
    if (!head) return null;
    const h = ctx.h;
    const next = withNext && row.cause_action && nextText(row.cause_action) !== str(row.action)
      ? h("div", { class: "small" }, h("b", { text: "What the diagnosis suggests: " }), nextText(row.cause_action)) : null;
    if (row.cls === "indexed_ok" || typeof ctx.loadSite !== "function") return [head, next];
    const box = h("div", { class: "small" }, h("div", { class: "small muted", text: "Loading evidence…" }));
    const fill = (nodes) => { if (typeof box.replaceChildren === "function") box.replaceChildren(...nodes.filter(Boolean)); };
    box.ready = part(ctx).then((p) => fill(evidence(h, p, row.url)),
      () => fill([h("div", { class: "small muted", text: "Evidence could not be loaded. Reload the page to try again." })]));
    return [head, next, box];
  }

  const api = { line, evidence, freshness, ageDays, causeText, classText, nextText, day, reset: () => cache.clear() };
  globalThis.IEDiagnosis = Object.freeze(api);
  if (globalThis.IEPanels) {
    globalThis.IEPanels.register("urlDetail", "diagnosis", (ctx) => panel(ctx, false));
    globalThis.IEPanels.register("siteRow", "diagnosis", (ctx) => panel(ctx, true));
  }
})();
