// Index Engine dashboard. No framework, no build step. All text goes through textContent (crawled titles are untrusted).
"use strict";

const LABEL = {
  INDEXED: "Indexed by Google", CRAWLED_NOT_INDEXED: "Crawled, not indexed", DISCOVERED_NOT_INDEXED: "Discovered, not crawled",
  UNKNOWN_TO_GOOGLE: "Unknown to Google", GOOGLE_STALE: "Fixed since Google's last look", GOOGLE_PICKED_OTHER: "Google picked another URL",
  NOT_INSPECTED: "No Google data yet", NOT_CHECKED: "Not fetched yet", FETCH_FAILED: "Fetch failed", BROKEN: "Broken (4xx)",
  SERVER_ERROR: "Server error (5xx)", REDIRECTS: "Redirects", NOINDEX: "noindex", ROBOTS_BLOCKED: "Blocked by robots.txt",
  CANONICAL_ELSEWHERE: "Canonical elsewhere", NOT_HTML: "Not HTML",
};
const ORDER = ["INDEXED", "GOOGLE_STALE", "GOOGLE_PICKED_OTHER", "CRAWLED_NOT_INDEXED", "DISCOVERED_NOT_INDEXED", "UNKNOWN_TO_GOOGLE",
  "NOT_INSPECTED", "NOT_CHECKED", "NOINDEX", "REDIRECTS", "CANONICAL_ELSEWHERE", "ROBOTS_BLOCKED", "BROKEN", "SERVER_ERROR", "FETCH_FAILED", "NOT_HTML"];
const BLOCKERS = new Set(["FETCH_FAILED", "BROKEN", "SERVER_ERROR", "REDIRECTS", "NOINDEX", "ROBOTS_BLOCKED", "CANONICAL_ELSEWHERE", "NOT_HTML"]);
const KNOWN = ["INDEXED", "CRAWLED_NOT_INDEXED", "DISCOVERED_NOT_INDEXED", "UNKNOWN_TO_GOOGLE", "GOOGLE_STALE", "GOOGLE_PICKED_OTHER"];
const REQUEUE_DAYS = 14;
const PAGE_SIZE = typeof matchMedia === "function" && matchMedia("(max-width: 640px)").matches ? 20 : 50;    // a site's URL table, per page
const DRIVER = {
  site_rate: "The site's overall standing with Google", inl_indexed: "Links from pages Google already indexes",
  inl_body: "Links from article text", inl_all: "Internal links in any placement", log_words: "Longer main content",
  near_dup: "Being a near-duplicate", thin: "Thin content", trust: "Unverified first-hand claims",
  log_bing_impr: "Search demand seen on Bing", bing_click: "Earning Bing clicks", log_age: "An older publish date",
  depth: "A deeper URL", in_sitemap: "Being in a sitemap", is_post: "Being a blog post (vs a page)",
};
const ACTION_SHORT = { add_links: "Add links", request: "Request indexing", differentiate: "De-duplicate", expand: "Add substance", fix_trust: "Source claims" };
const TIMEOUT_MS = 20000;         // a request that takes longer counts as failed (a phone on a bad network must not hang)
const POLL_MS = 60000;            // /api/status every minute; /api/state only when its version moved
const STALE_DATA_H = 36;          // a site table older than this is shown in amber
// A phone: lists show half as many rows at a time, and long reasons start as two lines (tap to read them all).
const PHONE = typeof matchMedia === "function" && matchMedia("(max-width: 640px)").matches;
const SHOW_STEP = PHONE ? 10 : 20;  // lists show 20 rows (10 on a phone), then "Show 20 more"

// summary/st: the uploaded results and /api/state. sites: loaded site tables (and parts) by key, siteMeta: their ETag
// and the table_at they were checked for. status: the last /api/status. loadedAt/loadError: the last good refresh and
// the last failure. renderSeq: bumped by every render(), so a slow page never paints over the one asked for since.
const S = { summary: null, st: null, sites: {}, siteMeta: {}, view: {}, health: null, status: null, stateEtag: null, summaryEtag: null,
  loadedAt: 0, loadError: null, renderSeq: 0, drawnSig: "", summaryCheckedAt: 0, seenAtChecked: null, healthAt: 0, noStatus: false, noParts: {} };

/* ------------------------------------------------------------------ helpers */
function h(tag, attrs = {}, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") el.className = v;
    else if (k === "text") el.textContent = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (k === "href" && !/^(https?:|#|\/)/i.test(String(v))) continue;      // never javascript:, data: ... from crawled data
    else if (k === "style") Object.assign(el.style, v);
    else el.setAttribute(k, v === true ? "" : v);
  }
  for (const c of kids.flat()) if (c !== null && c !== undefined && c !== false) el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  return el;
}
function svg(tag, attrs = {}, ...kids) {
  const el = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [k, v] of Object.entries(attrs)) el.setAttribute(k, v);
  for (const c of kids.flat()) if (c) el.append(c instanceof Node ? c : document.createTextNode(String(c)));
  return el;
}
const fmt = (n) => (n === null || n === undefined ? "–" : Number(n).toLocaleString());
const pct = (x) => (x === null || x === undefined ? "–" : `${Math.round(x * 100)}%`);
/** "1 search", "3 searches": the plural form is given where adding an s is wrong. */
const plural = (n, one, many) => `${fmt(n)} ${Number(n) === 1 ? one : many || `${one}s`}`;
/** ids in slices of at most `size`: the approval endpoints take 100 (links) or 200 (cleanups, prunes) at a time. */
function chunks(ids, size) { const out = []; for (let i = 0; i < ids.length; i += size) out.push(ids.slice(i, i + size)); return out; }
const stripWeak = (etag) => (etag ? String(etag).replace(/^W\//, "") : null);
function rel(iso) {
  if (!iso) return "never";
  const s = (Date.now() - new Date(iso).getTime()) / 1000;
  if (s < 90) return "just now";
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  if (s < 86400 * 2) return `${Math.round(s / 3600)} h ago`;
  return `${Math.round(s / 86400)} days ago`;
}
const daysSince = (iso) => (iso ? (Date.now() - new Date(iso).getTime()) / 86400000 : Infinity);
function toast(msg, ms = 2600) {
  for (const old of document.querySelectorAll(".toast")) old.remove();         // one at a time, never stacked
  const t = h("div", { class: "toast", role: "status", text: msg });
  document.body.append(t);
  setTimeout(() => t.remove(), ms);
}
/** A toast with an Undo button, for one-tap actions that take effect at once. */
function undoToast(msg, onUndo, ms = 8000) {
  for (const old of document.querySelectorAll(".toast")) old.remove();
  const t = h("div", { class: "toast", role: "status" }, h("span", { text: msg }),
    h("button", { type: "button", onclick: async () => { t.remove(); try { await onUndo(); } catch (e) { toast(e.message); } } }, "Undo"));
  document.body.append(t);
  setTimeout(() => t.remove(), ms);
}
// Crawled text reaches us with HTML entities (&#8220;). An inert parser turns them into characters; nothing is executed.
function decodeEntities(text) {
  return new DOMParser().parseFromString(`<!doctype html><body>${String(text || "")}`, "text/html").body.textContent;
}
function oddsSpan(p) {
  if (p === null || p === undefined || p === "") return h("span", { class: "muted", text: "–" });
  const v = Number(p);
  return h("span", { class: `odds ${v < 0.15 ? "lo" : v < 0.4 ? "mid" : "hi"}`, title: "Estimated chance Google indexes it",
    text: v > 0 && v < 0.005 ? "<1%" : pct(v) });
}
function markIn(text, phrase) {
  const i = (text || "").toLowerCase().indexOf((phrase || "").toLowerCase());
  if (i < 0 || !phrase) return [text || ""];
  return [text.slice(0, i), h("mark", { text: text.slice(i, i + phrase.length) }), text.slice(i + phrase.length)];
}
// Search Console's own link to a URL's inspection report (from the URL Inspection API), else the property's home.
// A link with the page URL in ?id= answers 404: Search Console's id is an opaque report id, not a URL.
// Only a report link Google issued: its id is opaque. A link carrying a page URL as id (built by older engine
// versions and still in uploaded data until the PC updates) answers 404, so it is never used.
function gscReportLink(link) {
  if (typeof link !== "string" || !link.startsWith("https://search.google.com/")) return null;
  try { return /^https?:/i.test(new URL(link).searchParams.get("id") || "") ? null : link; } catch { return null; }
}
function gscLink(prop, url, link) {
  if (gscReportLink(link)) return link;
  return prop ? `https://search.google.com/search-console?resource_id=${encodeURIComponent(prop)}` : null;
}
// Opening Search Console also copies the page URL, so it can be pasted straight into the inspect bar.
function gscButton(prop, url, link, label = "Open in Search Console") {
  const href = gscLink(prop, url, link);
  if (!href) return null;
  const direct = href !== gscLink(prop, url);
  return h("a", { class: "btn small", href, target: "_blank", rel: "noopener",
    title: direct ? "Opens this page's inspection report" : "Opens Search Console and copies the page URL: paste it into the inspect bar at the top",
    onclick: () => { try { navigator.clipboard.writeText(url).then(() => toast(direct ? "Page URL copied" : "Page URL copied: paste it into Search Console's inspect bar (Ctrl+V), then click Request indexing")); } catch { /* clipboard unavailable */ } } }, label);
}

const api = {
  /** One request, never longer than 20 s: {status, ok, etag, body}. etag sends If-None-Match, so an unchanged answer is
      an empty 304 (the browser passes it through instead of re-reading its cached copy). 401 goes to sign-in. */
  async raw(path, opts = {}) {
    const { etag, ...init } = opts;
    const ctl = typeof AbortController === "function" ? new AbortController() : null;
    const timer = ctl ? setTimeout(() => ctl.abort(), TIMEOUT_MS) : null;
    try {
      const headers = { ...(init.headers || {}), ...(etag ? { "If-None-Match": etag } : {}) };
      const r = await fetch(path, { credentials: "same-origin", ...init, headers, ...(ctl ? { signal: ctl.signal } : {}) });
      if (r.status === 401) { location.replace(`/login${location.hash || ""}`); throw new Error("Signed out"); }
      const tag = stripWeak(r.headers.get("ETag"));
      const tableAt = r.headers.get("X-Table-At");          // the version of a site table actually served
      if (r.status === 304 || r.status === 204) return { status: r.status, ok: true, etag: tag, tableAt, body: null };
      const ct = r.headers.get("Content-Type") || "";
      const body = ct.includes("json") ? await r.json() : await r.text();
      return { status: r.status, ok: r.ok, etag: tag, tableAt, body };
    } catch (e) {
      if (e && e.name === "AbortError") {
        throw new Error(init.method === "POST" ? "No answer within 20 seconds: it may have been saved. Refresh before trying again."
          : "No answer within 20 seconds");
      }
      throw new Error(e instanceof TypeError ? "Can't reach the dashboard" : (e && e.message) || "Request failed");
    } finally { if (timer) clearTimeout(timer); }
  },
  /** The body; null for "nothing uploaded yet" (404 under /api/data/) and for 204. Other errors throw, with .status. */
  async req(path, opts = {}) {
    const r = await this.raw(path, opts);
    if (r.status === 204 || (r.status === 404 && path.startsWith("/api/data/"))) return null;
    if (!r.ok) {
      const err = new Error((r.body && r.body.error) || `HTTP ${r.status}`);
      err.status = r.status; err.body = r.body;
      throw err;
    }
    return r.body;
  },
  get(path) { return this.req(path); },
  post(path, data) {
    return this.req(path, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(data) });
  },
};

/* ------------------------------------------------------------------ loading
   The page polls GET /api/status (about 1 KB) every minute. It carries the heartbeat and the version of /api/state, so
   /api/state is asked for again only when something in it changed, and then with If-None-Match. The summary is asked
   for again (conditionally) after each heartbeat, when the engine may have uploaded. A heartbeat alone never redraws
   the page: it only refreshes the status chip. */
function overlayStatus() {
  if (!S.st || !S.status) return;
  const set = S.st.settings || (S.st.settings = {});
  const newer = (key, value, at) => {
    const now = set[key] && set[key].value;
    const was = now && (now.received_at || now.at);
    if (value && (!was || String(at) >= String(was))) set[key] = { value, updated_at: at };
  };
  const seen = S.status.engine_last_seen, health = S.status.engine_health;
  if (seen) newer("engine_last_seen", seen, seen.at);
  if (health) newer("engine_health", health, health.received_at || health.at);
}
/** /api/state, asked conditionally once a copy is held. true when a new copy arrived. */
async function fetchState() {
  const r = await api.raw("/api/state", { etag: S.st ? S.stateEtag : null });
  if (r.status === 304) return false;
  if (!r.ok || !r.body || typeof r.body !== "object") throw new Error((r.body && r.body.error) || `HTTP ${r.status}`);
  S.st = r.body;
  S.stateEtag = r.etag;
  S.urlState = new Map((S.st.url_state || []).map((u) => [u.url, u]));
  overlayStatus();
  return true;
}
/** The uploaded summary, asked conditionally. true when a new copy arrived. */
async function fetchSummary() {
  S.summaryCheckedAt = Date.now();
  const r = await api.raw("/api/data/summary", { etag: S.summary ? S.summaryEtag : null });
  if (r.status === 304) return false;
  if (r.status === 404) { const had = S.summary !== null; S.summary = null; return had; }
  if (!r.ok) throw new Error((r.body && r.body.error) || `HTTP ${r.status}`);
  S.summary = r.body;
  S.summaryEtag = r.etag;
  return true;
}
/** The last connection check (null until there is one: the dashboard answers 204). */
async function fetchHealth() {
  S.healthAt = Date.now();
  S.health = await api.get("/api/data/health").catch(() => S.health || null);
  if (S.health === "") S.health = null;
}
function markLoaded() { S.loadedAt = Date.now(); S.loadError = null; }

/** Everything the pages draw from, asked again now (after the owner's own action, a Retry, a page that was away).
    Unchanged parts cost a 304. */
async function loadAll() {
  await Promise.all([fetchSummary(), fetchState()]);
  if (!S.healthAt || Date.now() - S.healthAt > 30 * 60000) await fetchHealth();
  markLoaded();
  renderChrome();
  showStale();
}

/** One poll: the status, then whatever it says changed. true when new data arrived. */
async function pollOnce() {
  if (S.noStatus) return (await fetchState()) | (await fetchSummary()) ? true : false;
  const r = await api.raw("/api/status");
  if (r.status === 404) { S.noStatus = true; return pollOnce(); }        // a dashboard from before /api/status
  if (!r.ok || !r.body) throw new Error((r.body && r.body.error) || `HTTP ${r.status}`);
  S.status = r.body;
  overlayStatus();
  let changed = false;
  if (!S.st || stripWeak(r.body.state_etag) !== S.stateEtag) changed = (await fetchState()) || changed;
  const seenAt = (r.body.engine_last_seen || {}).at || null;
  if (seenAt !== S.seenAtChecked || Date.now() - S.summaryCheckedAt > 10 * 60000) {
    changed = (await fetchSummary()) || changed;
    S.seenAtChecked = seenAt;
  }
  if (Date.now() - S.healthAt > 30 * 60000) await fetchHealth();
  return changed;
}
async function poll() {
  if (document.hidden) return;
  try { await pollOnce(); markLoaded(); maybeRender(); }
  catch (e) { S.loadError = e.message || "unreachable"; }
  renderChrome();
  showStale();
}
/** After a failure, a Retry or coming back to the page: ask for everything again. */
async function refresh() {
  const first = !S.st;
  try {
    await loadAll();
    if (first) render(); else maybeRender();
  } catch (e) { S.loadError = e.message || "unreachable"; renderChrome(); showStale(); }
}
/** Redraw only when what the page shows changed, and never while the owner is typing or has a dialog open. */
function maybeRender() {
  if (!S.st) return;
  const busy = document.querySelector("dialog[open]") || /^(INPUT|TEXTAREA|SELECT)$/.test((document.activeElement || {}).tagName || "");
  if (signature() !== S.drawnSig && !busy && routeOf(location.hash).route !== "settings") render();
}
/** What a redraw depends on. The heartbeat (engine_last_seen, engine_health) is left out on purpose. */
function signature() {
  const st = S.st || {};
  const ids = (rows, f) => (rows || []).map(f).join(",");
  const settings = Object.entries(st.settings || {}).filter(([k]) => !["engine_last_seen", "engine_health", "notify_state"].includes(k))
    .map(([k, v]) => `${k}=${v && v.updated_at}`).sort().join(";");
  return JSON.stringify([ids(st.links, (l) => `${l.id}${l.status}${(l.result || "").length}`), ids(st.prunes, (p) => `${p.id}${p.status}`),
    ids(st.cleanups, (c) => `${c.id}${c.status}`), ids(st.commands, (c) => `${c.id}${c.status}`), ids((st.runs || []).slice(0, 5), (r) => `${r.id}${r.status}`),
    ids(st.alerts, (a) => `${a.id}${a.acked}${a.resolved_at ? 1 : 0}`), ids(st.fixes, (f) => `${f.id}${f.status}`),
    // Each page's own marks, not only how many rows there are: an ignore or a request mark replaces its row in place.
    ids(st.url_state, (u) => `${u.url}|${Number(u.ignored) === 1 ? 1 : 0}|${u.requested_at || ""}|${u.updated_at || ""}`),
    settings, S.summary && S.summary.generated_at, ids(st.action_state, (a) => `${a.key}=${a.status}@${a.until || ""}`),
    S.summary && S.summary.verification && S.summary.verification.at]);
}

/** The banner shown while the dashboard cannot be reached: how old the data on the screen is, and a Retry. */
function showStale() {
  const app = document.getElementById("app");
  if (!app || !app.parentNode) return;
  let slot = document.getElementById("stale-slot");
  if (!S.loadError || !S.loadedAt) { if (slot) slot.remove(); return; }
  if (!slot) {
    slot = h("div", { id: "stale-slot", role: "status", style: { position: "sticky", top: "64px", zIndex: "4", width: "100%", maxWidth: "1280px",
      margin: "0 auto", padding: "12px clamp(16px, 3vw, 32px) 0" } });
    app.parentNode.insertBefore(slot, app);
  }
  const retry = h("button", { class: "btn small", type: "button", onclick: async (e) => { e.currentTarget.disabled = true; await refresh(); } }, "Retry");
  slot.replaceChildren(h("div", { class: "banner stale", style: { position: "static" } },
    h("span", { text: `Can't reach the dashboard; showing data from ${rel(new Date(S.loadedAt).toISOString())}` }), retry));
}

/** The version of a site's table the dashboard holds (summary.sites[].table_at), else the summary's own time: a cached
    table is used only while it is that version. */
function tableAt(site) {
  const meta = S.summary && (S.summary.sites || []).find((s) => s.site === site);
  return (meta && meta.table_at) || (S.summary && S.summary.generated_at) || null;
}
const inflight = {};
/** A site's table, or one part of it (prune, opportunities, crawl, revival) where the dashboard has parts; a page that
    needs one part then downloads a few KB instead of the whole table. Fetched again only when tableAt() moved, and then
    with If-None-Match. null when nothing was uploaded for the site. */
async function loadSite(site, part) {
  const want = tableAt(site);
  if (part) {
    // Parts come with table_at (the same engine version uploads both); without it, or when this version has none, the full table.
    const m = S.summary && (S.summary.sites || []).find((s) => s.site === site);
    // The diagnosis evidence travels only as its own part (the full table leaves it out), so it never falls back to it.
    if (!m || !m.table_at || S.noParts[site] === want) return part === "diagnosis" ? null : loadSite(site);
    const full = S.sites[site];
    if (full && part !== "diagnosis" && S.siteMeta[site] && S.siteMeta[site].checkedFor === want) return full;   // the full table has every other part
  }
  const key = part ? `${site}#${part}` : site;
  const meta = S.siteMeta[key] || {};
  const have = S.sites[key];
  if (Object.prototype.hasOwnProperty.call(S.sites, key) && want && (meta.checkedFor === want || (have && have.generated_at === want))) {
    S.siteMeta[key] = { ...meta, checkedFor: want };
    return have;
  }
  if (inflight[key]) return inflight[key];
  // at= pins the read to the version the summary names (the dashboard keeps the previous one readable), so a table
  // and its parts always come from the same upload.
  const q = new URLSearchParams();
  if (part) q.set("part", part);
  if (want) q.set("at", want);
  const path = `/api/data/site/${encodeURIComponent(site)}${q.toString() ? `?${q}` : ""}`;
  inflight[key] = (async () => {
    const r = await api.raw(path, { etag: have ? meta.etag : null });
    if (r.status === 304) { S.siteMeta[key] = { ...meta, checkedFor: want }; return have; }
    // No diagnosis part means the engine has not uploaded one for this site yet (it uploads an empty part once a site
    // has none to show): not a sign that parts are missing.
    if (r.status === 404 && part === "diagnosis") { S.sites[key] = null; S.siteMeta[key] = { checkedFor: want }; return null; }
    if (r.status === 404 && part) { S.noParts[site] = want; return null; }
    if (r.status === 404) { S.sites[key] = null; S.siteMeta[key] = { checkedFor: want }; return null; }
    if (!r.ok) throw new Error((r.body && r.body.error) || `HTTP ${r.status}`);
    S.sites[key] = r.body;
    // Another version than the one asked for (the summary is ahead of the committed table, or behind it by more than
    // one version): shown, but not remembered as that version, so the next refresh asks again.
    const exact = !want || !r.tableAt || r.tableAt === want;
    S.siteMeta[key] = { etag: r.etag, checkedFor: exact ? want : null, servedAt: r.tableAt || null };
    return r.body;
  })().finally(() => { delete inflight[key]; });
  const got = await inflight[key];
  if (got === null && part && part !== "diagnosis" && S.noParts[site] === want) return loadSite(site);
  return got;
}
/** "Data from 3 h ago": amber once the table is older than 36 hours. */
function dataPill(at) {
  if (!at) return null;
  const old = daysSince(at) * 24 > STALE_DATA_H;
  return h("span", { class: `pill ${old ? "warn" : ""}`, title: `Uploaded by the engine ${new Date(at).toLocaleString()}` },
    h("span", { class: `dot ${old ? "warn" : "ok"}` }), `Data from ${rel(at)}`);
}
const setting = (k, dflt) => (S.st && S.st.settings && S.st.settings[k] ? S.st.settings[k].value : dflt);
const stamp = (k) => (S.st && S.st.settings && S.st.settings[k] ? S.st.settings[k].updated_at || null : null);
/** Save settings: only the keys given, each guarded by the version the page was drawn from, so a stale phone or tab
    can never undo what another device saved. A 409 reloads and redraws. true when saved. */
async function saveSettings(values, okText, drawnStamps) {
  const keys = Object.keys(values);
  if (!keys.length) { toast("Nothing changed."); return false; }
  const expected = Object.fromEntries(keys.map((k) => [k, drawnStamps && k in drawnStamps ? drawnStamps[k] : stamp(k)]));
  try {
    try { await api.post("/api/settings", { ...values, _expected: expected }); }
    catch (e) {
      if (e.status === 400 && /_expected/.test(e.message)) await api.post("/api/settings", values);     // a dashboard from before the guard
      else throw e;
    }
  } catch (e) {
    if (e.status === 409) { await loadAll().catch(() => {}); render(); toast("Changed on another device; reloaded", 7000); return false; }
    toast(`Not saved: ${e.message}`, 7000);
    return false;
  }
  await loadAll().catch(() => {});
  if (okText) toast(okText, 7000);
  return true;
}
// Paused means paused in Settings now; the published results only know what was true when they were made.
const isPaused = (site) => (setting("sites_disabled", []) || []).includes(site);
function preset(v, params, keys) {
  if (!params || v.presetFor === location.hash) return;
  v.presetFor = location.hash;
  for (const k of keys) if (params.has(k)) { v[k] = params.get(k); v.page = 0; }
}

/* ------------------------------------------------------------------ derived numbers */
function siteNumbers(s) {
  const c = s.counts || {};
  const known = KNOWN.reduce((a, k) => a + (c[k] || 0), 0);
  return {
    urls: s.urls, indexed: c.INDEXED || 0, crawled: c.CRAWLED_NOT_INDEXED || 0, discovered: c.DISCOVERED_NOT_INDEXED || 0,
    unknown: c.UNKNOWN_TO_GOOGLE || 0, stale: (c.GOOGLE_STALE || 0) + (c.GOOGLE_PICKED_OTHER || 0),
    nodata: (c.NOT_INSPECTED || 0) + (c.NOT_CHECKED || 0), known, share: known >= 10 ? (c.INDEXED || 0) / known : null,
    conflicts: s.conflicts || 0, excluded: s.excluded || 0, earners: s.bing_earners || 0,
  };
}
/** URLs the prune queue wants out of Google (proposed, approved or applied): never on the request list or the Plan. */
function prunedUrls() {
  return new Set(((S.st && S.st.prunes) || []).filter((p) => ["proposed", "approved", "applied"].includes(p.status)).map((p) => p.url));
}
/** The request list: IndexGuide's one definition (Today's card, the Approvals hub and #/requests show the same
    pages), read with this tab's latest marks (S.urlState is updated the moment a page is marked requested). */
function openRequests() {
  if (!S.summary) return [];
  return IndexGuide.openRequests(S.summary, { ...(S.st || {}), url_state: [...(S.urlState || new Map()).values()] }, Date.now());
}
/** The engine's state in one rule for every page (IndexGuide): {cls, text, level, ...}. */
function engineStatus() {
  const es = IndexGuide.engineStatus(S.st, Date.now());
  return { ...es, cls: es.level };
}

function bucketBar(counts, onPick, active) {
  const bar = h("div", { class: "bar", role: "img", "aria-label": "URL states" });
  const legend = h("div", { class: "legend" });
  const keys = ORDER.filter((k) => counts[k]);
  for (const k of keys) {
    const seg = h("span", { class: `b-${BLOCKERS.has(k) ? "blocked" : k}`, title: `${LABEL[k]}: ${counts[k]}` });
    seg.style.flex = String(counts[k]);
    bar.append(seg);
    if (onPick) {
      legend.append(h("button", { type: "button", class: active === k ? "on" : null, onclick: () => onPick(active === k ? "" : k) },
        h("span", { class: `sw b-${BLOCKERS.has(k) ? "blocked" : k}` }), `${LABEL[k]} ${fmt(counts[k])}`));
    }
  }
  return onPick ? h("div", {}, bar, legend) : bar;
}

/* ------------------------------------------------------------------ chrome */
/** The status chip, the badges and the side menu's status line, all from IndexGuide. Runs after every poll (every
    minute, whether or not the dashboard answered), so "4 min ago" stays true. */
/** Today's cards (IndexGuide.needsYou) without those dismissed or snoozed in Actions; an urgent one always stays. Today,
    its badge and the header chip count this same list. */
function visibleNeeds(cards) {
  if (!S.summary || typeof ActionsUI !== "object" || typeof ActionModel !== "object" || typeof ActionModel.visibleNeeds !== "function") return cards;
  return ActionModel.visibleNeeds(ActionsUI.model(), cards);
}
function renderChrome() {
  if (!S.st) return;
  const now = Date.now();
  const cards = visibleNeeds(IndexGuide.needsYou(S.summary, S.st, null, now));
  const vd = IndexGuide.verdict(S.summary, S.st, now, cards);
  const b = IndexGuide.badges(S.summary, S.st, now, cards);
  const c = (S.status && S.status.counts) || null;
  const chip = document.getElementById("status-chip");
  if (chip) {
    chip.className = `status-chip s-${vd.level}`;
    chip.setAttribute("title", [vd.text, vd.detail].filter(Boolean).join(" "));
    chip.replaceChildren(h("span", { class: `dot s-${vd.level}`, "aria-hidden": "true" }), h("span", { text: vd.short }));
  }
  const badge = (id, n) => {
    const el = document.getElementById(id);
    if (el) el.textContent = n ? (n > 999 ? "999+" : String(n)) : "";
  };
  badge("b-today", b.today);
  badge("b-approvals", b.approvals);
  badge("b-primary-decisions", b.today);
  badge("b-alerts", b.alerts);
  // Soft, not red, when every open alert is a routine page change that Today folds under "Worth a look".
  const alertsBadge = document.getElementById("b-alerts");
  if (alertsBadge) alertsBadge.classList.toggle("soft", b.alertsTone === "none");
  badge("b-links", c ? c.links_proposed : (S.st.links || []).filter((l) => l.status === "proposed").length);
  // Waiting prunes on live sites, as the Approvals hub and Today count them (a paused site's are not waiting on you).
  badge("b-prune", Array.isArray(S.st.prunes) ? S.st.prunes.filter((p) => p.status === "proposed" && !isPaused(p.site)).length
    : c ? c.prunes_proposed : 0);
  badge("b-crawl", ((S.summary && S.summary.sites) || []).filter((x) => x.crawl && x.crawl.googlebot_7d &&
    crawlBad(x.crawl.status_7d) / x.crawl.googlebot_7d >= 0.1).length);
  const sel = document.getElementById("run-site");
  if (sel && !(document.getElementById("run-dlg") || {}).open) {
    sel.replaceChildren(h("option", { value: "", text: "All enabled sites" }),
      ...((S.summary && S.summary.sites) || []).map((s) => h("option", { value: s.site, disabled: isPaused(s.site),
        text: s.site + (isPaused(s.site) ? " (paused in Settings)" : "") })));
  }
  const es = engineStatus();
  const side = document.getElementById("side-status");
  if (side) side.replaceChildren(h("span", { class: `dot ${es.cls}` }), h("span", { class: "side-status-t", text: es.short || es.text }),
    h("span", { class: "muted tiny", text: S.summary ? plural((S.summary.sites || []).length, "website") : "" }));
}

/* ------------------------------------------------------------------ shared pieces */
function noData() {
  return h("div", { class: "card empty-state" }, h("div", { class: "es-t", text: "No data yet" }),
    h("div", { class: "small", text: "The engine on your PC uploads results after its next run. Use Run now, or wait for the daily run." }));
}
/** A page heading row: the title, then anything else (pills, a button), wrapping on a phone. */
// Where the top bar already shows the page's name (under 961px), the page's own h1 stays for screen readers only.
// On narrow screens the top bar already shows the title (#page-title): the page's own h1 stays for screen readers.
const pageTitle = (title) => h("h1", { class: "page-h1", text: title });
const pageHead = (title, ...rest) => {
  const tools = rest.filter(Boolean);
  return h("div", { class: "page-head" }, pageTitle(title), tools.length ? h("div", { class: "row" }, ...tools) : null);
};
/** "Show 20 more" under a list that `draw(n)` paints; the count lives in the view state, so a redraw keeps it. */
function moreButton(v, key, total, draw) {
  if ((v[key] || SHOW_STEP) >= total) return null;
  const left = total - (v[key] || SHOW_STEP);
  return h("div", { class: "pager" }, h("button", { class: "btn", type: "button", onclick: () => { v[key] = (v[key] || SHOW_STEP) + SHOW_STEP; draw(); } },
    `Show ${fmt(Math.min(SHOW_STEP, left))} more`), h("span", { class: "muted small", text: `${fmt(total - left)} of ${fmt(total)} shown` }));
}
/** A card's reason as visible text. On a phone a long one starts as two lines; a tap shows it all (the whole text is
    in the page either way, for screen readers and search). */
function whyLine(text, cls = "") {
  if (!text) return null;
  const clamp = PHONE && text.length > 110;
  return h("div", { class: `qcard-why ${cls} ${clamp ? "clamp" : ""}`, text, title: clamp ? "Tap to read it all" : null,
    onclick: clamp ? (e) => e.currentTarget.classList.toggle("clamp") : null });
}
/** replaceChildren without the empty slots: the DOM would write a null as the text "null". */
const fill = (el, ...kids) => el.replaceChildren(...kids.flat().filter((k) => k !== null && k !== undefined && k !== false));
/** A table cell with a site's name that wraps anywhere on a phone instead of widening the table. */
const siteCell = (site) => h("td", { style: { overflowWrap: "anywhere" } }, h("b", { text: site }));
/** A segmented control: [[key, label]] with the active one pressed. */
function seg(items, active, onPick, label) {
  return h("div", { class: "seg", role: "group", "aria-label": label || "Show" }, ...items.map(([k, text]) =>
    h("button", { type: "button", "aria-pressed": String(k === active), onclick: () => onPick(k) }, text)));
}
/** Lists longer than this draw only the rows near the screen (ActionsUI.vlist): a 6,000-row list stays a few hundred
    elements. Shorter ones keep "Show more". */
const LONG_LIST = 4 * SHOW_STEP;
const windowed = (n) => n > LONG_LIST && typeof ActionsUI === "object" && typeof ActionsUI.vlist === "function";

/** A list of pages with a Show-more pager, or windowed when long: returns the box; draw() paints it from the view state. */
function pagedList(v, key, items, card, empty) {
  if (windowed(items.length)) {
    const box = h("div", {});
    ActionsUI.vlist(box, items, card, { estimate: 150, overscan: 6 });
    return box;
  }
  const box = h("div", { class: "stack" });
  const draw = () => {
    const n = Math.min(items.length, v[key] || SHOW_STEP);
    fill(box, ...(items.length ? items.slice(0, n).map(card) : [empty || h("div", { class: "card empty", text: "Nothing here." })]),
      moreButton(v, key, items.length, draw));
  };
  draw();
  return box;
}

/* ------------------------------------------------------------------ approval queues: one toolbar, one card
   Prunes, cleanups and links share their states, their buttons and their bulk actions. Bulk actions confirm with the
   count and go in slices the endpoints accept (100 links, 200 cleanups or prunes per request). Every approval is still
   the owner's own tap; nothing here approves on its own. */
const QUEUES = {
  prune: { path: "/api/prune", size: 200, key: "prunes", route: "prune", one: "page", many: "pages", cap: () => Number(setting("prunes_per_site_per_day", 25)) },
  cleanup: { path: "/api/cleanup", size: 200, key: "cleanups", route: "cleanups", one: "post", many: "posts", cap: () => Number(setting("cleanups_per_site_per_day", 10)) },
  link: { path: "/api/link", size: 100, key: "links", route: "links", one: "link", many: "links", cap: () => Number(setting("links_per_site_per_day", 5)) },
};
// Owner transitions, as the endpoints allow them (functions/api/{link,cleanup,prune}.js): from these statuses, to that one.
const MOVE = { approve: [["proposed", "failed"], "approved"], reject: [["proposed", "approved"], "rejected"],
  cancel: [["approved"], "proposed"], undo: [["applied", "undo_failed"], "undo"], reopen: [["rejected", "failed", "undone"], "proposed"] };
const QUEUE_TABS = [["proposed", "Waiting", ["proposed"]], ["approved", "In progress", ["approved", "undo"]], ["applied", "Applied", ["applied"]],
  ["problems", "Needs a look", ["undo_failed", "failed"]], ["closed", "Closed", ["rejected", "undone"]]];
const STATE_CHIP = { proposed: ["s-none", "Waiting for you"], approved: ["s-busy", "Approved: your PC applies it"], undo: ["s-busy", "Undo queued"],
  applied: ["s-ok", "Applied"], failed: ["s-bad", "Failed"], undo_failed: ["s-bad", "Undo failed: still live"], rejected: ["s-none", "Rejected"],
  undone: ["s-none", "Undone"] };
/** The buttons a row gets in its status. 'undo_failed' means the change is still live: only a retried undo. */
function rowButtons(kind, status) {
  const keep = kind === "prune" ? "Keep the page" : "Reject";
  return ({ proposed: [["approve", "Approve", "primary"], ["reject", keep, ""]], approved: [["cancel", "Cancel", ""]],
    failed: [["approve", "Retry", "primary"], ["reject", keep, ""]], applied: [["undo", "Undo", ""]], undo_failed: [["undo", "Retry undo", "primary"]],
    rejected: [["reopen", "Reopen", ""]], undone: [["reopen", "Reopen", ""]] })[status] || [];
}
// One-at-a-time approval: sites whose own rules ask for a click on every change (gearuptofit AGENTS.md).
const isStrict = (site) => IndexGuide.STRICT_SITES.includes(site) && !(setting("autonomous", false) === true && setting("autonomous_strict_sites", false) === true);
// No autopilot or Autonomous work: every site until the owner opts it out by name (engine/pacing.py strict, P0 16 Dec 2026).
const noAutoWork = (site) => { const o = setting("strict_opt_out", []); return !(Array.isArray(o) && o.includes(site)); };
const pcNote = () => (engineStatus().cls === "bad" ? "your PC is off or asleep, so it happens when it is back" : "your PC picks it up within 10 minutes");

/** Send one owner decision for many rows, in slices. Rows that moved are updated here; anything unexpected reloads. */
async function queueAct(kind, ids, action, btn, done) {
  const q = QUEUES[kind];
  // Only the rows that can still make this move as the latest poll shows them: a bulk button drawn a minute ago must
  // not re-approve a page the owner kept on another device meanwhile (UI-2).
  const now = new Map((S.st[q.key] || []).map((r) => [String(r.id), r.status]));
  const list = ids.map(String).filter((id) => !now.has(id) || MOVE[action][0].includes(now.get(id)));
  const many = (n) => plural(n, q.one, q.many);
  if (!list.length) {
    toast("Nothing changed: the list was out of date, so it has been refreshed.", 7000);
    await loadAll().catch(() => {});
    renderChrome();
    render();
    return 0;
  }
  const label = btn ? btn.textContent : "";
  if (btn) { btn.disabled = true; btn.textContent = "Saving…"; }
  const rows = (S.st[q.key] || []).filter((r) => list.includes(String(r.id)) && MOVE[action][0].includes(r.status));
  let changed = 0, failed = null;
  try {
    for (const part of chunks(list, q.size)) changed += Number((await api.post(q.path, { ids: part, action })).changed) || 0;
  } catch (e) {
    if (btn) { btn.disabled = false; btn.textContent = label; }
    failed = e.message;
    if (!changed) { toast(`Not saved: ${e.message}`, 7000); return 0; }
  }
  if (!failed && changed && changed === rows.length) for (const r of rows) r.status = MOVE[action][1];
  else await loadAll().catch(() => {});
  // A slice that failed after others went through: say so, never with the success text (UI-6).
  toast(failed ? `Saved ${fmt(changed)} of ${many(list.length)}; ${fmt(list.length - changed)} not saved (${failed}). Try again.`
    : !changed ? "Nothing changed: the list was out of date, so it has been refreshed."
    : done ? done(changed) : action === "approve" ? `Approved ${many(changed)}. Your PC applies up to ${q.cap()} per site a day; ${pcNote()}.`
      : action === "undo" ? `Undo queued for ${many(changed)}: ${pcNote()}.` : action === "reject" ? `${kind === "prune" ? "Kept" : "Rejected"} ${many(changed)}.`
        : action === "cancel" ? `Back in the waiting list: ${many(changed)}.` : `Reopened ${many(changed)}.`, 8000);
  renderChrome();
  render();
  return changed;
}

/** The toolbar over a queue: status tabs with counts, a site filter, and the bulk actions of the open tab.
    rows: this queue's rows for the chosen site. Returns {node, shown} where shown are the rows of the open tab. */
function queueBar(kind, v, rows, allRows, opts = {}) {
  const q = QUEUES[kind];
  const count = (tab) => rows.filter((r) => tab[2].includes(r.status)).length;
  const tabs = QUEUE_TABS.filter((t) => t[0] === "proposed" || count(t));
  if (!tabs.some((t) => t[0] === v.tab)) v.tab = "proposed";
  const tab = QUEUE_TABS.find((t) => t[0] === v.tab);
  const shown = rows.filter((r) => tab[2].includes(r.status));
  const sites = [...new Set(allRows.map((r) => r.site))].sort();
  const waiting = (s) => allRows.filter((r) => r.site === s && r.status === "proposed").length;
  const picker = h("select", { "aria-label": "Website", onchange: (e) => { location.hash = `#/${q.route}${e.target.value ? `?site=${encodeURIComponent(e.target.value)}` : ""}`; } },
    h("option", { value: "", text: `All websites (${fmt(allRows.filter((r) => r.status === "proposed").length)} waiting)` }),
    ...sites.map((s) => h("option", { value: s, selected: s === v.site, text: `${s} · ${fmt(waiting(s))} waiting` })));
  const where = v.site ? ` on ${v.site}` : sites.length > 1 ? " on every website" : "";
  const bulk = (label, ids, action, question, cls = "") => (ids.length ? h("button", { class: `btn ${cls}`, type: "button", onclick: (e) => {
    if (confirm(question)) queueAct(kind, ids, action, e.currentTarget, action === "approve" && opts.approved ? opts.approved(ids) : undefined);
  } }, label) : null);
  const many = (n) => plural(n, q.one, q.many);
  const ids = (list) => list.map((r) => r.id);
  const recent = (days) => rows.filter((r) => r.status === "applied" && r.applied_at && daysSince(r.applied_at) <= days);
  const undoText = (list, span) => `Undo ${many(list.length)} applied${where} in the last ${span}?\n\nYour PC removes each change and checks the live page. ` +
    `${[...new Set(list.map((r) => r.site))].length > 1 ? `They are on ${plural([...new Set(list.map((r) => r.site))].length, "website")}.` : ""}`;
  let actions = [], note = null;
  if (v.tab === "proposed" && shown.length) {
    // A site whose own rules ask for the owner's click on every change (gearuptofit) is never in a bulk approval.
    const strict = shown.filter((r) => isStrict(r.site));
    // A paused site is left out too, as the Approvals hub, the badge and Today's sheet leave it out (UI-5).
    const paused = shown.filter((r) => !isStrict(r.site) && isPaused(r.site));
    const bulkable = shown.filter((r) => !isStrict(r.site) && !isPaused(r.site));
    const strictSites = [...new Set(strict.map((r) => r.site))].join(", ");
    const pausedSites = [...new Set(paused.map((r) => r.site))].join(", ");
    const useSheet = kind === "prune" && !v.site && bulkable.length > (typeof TodayModel === "object" ? TodayModel.BULK_LIMIT : 50) && typeof TodayUI === "object";
    // The sheet counts what it will offer itself: label its button with the sheet's own total.
    const sheetTotal = () => TodayModel.pruneSites(allRows, ((S.summary && S.summary.sites) || []).map((s) => s.site).filter((s) => !isPaused(s)), q.cap())
      .reduce((n, r) => n + r.count, 0);
    const approve = useSheet
      ? h("button", { class: "btn primary", type: "button", onclick: () => TodayUI.openPruneSheet("") }, `Approve all ${fmt(sheetTotal())}…`)
      : bulk(`Approve all ${fmt(bulkable.length)}`, ids(bulkable), "approve", `Approve all ${many(bulkable.length)}${where}?\n\n` +
        `Your PC applies up to ${q.cap()} per site a day, with a backup and a check of the live page. Each one can be undone.` +
        (strict.length ? `\n\nLeft out: ${many(strict.length)} on ${strictSites}, whose own rules ask for your click on each one.` : "") +
        (paused.length ? `\n\nLeft out: ${many(paused.length)} on ${pausedSites}, paused in Settings.` : ""), "primary");
    actions = [approve, bulk(`${kind === "prune" ? "Keep" : "Reject"} all ${fmt(shown.length)}`, ids(shown), "reject",
      `${kind === "prune" ? "Keep" : "Reject"} all ${many(shown.length)}${where}? They leave the waiting list; Reopen brings one back.`)];
    const notes = [strict.length ? `${strictSites}: its own rules ask for your click on every change, so its ${many(strict.length)} ` +
      `${bulkable.length ? "are left out of Approve all; " : ""}approve them one at a time.` : null,
    paused.length ? `${pausedSites}: paused in Settings, so its ${many(paused.length)} ${bulkable.length ? "are left out of Approve all; " : "wait; "}` +
      "resume the site to approve them all, or approve them one at a time." : null].filter(Boolean);
    if (notes.length) note = h("div", { class: "small muted", text: notes.join(" ") });
  } else if (v.tab === "applied") {
    const day = recent(1), week = recent(7);
    actions = [bulk(`Undo all 24 h (${fmt(day.length)})`, ids(day), "undo", undoText(day, "24 hours")),
      week.length > day.length ? bulk(`Undo all 7 d (${fmt(week.length)})`, ids(week), "undo", undoText(week, "7 days")) : null];
  } else if (v.tab === "problems") {
    const stuck = rows.filter((r) => r.status === "undo_failed");
    actions = [bulk(`Retry every undo (${fmt(stuck.length)})`, ids(stuck), "undo", `Ask your PC to undo ${many(stuck.length)}${where} again? They are still live.`, "primary")];
  }
  const node = h("div", { class: "stack" },
    h("div", { class: "row" }, tabs.length > 1 ? seg(tabs.map((t) => [t[0], `${t[1]} ${fmt(count(t))}`]), v.tab, (k) => { v.tab = k; v.shown = SHOW_STEP; render(); }, "Status") : null,
      sites.length > 1 || v.site ? picker : null),
    actions.filter(Boolean).length ? h("div", { class: "row" }, ...actions.filter(Boolean)) : null, note);
  return { node, shown };
}

/** One queue row as a card: title, chips, two numbers, the reason as text, and its buttons (full width on a phone). */
function queueCard(kind, r, { title, href, chips = [], numbers, why, extra, actions = [], state, approved }) {
  const [cls, text] = state || STATE_CHIP[r.status] || ["s-none", r.status];
  const strict = isStrict(r.site) && ["proposed", "failed"].includes(r.status) && kind !== "prune";
  return h("article", { class: `qcard ${r.status === "undo_failed" || r.status === "failed" ? "s-bad" : ""}`, "data-id": String(r.id) },
    h("div", { class: "qcard-head" }, href ? h("a", { href, target: "_blank", rel: "noopener", text: title }) : h("span", { text: title })),
    h("div", { class: "row small", style: { gap: "4px 6px" } }, ...chips,
      r.status === "proposed" && !state ? null : h("span", { class: `chip ${cls}`, text }),            // the Waiting tab says it already
      strict ? h("span", { class: "chip s-warn", title: "Its own rules ask for your click on every change", text: "needs your click" }) : null),
    numbers ? h("div", { class: "small muted", text: numbers }) : null,
    whyLine(why),
    extra || null,
    r.result ? h("div", { class: `tiny ${r.status === "failed" || r.status === "undo_failed" ? "bad" : "muted"}`, text: r.result }) : null,
    h("div", { class: "qcard-actions" }, ...actions,
      ...rowButtons(kind, r.status).map(([a, label, c]) => h("button", { class: `btn ${c}`, type: "button",
        onclick: (e) => queueAct(kind, [r.id], a, e.currentTarget, a === "approve" && approved ? approved([r.id]) : undefined) }, label))));
}

/* ------------------------------------------------------------------ the ranked to-do list (IndexGuide.priorities) */
const effortText = (m) => (m < 60 ? `${Math.max(1, Math.round(m))} min` : `about ${Math.round(m / 60)} h`);
/** An item's button: one that does what it says (approve a site's prunes in the sheet, resume), else a link. */
function ctaOf(p) {
  const cls = `btn small ${p.tier <= 1 ? "primary" : ""}`;
  if (p.action === "approve_prunes" && typeof TodayUI === "object") {
    return h("button", { class: cls, type: "button", onclick: () => TodayUI.openPruneSheet(p.site || "") }, p.cta);
  }
  if (p.action === "resume") {
    return h("button", { class: cls, type: "button", onclick: async (e) => {
      e.currentTarget.disabled = true;
      if (await saveSettings({ submit_paused: false }, "Resumed: your PC applies changes again from its next check.")) render();
    } }, p.cta);
  }
  return h("a", { class: cls, href: p.href, ...(/^https?:/.test(p.href) ? { target: "_blank", rel: "noopener" } : {}) }, p.cta);
}
function priorityList(items, limit) {
  const v = (S.view.__prio ||= { shown: limit });
  const ol = h("ol", { class: "prio" });
  const gainText = (g) => `≈ +${g < 1 ? g.toFixed(1) : Math.round(g)} ${g >= 0.95 && g < 1.5 ? "page" : "pages"} indexed`;
  const draw = () => {
    ol.replaceChildren(...items.slice(0, v.shown).map((p, i) => h("li", {},
      h("span", { class: `n t${p.tier}`, text: String(i + 1) }),
      h("div", { class: "body" },
        h("div", { class: "ttl", text: p.title }),
        h("div", { class: "muted small", text: p.why }),
        h("div", {},
          h("span", { class: `chip tier t${p.tier}`, text: p.label || IndexGuide.TIER[p.tier] }),
          p.gain !== null && p.gain !== undefined && p.gain >= 0.05 ? h("span", { class: "chip gain", title: "Expected extra pages in Google's index (model estimate)", text: gainText(p.gain) }) : null,
          p.clicks ? h("span", { class: "chip gain", title: "Estimated extra clicks per 4 weeks, from the site's own click-through by position", text: `≈ +${fmt(Math.round(p.clicks))} clicks / 4 wks` }) : null,
          p.minutes ? h("span", { class: "chip", text: `⏱ ${effortText(p.minutes)}` }) : null)),
      ctaOf(p))));
    more.hidden = items.length <= v.shown;
  };
  const more = h("button", { class: "btn small", type: "button", onclick: () => { v.shown = items.length; draw(); } }, `Show all ${items.length}`);
  draw();
  return h("div", { class: "stack" }, ol, more);
}

/** The portfolio's numbers, one definition for Analytics, Runs and the funnel: enabled sites only, with a footnote that
    names the paused ones (IndexGuide.portfolioTotals). */
const totals = () => IndexGuide.portfolioTotals(S.summary, { state: S.st });
function funnel(t) {
  const indexable = Math.max(0, t.urls - t.broken - t.excluded);
  const knownToGoogle = Math.max(0, t.known - t.unknown);
  const crawled = t.indexed + t.crawled + t.stale;
  const steps = [
    ["Found on your sites", t.urls, null],
    ["Indexable", indexable, `${fmt(t.urls - indexable)} blocked on purpose or by an error (noindex, redirect, canonical, 4xx/5xx)`],
    ["Known to Google", knownToGoogle, `${fmt(t.unknown)} unknown to Google · ${fmt(t.noData)} without Google data yet (about 2,000 checks a day per site)`],
    ["Crawled by Google", crawled, `${fmt(t.discovered)} discovered but not crawled yet`],
    ["Indexed", t.indexed, `${fmt(t.crawled + t.stale)} crawled but not indexed (or changed since Google's look): quality, duplication or weak internal links`],
  ];
  const max = Math.max(1, t.urls);
  return h("div", { class: "funnel", "data-urls": String(t.urls), "data-indexed": String(t.indexed) }, ...steps.map(([label, v, lost], i) => h("div", { class: "step" },
    h("div", { class: "row small" }, h("b", { text: label }), h("span", { class: "spacer" }), h("span", { class: "num", text: fmt(v) }),
      i ? h("span", { class: "muted tiny", text: `${pct(v / Math.max(1, steps[i - 1][1]))} of previous` }) : null),
    h("div", { class: "fbar" }, h("span", { class: i === steps.length - 1 ? "ok" : null, style: { width: `${Math.max(0.5, (v / max) * 100)}%` } })),
    lost ? h("div", { class: "muted tiny", text: lost }) : null)),
    t.footnote ? h("div", { class: "muted tiny", text: t.footnote }) : null);
}

function viewOverview(...args) { return lazyView("viewOverview", args); }

function trendChart() {
  const pts = S.st.runs.filter((r) => r.status === "ok" && r.summary && r.summary.totals && r.summary.totals.known)
    .map((r) => ({ t: new Date(r.finished_at || r.started_at).getTime(), y: r.summary.totals.indexed / r.summary.totals.known }))
    .reverse();
  if (pts.length < 2) return h("p", { class: "muted small", text: "The trend appears after the second run with Google data." });
  const W = 600, H = 160, P = 28;
  const t0 = pts[0].t, t1 = pts[pts.length - 1].t || t0 + 1;
  const ymax = Math.max(0.1, ...pts.map((p) => p.y)) * 1.15;
  const x = (t) => P + ((t - t0) / Math.max(1, t1 - t0)) * (W - 2 * P);
  const y = (v) => H - P + 6 - (v / ymax) * (H - 2 * P);
  const line = pts.map((p) => `${x(p.t).toFixed(1)},${y(p.y).toFixed(1)}`).join(" ");
  return svg("svg", { class: "chart", viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": "Indexed share over time" },
    ...[0, 0.5, 1].map((f) => svg("line", { class: "grid-line", x1: P, x2: W - P, y1: y(ymax * f / 1.15), y2: y(ymax * f / 1.15) })),
    ...[0, 0.5, 1].map((f) => svg("text", { x: 2, y: y(ymax * f / 1.15) + 4 }, pct(ymax * f / 1.15))),
    svg("polyline", { class: "l1", points: line }),
    svg("text", { x: P, y: H - 4 }, new Date(t0).toLocaleDateString()),
    svg("text", { x: W - P - 60, y: H - 4 }, new Date(t1).toLocaleDateString()));
}

/* ------------------------------------------------------------------ revival: traffic, Bing health, where the lost clicks went
   Everything here is read from the engine's upload: daily clicks from Bing and Google, Bing's own crawl report, and per-page
   changes between the latest 28 days and the 28 before. Associations in the engines' data, not causes. */
const VERDICT = { declining: ["bad", "Clear drop"], growing: ["good", "Clear rise"], stable: ["", "No clear change"], too_little_data: ["", "Too few clicks to judge"] };
// A percentage is shown only next to a clear drop or rise; otherwise it would read as a change the data does not support.
const judged = (t) => t && t.clicks && (t.clicks.verdict === "declining" || t.clicks.verdict === "growing");
const dsign = (p) => (p === null || p === undefined ? "–" : `${p > 0 ? "+" : ""}${Math.round(p)}%`);
const KIND = {
  live: ["Live pages that lost visibility", "Indexable and answering normally, so the page itself lost rankings or demand."],
  blocked: ["Pages that are blocked", "noindex, redirect, canonical elsewhere, robots.txt or errors: a fix, or a decision you already made."],
  gone: ["Removed pages", "The URL now answers 404 or 410."],
  moved: ["Pages that redirect elsewhere", "Their clicks may now be counted on the page they redirect to."],
  unlisted: ["Live but not in your sitemap or WordPress list", "Nothing tracks or submits these."],
  unchecked: ["Not in your list, not checked yet", "Small losses are checked a few at a time on each run."],
};
const ENGINE = { bing: "Bing", google: "Google" };

function verdictChip(t) {
  if (!t) return h("span", { class: "muted small", text: "no data" });
  const [cls, label] = VERDICT[t.clicks.verdict] || VERDICT.too_little_data;
  return h("span", { class: `chip v ${cls}`, text: label,
    title: t.clicks.confidence ? `${t.clicks.confidence} confidence (${t.clicks.z} standard errors)` : "A change must be at least 25% and clearly more than chance" });
}

function clicksChart(series, label) {
  if (!series || series.length < 14) return h("p", { class: "muted small", text: "The chart appears once there are two weeks of data." });
  const W = 640, H = 190, P = 32, n = series.length;
  const pts = series.map((_, i) => {
    const w = series.slice(Math.max(0, i - 6), i + 1);
    return [w.reduce((s, r) => s + r[1], 0) / w.length, w.reduce((s, r) => s + r[3], 0) / w.length];     // 7-day averages
  });
  const ymax = Math.max(1, ...pts.map((p) => Math.max(p[0], p[1]))) * 1.12;
  const x = (i) => P + (i / (n - 1)) * (W - 2 * P);
  const y = (val) => H - P + 4 - (val / ymax) * (H - 2 * P);
  const line = (k) => pts.map((p, i) => `${x(i).toFixed(1)},${y(p[k]).toFixed(1)}`).join(" ");
  const mark = (i, text) => [svg("line", { class: "mark", x1: x(i), x2: x(i), y1: P - 8, y2: H - P + 4 }), svg("text", { x: x(i) + 3, y: P - 1 }, text)];
  return svg("svg", { class: "chart tall", viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": label },
    ...[0, 0.5, 1].map((f) => svg("line", { class: "grid-line", x1: P, x2: W - P, y1: y(ymax * f / 1.12), y2: y(ymax * f / 1.12) })),
    ...[0, 0.5, 1].map((f) => svg("text", { x: 2, y: y(ymax * f / 1.12) + 4 }, String(Math.round(ymax * f / 1.12)))),
    ...(n >= 56 ? [...mark(n - 56, "previous 28 days"), ...mark(n - 28, "latest 28 days")] : []),
    svg("polyline", { class: "l2", points: line(0) }),
    svg("polyline", { class: "l1", points: line(1) }),
    svg("text", { x: P, y: H - 4 }, series[0][0]),
    svg("text", { x: W - P - 56, y: H - 4 }, series[n - 1][0]));
}
const chartLegend = () => h("div", { class: "legend small muted" },
  h("span", {}, h("span", { class: "sw", style: { background: "var(--accent)" } }), " Bing clicks per day"),
  h("span", {}, h("span", { class: "sw", style: { background: "var(--b-indexed)" } }), " Google clicks per day"),
  h("span", { text: "7-day averages" }));

function viewRevival(...args) { return lazyView("viewRevival", args); }

/* ------------------------------------------------------------------ Growth: search opportunities and AI crawler access */
const OPP_KIND = {
  close_to_top: ["Close to the top", "Shown at about positions 4 to 15 for a search with real demand. The top 3 is where most clicks start."],
  long_tail: ["Many small searches, one topic", "Shown at about positions 4 to 20 for several related searches. Each is too small to notice alone; together they have real demand. Answer the most common ones in the page, each under its own heading."],
  low_ctr: ["Ranks well, rarely clicked", "Already near the top but clicked far less than usual at that position on your site, by more than chance explains. The title or meta description is the usual cause."],
  split: ["Your pages compete with each other", "Two or more of your pages share one search's impressions and none reaches the top 3."],
  engine_gap: ["Ranks on Bing, missing on Google", "Bing shows the page in its top 8 for a search. Google has not indexed the page, or has it indexed and reports it far lower or not at all for that search. One engine already ranks it, so the page can rank."],
};
// A kind an area module adds is named by that module (panels.js registerKind); null when nobody names it.
const oppKind = (kind) => OPP_KIND[kind] || (globalThis.IEPanels ? IEPanels.kindLabel(kind) : null);
const SEARCH_BOTS = [["Googlebot", "Google"], ["bingbot", "Bing"], ["OAI-SearchBot", "ChatGPT search"],
  ["ChatGPT-User", "ChatGPT browsing"], ["Claude-SearchBot", "Claude search"], ["Claude-User", "Claude browsing"],
  ["PerplexityBot", "Perplexity search"], ["Perplexity-User", "Perplexity browsing"]];
const httpUrl = (u) => typeof u === "string" && /^https?:\/\//i.test(u);
const shortPath = (u) => { try { return new URL(u).pathname; } catch { return u || ""; } };

function aiAccessCard(sites) {
  const checked = sites.filter((s) => s.ai_access);
  const head = h("div", { class: "stack" }, h("h2", { text: "Crawler access evidence" }),
    h("p", { class: "muted small", text: "Home-page checks, not verified crawler visits or AI citations. Search and user-requested crawlers are distinct from training preferences." }));
  if (!checked.length) return h("div", { class: "card stack" }, head, h("div", { class: "empty", text: "Not checked yet: the next daily run does it." }));
  const stale = (s) => {
    const age = Date.now() - Date.parse(s.ai_access.checked_at || "");
    return !Number.isFinite(age) || age < -300000 || age > 48 * 3600000;
  };
  const botState = (s, bot) => {
    if (stale(s)) return "stale";
    const b = (s.ai_access.bots || []).find((x) => x.bot === bot);
    if (!b || (b.state === "allowed" && b.http !== 200)) return "unknown";
    return b.state;
  };
  const describe = (state) => ({
    allowed: ["HTTP 200", "good", "A request using this user-agent received HTTP 200; not proof of a real crawler visit."],
    robots_only: ["Robots only", "muted", "Robots rules allow the home page; no live user-agent probe."],
    blocked_robots: ["Robots block", "bad", "The observed robots.txt disallows the home page."],
    blocked_edge: ["Edge suspect", "bad", "The user-agent probe was challenged or refused; verify real crawler access."],
    stale: ["Stale", "muted", "Evidence is more than 48 hours old or has no valid check time."],
    unknown: ["Unknown", "muted", "Missing or inconclusive evidence; recheck before changing settings."]
  }[state] || ["Unknown", "muted", "Unrecognized evidence state."]);
  const cell = (s, bot) => {
    const [label, tone, title] = describe(botState(s, bot));
    return h("td", { class: "n small " + tone, title, text: label });
  };
  const stats = (s) => {
    const states = SEARCH_BOTS.map(([bot]) => botState(s, bot));
    return { blocks: states.filter((x) => x === "blocked_robots" || x === "blocked_edge").length,
      probes: states.filter((x) => x === "allowed").length,
      rules: states.filter((x) => x === "robots_only").length,
      unknown: states.filter((x) => x === "unknown" || x === "stale").length };
  };
  const anyBlocked = checked.filter((s) => stats(s).blocks);
  const anyUnknown = checked.some((s) => stats(s).unknown) || checked.length !== sites.length;
  const lines = h("ul", { class: "plain small show-sm" }, ...checked.map((s) => {
    const n = stats(s);
    const blocked = SEARCH_BOTS.filter(([bot]) => ["blocked_robots", "blocked_edge"].includes(botState(s, bot))).map(([bot]) => bot);
    return h("li", {}, h("b", { text: s.site + ": " }), h("span", { class: n.blocks ? "bad" : "muted",
      text: (blocked.length ? "Restrictions: " + blocked.join(", ") + "; " : "") + n.probes + " HTTP 200, " + n.rules + " robots only, " + n.unknown + " unknown/stale" }));
  }));
  return h("div", { class: "card stack" }, head,
    h("div", { class: "note small " + (anyBlocked.length ? "bad" : "muted"), text: anyBlocked.length
      ? "Restrictions or suspected edge blocks: " + anyBlocked.map((s) => s.site).join(", ") + ". Verify robots.txt and Cloudflare bot settings."
      : "No restrictions detected in the available home-page evidence." }),
    anyUnknown ? h("p", { class: "muted small", text: "Some checks are missing, inconclusive or stale; absence of a detected block is not proof of access." }) : null,
    checked.length < sites.length ? h("p", { class: "muted small", text: (sites.length - checked.length) + " sites have not been checked." }) : null,
    lines,
    h("div", { class: "tablewrap hide-sm" }, h("table", {},
      h("thead", {}, h("tr", {}, h("th", { text: "Site" }), ...SEARCH_BOTS.map(([bot, what]) => h("th", { class: "n", title: what, text: bot })),
        h("th", { text: "Training restrictions" }))),
      h("tbody", {}, ...checked.map((s) => h("tr", {}, h("td", { text: s.site }), ...SEARCH_BOTS.map(([bot]) => cell(s, bot)),
        h("td", { class: "small muted", text: stale(s) ? "Stale" : ((s.ai_access.training_blocked || []).join(", ") || "None detected") }))))))
    ,
    h("div", { class: "muted tiny", text: "HTTP 200 is a simulated probe; robots-only is a policy observation. Real crawling and citations need separate evidence." }));
}

/* ------------------------------------------------------------------ measured results of the engine's links */
function viewResults(...args) { return lazyView("viewResults", args); }

function viewGrowth(...args) { return lazyView("viewGrowth", args); }

/* A compact traffic card for the Analytics page. */
function trafficCard() {
  const sites = S.summary.sites.filter((s) => !isPaused(s.site) && s.traffic && (s.traffic.bing || s.traffic.google));
  if (!sites.length) return null;
  const sum = (k, f) => sites.reduce((n, s) => n + (((s.traffic[k] || {})[f]) || 0), 0);
  const big = (k) => {
    const now = sum(k, "clicks_now"), prev = sum(k, "clicks_prev");
    return h("div", { class: "kpi" }, h("div", { class: `v ${now < prev ? "bad" : now > prev ? "good" : ""}`, text: fmt(now) }),
      h("div", { class: "l", text: `${ENGINE[k]} clicks, latest 28 days (${fmt(prev)} the 28 before)` }));
  };
  const drops = sites.filter((s) => ["bing", "google"].some((k) => s.traffic[k] && s.traffic[k].clicks.verdict === "declining")).length;
  return h("div", { class: "card stack" }, h("div", { class: "row" }, h("h2", { text: "Search traffic", style: { margin: "0" } }), h("span", { class: "spacer" }),
    h("a", { href: "#/revival", class: "small", text: drops ? `${drops} site${drops > 1 ? "s" : ""} with a clear drop: open Revival →` : "Open Revival →" })),
    h("div", { class: "row" }, big("bing"), h("span", { class: "spacer" }), big("google")),
    clicksChart(S.summary.portfolio_series, "Daily clicks, all sites"), chartLegend());
}

/** "Google verdicts: 82% of pages, median 4 days old": how far the numbers can be trusted (summary.sites[].data_health). */
function dataHealthLine(meta) {
  const d = meta && meta.data_health;
  if (!d || d.verdict_share === null || d.verdict_share === undefined) return null;
  const age = d.median_verdict_age_days;
  const low = d.verdict_share < 0.7;
  return h("div", { class: `small ${low ? "warn" : "muted"}`, title: `${fmt(d.indexable - (d.unverified || 0))} of ${fmt(d.indexable)} indexable pages have a Google verdict` },
    `Google verdicts: ${pct(d.verdict_share)} of pages` + (age !== null && age !== undefined ? `, median ${plural(Math.round(age), "day")} old` : "") +
    (low ? ". The rest are checked a little every day (Google allows about 2,000 a day per site)." : ""));
}

/** One switch per site: keep measuring it, but change nothing on it (links, cleanups, prunes). Undo requests still run. */
function sitePauseToggle(site) {
  const list = setting("writes_paused_sites", []) || [];
  const on = list.includes(site);
  // The version this page was drawn from goes with the change: when another device paused or resumed a site since,
  // the server answers 409 and the page reloads, instead of this list silently undoing that (UI-3).
  const drawn = stamp("writes_paused_sites");
  const box = h("input", { type: "checkbox", name: "writes_paused_sites", checked: on, onchange: async (e) => {
    e.target.disabled = true;
    const now = setting("writes_paused_sites", []) || [];
    const next = e.target.checked ? [...new Set([...now, site])] : now.filter((s) => s !== site);
    const ok = await saveSettings({ writes_paused_sites: next }, e.target.checked
      ? `Changes paused on ${site}. It is still measured and submitted; undo requests still run.` : `Changes on ${site} resume on your PC's next tick.`,
    { writes_paused_sites: drawn });
    if (ok) render(); else e.target.disabled = false;
  } });
  return h("div", { class: `card stack ${on ? "note" : ""}`, style: { padding: "10px 14px" } },
    h("label", { class: "chk" }, box, h("b", { text: "Pause changes on this site" })),
    h("div", { class: "muted tiny", text: on ? "Paused: no link, cleanup or prune is applied here. Pages are still measured and submitted, and undo requests still run."
      : "Stops links, cleanups and prunes on this site only. It is still measured and submitted, and undo requests still run." }));
}

function viewSite(...args) { return lazyView("viewSite", args); }

function detailRow(site, meta, r, col, st, redraw) {
  const url = r[col.url];
  const act = async (action, extra = {}) => {
    try {
      const res = await api.post("/api/url", { url, site, action, ...extra });
      S.urlState.set(url, res.url_state);
      toast({ note: "Note saved", ignore: "Ignored: hidden from the work lists and never submitted", unignore: "No longer ignored",
        requested: "Marked as requested", unrequested: "Request mark removed" }[action] || "Saved");
      redraw();
    } catch (e) { toast(e.message); }
  };
  const note = h("textarea", { "aria-label": "Note", placeholder: "Note for yourself (kept in the dashboard)" });
  note.value = st.note || "";
  let why = [], trust = [];
  try { why = JSON.parse(r[col.why] || "[]"); } catch { /* older data */ }
  try { trust = JSON.parse(r[col.trust] || "[]"); } catch { /* older data */ }
  return h("tr", { class: "detail" }, h("td", { colspan: 5 }, h("div", { class: "stack" },
    h("div", {}, h("b", { text: "Why: " }), r[col.reason] || "–"),
    why.length && r[col.bucket] !== "INDEXED" ? h("div", {}, h("b", { text: "What holds it back (model): " }), why.join("; ")) : null,
    r[col.action] ? h("div", {}, h("b", { text: "What to do: " }), r[col.action]) : null,
    trust.length ? h("div", { class: "small" }, h("b", { text: "Claims to verify:" }),
      h("ul", {}, ...trust.map((t) => h("li", {}, h("span", { class: "chip", text: t.kind }), `“${t.excerpt}”`)))) : null,
    h("div", {}, ...(r[col.flags] || "").split(",").filter(Boolean).map((f) => h("span", { class: "chip", text: f })),
      h("span", { class: "chip", text: `${r[col.kind]} · ${fmt(r[col.words])} words · ${+r[col.in_sitemap] ? "in sitemap" : "not in sitemap"}` }),
      r[col.google] ? h("span", { class: "chip", text: `Google: ${r[col.google]}` }) : null),
    h("div", { class: "row" },
      h("a", { class: "btn small", href: url, target: "_blank", rel: "noopener" }, "Open page"),
      gscButton(meta.gsc_property, url, col.gsc_link === undefined ? null : r[col.gsc_link], "Inspect in Search Console"),
      st.ignored ? h("button", { class: "btn small", onclick: () => act("unignore") }, "Stop ignoring")
        : h("button", { class: "btn small", title: "Hide from work lists and never submit", onclick: () => act("ignore") }, "Ignore"),
      st.requested_at ? h("span", { class: "chip", text: `requested ${rel(st.requested_at)}` }) : null),
    note, h("div", {}, h("button", { class: "btn small", onclick: () => act("note", { note: note.value }) }, "Save note")),
    globalThis.IEPanels ? IEPanels.render("siteRow", { site, row: Object.fromEntries(Object.entries(col).map(([c, i]) => [c, r[i]])), h, loadSite }) : null)));
}

function linkPlan(data) {
  if (!data.plan || !data.plan.length) return null;
  return h("div", {}, h("h3", { text: "Internal links to add (from pages Google indexes or that earn Bing clicks)" }),
    h("div", { class: "tablewrap" }, h("table", {},
      h("thead", {}, h("tr", {}, h("th", { text: "On this page" }), h("th", { text: "Link to" }), h("th", { class: "hide-sm", text: "Shared terms" }))),
      h("tbody", {}, ...data.plan.slice(0, 40).map((p) => h("tr", {},
        h("td", { class: "page" }, h("a", { href: p.source, target: "_blank", rel: "noopener", text: p.source_title || p.source })),
        h("td", { class: "page" }, h("a", { href: p.target, target: "_blank", rel: "noopener", text: p.target_title || p.target })),
        h("td", { class: "hide-sm small muted", text: p.shared_terms })))))));
}

async function markUrl(url, site, action) {
  const res = await api.post("/api/url", { url, site, action });
  S.urlState.set(url, res.url_state);
}

/** Search Console for a page, in one tap: it opens Search Console (copying the URL for its inspect bar) and marks the
    page requested at once, with Undo. Requesting stays a manual step in Search Console; this only records it. */
function requestButton(r, label = "Request in Search Console", cls = "btn primary") {
  const prop = ((S.summary && S.summary.sites) || []).find((s) => s.site === r.site) || {};
  const href = gscLink(prop.gsc_property, r.url, r.link || r.gsc_link);
  if (!href) return null;
  return h("a", { class: cls, href, target: "_blank", rel: "noopener", "data-request": r.url, onclick: () => {
    try { navigator.clipboard.writeText(r.url).catch(() => {}); } catch { /* clipboard unavailable */ }
    markRequested(r);
  } }, label);
}
async function markRequested(r) {
  const before = S.urlState.get(r.url);
  S.urlState.set(r.url, { ...(before || { url: r.url, site: r.site }), requested_at: new Date().toISOString() });
  setTimeout(render, 30);                     // after the link has opened Search Console
  try {
    const res = await api.post("/api/url", { url: r.url, site: r.site, action: "requested" });
    S.urlState.set(r.url, res.url_state);
  } catch (e) {
    if (before) S.urlState.set(r.url, before); else S.urlState.delete(r.url);
    render();
    toast(`Not saved: ${e.message}`, 7000);
    return;
  }
  undoToast("Marked as requested. The page URL is copied: paste it into Search Console's inspect bar, then click Request indexing.", async () => {
    const res = await api.post("/api/url", { url: r.url, site: r.site, action: "unrequested" });
    S.urlState.set(r.url, res.url_state);
    render();
  }, 10000);
}
/** WordPress's post list searched for a page's title: the quickest way from a phone to the editor of that page. */
function wpFind(url, title) {
  try {
    const u = new URL(url);
    const words = decodeEntities(title || "") || decodeURIComponent(u.pathname).split("/").filter(Boolean).pop().replace(/[-_]+/g, " ");
    return `${u.origin}/wp-admin/edit.php?s=${encodeURIComponent(words)}`;
  } catch { return null; }
}

// A driver that points against the actions the plan recommends (more links lowering the odds, thin content raising them)
// is a quirk of the data, not advice: it is left out.
const CONTRARY = { inl_indexed: "lowers", inl_body: "lowers", inl_all: "lowers", log_words: "lowers", thin: "raises", near_dup: "raises", trust: "raises" };
function viewPlan(...args) { return lazyView("viewPlan", args); }

/* Pages no trusted page links to (engine/linkgaps.py): every site, WordPress or not. Advice only; nothing is applied. */
const GAP_LABEL = { UNKNOWN_TO_GOOGLE: "unknown to Google", DISCOVERED_NOT_INDEXED: "discovered, not crawled", CRAWLED_NOT_INDEXED: "crawled, not indexed" };
function linkGapsCard() {
  const sites = ((S.summary && S.summary.sites) || []).filter((s) => s.link_gaps && s.link_gaps.pages)
    .sort((a, b) => b.link_gaps.pages - a.link_gaps.pages);
  if (!sites.length) return null;
  const v = (S.view.__gaps ||= { site: "" });
  const total = sites.reduce((n, s) => n + s.link_gaps.pages, 0);
  const body = h("div", { class: "stack" });
  const show = async (site) => {
    v.site = site;
    body.replaceChildren(h("div", { class: "muted small", text: "Loading…" }));
    const data = site ? await loadSite(site).catch(() => null) : null;
    if (v.site !== site) return;
    const items = ((data && data.link_gaps) || {}).items || [];
    if (!site) { body.replaceChildren(); return; }
    if (!items.length) { body.replaceChildren(h("div", { class: "muted small", text: "No list for this site yet. It appears after the next full run." })); return; }
    body.replaceChildren(h("div", { class: "tablewrap" }, h("table", {},
      h("thead", {}, h("tr", {}, ...["Page that needs a link", "Links to it now", "Pages that could link to it"].map((x, i) => h("th", { class: i === 1 ? "n" : null, text: x })))),
      h("tbody", {}, ...items.map((x) => h("tr", {},
        h("td", { class: "page" }, h("a", { href: x.url, target: "_blank", rel: "noopener", text: x.title || shortPath(x.url) }),
          h("div", { class: "u", text: `${shortPath(x.url)} · ${GAP_LABEL[x.bucket] || x.bucket}` })),
        h("td", { class: "n", title: "audited pages of this site that link to it, anywhere on the page", text: fmt(x.inlinks) }),
        h("td", { class: "small" }, ...(x.sources.length ? x.sources.map((s) => h("div", {},
          h("a", { href: s.url, target: "_blank", rel: "noopener", text: s.title || shortPath(s.url) }),
          s.shared && s.shared.length ? h("span", { class: "muted tiny", text: `  same subject: ${s.shared.join(", ")}` }) : null))
          : [h("span", { class: "muted", text: "No indexed page on the same subject yet. Link it from the nearest hub or category page." })]))))))));
  };
  const select = h("select", { "aria-label": "Site with pages that need links", onchange: (e) => show(e.target.value) },
    h("option", { value: "", text: "Choose a site" }),
    ...sites.map((s) => h("option", { value: s.site, selected: v.site === s.site,
      text: `${s.site}: ${fmt(s.link_gaps.pages)} page${s.link_gaps.pages === 1 ? "" : "s"}${s.link_gaps.orphans ? `, ${fmt(s.link_gaps.orphans)} with no link at all` : ""}` })));
  if (v.site) show(v.site);
  return h("details", { class: "card stack", open: v.site ? "" : null },
    h("summary", {}, h("b", { text: `Pages no indexed page links to: ${fmt(total)} on ${sites.length} site${sites.length === 1 ? "" : "s"}` })),
    h("div", { class: "small muted", text: "Pages Google has not indexed, which none of the site's indexed (or Bing-earning) pages links to from its text. " +
      "Such a page has no route by which an engine would reach or value it. The list covers every site, including the ones the engine cannot edit, " +
      "and names indexed pages on the same subject that could link to each. Nothing here is changed automatically." }),
    h("div", { class: "row" }, select), body);
}

function viewLinks(...args) { return lazyView("viewLinks", args); }

/* ------------------------------------------------------------------ alerts
   Open alerts (neither acknowledged nor cleared by the engine) are grouped by kind, then by site, with one next step
   each. Good news never counts as unread: it is a weekly digest. */
const site_ = (s) => encodeURIComponent(s || "");
const pageQ = (s, u) => (u ? `#/site/${site_(s)}?q=${encodeURIComponent(shortPath(u))}` : `#/site/${site_(s)}`);
// kind -> [button, href(site, url)]: the one next step for each kind the engine raises (and the dashboard's own).
const ALERT_ACTION = {
  became_blocked: { label: "See the page", href: (s, u) => (u ? pageQ(s, u) : `#/site/${site_(s)}?bucket=NOINDEX`) },
  pages_blocked: { label: "See pages", href: (s) => `#/site/${site_(s)}?bucket=NOINDEX` },
  unblocked: { label: "See the page", href: pageQ },
  pages_unblocked: { label: "See pages", href: (s) => `#/site/${site_(s)}` },
  pages_redirected: { label: "See pages", href: (s) => `#/site/${site_(s)}?bucket=REDIRECTS` },
  dropped_from_google: { label: "See the page", href: pageQ },
  pages_dropped: { label: "See pages", href: (s, u) => pageQ(s, u) },
  newly_indexed: { label: "See the page", href: pageQ },
  content_shrank: { label: "See the page", href: pageQ },
  site_unavailable: { label: "See crawlers", href: (s) => `#/crawl?site=${site_(s)}` },
  site_failing: { label: "See crawlers", href: (s) => `#/crawl?site=${site_(s)}` },
  fetch_errors: { label: "See pages", href: (s) => `#/site/${site_(s)}?bucket=FETCH_FAILED` },
  googlebot_errors: { label: "See crawlers", href: (s) => `#/crawl?site=${site_(s)}` },
  googlebot_missing: { label: "See crawlers", href: (s) => `#/crawl?site=${site_(s)}` },
  sitemap_shrank: { label: "See site", href: (s) => `#/site/${site_(s)}` },
  sitemap_unstable: { label: "See site", href: (s) => `#/site/${site_(s)}` },
  sitemap_grew: { label: "See site", href: (s) => `#/site/${site_(s)}` },
  sitemap_pruned: { label: "See site", href: (s) => `#/site/${site_(s)}` },
  traffic_drop_google: { label: "See Revival", href: (s) => `#/revival?site=${site_(s)}` },
  traffic_drop_bing: { label: "See Revival", href: (s) => `#/revival?site=${site_(s)}` },
  traffic_up_google: { label: "See Revival", href: (s) => `#/revival?site=${site_(s)}` },
  traffic_up_bing: { label: "See Revival", href: (s) => `#/revival?site=${site_(s)}` },
  bing_index_bloat: { label: "See Bing health", href: (s) => `#/revival?site=${site_(s)}` },
  bing_robots_blocked: { label: "See Bing health", href: (s) => `#/revival?site=${site_(s)}` },
  bing_server_errors: { label: "See Bing health", href: (s) => `#/revival?site=${site_(s)}` },
  bing_missing_pages: { label: "See Bing health", href: (s) => `#/revival?site=${site_(s)}` },
  revival_duplicate_urls: { label: "See Revival", href: (s) => `#/revival?site=${site_(s)}` },
  ai_search_blocked: { label: "See access", href: (s) => `#/growth?site=${site_(s)}` },
  ai_search_unblocked: { label: "See access", href: (s) => `#/growth?site=${site_(s)}` },
  ai_training_access: { label: "See access", href: (s) => `#/growth?site=${site_(s)}` },
  autonomous_paused: { label: "See cleanups", href: (s) => `#/cleanups?site=${site_(s)}` },
  autonomous_blocked_no_login: { label: "Fix the login", href: () => "#/connections" },
  access_wordpress: { label: "Fix the login", href: () => "#/connections" },
  access_google: { label: "See connections", href: () => "#/connections" },
  access_bing: { label: "See connections", href: () => "#/connections" },
  inspection_errors: { label: "See runs", href: () => "#/runs" },
  fresh_site_unreachable: { label: "See crawlers", href: (s) => `#/crawl?site=${site_(s)}` },
  engine_run_killed: { label: "See runs", href: () => "#/runs" },
  engine_task_reverted: { label: "See runs", href: () => "#/runs" },
  engine_offline: { label: "See runs", href: () => "#/runs" },
  engine_rolled_back: { label: "See runs", href: () => "#/runs" },
  engine_updated: { label: "See runs", href: () => "#/runs" },
  engine_update_blocked: { label: "See runs", href: () => "#/runs" },
  engine_update_rejected: { label: "See runs", href: () => "#/runs" },
  upload_incomplete: { label: "See runs", href: () => "#/runs" },
  database_damaged: { label: "See runs", href: () => "#/runs" },
  equity_at_risk: { label: "See the pages", href: (s) => `#/alerts?site=${site_(s)}` },
  content_churn: { label: "See alerts", href: (s) => `#/alerts?site=${site_(s)}` },
  rankings_collapsed: { label: "See Recovery", href: (s) => `#/recovery?site=${site_(s)}` },
};
const alertAction = (a) => {
  const x = ALERT_ACTION[a.kind] || (/^traffic_|^bing_|^revival_/.test(a.kind) ? ALERT_ACTION.traffic_drop_google : null);
  return x ? { label: x.label, href: x.href(a.site || "", a.url || null) } : { label: a.site ? "See site" : "See runs", href: a.site ? `#/site/${site_(a.site)}` : "#/runs" };
};
// What a group of alerts of one kind says, by how many there are.
const ALERT_TITLE = {
  became_blocked: (n) => (n === 1 ? "A page became blocked" : `${fmt(n)} pages became blocked`),
  pages_blocked: () => "Pages became blocked", pages_redirected: () => "Pages now redirect",
  dropped_from_google: (n) => (n === 1 ? "A page left Google" : `${fmt(n)} pages left Google`), pages_dropped: () => "Pages left Google",
  content_shrank: (n) => (n === 1 ? "A page's text shrank" : `Text shrank on ${fmt(n)} pages`),
  site_unavailable: () => "A site stopped answering", site_failing: () => "A site keeps failing", fetch_errors: () => "Pages failed to load",
  googlebot_errors: () => "Googlebot gets errors", googlebot_missing: () => "Googlebot stopped coming",
  sitemap_shrank: () => "A sitemap lost URLs", sitemap_unstable: () => "A sitemap keeps changing", sitemap_grew: () => "A sitemap grew",
  traffic_drop_google: () => "Google clicks fell", traffic_drop_bing: () => "Bing clicks fell",
  bing_index_bloat: () => "Bing holds far more pages than the site has", bing_robots_blocked: () => "Bing asks for pages robots.txt blocks",
  bing_server_errors: () => "Bing meets server errors", revival_duplicate_urls: () => "Pages answer at two addresses",
  ai_search_blocked: () => "A search crawler is blocked", autonomous_paused: () => "Automatic cleanups stopped",
  autonomous_blocked_no_login: () => "Automatic work waits for a WordPress login", access_wordpress: () => "WordPress login failed",
  access_google: () => "Google access failed", access_bing: () => "Bing access failed", inspection_errors: () => "Google inspections are failing",
  fresh_site_unreachable: () => "A site missed the fresh check", engine_run_killed: () => "A run stopped before finishing",
  engine_task_reverted: () => "The engine's task went back to a console window", engine_offline: () => "Your PC went silent",
  engine_rolled_back: () => "The engine rolled back an update", engine_update_blocked: () => "An engine update is on hold",
  engine_update_rejected: () => "An engine update was rejected", upload_incomplete: () => "An upload was incomplete",
  equity_at_risk: () => "Pages with search history are out of search", content_churn: () => "Something keeps rewriting posts",
  rankings_collapsed: () => "Rankings collapsed (retired check)",
  redate_detected: () => "A link save re-dated a post", noindex_incident: () => "Noindex incident: pages flipped to noindex",
  engine_rules_unexplained: () => "Noindex rules the engine did not set",
  database_damaged: () => "The engine's database needs a look",
};
const GOOD_TITLE = { newly_indexed: "pages newly indexed", unblocked: "pages indexable again", pages_unblocked: "pages indexable again",
  traffic_up_google: "Google traffic rises", traffic_up_bing: "Bing traffic rises", engine_updated: "engine updates", ai_search_unblocked: "crawlers unblocked",
  sitemap_pruned: "sitemaps tidied", bing_missing_pages: "Bing notes on missing pages", ai_training_access: "training-crawler notes" };

async function ackAlerts(ids, btn) {
  if (btn) btn.disabled = true;
  let changed = 0;
  try {
    for (const part of chunks(ids, 500)) changed += Number((await api.post("/api/alert", { ids: part })).changed) || 0;
  } catch (e) { if (btn) btn.disabled = false; toast(`Not saved: ${e.message}`, 7000); return; }
  const set = new Set(ids);
  for (const a of S.st.alerts || []) if (set.has(a.id)) a.acked = 1;
  toast(changed ? `Acknowledged ${plural(changed, "alert")}.` : "Nothing changed: already acknowledged.");
  renderChrome();
  render();
}

function viewAlerts(...args) { return lazyView("viewAlerts", args); }

/* ------------------------------------------------------------------ request indexing */
const MANUAL_PER_PROPERTY = 10;
function viewRequests(...args) { return lazyView("viewRequests", args); }

/* ------------------------------------------------------------------ fixes */
function viewFixes(...args) { return lazyView("viewFixes", args); }

/* ------------------------------------------------------------------ runs, logs and the PC's health */
const RUN_FILTERS = [["daily", "Daily + manual"], ["fresh", "Fresh"], ["failed", "Failed"]];
const runOptions = (o) => Object.entries(o || {}).map(([k, val]) => (val === true ? k.replace(/_/g, " ") : `${k}=${val}`)).join(", ") || "all sites";
const minutes = (a, b) => (a && b ? Math.max(1, Math.round((new Date(b) - new Date(a)) / 60000)) : null);
/** Re-queue a run or command with the same kind and options; the toast carries the dashboard's note (PC offline). */
async function queueCommand(kind, options, btn) {
  if (btn) btn.disabled = true;
  try {
    const r = await api.post("/api/command", kind === "doctor" ? { kind } : { kind, options: options || {} });
    toast(r.note || (kind === "run" ? "Run queued. Your PC picks it up within 10 minutes." : "Queued. Your PC picks it up within 10 minutes."), 8000);
    await loadAll().catch(() => {});
    render();
  } catch (e) { if (btn) btn.disabled = false; toast(`Not queued: ${e.message}`, 7000); }
}
/** 14 days of heartbeats, one cell per hour: green when the PC checked in, blue while it ran, empty when silent. */
function uptimeStrip(data) {
  const b = (data && data.buckets) || [];
  if (!b.length) return h("p", { class: "muted small", text: "No heartbeats recorded yet." });
  const days = [];
  for (const x of b) {
    const day = x.start.slice(0, 10);
    if (!days.length || days[days.length - 1].day !== day) days.push({ day, hours: [] });
    days[days.length - 1].hours.push(x);
  }
  const cell = 12, gap = 2, label = 44, W = label + 24 * (cell + gap), H = days.length * (cell + gap);
  const g = svg("svg", { class: "chart", viewBox: `0 0 ${W} ${H}`, role: "img", "aria-label": `PC check-ins per hour, last ${days.length} days` });
  Object.assign(g.style, { width: "100%", maxWidth: `${W * 1.6}px`, height: "auto" });      // the grid's own shape, no empty bands
  days.forEach((d, i) => {
    g.append(svg("text", { x: 0, y: i * (cell + gap) + cell - 2 }, new Date(`${d.day}T12:00:00Z`).toLocaleDateString([], { weekday: "short", day: "numeric" })));
    for (const x of d.hours) {
      const hr = Number(x.start.slice(11, 13));
      const r = svg("rect", { x: label + hr * (cell + gap), y: i * (cell + gap), width: cell, height: cell, rx: 2 }, svg("title", {}, `${x.start.slice(0, 13)}:00 UTC · ${x.ticks} check-ins${x.busy ? `, ${x.busy} while running` : ""}`));
      r.style.fill = x.busy ? "var(--accent)" : x.ticks ? "var(--good)" : "var(--soft)";
      g.append(r);
    }
  });
  const silent = b.filter((x) => !x.ticks).length;
  return h("div", { class: "stack" }, g, h("div", { class: "legend small muted" },
    h("span", {}, h("span", { class: "sw", style: { background: "var(--good)" } }), " checked in"),
    h("span", {}, h("span", { class: "sw", style: { background: "var(--accent)" } }), " running"),
    h("span", {}, h("span", { class: "sw", style: { background: "var(--soft)", outline: "1px solid var(--line)" } }), " silent"),
    h("span", { text: `${plural(silent, "silent hour")} in the last ${plural(Math.round(b.length / 24), "day")} (UTC hours)` })));
}
/** The PC's own report from its heartbeat (engine_health): ticks, errors, retries, updates, the scheduled task, power. */
function healthCard() {
  const hl = setting("engine_health", null);
  if (!hl) return h("div", { class: "card stack" }, h("h2", { text: "System health" }),
    h("p", { class: "muted small", style: { margin: 0 }, text: "Your PC does not send a health report yet; it does once the engine has updated itself." }));
  const tick = hl.last_tick || {}, runs = hl.runs_7d || {}, up = hl.update || {}, pc = hl.pc || {};
  const stat = (big, label, cls) => h("div", { class: "s" }, h("b", { class: cls || null, text: big }), h("span", { class: "muted tiny", text: label }));
  const task = [pc.task_action && pc.task_action !== "unknown" ? pc.task_action : null, pc.task_logon && pc.task_logon !== "unknown" ? `logon ${pc.task_logon}` : null].filter(Boolean).join(", ");
  return h("div", { class: "card stack", id: "system-health" }, h("h2", { text: "System health" }),
    h("div", { class: "stat-grid" },
      stat(tick.at ? rel(tick.at) : "–", `last check${tick.outcome ? ` (${tick.outcome}${tick.ms ? `, ${Math.round(tick.ms / 1000)} s` : ""})` : ""}`),
      stat(fmt(hl.consecutive_errors || 0), "checks failed in a row", hl.consecutive_errors ? "bad" : ""),
      stat(fmt(runs.killed || 0), "runs stopped unfinished, 7 days", runs.killed ? "warn" : ""),
      stat(`${fmt(runs.ok || 0)} / ${fmt(runs.failed || 0)}`, "runs ok / failed, 7 days", runs.failed ? "warn" : ""),
      stat(fmt(((hl.pending_retries || {}).google_inspections) || 0), "Google inspections waiting for a retry"),
      stat(hl.last_ok_full_run_at ? rel(hl.last_ok_full_run_at) : "–", "last good full run")),
    tick.error ? h("div", { class: "small bad", text: `Last error: ${tick.error}` }) : null,
    h("ul", { class: "plain small" },
      h("li", {}, h("b", { text: "Engine: " }), up.version ? `version ${up.version}` : "version not reported", up.last_result ? `; last update: ${up.last_result}` : "",
        up.blocked ? h("span", { class: "warn", text: `; update on hold: ${up.blocked}` }) : null),
      task ? h("li", {}, h("b", { text: "Scheduled task: " }), task,
        pc.task_action === "python.exe" ? h("span", { class: "muted", text: " (a console window; Settings → Run without a console window hides it)" }) : null) : null,
      h("li", {}, h("b", { text: "PC: " }), [pc.boot_at ? `started ${rel(pc.boot_at)}` : null,
        Number.isFinite(pc.unexpected_shutdowns_7d) ? `${plural(pc.unexpected_shutdowns_7d, "unexpected shutdown")} in 7 days` : null,
        Number.isFinite(pc.disk_free_gb) ? `${fmt(Math.round(pc.disk_free_gb))} GB free` : null,
        Number.isFinite(pc.db_mb) ? `database ${fmt(Math.round(pc.db_mb))} MB` : null].filter(Boolean).join(" · ") || "not reported"),
      pc.unexpected_shutdowns_7d ? h("li", { class: "warn", text: "The PC lost power or crashed this week. In its BIOS, set 'Restore on AC power loss' to 'Power On', or use a small UPS." }) : null),
    h("div", { class: "muted tiny", text: `Reported ${rel(hl.received_at || hl.at)}.` }));
}

function viewRuns(...args) { return lazyView("viewRuns", args); }

const DOMAIN_RE = /^(?=.{4,80}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}$/;
const cleanDomain = (v) => {
  const d = String(v || "").trim().toLowerCase().replace(/^[a-z]+:\/\//, "").split(/[/?#:]/)[0].replace(/\.$/, "");
  return DOMAIN_RE.test(d) ? d : null;
};
/** Websites: every site the engine tracks (ticked = measured and changed), plus a box to add more by domain name.
    form: the Settings form's field registry, so the ticks are saved with the rest and only when they changed. */
function websitesCard(form, known) {
  const extra = setting("sites_extra", []) || [];
  const extraStamp = stamp("sites_extra");
  const bare = (d) => d.replace(/^www\./, "");
  const save = async (list, msg) => { if (await saveSettings({ sites_extra: list }, msg, { sites_extra: extraStamp })) render(); };
  const disabled = new Set(setting("sites_disabled", []) || []);
  const checks = known.map((s) => h("label", { class: "chk" }, h("input", { type: "checkbox", value: s, checked: !disabled.has(s) }), s));
  form.field("sites_disabled", () => checks.map((c) => c.firstChild).filter((i) => !i.checked).map((i) => i.value));
  const input = h("textarea", { rows: 3, placeholder: "One domain per line, e.g. example.com", "aria-label": "Websites to add" });
  const add = () => {
    const raw = input.value.split(/[\s,;]+/).filter(Boolean);
    const good = [...new Set(raw.map(cleanDomain).filter(Boolean))];
    const bad = raw.filter((x) => !cleanDomain(x));
    const have = new Set([...known, ...extra].map(bare));
    const fresh = good.filter((d) => !have.has(bare(d)));
    if (!fresh.length) { toast(bad.length ? `Not a domain name: ${bad.slice(0, 3).join(", ")}` : "Already tracked.", 6000); return; }
    save([...extra, ...fresh].slice(0, 100), `Added ${fresh.join(", ")}. Your PC starts tracking ${fresh.length === 1 ? "it" : "them"} on its next tick; ` +
      `the first full run discovers every URL${bad.length ? `. Skipped (not a domain): ${bad.slice(0, 3).join(", ")}` : ""}.`);
  };
  const pending = extra.filter((d) => !known.includes(d));
  return h("div", { class: "card stack" }, h("h2", { text: "Websites" }),
    checks.length ? h("div", { class: "grid sites-grid" }, ...checks) : null,
    h("div", { class: "muted tiny", text: "Unticked sites are skipped by every run, link edit, cleanup and fresh-content check, even when you pick one in Run now. To keep measuring a site but change nothing on it, use “Pause changes on this site” on its page." }),
    form.saveButton(),
    pending.length ? h("div", { class: "stack small" }, h("b", { text: "Added, waiting for the engine's first run" }),
      ...pending.map((d) => h("div", { class: "row" }, h("span", { text: d }), h("span", { class: "spacer" }),
        h("button", { class: "btn small", type: "button", onclick: () => save(extra.filter((x) => x !== d), `${d} removed.`) }, "Remove")))) : null,
    h("label", { class: "stack small" }, "Add websites", input),
    h("div", { class: "muted tiny", text: "Plain domain names. For full data, the site also needs the engine's Google service account as a user of its Search Console property " +
      "(Settings → Users and permissions) and to be in Bing Webmaster Tools. Without them the engine still discovers, audits and submits through IndexNow where a key file exists. " +
      "Link and cleanup work needs a WordPress login on the PC." }),
    h("div", {}, h("button", { class: "btn primary", type: "button", onclick: add }, "Add")),
    extra.filter((d) => known.includes(d)).length ? h("details", { class: "small" }, h("summary", { class: "muted", text: "Remove a website you added" }),
      ...extra.filter((d) => known.includes(d)).map((d) => h("div", { class: "row" }, h("span", { text: d }), h("span", { class: "spacer" }),
        h("button", { class: "btn small", type: "button", onclick: () => { if (confirm(`Stop tracking ${d}? Its results stay until the next run.`)) save(extra.filter((x) => x !== d), `${d} removed.`); } }, "Remove")))) : null);
}

/** The Settings form's memory: each field's value and version when the page was drawn. save() posts only what changed,
    guarded by those versions, so a phone left open on Settings can never undo what another device saved since. */
function settingsForm() {
  const fields = new Map(), drawn = {}, stamps = {};
  const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
  const form = {
    field(key, read) { fields.set(key, read); drawn[key] = read(); stamps[key] = stamp(key); },
    input(key, attrs, read) {
      const el = h("input", { name: key, ...attrs });
      form.field(key, () => read(el));
      return el;
    },
    changed() {
      const out = {};
      for (const [k, read] of fields) { const now = read(); if (!same(now, drawn[k])) out[k] = now; }
      return out;
    },
    async save(btn) {
      const values = form.changed();
      if (!Object.keys(values).length) { toast("Nothing changed."); return; }
      if (btn) btn.disabled = true;
      const expected = Object.fromEntries(Object.keys(values).map((k) => [k, stamps[k]]));
      const ok = await saveSettings(values, "Saved. The engine applies it on its next tick.", expected);
      if (btn) btn.disabled = false;
      if (ok) render();
    },
    saveButton: () => h("div", {}, h("button", { class: "btn primary", type: "button", onclick: (e) => form.save(e.currentTarget) }, "Save settings")),
  };
  return form;
}

const NOTIFY_KINDS = [["engine_silent", "Your PC goes silent"], ["engine_back", "It is back"], ["daily_run_missing", "The daily run did not happen"],
  ["run_failed", "A run failed"], ["high_alerts", "Urgent alerts"], ["digest", "The evening digest"]];
function viewSettings(...args) { return lazyView("viewSettings", args); }

/* ------------------------------------------------------------------ connections */
// What each status means and what to do about it, when the connection check gives no fix of its own.
const STATUS_HOWTO = {
  ok: "Working.", login_ok: "WordPress accepted the saved login.", configured: "Set up on the PC; the next online check confirms it works.",
  not_applicable: "Not needed for this site.", not_needed: "Not needed: the site is already in Search Console and Bing.",
  unverified: "Not checked yet: tap Check connections now (your PC must be on).", missing: "Not set up yet.",
  error: "Set up, but the service refused it. The fix line says what to renew.", login_failed: "WordPress refused the saved login: create a new Application Password.",
  no_credentials_folder: "No WordPress login on the PC for this site.", waiting: "The engine started setting this up; it finishes on a later run.",
  failed: "Set up once, but it stopped working.",
};
/** The setup checklist, one block per action that fixes something (IndexGuide.setupActions, as Today's Setup card
    counts them): one Cloudflare token change that fixes 8 sites is one action, with the sites it covers. Optional
    actions and those onboarding is doing are marked and come last. */
function setupCard() {
  const actions = S.summary ? IndexGuide.setupActions(S.summary, S.st, Date.now()) : [];
  if (!actions.length) return h("div", { class: "card stack" }, h("h2", { text: "Setup checklist" }), h("p", { class: "small good", style: { margin: 0 }, text: "Nothing left to set up on the enabled sites." }));
  const needed = actions.filter((a) => a.needed).length, optional = actions.filter((a) => a.optional).length, waiting = actions.filter((a) => a.waiting).length;
  const sentence = (t) => (/[.!?]$/.test(t) ? t : `${t}.`);
  const cap = (t) => t.charAt(0).toUpperCase() + t.slice(1);
  const sitesOf = (a) => {
    // One line when the sites differ in nothing but their name; else one line per site with its own state. Each site's
    // reason shows unless the action is optional: onboarding in progress says what it waits for (review of 30 Nov 2026).
    if (a.sites.every((r) => !r.path && r.status === a.sites[0].status && (a.detail || a.optional || !r.detail))) {
      return h("div", { class: "small muted" }, h("b", { text: `${cap(a.sites[0].status)} on: ` }), a.sites.map((r) => r.site).join(", "));
    }
    return h("ul", { class: "plain small" }, ...a.sites.map((r) => h("li", { class: "muted" }, h("b", { text: `${r.site}: ` }), r.status +
      (!a.optional && !a.detail && r.detail ? `. ${r.detail}` : "") + (r.path ? ` (${r.path})` : ""))));
  };
  return h("div", { class: "card stack", id: "setup" },
    h("h2", { text: `Setup checklist: ${[needed ? plural(needed, "action") : "nothing required", optional ? `${fmt(optional)} optional` : "",
      waiting ? `${fmt(waiting)} in progress` : ""].filter(Boolean).join(", ")}` }),
    h("p", { class: "muted small", style: { margin: 0 }, text: "One-time steps, one per action: a single change can fix many sites. The engine re-checks them on every run." }),
    ...actions.map((a) => h("div", { class: "stack", style: { gap: "4px" }, "data-setup": a.key, "data-needed": String(a.needed) },
      h("div", { class: "row small" }, h("b", { text: a.title }),
        h("span", { class: `chip ${a.needed ? "s-warn" : "s-none"}`, text: a.needed ? plural(a.count, "site") : a.optional ? "optional" : "in progress" })),
      a.note ? h("div", { class: "small muted", text: a.note }) : null,
      a.detail && !a.optional ? h("div", { class: "small muted", text: `Why: ${sentence(a.detail)}` }) : null,
      h("div", { class: "small", text: `How: ${a.fix}` }),
      sitesOf(a))));
}

function viewConnections(...args) { return lazyView("viewConnections", args); }

/* ------------------------------------------------------------------ cleanups: every site's queue (#/cleanups)
   One line per post ("7 sections, 1,127 words to cut") with Preview, Approve and Reject; the preview opens in place.
   Sections about sources, safety or disclosures are the owner's alone, even in Autonomous mode: they are flagged with
   their headings. */
const CUT_KIND = { numbered: "Numbered template", leftover: "Pipeline leftover", boilerplate: "Repeated boilerplate" };
// Mirror of engine/cleanup.py OWNER_ONLY, used to name the headings of a row the engine flagged owner_only.
const OWNER_RE = /source|reference|resource|further reading|citation|disclos|disclaim|safe|warning|caution|medical|legal|affiliate|checklist|responsib|grounded|prove/i;
function cleanupCard(c, v) {
  const sections = c.sections || [];
  const words = c.words || sections.reduce((n, x) => n + (x.words || 0), 0);
  const owner = IndexGuide.ownerOnly(c);
  const heads = sections.map((x) => (x && x.heading) || "").filter((hd) => OWNER_RE.test(hd));
  const kinds = [...new Set(sections.map((x) => CUT_KIND[x.kind] || x.kind))].join(" · ");
  const box = h("div", { class: "stack small", style: { gap: "6px" } });
  const paint = () => fill(box, ...(v.preview[c.id] ? [h("ul", { class: "small", style: { margin: 0, paddingLeft: "18px" } }, ...sections.map((x) => h("li", {},
    h("span", { class: "chip", text: CUT_KIND[x.kind] || x.kind }), h("b", { text: x.heading }), h("span", { class: "muted tiny", text: ` · ${fmt(x.words)} words` }),
    x.excerpt ? h("div", { class: "tiny muted", text: `“${x.excerpt}${x.excerpt.length >= 180 ? "…" : ""}”` }) : null)))] : []));
  paint();
  const preview = h("button", { class: "btn", type: "button", "aria-expanded": String(Boolean(v.preview[c.id])), onclick: (e) => {
    v.preview[c.id] = !v.preview[c.id];
    e.currentTarget.textContent = v.preview[c.id] ? "Hide" : "Preview";
    e.currentTarget.setAttribute("aria-expanded", String(v.preview[c.id]));
    paint();
  } }, v.preview[c.id] ? "Hide" : "Preview");
  return queueCard("cleanup", c, {
    title: decodeEntities(c.title || "") || shortPath(c.url), href: httpUrl(c.url) ? c.url : null,
    chips: [v.site ? null : h("span", { class: "chip", text: c.site }),
      owner ? h("span", { class: "chip s-warn", title: "Sections about sources, safety or disclosures wait for you, even in Autonomous mode", text: "only you" }) : null,
      c.auto ? h("span", { class: "chip", text: "autonomous" }) : null],
    numbers: `${plural(sections.length, "section")}, ${fmt(words)} words to cut`,
    why: owner && heads.length ? `Sections only you may remove: ${heads.slice(0, 3).map((x) => `“${x}”`).join(", ")}${heads.length > 3 ? ` and ${heads.length - 3} more` : ""}.` : kinds,
    extra: box, actions: sections.length ? [preview] : [],
  });
}
function viewCleanups(...args) { return lazyView("viewCleanups", args); }

/* ------------------------------------------------------------------ recovery
   #/recovery: is each engine still showing each site, and what to do for one that collapsed. Its page decisions are at
   #/recovery/<site>; its cleanups at #/cleanups and its prune queue at #/prune. */
const VIS = {
  collapsed: ["Collapsed", "v bad"], severe_drop: ["Severe drop", "v bad"], declining: ["Declining", "v warn"], stable: ["Stable", "v"],
  growing: ["Growing", "v good"], never_visible: ["Little data", "", "The engine has seen very few impressions for this site"],
  too_little_data: ["Too new", "", "Not enough daily history to judge yet"],
};
const DECISION = {
  fix: ["Fix", "Earns impressions or clicks but is flagged (trust, thin, templated). Fix these first: they are pages Google still shows."],
  noindex: ["Noindex", "No clicks and next to no impressions on either engine, and thin, flagged or left out of Google's index. Noindex is reversible."],
  merge: ["Merge", "A near-copy of a stronger page. Move anything unique into the target, then 301."],
  redirect: ["Redirect", "No search value, but other sites link to it. 301 to the target so the links keep counting."],
  review: ["Review", "The rules do not decide it. Your call."],
  keep: ["Keep", "Earns search traffic, or is the home page or a hub."],
};
function visChip(e) {
  const [label, cls, tip] = VIS[(e || {}).state] || VIS.too_little_data;
  return h("span", { class: `chip ${cls}`, text: label, title: tip || null, style: { whiteSpace: "nowrap" } });
}
function visLine(e, name) {
  if (!e || !e.ref_impr_per_day) return h("div", { class: "small muted", text: `${name}: not enough daily data yet.` });
  const st = e.step ? ` Biggest step down around ${e.step.day}: ${fmt(Math.round(e.step.before))} → ${fmt(Math.round(e.step.after))} impressions/day.` : "";
  return h("div", { class: "small" }, h("b", { text: `${name}: ` }), visChip(e),
    h("span", { text: ` ${fmt(Math.round(e.recent_impr_per_day))} impressions/day in the last 14 days against a usual ${fmt(Math.round(e.ref_impr_per_day))} (${pct(e.ratio)}).${st}` }));
}
function pruneCsv(site, rows) {
  const cols = ["decision", "url", "title", "why", "target", "bucket", "flags", "google_clicks_90d", "google_impr_90d", "bing_clicks", "bing_impr", "words", "age_days", "inbound_links"];
  // The Pages CSV's cell rule (IndexWorkspace.csv): crawled text that starts like a formula (=, +, -, @, or a tab or CR
  // first) gets a leading ' so a spreadsheet shows it as text; quotes, commas and line breaks (CR too) are quoted. Numbers
  // stay numbers.
  const esc = (v) => {
    if (typeof v === "number") return Number.isFinite(v) ? String(v) : "";
    let t = v === null || v === undefined ? "" : String(v);
    if (/^\s*[=+@-]/.test(t) || /^[\t\r\n]/.test(t)) t = `'${t}`;
    return /[",\r\n]/.test(t) ? `"${t.replace(/"/g, '""')}"` : t;
  };
  const text = [cols.join(","), ...rows.map((r) => cols.map((c) => esc(r[c])).join(","))].join("\n");
  saveFile(`prune-plan-${site}.csv`, ["﻿" + text], "text/csv;charset=utf-8");
}

/** Save text as a file. h() refuses any href but http(s), # and / (crawled data), which dropped these blob: links and
    made both CSV exports do nothing; the link is made here from local data, so it is set directly. */
function saveFile(name, parts, type) {
  const url = URL.createObjectURL(new Blob(parts, { type }));
  const a = h("a", { download: name });
  a.href = url;
  document.body.append(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function viewRecovery(...args) { return lazyView("viewRecovery", args); }

/** #/recovery/<site>: one decision per page, with its evidence and a CSV of all of them. */
function viewRecoveryPages(...args) { return lazyView("viewRecoveryPages", args); }

/* ------------------------------------------------------------------ route views loaded on demand (routes.js)
   The Command Center needs none of the views below the hubs; they live in routes.js, fetched once after the first
   paint or as soon as a view asks for one. A stub keeps each view's name: it answers at once when routes.js is
   there, else with a promise that render() shows a skeleton for. whenReady() lets a hub wrap either. */
let routesLoading = null;
function loadRoutes() {
  if (globalThis.IERoutes) return Promise.resolve(globalThis.IERoutes);
  if (!routesLoading) {
    routesLoading = new Promise((resolve, reject) => {
      const el = document.createElement("script");
      el.src = "/routes.js";
      el.onload = () => (globalThis.IERoutes ? resolve(globalThis.IERoutes) : reject(new Error("routes.js did not register")));
      el.onerror = () => { routesLoading = null; reject(new Error("Could not load this page's code; check the connection and try again")); };
      document.head.appendChild(el);
    });
  }
  return routesLoading;
}
function lazyView(name, args) {
  const R = globalThis.IERoutes;
  if (R) return R[name](...args);
  return loadRoutes().then((r) => r[name](...args));
}
const whenReady = (x, f) => (x && typeof x.then === "function" ? x.then(f) : f(x));

/* ------------------------------------------------------------------ hubs: Approvals, Sites, Activity (the phone's tabs) */
function hub(tabs, active, route, render_) {
  return whenReady(render_(), (inner) => h("div", { class: "stack" }, seg(tabs.map(([k, label, n]) => [k, n ? `${label} ${fmt(n)}` : label]), active,
    (k) => { location.hash = `#/${route}?tab=${k}`; }, "Section"), inner));
}
function viewApprovals(params) {
  const v = (S.view.__approvals ||= { tab: "" });
  const waiting = (rows) => (rows || []).filter((r) => r.status === "proposed" && !isPaused(r.site)).length;
  const tabs = [["prune", "Prune", waiting(S.st.prunes)], ["cleanups", "Cleanups", waiting(S.st.cleanups)], ["links", "Links", waiting(S.st.links)],
    ["requests", "Requests", S.summary ? openRequests().filter((r) => !isPaused(r.site)).length : 0], ["fixes", "Fixes", (S.st.fixes || []).filter((f) => f.status === "open").length]];
  const asked = params.get("tab");
  const tab = tabs.some((t) => t[0] === asked) ? asked : tabs.some((t) => t[0] === v.tab) ? v.tab : (tabs.find((t) => t[2]) || tabs[0])[0];
  v.tab = tab;
  const empty = new URLSearchParams();
  return hub(tabs, tab, "approvals", () => ({ prune: viewPrune, cleanups: viewCleanups, links: viewLinks, requests: viewRequests, fixes: viewFixes })[tab](empty));
}
const TOOLS = [["#/pages", "Pages", "Every URL that needs a look, with its evidence and one next action"],
  ["#/growth", "Growth", "Searches your pages already show for, and where one change pays"],
  ["#/recovery", "Recovery", "Sites an engine stopped showing, and a decision per page"],
  ["#/revival", "Revival", "Where clicks went, page by page, and Bing's crawl report"],
  ["#/crawl", "Crawlers", "What Googlebot and Bingbot fetched, day by day"],
  ["#/plan", "Plan", "Pages to work on, ranked by expected gain"]];
function listRow(href, dotClass, title, sub, side) {
  return h("a", { class: "list-row", href },
    h("span", { class: `dot ${dotClass}`, "aria-hidden": "true" }),
    h("span", { class: "lr-main" }, h("span", { class: "lr-title", text: title }), h("span", { class: "lr-sub" }, ...[].concat(sub))),
    side || h("span", {}),
    svg("svg", { class: "chev", viewBox: "0 0 20 20", "aria-hidden": "true" }, svg("path", { d: "m8 5 5 5-5 5", fill: "none", stroke: "currentColor", "stroke-width": "1.8", "stroke-linecap": "round" })));
}
function viewSites() {
  if (!S.summary) return noData();
  const rows = IndexGuide.siteHealth(S.summary, S.st, Date.now(), { tables: S.sites });
  const tone = { bad: "s-bad", warn: "s-warn", ok: "s-ok", new: "s-none", paused: "s-none" };
  const spark = (points) => {
    const p = typeof TodayModel === "object" ? TodayModel.sparkPath(points) : null;
    if (!p) return h("span", {});
    return svg("svg", { class: `spark ${p.down ? "down" : ""}`, viewBox: "0 0 64 20", width: "64", height: "20", "aria-hidden": "true" },
      svg("path", { class: "area", d: p.area }), svg("path", { class: "line", d: p.line }));
  };
  const t = totals();
  return h("div", { class: "stack" }, pageHead("Sites", dataPill(S.summary.full_run_at || S.summary.generated_at)),
    h("div", { class: "small muted", text: `${fmt(t.indexed)} of ${fmt(t.urls)} URLs indexed on ${plural(t.sites, "enabled site")}.${t.footnote ? ` ${t.footnote}` : ""}` }),
    h("section", { class: "card" }, h("div", { class: "sec-head" }, h("h2", { text: "Health, worst first" })),
      h("div", {}, ...rows.map((r) => listRow(`#/site/${encodeURIComponent(r.site)}`, `s-${r.state}`, r.site,
        [h("span", { class: `chip ${tone[r.state]}`, text: r.chip }), h("span", { text: r.next.label })], spark(r.spark))))),
    h("section", { class: "card" }, h("div", { class: "sec-head" }, h("h2", { text: "Tools" })),
      h("div", {}, ...TOOLS.map(([href, title, sub]) => listRow(href, "s-busy", title, [h("span", { text: sub })])))));
}
function viewActivity(params) {
  const v = (S.view.__activity ||= { tab: "results" });
  const tabs = [["runs", "Runs", 0], ["alerts", "Alerts", IndexGuide.openAlerts(S.st).length], ["results", "Results", 0], ["overview", "Analytics", 0]];
  const asked = params.get("tab");
  const tab = tabs.some((t) => t[0] === asked) ? asked : v.tab;
  v.tab = tab;
  const empty = new URLSearchParams();
  const content = hub(tabs, tab, "activity", () => ({ runs: viewRuns, alerts: viewAlerts, results: viewResults, overview: viewOverview })[tab](empty));
  return whenReady(content, (inner) => h("div", { class: "stack" }, pageTitle("Autopilot & results"),
    h("div", { class: "row" }, h("a", { class: "btn", href: "#/settings" }, "Autopilot settings"),
      h("a", { class: "btn", href: "#/connections" }, "Connections"),
      h("a", { class: "btn", href: "#/settings?section=notifications" }, "Notifications")), inner));
}

/* ------------------------------------------------------------------ Pages: every URL that needs a look (#/pages)
   The former /workspace, inside the shell. One site's table loads by default; "All sites" loads the tables one after
   another, each cached by its table_at, and nothing refreshes on a timer. IndexWorkspace (workspace-model.js) decides. */
let modelLoading = null;
function loadModel() {
  if (globalThis.IndexWorkspace) return Promise.resolve(globalThis.IndexWorkspace);
  modelLoading ||= new Promise((resolve, reject) => {
    const s = document.createElement("script");
    s.src = "/workspace-model.js";
    s.onload = () => resolve(globalThis.IndexWorkspace);
    s.onerror = () => { modelLoading = null; reject(new Error("Could not load the page model")); };
    document.head.append(s);
  });
  return modelLoading;
}
/** The site to open first: the one with the most broken and conflicting pages among those light enough for a phone. */
function pagesDefaultSite() {
  const live = S.summary.sites.filter((s) => !isPaused(s.site));
  const score = (s) => IndexGuide.BROKEN_SET.reduce((n, k) => n + ((s.counts || {})[k] || 0), 0) + (s.conflicts || 0);
  const light = live.filter((s) => (s.urls || 0) <= 2500);
  return ([...(light.length ? light : live)].sort((a, b) => score(b) - score(a))[0] || S.summary.sites[0] || {}).site || "";
}
const FOCUS = [["broken", "Broken", "Answer 4xx or 5xx, or fail to load: fix, redirect, or drop from the sitemap"],
  ["conflicts", "Conflicts", "Listed in a sitemap but blocked (noindex, redirect, canonical or broken)"],
  ["decisions", "Your decision", "Content only you can judge: unverified claims, near-duplicates, Google picking another URL"],
  ["contradictions", "Out-of-date answers", "Google's last answer is older than what we see now: the engine re-checks these itself, no request needed"]];
function viewPages(...args) { return lazyView("viewPages", args); }

/* ------------------------------------------------------------------ router
   Every page has a route; the old hashes all still work. Anything else is Today. */
const safeDecode = (x) => { try { return decodeURIComponent(x); } catch { return x; } };   // a hand-typed "%" must not break the page
function routeOf(hash) {
  const [path, query] = String(hash || "").replace(/^#\/?/, "").split("?");
  const [route, ...rest] = path.split("/");
  return { route: route || "", arg: rest.join("/"), params: new URLSearchParams(query || "") };
}
const ROUTES = {
  "": { title: "Command center", view: () => (typeof viewToday === "function" ? viewToday() : noData()) },
  "actions": { title: "Actions", view: (p) => (typeof viewActions === "function" ? viewActions(p) : noData()) },
  "approvals": { title: "Approvals", view: viewApprovals },
  "prune": { title: "Prune queue", view: (p) => viewPrune(p) },
  "cleanups": { title: "Cleanups", view: viewCleanups },
  "links": { title: "Links", view: viewLinks },
  "requests": { title: "Request indexing", view: viewRequests },
  "fixes": { title: "Fixes", view: viewFixes },
  "sites": { title: "Sites", view: viewSites },
  "site": { title: "Site", view: (p, arg) => viewSite(safeDecode(arg), p) },
  "pages": { title: "Pages", view: viewPages },
  "growth": { title: "Growth", view: viewGrowth },
  "recovery": { title: "Recovery", view: viewRecovery },
  "revival": { title: "Revival", view: viewRevival },
  "crawl": { title: "Crawlers", view: (p) => viewCrawl(p) },
  "plan": { title: "Plan", view: viewPlan },
  "activity": { title: "Activity", view: viewActivity },
  "runs": { title: "Runs & logs", view: viewRuns },
  "alerts": { title: "Alerts", view: viewAlerts },
  "results": { title: "Results", view: viewResults },
  "overview": { title: "Analytics", view: viewOverview },
  "settings": { title: "Settings", view: viewSettings },
  "connections": { title: "Connections", view: viewConnections },
};
function pageSkeleton(what) {
  return h("div", { class: "stack", "aria-busy": "true" }, h("span", { class: "skeleton", style: { minHeight: "34px", maxWidth: "340px" } }),
    what ? h("div", { class: "muted small", text: `Loading ${what}…` }) : null,
    h("span", { class: "skeleton card" }), h("span", { class: "skeleton card" }), h("span", { class: "skeleton card" }));
}
function errorCard(e) {
  return h("div", { class: "card empty-state" }, h("div", { class: "es-t", text: "Could not load this page" }), h("div", { class: "small", text: e.message || String(e) }),
    h("button", { class: "btn", type: "button", onclick: () => render() }, "Try again"));
}

/** Draw the page the hash asks for. Each call takes a number; a slow page (a big site table on a phone) that finishes
    after the owner moved on is dropped, so it never paints over the page asked for since. */
async function render() {
  const app = document.getElementById("app");
  const seq = ++S.renderSeq;
  const { route, arg, params } = routeOf(location.hash);
  const key = Object.prototype.hasOwnProperty.call(ROUTES, route) && !(route === "site" && !arg) ? route : "";
  const r = ROUTES[key];
  const title = key === "site" ? safeDecode(arg) : key === "recovery" && arg ? safeDecode(arg) : r.title;
  const same = S.shownHash === location.hash;
  const paint = (node) => {
    const heading = document.getElementById("page-title");
    if (heading) heading.textContent = title;
    document.title = `${title} · Index Engine`;
    app.replaceChildren(node);
    if (!same && typeof window.scrollTo === "function") window.scrollTo(0, 0);
    S.shownHash = location.hash;
    S.drawnSig = signature();
  };
  let out;
  try { out = r.view(params, arg); } catch (e) { paint(errorCard(e)); return; }
  if (out && typeof out.then === "function") {
    if (!same) paint(pageSkeleton(key === "site" ? title : null));
    try { out = await out; } catch (e) { if (seq === S.renderSeq) paint(errorCard(e)); return; }
    if (seq !== S.renderSeq) return;
  }
  paint(out);
}

/* ------------------------------------------------------------------ boot */
function openRunDialog(site = "") {
  const dlg = document.getElementById("run-dlg");
  document.getElementById("run-site").value = site;
  dlg.showModal();
}
document.getElementById("run-cancel").addEventListener("click", () => document.getElementById("run-dlg").close());
// The form's submit event fires synchronously with the button press (the dialog's close event is queued and can be
// delayed in background tabs). method="dialog" then closes the dialog by itself.
document.getElementById("run-form").addEventListener("submit", async (e) => {
  if (!e.submitter || e.submitter.value !== "ok") return;
  await queueCommand("run", {
    site: document.getElementById("run-site").value || undefined,
    no_submit: document.getElementById("run-nosubmit").checked,
    force_audit: document.getElementById("run-force").checked,
    dry_run: document.getElementById("run-dry").checked,
  });
});
document.getElementById("logout").addEventListener("click", async () => {
  await api.post("/api/auth/logout", {}).catch(() => {});
  location.replace("/login");
});
window.addEventListener("hashchange", render);
// The area modules arrive after the first paint (panels.js): draw a view again that asked for a slot before they had.
window.addEventListener("ie-panels-ready", () => { render(); });
// Back to the page after a while (or back online): refresh at once instead of waiting for the next poll.
document.addEventListener("visibilitychange", () => { if (!document.hidden && (S.loadError || Date.now() - S.loadedAt > 60000)) refresh(); });
window.addEventListener("online", () => refresh());
setInterval(poll, POLL_MS);

loadAll().then(render).then(() => {
  if (globalThis.IEPanels && IEPanels.ensure) setTimeout(IEPanels.ensure, 0);
  setTimeout(() => loadRoutes().catch(() => { /* fetched again when a page needs it */ }), 0);
}).catch((e) => {
  S.loadError = e.message;
  document.getElementById("app").replaceChildren(h("div", { class: "card empty-state" }, h("div", { class: "es-t", text: "Could not load the dashboard" }),
    h("div", { class: "small", text: e.message }),
    h("button", { class: "btn primary", type: "button", onclick: async (ev) => { ev.currentTarget.disabled = true; await refresh(); if (!S.st) location.reload(); } }, "Try again")));
});
