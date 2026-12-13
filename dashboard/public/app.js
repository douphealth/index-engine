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
const isStrict = (site) => IndexGuide.STRICT_SITES.includes(site) && !(setting("autonomous", false) === true && setting("autonomous_strict_sites", false) === true);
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

function viewOverview() {
  if (!S.summary) return noData();
  const now = Date.now();
  const sites = S.summary.sites.map((s) => ({ s, n: siteNumbers(s) }));
  const t = totals();
  const lastRun = (S.st.runs || []).find((r) => r.trigger !== "fresh") || S.st.runs[0];
  const queued = S.st.commands.find((c) => c.status === "pending" || c.status === "running");
  const todo = IndexGuide.priorities(S.summary, S.st, now);
  const es = engineStatus();

  const kpi = (v, l, cls, key) => h("div", { class: "card kpi", "data-kpi": key || null }, h("div", { class: `v ${cls || ""}`, text: v }), h("div", { class: "l", text: l }));
  const head = pageHead("Analytics",
    h("span", { class: "pill" }, h("span", { class: `dot ${es.cls}` }), `Engine: ${es.short || es.text}`),
    h("span", { class: "pill" }, h("span", { class: `dot ${lastRun && lastRun.status === "failed" ? "bad" : "ok"}` }),
      lastRun ? `Last run ${rel(lastRun.finished_at || lastRun.started_at)} · ${lastRun.status}` : "No runs yet"),
    queued ? h("span", { class: "pill" }, h("span", { class: "dot warn" }), `Run ${queued.status} (queued ${rel(queued.created_at)})`) : null,
    dataPill(S.summary.full_run_at || S.summary.generated_at));

  const urgent = todo.filter((p) => p.tier === 0).length, quick = todo.filter((p) => p.tier === 1).length;
  const prioCard = h("div", { class: "card stack prio-card" },
    h("div", { class: "row" }, h("h2", { text: "Your priorities", style: { margin: "0" } }), h("span", { class: "spacer" }),
      todo.length ? h("span", { class: "muted small", text: `${plural(urgent, "urgent item")} · ${plural(quick, "approval or quick win", "approvals and quick wins")}` }) : null),
    todo.length ? priorityList(todo, 8)
      : h("p", { class: "muted", text: "Nothing needs you right now. The engine keeps submitting, checking and watching every page." }),
    h("div", { class: "muted tiny", text: "Ranked: urgent problems first, then approvals and quick wins, then technical fixes, then content work. " +
      "Submissions, inspections, re-checks and approved changes run on their own; this list is only what needs you." }));

  const kpis = h("div", { class: "grid kpis" },
    kpi(fmt(t.urls), "URLs found on your sites", "", "urls"),
    kpi(fmt(t.indexed), `Indexed by Google${t.known ? ` (${pct(t.indexed / t.known)} of checked)` : ""}`, "good", "indexed"),
    kpi(fmt(t.notIndexed), "Not indexed yet (incl. pages Google has not found)", "bad", "not-indexed"),
    kpi(fmt(t.broken), "Broken (4xx, 5xx, failed)", t.broken ? "warn" : "", "broken"),
    kpi(fmt(t.conflicts), "In a sitemap but blocked", t.conflicts ? "warn" : "", "conflicts"),
    kpi(fmt(t.earners), "Pages earning Bing clicks", "", "earners"));

  const imp = S.summary.impact || {};
  const rateTxt = (a, b) => (a ? `${b} of ${a} (${pct(b / a)})` : "not measured yet");
  const impact = h("div", { class: "card stack" }, h("h2", { text: `Last ${imp.days || 30} days` }),
    h("div", { class: "row" },
      h("div", { class: "kpi" }, h("div", { class: "v good", text: `+${fmt(imp.gained || 0)}` }), h("div", { class: "l", text: "entered Google's index" })),
      h("span", { class: "spacer" }),
      h("div", { class: "kpi" }, h("div", { class: "v bad", text: `−${fmt(imp.lost || 0)}` }), h("div", { class: "l", text: "dropped out" }))),
    h("div", { class: "small" }, h("b", { text: "Requests: " }), rateTxt((imp.requests || {}).measured, (imp.requests || {}).indexed), " last reported indexed among requests at least 7 days old"),
    h("div", { class: "small" }, h("b", { text: "New links: " }), rateTxt((imp.links || {}).measured, (imp.links || {}).indexed), " targets last reported indexed among links at least 7 days old"),
    h("div", { class: "small" }, h("b", { text: "Bing: " }), rateTxt((imp.bing || {}).measured, (imp.bing || {}).crawled_or_shown), " submitted URLs crawled since submission or shown in Bing"),
    h("div", { class: "muted tiny", text: "Action totals cover all eligible historical records, not just the period above. Current status may be based on older observations; these associations do not establish that an action caused indexing." }));

  const open = IndexGuide.openAlerts(S.st);
  const alertCard = h("div", { class: "card stack" }, h("h2", {}, "Alerts ", open.length ? h("span", { class: "badge", text: String(open.length) }) : null),
    open.length ? h("ul", { class: "plain" }, ...open.slice(0, 4).map((a) => h("li", { class: "alert-row small" },
      h("span", { class: `sev ${a.severity}` }), h("span", {}, h("b", { text: `${a.site || ""} ` }), a.message))))
      : h("p", { class: "muted small", text: "Nothing needs you. The engine watches every page for regressions on each run." }),
    h("a", { href: "#/alerts", class: "small", text: "All alerts →" }));

  const pruned = prunedUrls();
  const acts = (S.summary.actions || []).filter((a) => !pruned.has(a.url)).slice(0, 5);
  const actCard = h("div", { class: "card stack" }, h("h2", { text: "Top pages to work on" }),
    acts.length ? h("ul", { class: "plain" }, ...acts.map((a) => h("li", { class: "small" },
      h("b", { text: ACTION_SHORT[a.action] || a.action }), " · ", h("a", { href: a.url, target: "_blank", rel: "noopener", text: decodeEntities(a.title || "") || a.url }),
      h("div", { class: "muted tiny" }, `${a.site} · odds `, oddsSpan(a.p_now), h("span", { class: "arrow", text: "→" }), oddsSpan(a.p_after)))))
      : h("p", { class: "muted small", text: "Appears after a run with Google data." }),
    h("a", { href: "#/plan", class: "small", text: "Full plan →" }));

  const lever = (site) => todo.find((p) => p.site === site);
  const short = (title, site) => title.replace(` on ${site}`, "").replace(` in the ${site} sitemaps`, " in its sitemaps").replace(` from the ${site} sitemaps`, " from its sitemaps");
  const table = h("table", {},
    h("thead", {}, h("tr", {}, ...["Site", "URLs", "States", "Indexed", "Share", "Crawled", "Unknown", "Next step"].map((x, i) =>
      h("th", { class: [i && i !== 2 && i !== 7 ? "n" : "", [1, 2, 4, 5, 6].includes(i) ? "hide-sm" : ""].join(" ").trim() || null, text: x })))),
    h("tbody", {}, ...sites.map(({ s, n }) => {
      const lv = lever(s.site);
      return h("tr", { class: "click", onclick: () => (location.hash = `#/site/${encodeURIComponent(s.site)}`) },
        h("td", { style: { overflowWrap: "anywhere" } }, h("a", { href: `#/site/${encodeURIComponent(s.site)}`, text: s.site }), isPaused(s.site) ? h("span", { class: "chip", text: "paused" }) : null),
        h("td", { class: "n hide-sm", text: fmt(n.urls) }),
        h("td", { class: "hide-sm" }, bucketBar(s.counts || {})),
        h("td", { class: "n good", text: fmt(n.indexed) }),
        h("td", { class: "n hide-sm", text: pct(n.share) }),
        h("td", { class: "n hide-sm", text: fmt(n.crawled) }),
        h("td", { class: "n hide-sm", text: fmt(n.unknown) }),
        h("td", { class: "small lever" }, lv ? h("a", { href: lv.href, onclick: (e) => e.stopPropagation(), text: short(lv.title, s.site),
          ...(lv.href.startsWith("http") ? { target: "_blank", rel: "noopener" } : {}) })
          : h("span", { class: "muted", text: isPaused(s.site) ? "paused" : "nothing pending" })));
    })));

  return h("div", { class: "stack" }, head, prioCard, kpis, t.footnote ? h("div", { class: "muted tiny", text: t.footnote }) : null, trafficCard(),
    h("div", { class: "cols" },
      h("div", { class: "card" }, h("h2", { text: "Google indexed share of checked URLs" }), trendChart()),
      h("div", { class: "card" }, h("h2", { text: "Where pages get stuck" }), funnel(t))),
    h("div", { class: "grid kpis", style: { gridTemplateColumns: "repeat(auto-fit, minmax(min(100%, 280px), 1fr))", margin: "0" } }, actCard, impact, alertCard),
    h("h3", { text: "Sites" }), h("div", { class: "tablewrap" }, table));
}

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

async function viewRevival(params) {
  if (!S.summary) return noData();
  const sites = S.summary.sites.filter((s) => !isPaused(s.site) && s.traffic && (s.traffic.bing || s.traffic.google));
  const intro = h("div", { class: "stack" }, pageTitle("Revival"),
    h("p", { class: "muted", text: "Search traffic is the goal; indexation is only a means. This page shows, from Bing's and Google's own daily reports, where each " +
      "site's clicks are moving and which pages explain it. It shows associations in the engines' data. It cannot tell you why a page lost clicks." }));
  if (!sites.length) {
    return h("div", { class: "stack" }, intro, h("div", { class: "card empty", text: "No traffic history yet. The next engine run records daily clicks and impressions from Bing and Google, and Bing's crawl report." }));
  }
  const v = (S.view.__revival ||= { site: "" });
  preset(v, params, ["site"]);
  const eng = (s, k) => s.traffic[k] || null;
  const lostOf = (s) => ["bing", "google"].reduce((n, k) => n + Math.max(0, ((eng(s, k) || {}).clicks_prev || 0) - ((eng(s, k) || {}).clicks_now || 0)), 0);
  const attention = (s) => ["bing", "google"].some((k) => eng(s, k) && eng(s, k).clicks.verdict === "declining");
  const findingsOf = (s) => [...((s.bing_health || {}).findings || []), ...(s.revival_findings || [])];
  const order = [...sites].sort((a, b) => (attention(b) - attention(a)) || (lostOf(b) - lostOf(a)) || (findingsOf(b).length - findingsOf(a).length));
  const chosen = sites.some((s) => s.site === v.site) ? v.site : order[0].site;
  const open = (site) => { location.hash = `#/revival?site=${encodeURIComponent(site)}`; };

  // ---- all sites together
  const sum = (k, f) => sites.reduce((n, s) => n + ((eng(s, k) || {})[f] || 0), 0);
  const big = (k) => {
    const now = sum(k, "clicks_now"), prev = sum(k, "clicks_prev");
    return h("div", { class: "kpi" }, h("div", { class: `v ${now < prev ? "bad" : now > prev ? "good" : ""}`, text: fmt(now) }),
      h("div", { class: "l", text: `${ENGINE[k]} clicks, latest 28 days (${fmt(prev)} the 28 before)` }));
  };
  const ends = [...new Set(sites.flatMap((s) => ["bing", "google"].map((k) => (eng(s, k) || {}).end).filter(Boolean)))].sort();
  const together = h("div", { class: "card stack" }, h("h2", { text: "All sites together" }),
    h("div", { class: "row" }, big("bing"), h("span", { class: "spacer" }), big("google")),
    clicksChart(S.summary.portfolio_series, "Daily clicks from Bing and Google, all sites"), chartLegend(),
    h("div", { class: "muted tiny", text: `Latest 28 days of data vs the 28 before, each engine ending on its last reported day (${ends.join(", ")}). ` +
      "Totals are sums of the sites below; whether a change is real is judged for each site, not for the sum." }));

  // ---- one row per site
  const rows = order.map((s) => {
    const b = eng(s, "bing"), g = eng(s, "google"), hl = s.bing_health, nf = findingsOf(s).length;
    const change = (t) => (!t ? [h("span", { class: "muted", text: "–" })] : judged(t)
      ? [h("span", { class: t.clicks.pct < 0 ? "bad" : "good", text: dsign(t.clicks.pct) }), " ", verdictChip(t)] : [verdictChip(t)]);
    return h("tr", { class: `click ${s.site === chosen ? "sel" : ""}`, tabindex: "0", role: "button", "aria-label": `Show ${s.site}`, onclick: () => open(s.site),
      onkeydown: (e) => { if ((e.key === "Enter" || e.key === " ") && e.target === e.currentTarget) { e.preventDefault(); open(s.site); } } },
      siteCell(s.site),
      h("td", { class: "n", text: b ? fmt(b.clicks_now) : "–" }), h("td", {}, ...change(b)),
      h("td", { class: "n hide-sm", text: g ? fmt(g.clicks_now) : "–" }), h("td", { class: "hide-sm" }, ...change(g)),
      h("td", { class: "n hide-sm", title: hl ? `${fmt(hl.in_index)} pages in Bing's index, ${fmt(hl.known_urls)} URLs the engine can find` : "" },
        hl ? `${fmt(hl.in_index)} / ${fmt(hl.known_urls)}` : "–"),
      h("td", { class: "n", text: nf ? String(nf) : "–" }));
  });
  const table = h("div", { class: "tablewrap" }, h("table", {},
    h("thead", {}, h("tr", {}, ...["Site", "Bing clicks", "Bing change", "Google clicks", "Google change", "Bing index / URLs", "Findings"].map((x, i) =>
      h("th", { class: [1, 3, 5, 6].includes(i) ? `n${[3, 5].includes(i) ? " hide-sm" : ""}` : i === 4 ? "hide-sm" : null, text: x })))),
    h("tbody", {}, ...rows)));
  const method = h("details", { class: "card small" }, h("summary", { class: "muted", text: "How a change is judged" }),
    h("p", { text: "Each site's clicks in the latest 28 days are compared with the 28 days before. A change is called a clear drop or rise only when it is at least 25% " +
      "and more than 3 standard errors for count data (the square root of the two totals added). Below 50 clicks in both windows it is called too little data, " +
      "however large the percentage. Daily traffic is noisier than a pure count, so medium confidence is indicative, not proof." }));

  // ---- the chosen site
  const site = sites.find((s) => s.site === chosen);
  const data = await loadSite(chosen, "revival");
  const rev = (data && data.revival) || null;
  const detail = h("div", { class: "stack" }, h("div", { class: "page-head" }, h("h2", { text: chosen, style: { margin: 0 } }), dataPill(data && data.generated_at)),
    h("div", { class: "row" }, ...["bing", "google"].filter((k) => eng(site, k)).map((k) => h("span", { class: "pill" }, `${ENGINE[k]}: `, verdictChip(eng(site, k)),
      h("span", { class: "muted small", text: ` ${fmt(eng(site, k).clicks_prev)} to ${fmt(eng(site, k).clicks_now)} clicks` })))),
    rev ? h("p", { text: rev.headline }) : null,
    h("div", { class: "card stack" }, h("h3", { text: "Clicks per day" }), clicksChart(data && data.traffic_series, `Daily clicks, ${chosen}`), chartLegend()));

  if (rev && (rev.clicks_lost || rev.clicks_gained)) {
    const maxLost = Math.max(1, ...Object.values(rev.lost_by_kind).map((k) => k.clicks_lost));
    const live = (rev.lost_by_kind.live || {}).clicks_lost || 0;
    const cov = rev.coverage && rev.coverage.now;
    detail.append(h("div", { class: "card stack" }, h("h3", { text: "Where the lost clicks went" }),
      h("p", { class: "small", text: `${fmt(rev.pages_lost)} pages lost ${fmt(rev.clicks_lost)} clicks; ${fmt(rev.pages_gained)} pages gained ${fmt(rev.clicks_gained)}.` +
        (rev.clicks_lost ? ` ${fmt(live)} of the lost clicks (${Math.round((live / rev.clicks_lost) * 100)}%) were on live, indexable pages.` : "") }),
      h("div", { class: "bars" }, ...Object.entries(KIND).filter(([k]) => rev.lost_by_kind[k]).map(([k, [title, note]]) => h("div", { class: "bar-row" },
        h("div", { class: "row small" }, h("b", { text: title }), h("span", { class: "spacer" }),
          h("span", { class: "num", text: `${fmt(rev.lost_by_kind[k].clicks_lost)} clicks on ${fmt(rev.lost_by_kind[k].pages)} pages` })),
        h("div", { class: "track" }, h("span", { style: { width: `${Math.max(2, (rev.lost_by_kind[k].clicks_lost / maxLost) * 100)}%` } })),
        h("div", { class: "muted tiny", text: note })))),
      h("div", { class: "muted tiny", text: cov === null || cov === undefined ? "" :
        `Coverage: the page rows account for ${Math.round(cov * 100)}% of this site's clicks in the latest window. The engines report some low-volume traffic only at site level, so page totals can be lower than the site total.` })));
  }

  const findings = findingsOf(site);
  if (findings.length) {
    detail.append(h("div", { class: "card stack" }, h("h3", { text: "What deserves a look" }),
      ...findings.map((f) => h("div", { class: "finding small" }, h("span", { class: `sev ${f.severity}` }), h("span", { text: f.message })))));
  }
  const hl = site.bing_health;
  if (hl) {
    const stat = (v2, l) => h("div", { class: "s" }, h("b", { text: v2 }), h("span", { class: "muted tiny", text: l }));
    detail.append(h("div", { class: "card stack" }, h("h3", { text: `Bing's crawl report (${hl.day})` }),
      h("div", { class: "stat-grid" }, stat(fmt(hl.in_index), "pages in Bing's index"), stat(fmt(hl.known_urls), "URLs the engine can find"),
        stat(hl.ratio === null ? "–" : `${hl.ratio}×`, "index vs known URLs"), stat(dsign(hl.growth_pct), "index size, 30 days"),
        stat(fmt(hl.crawled_week), "pages crawled, last 7 days"), stat(fmt(hl.c4xx_week), "missing pages (4xx) hit"),
        stat(fmt(hl.c5xx_week + (hl.timeouts_week || 0) + (hl.dns_week || 0)), "server errors / timeouts"), stat(fmt(hl.robots_week), "blocked by robots.txt")),
      h("div", { class: "muted tiny", text: "From Bing Webmaster Tools' crawl statistics. \"Pages in index\" is Bing's own figure; the engine cannot list those pages, so use Index Explorer in Bing Webmaster Tools to see them." })));
  }

  if (rev && rev.losers.length) {
    const path = (u) => { try { return new URL(u).pathname; } catch { return u; } };
    detail.append(h("div", { class: "stack" }, h("h3", { text: `Pages to recover first (${rev.losers.length} biggest losses)` }),
      h("div", { class: "tablewrap" }, h("table", {},
        h("thead", {}, h("tr", {}, ...["Page", "Clicks", "Change", "What holds it back / what to do"].map((x, i) => h("th", { class: i === 1 ? "n" : i === 2 ? "n hide-sm" : i === 3 ? "hide-sm" : null, text: x })))),
        h("tbody", {}, ...rev.losers.map((l) => h("tr", {},
          h("td", { class: "page" }, h("a", { href: `#/site/${encodeURIComponent(chosen)}?q=${encodeURIComponent(path(l.url))}`, text: decodeEntities(l.title || "") || path(l.url) }),
            h("div", { class: "u", text: l.url }),
            h("div", { class: "show-sm small" }, h("span", { class: "chip", text: (KIND[l.kind] || [l.kind])[0] }), h("div", { text: l.todo }))),
          h("td", { class: "n", text: `${fmt(l.prev)} → ${fmt(l.now)}`, title: `Bing ${l.bing_prev} → ${l.bing_now}, Google ${l.google_prev} → ${l.google_now}` }),
          h("td", { class: "n bad hide-sm", text: fmt(l.delta) }),
          h("td", { class: "small hide-sm" }, h("span", { class: "chip", text: (KIND[l.kind] || [l.kind])[0] }), h("div", { text: l.todo })))))))));
  }
  if (rev && rev.gainers.length) {
    detail.append(h("details", { class: "card small" }, h("summary", { class: "muted", text: `Pages that gained the most (${rev.gainers.length})` }),
      h("div", { class: "stack" }, ...rev.gainers.map((g) => h("div", {}, h("b", { class: "good", text: `+${fmt(g.delta)} ` }),
        h("a", { href: g.url, target: "_blank", rel: "noopener", text: g.title || g.url }), h("span", { class: "muted tiny", text: `  ${fmt(g.prev)} → ${fmt(g.now)}` }))))));
  }
  // All sites together, then the chosen site (a tap on a row of the table opens it here), then every site.
  return h("div", { class: "stack" }, intro, together, detail, h("h3", { text: "Sites, most in need first" }), table, method);
}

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
function viewResults() {
  if (!S.summary) return noData();
  const R = S.summary.results || {};
  const g = R.growth, ix = R.index, cal = R.calibration || {};
  const signed = (x) => (x === null || x === undefined ? "–" : `${x > 0 ? "+" : ""}${Math.round(x * 100)}%`);
  const posTxt = (x) => (x === null || x === undefined ? "–" : x < 0 ? `${Math.abs(x)} places higher` : x > 0 ? `${x} places lower` : "no change");
  const stat = (big, label) => h("div", { class: "kpi" }, h("div", { class: "v", text: big }), h("div", { class: "l", text: label }));
  const learned = (k, what) => {
    const m = cal[k] || 1;
    if ((cal.source || {})[k] === "randomized") return `${what}: ranked by the controlled experiment (multiplier ${m}), which compares them with pages held back at random.`;
    return m > 1 ? `${what} measurably beat similar pages without links, so the engine now ranks them higher.`
      : m < 1 ? `${what} did not beat similar pages without links, so the engine now ranks them lower and favours what works.`
      : `${what}: not enough measured pages yet to change how they are ranked (needs 15).`;
  };
  const growthCard = g ? h("div", { class: "card stack" }, h("h2", { text: `Links to pages that already rank (${fmt(g.n)} measured)` }),
    h("div", { class: "grid kpis" },
      stat(signed(g.median_impr_lift), "impressions, beyond what similar unlinked pages did"),
      stat(signed(g.median_clicks_lift), "clicks, beyond similar unlinked pages"),
      stat(posTxt(g.median_pos_change), "average position, beyond similar unlinked pages"),
      stat(`${fmt(g.beat_controls)} of ${fmt(g.n)}`, `pages beat their comparison pages${g.p_value !== null && g.p_value !== undefined ? ` (chance this is luck: ${g.p_value < 0.001 ? "<0.1%" : Math.round(g.p_value * 1000) / 10 + "%"})` : ""}`)),
    h("p", { class: "small", text: learned("growth", "Links to ranking pages") }))
    : h("div", { class: "card stack" }, h("h2", { text: "Links to pages that already rank" }),
      h("p", { class: "muted small", text: "No page measured yet. Each page is measured 31 days after its first link: the 28 days before against the 28 days after, compared with similar pages of the same site that got no link." }));
  const indexCard = ix ? h("div", { class: "card stack" }, h("h2", { text: `Links to pages not indexed yet (${fmt(ix.n)} measured)` }),
    h("div", { class: "grid kpis" },
      stat(pct(ix.indexed_rate), "indexed by Google within 30 days of the link"),
      stat(pct(ix.control_rate), "of similar pages without a link, in the same 30 days"),
      stat(ix.lift === null || ix.lift === undefined ? "–" : `${ix.lift > 0 ? "+" : ""}${Math.round(ix.lift * 100)} pts`, "difference, in percentage points")),
    h("p", { class: "small", text: learned("index", "Links to unindexed pages") }))
    : h("div", { class: "card stack" }, h("h2", { text: "Links to pages not indexed yet" }),
      h("p", { class: "muted small", text: "No page measured yet. A page counts once Google has inspected it again after its first link (31+ days)." }));
  const rows = (R.pages || []).map((p) => {
    const d = p.data || {};
    const what = p.kind === "growth"
      ? `impressions ${signed(d.impr_lift)}, clicks ${signed(d.clicks_lift)} vs similar pages; position ${d.before && d.before.pos || "–"} → ${d.after && d.after.pos || "–"}`
        + (d.anchor_query ? `; “${d.anchor_query.query}” ${d.anchor_query.pos_before || "–"} → ${d.anchor_query.pos_after || "–"}` : "")
      : `${d.indexed ? "indexed" : "not indexed"} within 30 days (similar unlinked pages: ${pct(d.control_rate)})`;
    return h("tr", {}, h("td", { class: "page" }, h("a", { href: p.target, target: "_blank", rel: "noopener", text: shortPath(p.target) || p.target }),
      h("div", { class: "muted tiny", text: `${p.site} · ${p.kind === "growth" ? "already ranked" : "not indexed"} · ${plural(p.links, "link")} from ${(p.applied_at || "").slice(0, 10)}` })),
      h("td", { class: "hide-sm", text: p.kind === "growth" ? "already ranked" : "not indexed" }), h("td", { class: "n hide-sm", text: fmt(p.links) }),
      h("td", { class: "hide-sm", text: (p.applied_at || "").slice(0, 10) }), h("td", { class: "small", text: what }));
  });
  return h("div", { class: "stack" }, pageTitle("Results"),
    h("p", { class: "muted", text: "What the internal links the engine applied measurably did. Each linked page is compared with similar pages of the same site that got no link in the same weeks, so seasonal and site-wide swings cancel out. That comparison is strong evidence, not proof; the controlled experiment below is the proof, once it has enough pages." }),
    growthCard, indexCard, experimentCard(), crawlAfterCard(),
    rows.length ? h("div", { class: "card stack" }, h("h2", { text: "Measured pages" }), h("div", { class: "tablewrap" }, h("table", {},
      h("thead", {}, h("tr", {}, ...["Page", "Before the link", "Links", "First link", "Result"].map((x, i) => h("th", { class: i === 2 ? "n hide-sm" : i === 1 || i === 3 ? "hide-sm" : null, text: x })))),
      h("tbody", {}, ...rows)))) : null,
    globalThis.IEPanels ? IEPanels.render("results", { summary: S.summary, h }) : null);
}

async function viewGrowth(params) {
  if (!S.summary) return noData();
  const sites = S.summary.sites.filter((s) => !isPaused(s.site));
  const intro = h("div", { class: "stack" }, pageTitle("Growth engine"),
    h("div", { class: "row" }, h("a", { class: "btn", href: "#/plan" }, "Prioritized plan"), h("a", { class: "btn", href: "#/recovery" }, "Recovery"), h("a", { class: "btn", href: "#/revival" }, "Lost traffic"), h("a", { class: "btn", href: "#/crawl" }, "Crawler health")),
    h("p", { class: "muted", text: "Rankings and clicks, not only indexation: the searches your pages already appear for on Bing and Google, and where one specific change " +
      "is most likely to pay. Gains are estimated per 4 weeks from each site's own click-through by position. They are estimates, not promises: the engines decide." }));
  const v = (S.view.__growth ||= { site: "", kind: "", shown: SHOW_STEP });
  preset(v, params, ["site", "kind"]);
  const opp = (s) => s.opportunities || null;
  const withOpp = sites.filter((s) => opp(s) && opp(s).pairs);
  const ai = aiAccessCard(sites);
  const ctx = { summary: S.summary, sites, h, loadSite };
  const more = globalThis.IEPanels ? IEPanels.render("growth", ctx) : [];
  if (!withOpp.length) {
    return h("div", { class: "stack" }, intro, h("div", { class: "card empty", text: "No search-query data yet. The next daily run reads Google's query report; Bing's per-page queries are read a few pages at a time every 10 minutes." }), ai, ...more);
  }
  const order = [...withOpp].sort((a, b) => (opp(b).gain || 0) - (opp(a).gain || 0));
  const chosen = withOpp.some((s) => s.site === v.site) ? v.site : order[0].site;
  ctx.site = chosen;                       // an area module's opportunity card also gets the site shown
  const open = (site) => { location.hash = `#/growth?site=${encodeURIComponent(site)}`; };
  const rows = order.map((s) => {
    const o = opp(s), cov = o.coverage || {};
    const pages = (o.close_to_top || 0) + (o.low_ctr || 0) + (o.long_tail || 0);
    return h("tr", { class: `click ${s.site === chosen ? "sel" : ""}`, tabindex: "0", role: "button", "aria-label": `Show ${s.site}`, onclick: () => open(s.site),
      onkeydown: (e) => { if ((e.key === "Enter" || e.key === " ") && e.target === e.currentTarget) { e.preventDefault(); open(s.site); } } },
      siteCell(s.site),
      h("td", { class: "n", text: o.gain ? `+${fmt(Math.round(o.gain))}` : "–" }),
      h("td", { class: "n hide-sm", text: fmt(pages + (o.engine_gap || 0)) }),
      h("td", { class: "n hide-sm", text: fmt(o.close_to_top) }),
      h("td", { class: "n hide-sm", title: o.long_tail ? `${fmt(o.long_tail_searches || 0)} small searches grouped into ${plural(o.long_tail, "topic")}` : "", text: fmt(o.long_tail || 0) }),
      h("td", { class: "n hide-sm", text: fmt(o.low_ctr) }), h("td", { class: "n hide-sm", text: fmt(o.split) }),
      h("td", { class: "n hide-sm", title: o.engine_gap ? `${fmt(o.engine_gap_unindexed || 0)} of them not indexed by Google` : "", text: fmt(o.engine_gap || 0) }),
      h("td", { class: "n hide-sm", title: `${fmt(cov.bing_pages_read)} pages' Bing queries read so far`, text: cov.bing_impr_covered == null ? "–" : pct(cov.bing_impr_covered) }));
  });
  const table = h("div", { class: "tablewrap" }, h("table", {},
    h("thead", {}, h("tr", {}, ...["Site", "Extra clicks / 4 wks", "Pages to work on", "Close to the top", "Topics of small searches", "Rarely clicked", "Competing pages", "Ranks on Bing, not Google", "Bing data read"].map((x, i) =>
      h("th", { class: i ? `n${i > 1 ? " hide-sm" : ""}` : null, text: x })))),
    h("tbody", {}, ...rows)));

  const data = await loadSite(chosen, "opportunities");
  const all = ((data && data.opportunities) || {}).items || [];
  const kinds = [...new Set([...Object.keys(OPP_KIND), ...all.map((x) => x.kind)])].filter((k) => oppKind(k));
  const counts = Object.fromEntries(kinds.map((k) => [k, all.filter((x) => x.kind === k).length]));
  const kind = counts[v.kind] ? v.kind : "";
  const items = kind ? all.filter((x) => x.kind === kind) : all;
  const filter = seg([["", `All ${all.length}`], ...kinds.filter((k) => counts[k]).map((k) => [k, `${oppKind(k)[0]} ${counts[k]}`])],
    kind, (k) => { v.kind = k; v.shown = SHOW_STEP; render(); }, "Kind of opportunity");
  const pageLink = (u, title) => h("a", { href: `#/site/${encodeURIComponent(chosen)}?q=${encodeURIComponent(shortPath(u))}`, text: decodeEntities(title || "") || shortPath(u) || "/" });
  const query = (x, q) => h("div", { class: "small" }, h("span", { text: `“${q.query}”` }),
    h("span", { class: "muted tiny", text: `  position ${q.pos}, ${plural(q.impr, "impression")}, ${plural(q.clicks, "click")}` +
      (x.kind === "engine_gap" && x.google === "indexed" ? (q.google_pos != null ? `; Google position ${q.google_pos}` : "; no Google impressions") : "") }));
  const card = (x) => {
    const c = globalThis.IEPanels && IEPanels.card(x.kind, x, ctx); if (c) return c;
    const tip = h("details", { class: "why" }, h("summary", { text: "What to do" }), h("div", { text: x.advice }));
    if (x.kind === "split") {
      return h("article", { class: "qcard" }, h("div", { class: "qcard-head" }, h("span", { text: `“${x.query}”` })),
        h("div", { class: "row small", style: { gap: "4px 6px" } }, h("span", { class: "chip", text: ENGINE[x.src] || x.src }), h("span", { class: "chip", text: OPP_KIND.split[0] })),
        h("div", { class: "small muted", text: `${plural(x.impr, "impression")} shared by ${plural(x.pages.length, "page")}` }),
        ...x.pages.map((p) => h("div", { class: "small" },
          httpUrl(p.url) ? h("a", { href: p.url, target: "_blank", rel: "noopener", text: decodeEntities(p.title || "") || shortPath(p.url) }) : h("span", { text: p.title || p.url }),
          h("span", { class: "muted tiny", text: `  position ${p.pos}, ${plural(p.impr, "impression")}` }))), tip);
    }
    const qs = x.queries || [];
    // The engine links to pages close to the top with the searches' own wording; show where that stands.
    const lk = (S.st.links || []).filter((l) => l.target === x.url);
    const nApplied = lk.filter((l) => l.status === "applied").length;
    const nOpen = lk.filter((l) => l.status === "proposed" || l.status === "approved").length;
    const clicks = qs.reduce((n, q) => n + (q.clicks || 0), 0) || x.clicks || 0;
    return h("article", { class: "qcard" }, h("div", { class: "qcard-head" }, pageLink(x.url, x.title)),
      h("div", { class: "row small", style: { gap: "4px 6px" } }, h("span", { class: "chip", text: ENGINE[x.src] || x.src }), h("span", { class: "chip", text: (oppKind(x.kind) || ["Opportunity"])[0] }),
        nApplied || nOpen ? h("a", { class: "tiny", href: `#/links?site=${encodeURIComponent(chosen)}`, text: `Internal links: ${nApplied} applied${nOpen ? `, ${nOpen} waiting` : ""}` }) : null),
      h("div", { class: "small muted", text: `Position ${x.pos} · ${plural(x.impr_total || x.impr, "impression")} · ${plural(clicks, "click")}` }),
      x.kind === "engine_gap"
        ? h("b", { class: "good small", text: x.google === "not_indexed" ? "Bing ranks it; Google has not indexed it" : "Bing ranks it; Google does not for these searches" })
        : h("b", { class: "good small", text: `≈ +${fmt(Math.round(x.gain))} clicks / 4 wks` + (x.kind === "long_tail" ? ` from ${plural(x.searches, "search", "searches")}` : "") }),
      ...qs.slice(0, 3).map((q) => query(x, q)),
      qs.length > 3 ? h("details", { class: "why" }, h("summary", { text: `${plural(qs.length - 3, "more search", "more searches")}` }), ...qs.slice(3).map((q) => query(x, q))) : null,
      x.kind === "long_tail" && x.searches > qs.length ? h("div", { class: "muted tiny", text: `and ${plural(x.searches - qs.length, "smaller search", "smaller searches")} on the same topic` }) : null,
      tip);
  };
  const site = sites.find((s) => s.site === chosen);
  const cov = (opp(site) || {}).coverage || {};
  const detail = h("div", { class: "stack" }, h("div", { class: "page-head" }, h("h2", { text: chosen, style: { margin: 0 } }), dataPill(data && data.generated_at)),
    h("div", { class: "muted small", text: `${fmt(opp(site).pairs)} page-and-search pairs from the latest 4 weeks, ${fmt(opp(site).searches || 0)} of them listed below. Bing: queries read for ${fmt(cov.bing_pages_read)} pages so far` +
      (cov.bing_impr_covered != null ? `, covering ${pct(cov.bing_impr_covered)} of the site's Bing impressions` : "") + "; more pages are read every 10 minutes." }),
    filter,
    pagedList(v, "shown", items, card, h("div", { class: "card empty", text: "No opportunity of this kind clears the evidence bar yet. That is a result, not a gap: the engine only lists what the data supports." })));
  const method = h("details", { class: "card small" }, h("summary", { class: "muted", text: "How opportunities are found" }),
    h("p", { text: "Each site's click-through by position is learned from its own query data for each engine, pulled toward the portfolio's where data is thin, " +
      "and never allowed to rise as the position gets worse. \"Close to the top\" estimates the clicks the page would get at position 3 minus what it gets now. " +
      "\"Rarely clicked\" is listed only when the page gets under half the usual rate and the shortfall has less than a 2% chance of being luck. " +
      "Searches for the site's own name and searches with no letters (\"17-8\") are left out. Nothing here is changed automatically." }));
  // The chosen site first (tapping a row of the table below opens it here, at the top), then every site.
  return h("div", { class: "stack" }, intro, detail, h("h3", { text: "Every site", style: { margin: "6px 0 0" } }), table, method, ai, ...more);
}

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

async function viewSite(site, params) {
  const meta = S.summary && S.summary.sites.find((s) => s.site === site);
  if (!meta) return h("div", { class: "card empty", text: `No data for ${site} yet.` });
  const data = await loadSite(site);
  if (!data) return h("div", { class: "card empty", text: `No URL data for ${site} yet.` });
  const v = (S.view[site] ||= { bucket: "", flag: "", q: "", ignored: false, page: 0, open: null });
  preset(v, params, ["bucket", "flag", "q"]);
  const col = Object.fromEntries(data.cols.map((c, i) => [c, i]));
  const n = siteNumbers(meta);
  const wrap = h("div", { class: "stack" });

  const flags = [...new Set(data.rows.flatMap((r) => (r[col.flags] || "").split(",").filter(Boolean)))].sort();
  const filtered = () => data.rows.filter((r) => {
    const st = S.urlState.get(r[col.url]);
    if (!v.ignored && st && st.ignored) return false;
    if (v.bucket && r[col.bucket] !== v.bucket) return false;
    if (v.flag && !(r[col.flags] || "").split(",").includes(v.flag)) return false;
    if (v.q) {
      const q = v.q.toLowerCase();
      if (!(r[col.url].toLowerCase().includes(q) || (r[col.title] || "").toLowerCase().includes(q))) return false;
    }
    return true;
  });

  const tableBox = h("div", {});
  // The odds read as a one-week chance only once the engine has calibrated them on recent verdicts (summary.model.live).
  const calibrated = Boolean(((S.summary.model || {}).live || {}).calibrated);
  function drawTable() {
    const rows = filtered();
    const pages = Math.max(1, Math.ceil(rows.length / PAGE_SIZE));
    v.page = Math.min(v.page, pages - 1);
    const slice = rows.slice(v.page * PAGE_SIZE, (v.page + 1) * PAGE_SIZE);
    const body = h("tbody");
    for (const r of slice) {
      const url = r[col.url], st = S.urlState.get(url) || {};
      const toggle = () => { v.open = v.open === url ? null : url; drawTable(); };
      const tr = h("tr", { class: `click ${st.ignored ? "dim" : ""}`, onclick: toggle, tabindex: "0", role: "button", "aria-expanded": String(v.open === url),
        onkeydown: (e) => { if ((e.key === "Enter" || e.key === " ") && e.target === e.currentTarget) { e.preventDefault(); toggle(); } } },
        h("td", { class: "page" }, h("div", { text: decodeEntities(r[col.title] || "") || url }), h("div", { class: "u", text: url })),
        h("td", {}, h("span", { class: "pill", style: { whiteSpace: "normal" } }, h("span", { class: `sw b-${BLOCKERS.has(r[col.bucket]) ? "blocked" : r[col.bucket]}` }), LABEL[r[col.bucket]] || r[col.bucket]),
          st.ignored ? h("span", { class: "chip", text: "ignored" }) : null),
        h("td", { class: "n hide-sm" }, r[col.bucket] === "INDEXED" || BLOCKERS.has(r[col.bucket]) ? h("span", { class: "muted", text: "–" }) : oddsSpan(r[col.odds])),
        h("td", { class: "hide-sm small", text: r[col.bing] || "" }),
        h("td", { class: "n hide-sm", text: (+r[col.value]).toFixed(1) }));
      body.append(tr);
      if (v.open === url) body.append(detailRow(site, meta, r, col, st, drawTable));
    }
    fill(tableBox, 
      h("div", { class: "tablewrap" }, h("table", {},
        h("thead", {}, h("tr", {}, h("th", { text: `Page (${fmt(rows.length)})` }), h("th", { text: "State" }),
          h("th", { class: "n hide-sm", text: "Odds", title: calibrated ? "Chance Google's next look (within about a week) finds it indexed, calibrated on recent verdicts"
            : "Estimated chance Google indexes it (model trained on your sites)" }),
          h("th", { class: "hide-sm", text: "Bing" }),
          h("th", { class: "n hide-sm", text: "Traffic score", title: "5 per click + 0.05 per impression + small bonuses; not money" }))),
        slice.length ? body : h("tbody", {}, h("tr", {}, h("td", { colspan: 5, class: "empty", text: "No URLs match." }))))),
      h("div", { class: "pager" }, h("span", { class: "muted small", text: `Page ${v.page + 1} of ${pages}` }),
        h("button", { class: "btn small", disabled: v.page === 0, onclick: () => { v.page--; drawTable(); } }, "Previous"),
        h("button", { class: "btn small", disabled: v.page >= pages - 1, onclick: () => { v.page++; drawTable(); } }, "Next")));
  }

  const pick = (b) => { v.bucket = b; v.page = 0; render(); };
  const controls = h("div", { class: "row" },
    h("input", { type: "search", placeholder: "Search URL or title", value: v.q, "aria-label": "Search",
      oninput: (e) => { v.q = e.target.value; v.page = 0; drawTable(); } }),
    h("select", { "aria-label": "Filter by state", onchange: (e) => pick(e.target.value) },
      h("option", { value: "", text: "All states" }),
      ...ORDER.filter((k) => meta.counts[k]).map((k) => h("option", { value: k, selected: v.bucket === k, text: `${LABEL[k]} (${meta.counts[k]})` }))),
    h("select", { "aria-label": "Filter by flag", onchange: (e) => { v.flag = e.target.value; v.page = 0; drawTable(); } },
      h("option", { value: "", text: "All flags" }), ...flags.map((f) => h("option", { value: f, selected: v.flag === f, text: f }))),
    h("label", { class: "chk small" }, h("input", { type: "checkbox", checked: v.ignored, onchange: (e) => { v.ignored = e.target.checked; drawTable(); } }), "Show ignored"));

  drawTable();
  fill(wrap,
    h("div", { class: "row small" }, h("a", { href: "#/sites", text: "← All sites" }), h("a", { href: `#/pages?site=${encodeURIComponent(site)}`, text: "Pages to work on" })),
    pageHead(site, isPaused(site) ? h("span", { class: "chip s-warn", text: "Paused in Settings" }) : null, dataPill(data.generated_at),
      h("a", { class: "btn small", href: `https://${site}/`, target: "_blank", rel: "noopener" }, "Open site"),
      h("button", { class: "btn small primary", type: "button", onclick: () => openRunDialog(site) }, "Run now")),
    dataHealthLine(meta),
    sitePauseToggle(site),
    h("div", { class: "kpi-grid" },
      ...[[fmt(n.urls), "URLs"], [fmt(n.indexed), `Indexed (${pct(n.share)} of checked)`], [fmt(n.crawled), "Crawled, not indexed"],
        [fmt(n.discovered + n.unknown), "Discovered or unknown"], [fmt(n.conflicts), "In a sitemap but blocked"], [fmt(n.earners), "Bing earners"]]
        .map(([a, b]) => h("div", { class: "kpi-tile" }, h("span", { class: "v", text: a }), h("span", { class: "l", text: b })))),
    h("div", { class: "card" }, h("h2", { text: "Diagnosis" }),
      h("ul", { class: "diag" }, ...((meta.diagnosis || []).length ? meta.diagnosis : [["ok", "Nothing to flag."]]).map(([k, m]) => h("li", { class: k, text: m })))),
    h("h3", { text: "URLs" }), bucketBar(meta.counts, pick, v.bucket), controls, tableBox,
    linkPlan(data),
    globalThis.IEPanels ? IEPanels.render("site", { site, s: meta, summary: S.summary, h, loadSite, params }) : null);
  return wrap;
}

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
function viewPlan(params) {
  if (!S.summary) return noData();
  const m = S.summary.model || {};
  const pruned = prunedUrls();
  const v = (S.view.__plan ||= { site: "", action: "", shown: SHOW_STEP });
  preset(v, params, ["site", "action"]);
  const byTarget = {};
  for (const l of S.st.links) (byTarget[l.target] ||= []).push(l);
  // The link autopilot searches every page's text for a natural anchor daily, so a page it has not ruled out is its
  // job, not the owner's. Kept: pages it searched and found no anchor for, and pages on sites it does not touch.
  const autopilot = (site) => (setting("autonomous", false) === true || setting("link_autopilot", true) !== false) && !isStrict(site);
  const retried = (a) => a.action === "add_links" && !(byTarget[a.url] || []).length && a.anchor_status !== "no_anchor" && autopilot(a.site);
  const acts = (S.summary.actions || []).filter((a) => !pruned.has(a.url));
  const left = acts.filter(retried);
  const todo = acts.filter((a) => !retried(a));
  const rows = todo.filter((a) => (!v.site || a.site === v.site) && (!v.action || a.action === v.action));

  const drivers = (m.drivers || []).filter((d) => DRIVER[d.feature] && CONTRARY[d.feature] !== d.direction).slice(0, 6);
  const how = h("details", { class: "card why" }, h("summary", { text: "How estimates work" }),
    h("div", { class: "stack" },
      h("p", { class: "small", style: { margin: 0 }, text: m.n ? `The odds come from a model learned from ${fmt(m.n)} pages Google has judged on your sites (${fmt(m.indexed)} indexed). ` +
        "Each action's \"after\" odds are what the model expects once the page has that change." : m.note || "No model yet." }),
      drivers.length ? h("ul", { class: "plain small" }, ...drivers.map((d) => h("li", {},
        h("span", { class: d.direction === "raises" ? "good" : "bad", text: d.direction === "raises" ? "▲ " : "▼ " }),
        `${DRIVER[d.feature]} → ${d.direction === "raises" ? "higher" : "lower"} odds`))) : null,
      h("p", { class: "muted tiny", style: { margin: 0 }, text: "Correlations, not proof of cause. Action scenarios are heuristics, not guaranteed gains." }),
      globalThis.IEPanels ? IEPanels.render("plan", { summary: S.summary, h }) : null));

  const doIt = (a) => {
    if (a.action === "request") {
      const st = S.urlState.get(a.url) || {};
      if (daysSince(st.requested_at) < REQUEUE_DAYS) return [h("span", { class: "chip s-ok", text: `requested ${rel(st.requested_at)}` })];
      return [requestButton({ url: a.url, site: a.site, link: a.gsc_link }, "Request in Search Console")];
    }
    if (a.action === "add_links") {
      const ls = byTarget[a.url] || [];
      const open = ls.filter((l) => l.status === "proposed").length;
      if (ls.length) return [h("a", { class: "btn primary", href: `#/links?target=${encodeURIComponent(a.url)}` }, open ? `Review ${plural(open, "proposed link")}` : `${plural(ls.filter((l) => l.status === "applied").length, "link")} applied`)];
      if ((a.sources || []).length) return [h("a", { class: "btn", href: a.url, target: "_blank", rel: "noopener" }, "Open page")];
      return [h("a", { class: "btn primary", href: `#/links?site=${encodeURIComponent(a.site)}` }, "Pick a page to link from")];
    }
    return [h("a", { class: "btn", href: a.url, target: "_blank", rel: "noopener" }, "Open page")];
  };
  const anchorText = { proposed: "A link with a natural anchor waits for your approval.", applied: "The engine already linked it.",
    no_anchor: "No page's text names it yet: add a link by hand.", unknown: "" };
  const sources = (a) => (a.action === "add_links" && (a.sources || []).length ? h("div", { class: "stack small", style: { gap: "4px" } },
    h("b", { text: "Add a link from:" }), ...a.sources.slice(0, 3).map((s) => h("div", { class: "row", style: { gap: "4px 10px" } },
      httpUrl(s.url) ? h("a", { href: s.url, target: "_blank", rel: "noopener", text: decodeEntities(s.title || "") || shortPath(s.url) }) : h("span", { text: s.url }),
      wpFind(s.url, s.title) ? h("a", { class: "tiny", href: wpFind(s.url, s.title), target: "_blank", rel: "noopener", text: "Find in WordPress" }) : null))) : null);
  const card = (a) => h("article", { class: "qcard", "data-url": a.url },
    h("div", { class: "qcard-head" }, h("a", { href: a.url, target: "_blank", rel: "noopener", text: decodeEntities(a.title || "") || a.url })),
    h("div", { class: "row small", style: { gap: "4px 6px" } }, h("span", { class: "chip s-busy", text: ACTION_SHORT[a.action] || a.action }),
      h("span", { class: "chip", text: a.site }), h("span", { class: "chip", text: LABEL[a.bucket] || a.bucket })),
    h("div", { class: "small muted" }, "Odds ", oddsSpan(a.p_now), h("span", { class: "arrow", text: "→" }), oddsSpan(a.p_after)),
    whyLine([a.label, anchorText[a.anchor_status]].filter(Boolean).join(" ")),
    sources(a),
    h("div", { class: "qcard-actions" }, ...doIt(a)));

  return h("div", { class: "stack" }, pageTitle("Plan"),
    h("p", { class: "muted small", style: { margin: 0 }, text: "Every action below is ranked by expected gain: how much it should raise the page's odds of being indexed, weighted by what the page is worth to you (clicks, impressions). Do them top-down." }),
    h("div", { class: "row" },
      h("select", { "aria-label": "Site", onchange: (e) => { v.site = e.target.value; v.shown = SHOW_STEP; render(); } },
        h("option", { value: "", text: "All sites" }), ...[...new Set(todo.map((a) => a.site))].map((s) => h("option", { value: s, selected: v.site === s, text: s }))),
      seg([["", "All"], ...Object.entries(ACTION_SHORT)], v.action, (k) => { v.action = k; v.shown = SHOW_STEP; render(); }, "Action")),
    h("div", { class: "muted small", text: `${plural(rows.length, "action")}` + (left.length ? `. ${plural(left.length, "page")} needing links ${left.length === 1 ? "is" : "are"} left out: the link autopilot looks for a natural anchor in them every day.` : "") }),
    pagedList(v, "shown", rows, card, h("div", { class: "card empty", text: "No actions for this filter." })),
    how);
}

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

function viewLinks(params) {
  const v = (S.view.__links ||= { tab: "proposed", site: "", shown: SHOW_STEP });
  v.site = params.get("site") || "";
  const target = params.get("target");
  const all = S.st.links || [];
  const rows = all.filter((l) => (!v.site || l.site === v.site) && (!target || l.target === target));
  const { node: bar, shown } = queueBar("link", v, rows, all, { approved: (ids) => approvedText(ids) });
  if (v.tab === "approved") shown.sort((a, b) => (a.updated_at < b.updated_at ? -1 : 1));    // the order the engine works in
  const cap = QUEUES.link.cap();
  const paused = setting("submit_paused", false);
  const pausedSites = new Set([...(setting("sites_disabled", []) || []), ...(setting("writes_paused_sites", []) || [])]);
  const autopilot = setting("link_autopilot", true);

  // What the engine will do with approved links: per site, `cap` in any 24 hours, oldest approval first.
  const slotsOf = () => {
    const out = {};
    for (const site of new Set(all.map((l) => l.site))) {
      const used = all.filter((l) => l.site === site && l.status === "applied" && l.applied_at && daysSince(l.applied_at) < 1);
      const approved = all.filter((l) => l.site === site && l.status === "approved").sort((a, b) => (a.updated_at < b.updated_at ? -1 : 1));
      const free = Math.max(0, cap - used.length);
      const nextFree = used.map((l) => new Date(l.applied_at).getTime() + 86400000).sort((a, b) => a - b)[0];
      out[site] = { used: used.length, free, approved: approved.length, next: new Set(approved.slice(0, free).map((l) => l.id)),
        queued: Math.max(0, approved.length - free), nextFree };
    }
    return out;
  };
  const blocked = (site) => (paused ? "everything is paused" : pausedSites.has(site) ? "this site is paused in Settings" : null);
  const approvedText = (ids) => (n) => {
    const slots = slotsOf();
    const now = all.filter((l) => ids.includes(l.id) && l.status === "approved");
    const why = [...new Set(now.map((l) => l.site))].map(blocked).find(Boolean);
    const soon = now.filter((l) => slots[l.site] && slots[l.site].next.has(l.id)).length;
    return why ? `Approved ${fmt(n)}, but ${why}: nothing is applied until you change that.`
      : `Approved ${fmt(n)}. ${soon ? `${soon} will be added soon` : "None fits today's limit"}` +
        `${now.length - soon > 0 ? `${soon ? ", " : ": "}${now.length - soon} wait for a free slot (${cap} per site per 24 hours)` : ""}; ${pcNote()}.`;
  };

  const live = (l) => /visible to visitors/.test(l.result || "");
  const seeIt = (l) => `${l.source}${l.source.includes("?") ? "&" : "?"}nc=${Date.now().toString(36)}#:~:text=${encodeURIComponent(decodeEntities(l.anchor))}`;
  const slots = slotsOf();
  const stateOf = (l) => {
    if (l.status === "applied") return live(l) ? ["s-ok", "Live for visitors"] : ["s-warn", "In WordPress, cache refreshing"];
    if (l.status === "approved" || l.status === "undo") {
      const why = blocked(l.site);
      if (why) return ["s-bad", `On hold: ${why}`];
      if (l.status === "undo") return ["s-busy", "Undo waiting for your PC"];
      return slots[l.site] && slots[l.site].next.has(l.id) ? ["s-busy", "Next: your PC adds it soon"] : ["s-busy", "Queued: waits for a free slot"];
    }
    return null;
  };
  const card = (l) => queueCard("link", l, {
      state: stateOf(l), approved: approvedText,
      title: `Link to “${decodeEntities(l.target_title || "") || shortPath(l.target)}”`, href: l.target,
      chips: [v.site ? null : h("span", { class: "chip", text: l.site }), l.auto ? h("span", { class: "chip", title: "Applied by the autopilot", text: "autopilot" }) : null,
        l.applied_at ? h("span", { class: "muted tiny", text: `applied ${rel(l.applied_at)}` }) : null],
      numbers: null,
      why: l.why ? `Why: ${l.why}` : null,
      extra: h("div", { class: "stack small", style: { gap: "4px" } },
        h("div", {}, "On ", h("a", { href: l.source, target: "_blank", rel: "noopener", text: decodeEntities(l.source_title || "") || l.source })),
        h("div", { class: "muted" }, "“", ...markIn(decodeEntities(l.context), decodeEntities(l.anchor)), "”")),
      actions: l.status === "applied" ? [h("a", { class: "btn", href: seeIt(l), target: "_blank", rel: "noopener", title: "Opens the page past the cache, scrolled to the linked words" }, "See it")] : [],
    });

  // One plain sentence per site about what will happen to its approved links.
  const queueNotes = Object.entries(slots).filter(([site, s]) => s.approved && (!v.site || site === v.site)).map(([site, s]) => {
    const why = blocked(site);
    const when = s.nextFree ? new Date(s.nextFree).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) : null;
    return h("div", {}, h("b", { text: `${site}: ` }), why ? `${s.approved} approved, on hold because ${why}.`
      : s.free ? `${Math.min(s.free, s.approved)} go out soon${s.queued ? `, ${s.queued} more follow as slots free up` : ""} (${cap} per site per 24 hours, ${s.used} used).`
        : `today's limit is reached (${s.used} of ${cap} added in the last 24 hours): ${s.approved} approved wait${when ? `; the next slot frees about ${when}` : ""}.`);
  });
  const noPurge = all.some((l) => l.status === "applied" && !live(l) && /cached copy/.test(l.result || "") && !/purge: purged/.test(l.result || ""));
  const hold = paused ? "Everything is paused: approved links are not applied until you resume. Undo requests still run."
    : pausedSites.size ? `Paused sites get no link changes: ${[...pausedSites].join(", ")}.` : null;
  const list = pagedList(v, "shown", shown, card, h("div", { class: "card empty", text: v.tab === "proposed" ? "No proposals waiting. New ones appear after the daily run." : "Nothing here." }));
  return h("div", { class: "stack" }, pageHead("Internal links"),
    h("details", { class: "card why" }, h("summary", { text: "How links are applied" }),
      h("div", { class: "stack small" },
        h("div", {}, "Links from pages Google already indexes are the strongest lever for pages Google knows but won't index. Each proposal links a phrase that ",
          h("b", { text: "already exists" }), " in the source page's text; nothing else on the page changes."),
        h("div", {}, `Approve a link and ${pcNote()}. It adds at most ${cap} per site in any 24 hours, on purpose: every save re-dates a post. Each one has a backup, a check of the page and Undo. `,
          `Autopilot is ${autopilot ? "on (it also applies the best proposals itself, except on gearuptofit)" : "off (only links you approve are applied)"}. `,
          h("a", { href: "#/settings", text: "Settings" })))),
    hold ? h("div", { class: "card small note" }, h("b", { text: "On hold. " }), hold, " ", h("a", { href: "#/settings", text: "Open Settings" })) : null,
    queueNotes.length ? h("div", { class: "card small note stack" }, h("b", { text: "What happens to approved links" }), ...queueNotes) : null,
    noPurge ? h("details", { class: "card small note" },
      h("summary", { text: "Links are in WordPress, but Cloudflare serves the old copy of those pages for up to 4 hours" }),
      h("div", { class: "stack" }, h("div", { text: "Visitors and Google see a link once the cache refreshes; each card says when. To make links show at once, let the engine clear the cache of just that page:" }),
        h("ol", { class: "tight" },
          h("li", {}, "Cloudflare dashboard → My Profile → API Tokens."),
          h("li", {}, "Edit the token you made for the Index Engine."),
          h("li", {}, "Permissions → Add: Zone · Cache Purge · Purge. Zone resources: All zones from the account."),
          h("li", {}, "Continue to summary → Update token. Nothing else to change: the engine picks it up on the next link.")))) : null,
    target ? h("div", { class: "row small" }, h("span", { text: `Showing links to ${target}` }), h("a", { href: "#/links", text: "show all" })) : null,
    bar, list,
    target ? null : linkGapsCard());
}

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
  rankings_collapsed: () => "Rankings collapsed (DataforSEO estimate)",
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

function viewAlerts(params) {
  const site = (params && params.get("site")) || "";
  const v = (S.view.__alerts ||= { open: {} });
  const all = S.st.alerts || [];
  const open = IndexGuide.openAlerts(S.st, site ? { site } : {});
  const total = IndexGuide.openAlerts(S.st).length;
  const kinds = new Map();
  for (const a of open) {
    if (!kinds.has(a.kind)) kinds.set(a.kind, { kind: a.kind, severity: a.severity, alerts: [] });
    const g = kinds.get(a.kind);
    g.alerts.push(a);
    if (a.severity === "high") g.severity = "high";
  }
  // Urgent first, then warnings, then the routine page changes Today folds under "Worth a look" (IndexGuide.routineAlerts,
  // counted over every open alert as Today counts them).
  const routine = IndexGuide.routineAlerts(IndexGuide.openAlerts(S.st));
  for (const g of kinds.values()) g.info = g.alerts.every((a) => routine.has(a));
  const rank = (g) => (g.severity === "high" ? 0 : g.info ? 2 : 1);
  const groups = [...kinds.values()].sort((a, b) => rank(a) - rank(b) || b.alerts.length - a.alerts.length);
  const alertRow = (a) => {
    const go = alertAction(a);
    return h("div", { class: "alert-row small", style: { padding: "6px 0", borderTop: "1px solid var(--line)" } },
      h("span", { class: `sev ${a.severity}` }),
      h("div", { style: { flex: "1", minWidth: "0" } }, h("div", { text: a.message }),
        a.url ? h("a", { class: "tiny", href: a.url, target: "_blank", rel: "noopener", text: a.url }) : null,
        h("div", { class: "muted tiny", text: rel(a.at) })),
      h("a", { class: "btn small", href: go.href }, go.label));
  };
  const groupCard = (g) => {
    const bySite = IndexGuide.groupAlerts(g.alerts);
    const sites = bySite.map((x) => x.site).filter(Boolean);
    const ids = g.alerts.map((a) => a.id);
    const n = g.alerts.length;
    const where = sites.length === 1 ? ` on ${sites[0]}` : sites.length > 1 ? ` on ${plural(sites.length, "site")}` : "";
    const first = bySite[0].alerts[0];
    // A group's step is about its pages on the first site, not about one page of it.
    const go = alertAction(n > 1 ? { ...first, url: null } : first);
    if (n > 1) go.label = go.label.replace("See the page", "See pages");
    const key = g.kind;
    const body = h("div", { class: "stack", style: { gap: "4px" } });
    const draw = () => fill(body, ...(v.open[key] ? bySite.flatMap((x) => [
      h("div", { class: "row small", style: { marginTop: "6px" } }, h("b", { text: x.site || "All sites" }), h("span", { class: "muted", text: plural(x.alerts.length, "alert") }),
        h("span", { class: "spacer" }), bySite.length > 1 ? h("button", { class: "btn small", type: "button", onclick: (e) => ackAlerts(x.ids, e.currentTarget) }, "Acknowledge these") : null),
      ...x.alerts.slice(0, v.open[key] === "all" ? x.alerts.length : 10).map(alertRow),
      x.alerts.length > 10 && v.open[key] !== "all" ? h("button", { class: "btn small", type: "button", onclick: () => { v.open[key] = "all"; draw(); } }, `Show all ${x.alerts.length}`) : null]) : []));
    draw();
    const tone = g.severity === "high" ? "s-bad" : g.info ? "s-info" : "s-warn";
    return h("article", { class: `qcard ${tone}`, "data-kind": g.kind },
      h("div", { class: "qcard-head" }, h("span", { text: `${(ALERT_TITLE[g.kind] || ((k) => `${plural(k, String(g.kind).replace(/_/g, " "))}`))(n)}${where}` }),
        h("span", { class: `chip ${g.severity === "high" ? "s-bad" : g.info ? "s-none" : "s-warn"}`, text: g.severity === "high" ? "Urgent" : g.info ? "Worth a look" : "Warning" })),
      h("div", { class: "qcard-why", text: first.message + (n > 1 ? ` (newest of ${fmt(n)})` : "") }),
      sites.length > 1 ? h("div", { class: "small muted", text: bySite.map((x) => `${x.site || "all"} ${x.alerts.length}`).join(" · ") }) : null,
      h("button", { class: "btn small ghost", type: "button", "aria-expanded": String(Boolean(v.open[key])), style: { justifySelf: "start" },
        onclick: (e) => {
          v.open[key] = v.open[key] ? false : true;
          e.currentTarget.textContent = v.open[key] ? "Hide the alerts" : `Show the ${plural(n, "alert")}`;
          e.currentTarget.setAttribute("aria-expanded", String(Boolean(v.open[key])));
          draw();
        } }, v.open[key] ? "Hide the alerts" : `Show the ${plural(n, "alert")}`),
      body,
      h("div", { class: "qcard-actions" }, h("a", { class: "btn primary", href: go.href }, go.label),
        h("button", { class: "btn", type: "button", "data-ack": ids.join(","), onclick: (e) => ackAlerts(ids, e.currentTarget) }, n > 1 ? `Acknowledge group (${fmt(n)})` : "Acknowledge")));
  };
  // Good news this week: never unread, just counted.
  const weekAgo = Date.now() - 7 * 86400000;
  const good = all.filter((a) => (a.severity === "good" || a.severity === "info") && Date.parse(a.at) >= weekAgo && (!site || a.site === site));
  const goodBy = good.reduce((m, a) => ((m[a.kind] = (m[a.kind] || 0) + 1), m), {});
  const cleared = all.filter((a) => a.resolved_at && (!site || a.site === site));
  const acked = all.filter((a) => Number(a.acked) && !a.resolved_at && (a.severity === "high" || a.severity === "warn") && (!site || a.site === site));
  const sitesWith = [...new Set(IndexGuide.openAlerts(S.st).map((a) => a.site).filter(Boolean))].sort();
  // The chip's tone is the worst open alert's: routine page changes alone are not red while Today says all is good.
  const tone = { bad: "s-bad", warn: "s-warn", none: "s-none", ok: "s-ok" }[IndexGuide.alertsTone(S.st)];
  return h("div", { class: "stack" },
    pageHead("Alerts", h("span", { class: `chip ${tone}`, "data-count": String(total), text: total ? `${fmt(total)} open` : "None open" }),
      sitesWith.length > 1 || site ? h("select", { "aria-label": "Website", onchange: (e) => { location.hash = e.target.value ? `#/alerts?site=${site_(e.target.value)}` : "#/alerts"; } },
        h("option", { value: "", text: "All websites" }), ...[...new Set([...sitesWith, ...(site ? [site] : [])])].map((s) => h("option", { value: s, selected: s === site, text: s }))) : null),
    site ? h("div", { class: "row small" }, h("span", { text: `Showing ${site}: ${plural(open.length, "open alert")}` }), h("a", { href: "#/alerts", text: "show every site" })) : null,
    h("p", { class: "muted small", style: { margin: 0 }, text: "Raised by the engine on each run: a page that turns noindex, 404s or redirects, text that shrinks, a sitemap that drops URLs, a site that stops answering, pages leaving Google. The engine closes an alert itself once its cause has cleared." }),
    open.length > 1 ? h("div", { class: "row" }, h("button", { class: "btn", type: "button", onclick: (e) => {
      if (confirm(`Acknowledge all ${plural(open.length, "open alert")}${site ? ` on ${site}` : ""}?`)) ackAlerts(open.map((a) => a.id), e.currentTarget);
    } }, `Acknowledge all ${fmt(open.length)}`)) : null,
    groups.length ? groups.map(groupCard) : h("div", { class: "card empty-state" }, h("div", { class: "es-t", text: "No open alerts." }),
      h("div", { class: "small", text: "The engine watches every page for regressions on each run." })),
    good.length ? h("details", { class: "card" }, h("summary", { text: `Good news this week (${fmt(good.length)})` }),
      h("ul", { class: "plain small" }, ...Object.entries(goodBy).sort((a, b) => b[1] - a[1]).map(([k, n]) => h("li", {}, h("span", { class: "sev good" }), ` ${fmt(n)} ${GOOD_TITLE[k] || k.replace(/_/g, " ")}`))),
      h("div", { class: "stack", style: { gap: "0" } }, ...good.slice(0, 12).map(alertRow))) : null,
    cleared.length ? h("details", { class: "card" }, h("summary", { text: `Cleared on its own (${fmt(cleared.length)})` }),
      h("div", { class: "stack", style: { gap: "0" } }, ...cleared.slice(0, 50).map((a) => h("div", { class: "alert-row small", style: { padding: "6px 0", borderTop: "1px solid var(--line)" } },
        h("span", { class: "sev good" }), h("div", { style: { flex: "1", minWidth: "0" } }, h("div", {}, h("b", { text: `${a.site || "all sites"} · ` }), a.message),
          h("div", { class: "muted tiny", text: `Cleared ${rel(a.resolved_at)}${a.resolved_reason ? `: ${a.resolved_reason}` : ""}` })))))) : null,
    acked.length ? h("details", { class: "card" }, h("summary", { text: `Acknowledged in the last 14 days (${fmt(acked.length)})` }),
      h("div", { class: "stack", style: { gap: "0" } }, ...acked.slice(0, 50).map(alertRow))) : null);
}

/* ------------------------------------------------------------------ request indexing */
const MANUAL_PER_PROPERTY = 10;
function viewRequests(params) {
  if (!S.summary) return noData();
  const only = params.get("site");
  const pruned = prunedUrls();
  const open = openRequests().filter((r) => !only || r.site === only);
  const done = (S.summary.requests || []).filter((r) => { const u = S.urlState.get(r.url); return !pruned.has(r.url) && u && daysSince(u.requested_at) < REQUEUE_DAYS; });
  const propOf = Object.fromEntries(S.summary.sites.map((s) => [s.site, s.gsc_property || s.site]));
  const midnight = new Date(); midnight.setHours(0, 0, 0, 0);
  const today = (prop) => [...S.urlState.values()].filter((u) => u && u.requested_at && Date.parse(u.requested_at) >= midnight.getTime() && propOf[u.site] === prop).length;
  const byProp = {};
  for (const r of open) (byProp[propOf[r.site]] ||= []).push(r);
  const card = (r, isDone) => h("article", { class: "qcard", "data-url": r.url },
    h("div", { class: "qcard-head" }, h("a", { href: r.url, target: "_blank", rel: "noopener", text: decodeEntities(r.title || "") || r.url })),
    h("div", { class: "small muted" }, `${r.site} · ${LABEL[r.bucket] || r.bucket} · odds `, oddsSpan(r.odds)),
    h("div", { class: "qcard-actions" }, isDone
      ? [h("span", { class: "chip s-ok", text: `Requested ${rel((S.urlState.get(r.url) || {}).requested_at)}` }),
        h("button", { class: "btn", type: "button", onclick: async (e) => {
          e.currentTarget.disabled = true;
          try { const res = await api.post("/api/url", { url: r.url, site: r.site, action: "unrequested" }); S.urlState.set(r.url, res.url_state); render(); }
          catch (err) { toast(err.message); }
        } }, "Undo")]
      : [requestButton(r, "Request in Search Console") || h("span", { class: "muted small", text: "No Search Console property for this site yet" })]));
  return h("div", { class: "stack" },
    pageHead("Request indexing"),
    only ? h("div", { class: "row small" }, h("span", { text: `Showing ${only}` }), h("a", { href: "#/requests", text: "show all sites" })) : null,
    h("p", { class: "muted", style: { margin: 0 }, text: "Search Console's Request indexing button has no API and a small daily limit (about 10 per property). " +
      `This list holds today's ${setting("manual_queue_total", 10)} best pages across all sites, where a request can help. Sites Google has demoted as a whole, and pages the prune queue takes out, are left out. ` +
      "Tap Request: Search Console opens with the page's URL copied, and the page is marked requested here (Undo if you did not). It stays off the list for 14 days." }),
    open.length ? Object.entries(byProp).map(([prop, rs]) => h("section", { class: "stack" },
      h("div", { class: "row" }, h("h3", { text: prop.replace(/^sc-domain:/, ""), style: { margin: "8px 0 0" } }), h("span", { class: "spacer" }),
        h("span", { class: `chip ${today(prop) >= MANUAL_PER_PROPERTY ? "s-warn" : "s-none"}`, text: `${today(prop)} of about ${MANUAL_PER_PROPERTY} today` })),
      ...rs.map((r) => card(r, false))))
      : h("div", { class: "card empty-state" }, h("div", { class: "es-t", text: "Nothing to request right now." }), h("div", { class: "small", text: "A new list comes with the next daily run." })),
    done.length ? h("details", { class: "card" }, h("summary", { text: `Done in the last 14 days (${done.length})` }),
      h("div", { class: "stack" }, ...done.map((r) => card(r, true)))) : null);
}

/* ------------------------------------------------------------------ fixes */
function viewFixes() {
  const set = async (f, status, btn) => {
    if (btn) btn.disabled = true;
    try { await api.post("/api/fix", { id: f.id, status }); f.status = status; renderChrome(); render(); } catch (e) { if (btn) btn.disabled = false; toast(e.message); }
  };
  const copy = async (text) => { try { await navigator.clipboard.writeText(text); toast("Copied"); } catch { toast("Copy failed"); } };
  const passing = (f) => Boolean(f.verified_note) || Number(f.check_passes) > 0;
  return h("div", { class: "stack" }, pageHead("Fixes"),
    h("p", { class: "muted", style: { margin: 0 }, text: "Changes to the live sites that need you: a command to run on your PC, or a setting in wp-admin. Each script runs a dry run first, backs up before it writes, and prints its own rollback." }),
    ...(S.st.fixes || []).map((f) => h("article", { class: `qcard ${f.status === "open" && !passing(f) ? "s-warn" : ""}` },
      h("div", { class: "qcard-head" }, h("span", { text: f.title })),
      h("div", { class: "row small", style: { gap: "4px 6px" } }, h("span", { class: `chip ${f.status === "open" ? "s-warn" : "s-ok"}`, text: f.status }),
        f.site ? h("span", { class: "chip", text: f.site }) : null,
        f.status === "open" && passing(f) ? h("span", { class: "chip s-ok", text: "Looks resolved" }) : null),
      f.verified_note ? h("div", { class: "small good", text: f.verified_note }) : null,
      h("div", { class: "qcard-why", text: f.detail || "" }),
      f.how ? h("details", { class: "why" }, h("summary", { text: "How" }), h("pre", { class: "code", text: f.how }),
        h("button", { class: "btn small", type: "button", onclick: () => copy(f.how) }, "Copy")) : null,
      h("div", { class: "qcard-actions" }, ...(f.status === "open"
        ? [h("button", { class: "btn primary", type: "button", onclick: (e) => set(f, "done", e.currentTarget) }, passing(f) ? "Confirm done" : "Mark done"),
          h("button", { class: "btn", type: "button", onclick: (e) => set(f, "skipped", e.currentTarget) }, "Skip")]
        : [h("button", { class: "btn", type: "button", onclick: (e) => set(f, "open", e.currentTarget) }, "Reopen")])))));
}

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

function viewRuns() {
  const v = (S.view.__runs ||= { filter: "daily", open: {}, shown: SHOW_STEP, logs: {}, uptime: null });
  const runs = S.st.runs || [];
  const pick = { daily: (r) => r.trigger !== "fresh", fresh: (r) => r.trigger === "fresh", failed: (r) => ["failed", "killed", "interrupted"].includes(r.status) }[v.filter] || (() => true);
  const shownRuns = runs.filter(pick);
  const uptimeBox = h("div", {}, h("span", { class: "skeleton", style: { minHeight: "150px" } }));
  const fillUptime = (data) => uptimeBox.replaceChildren(uptimeStrip(data));
  if (v.uptime && Date.now() - v.uptime.at < 5 * 60000) fillUptime(v.uptime.data);
  else api.get("/api/uptime?days=14").then((data) => { v.uptime = { at: Date.now(), data }; fillUptime(data); })
    .catch((e) => uptimeBox.replaceChildren(h("p", { class: "muted small", text: e.status === 404 ? "The uptime record starts once the dashboard is updated." : `Could not load: ${e.message}` })));

  const logBox = (id) => {
    const box = h("pre", { class: "log", text: "Loading the log…" });
    const show = (t, note) => { box.textContent = `${note ? `${note}\n\n` : ""}${t || "No log uploaded for this run."}`; };
    if (v.logs[id]) show(v.logs[id].text, v.logs[id].note);
    else api.get(`/api/data/log/${encodeURIComponent(id)}`).then(async (t) => {
      let note = "";
      if (!t) { t = await api.get("/api/data/log").catch(() => ""); note = t ? "This run has no log of its own; this is the last daily run's log." : ""; }
      v.logs[id] = { text: t || "", note };
      show(t, note);
    }).catch((e) => { box.textContent = e.message; });
    return box;
  };
  const runRow = (r) => {
    const t = (r.summary && r.summary.totals) || {};
    const bad = ["failed", "killed", "interrupted"].includes(r.status);
    const took = minutes(r.started_at, r.finished_at);
    const key = `r${r.id}`;
    const body = h("div", { class: "stack" });
    const draw = () => fill(body, ...(v.open[key] ? [
      r.error ? h("div", { class: "small bad", style: { whiteSpace: "pre-wrap" }, text: r.error }) : null,
      h("div", { class: "small muted", text: `Options: ${runOptions(r.options)}${t.known ? ` · indexed ${fmt(t.indexed)} of ${fmt(t.known)} checked` : ""}${t.submitted ? ` · ${fmt(t.submitted)} submitted` : ""}` }),
      v.open[key] === "log" ? logBox(r.id) : null] : []));
    draw();
    const toggle = () => { v.open[key] = v.open[key] ? false : true; draw(); head.setAttribute("aria-expanded", String(Boolean(v.open[key]))); };
    const head = h("div", { class: "row", role: "button", tabindex: "0", "aria-expanded": String(Boolean(v.open[key])), style: { cursor: "pointer" }, onclick: toggle,
      onkeydown: (e) => { if ((e.key === "Enter" || e.key === " ") && e.target === e.currentTarget) { e.preventDefault(); toggle(); } } },
      h("span", { class: `dot ${bad ? "bad" : r.status === "ok" ? "ok" : r.status === "running" ? "busy" : ""}` }),
      h("b", { text: new Date(r.started_at).toLocaleString([], { weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" }) }),
      h("span", { class: "chip", text: r.trigger || "run" }),
      h("span", { class: `small ${bad ? "bad" : "muted"}`, text: `${r.status}${took ? ` · ${took} min` : ""}` }),
      h("span", { class: "spacer" }), t.known ? h("span", { class: "small muted hide-sm", text: `${fmt(t.indexed)} / ${fmt(t.known)} indexed` }) : null);
    return h("article", { class: `qcard ${bad ? "s-bad" : ""}`, "data-run": String(r.id) }, head,
      r.error && !v.open[key] ? h("div", { class: "qcard-why small", text: r.error.split("\n")[0].slice(0, 160) }) : null,
      body,
      h("div", { class: "qcard-actions" },
        h("button", { class: "btn", type: "button", onclick: () => { v.open[key] = "log"; draw(); } }, "View log"),
        bad && r.trigger !== "fresh" ? h("button", { class: "btn primary", type: "button", onclick: (e) => queueCommand("run", r.options || {}, e.currentTarget) }, "Retry") : null));
  };
  const cmdRow = (c) => {
    const failed = c.status === "failed";
    return h("article", { class: `qcard ${failed ? "s-bad" : ""}`, "data-command": String(c.id) },
      h("div", { class: "row small" }, h("b", { text: c.kind === "doctor" ? "Connection check" : `Run: ${runOptions(c.options)}` }),
        h("span", { class: `chip ${failed ? "s-bad" : c.status === "running" ? "s-busy" : c.status === "pending" ? "s-warn" : "s-none"}`, text: c.status }),
        h("span", { class: "muted tiny", text: `queued ${rel(c.created_at)}` })),
      c.result ? h("div", { class: `small ${failed ? "bad" : "muted"}`, style: { whiteSpace: "pre-wrap" }, text: c.result }) : null,
      c.status === "pending" || failed ? h("div", { class: "qcard-actions" },
        c.status === "pending" ? h("button", { class: "btn", type: "button", onclick: async (e) => {
          e.currentTarget.disabled = true;
          try { await api.post("/api/command", { cancel: c.id }); await loadAll(); render(); } catch (err) { toast(err.message); }
        } }, "Cancel") : null,
        failed ? h("button", { class: "btn primary", type: "button", onclick: (e) => queueCommand(c.kind, c.options || {}, e.currentTarget) }, "Retry") : null) : null);
  };
  const t = totals();
  const recentCmds = (S.st.commands || []).filter((c) => ["pending", "running"].includes(c.status) || daysSince(c.created_at) < 3).slice(0, 10);
  return h("div", { class: "stack" },
    pageHead("Runs & logs", h("button", { class: "btn primary", type: "button", onclick: () => openRunDialog("") }, "Run now")),
    S.summary ? h("div", { class: "small muted", "data-totals": `${t.urls}/${t.indexed}` },
      `Now: ${fmt(t.indexed)} of ${fmt(t.urls)} URLs indexed by Google (${fmt(t.known)} checked).`, t.footnote ? ` ${t.footnote}` : "") : null,
    healthCard(),
    h("div", { class: "card stack" }, h("h2", { text: "When your PC checked in (14 days)" }), uptimeBox),
    recentCmds.length ? h("section", { class: "stack" }, h("h3", { text: "Queued by you" }), ...recentCmds.map(cmdRow)) : null,
    h("div", { class: "row" }, h("h3", { text: "History", style: { margin: 0 } }), h("span", { class: "spacer" }),
      seg(RUN_FILTERS.map(([k, label]) => [k, `${label} ${fmt(runs.filter({ daily: (r) => r.trigger !== "fresh", fresh: (r) => r.trigger === "fresh",
        failed: (r) => ["failed", "killed", "interrupted"].includes(r.status) }[k]).length)}`]), v.filter, (k) => { v.filter = k; v.shown = SHOW_STEP; render(); }, "Runs")),
    pagedList(v, "shown", shownRuns, runRow, h("div", { class: "card empty", text: "No runs here yet." })));
}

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
function viewSettings() {
  const sites = S.summary ? S.summary.sites.map((s) => s.site) : [];
  const form = settingsForm();
  const num = (lo, hi) => (el) => (el.value === "" ? null : Math.max(lo, Math.min(hi, Math.round(Number(el.value) || 0))));
  const chk = (el) => el.checked;
  const box = (key, dflt) => form.input(key, { type: "checkbox", checked: setting(key, dflt) === true }, chk);
  const number = (key, dflt, lo, hi, extra = {}) => form.input(key, { type: "number", min: lo, max: hi, value: setting(key, dflt) ?? "", ...extra }, (el) => num(lo, hi)(el) ?? (extra.placeholder ? null : 0));
  const paused = box("submit_paused", false);
  const time = form.input("daily_run_time", { type: "time", value: setting("daily_run_time", "10:30") }, (el) => el.value || "10:30");
  const queueTotal = number("manual_queue_total", 10, 0, 50);
  const queue = number("manual_queue_per_site", 10, 0, 50);
  const inspect = number("inspect_max_per_site", null, 0, 2000, { placeholder: "no cap" });
  const freshChk = form.input("fresh_check", { type: "checkbox", checked: setting("fresh_check", true) !== false }, chk);
  const hidden = box("run_hidden", true);          // on unless turned off; the engine reads it the same way (api/engine/state)
  const retry = form.input("google_retry", { type: "checkbox", checked: setting("google_retry", true) !== false }, chk);
  const autonomous = box("autonomous", false);
  const strictSites = box("autonomous_strict_sites", false);
  const cleanCap = number("cleanups_per_site_per_day", 10, 0, 30);
  const pruneCap = number("prunes_per_site_per_day", 25, 0, 100);
  const holdPct = number("holdout_pct", 10, 0, 30);
  const linkCap = number("links_per_site_per_day", 5, 0, 10);
  const autopilot = form.input("link_autopilot", { type: "checkbox", checked: setting("link_autopilot", true) !== false }, chk);
  const autoUpdate = form.input("auto_update", { type: "checkbox", checked: setting("auto_update", true) !== false }, chk);
  const notifyOn = form.input("notify_enabled", { type: "checkbox", checked: setting("notify_enabled", true) !== false }, chk);
  const kindsNow = setting("notify_kinds", null);
  const kindBoxes = NOTIFY_KINDS.map(([k, label]) => h("label", { class: "chk small" },
    h("input", { type: "checkbox", value: k, checked: !Array.isArray(kindsNow) || kindsNow.includes(k) }), label));
  form.field("notify_kinds", () => kindBoxes.map((l) => l.firstChild).filter((i) => i.checked).map((i) => i.value));
  const quiet = setting("notify_quiet_hours", null) || {};
  const qFrom = h("input", { type: "time", "aria-label": "Quiet from", value: quiet.from || "" });
  const qTo = h("input", { type: "time", "aria-label": "Quiet until", value: quiet.to || "" });
  form.field("notify_quiet_hours", () => (qFrom.value && qTo.value ? { from: qFrom.value, to: qTo.value } : null));
  const digest = form.input("notify_digest_time", { type: "time", value: setting("notify_digest_time", "19:00") }, (el) => el.value || "19:00");
  const running = (setting("engine_last_seen", null) || {}).version;
  const field = (label, input, help) => h("div", { class: "stack" }, h("label", { class: "stack small" }, label, input), help ? h("div", { class: "muted tiny", text: help }) : null);
  const save = () => form.saveButton();

  const notifications = typeof Notify === "object" && Notify && typeof Notify.card === "function" ? Notify.card()
    : h("section", { class: "card stack", id: "notifications" }, h("h2", { text: "Notifications" }));
  notifications.append(
    h("h3", { text: "What the dashboard sends", style: { margin: "8px 0 0" } }),
    h("label", { class: "chk" }, notifyOn, "Send notifications (to every phone that turned them on, and to ntfy if set up)"),
    h("div", { class: "grid", style: { gridTemplateColumns: "repeat(auto-fill, minmax(min(100%, 220px), 1fr))", gap: "4px 12px" } }, ...kindBoxes),
    h("div", { class: "row" }, h("label", { class: "stack small" }, "Quiet from", qFrom), h("label", { class: "stack small" }, "until", qTo),
      h("label", { class: "stack small" }, "Evening digest at", digest)),
    h("div", { class: "muted tiny", text: "Quiet hours use your PC's clock and hold everything back except a PC that has been silent for 3 hours; what was held goes out when they end. Leave both empty for none." }),
    save());

  // The pause first: it is what a phone opens Settings for. The long list of websites comes after the switches.
  const websites = websitesCard(form, sites);
  return h("div", { class: "stack" }, pageHead("Settings", h("a", { class: "btn small", href: "#/connections" }, "Connections")),
    h("div", { class: "card stack" }, h("h2", { text: "Engine" }),
      h("label", { class: "chk" }, paused, "Pause everything that changes something: submissions (Bing, IndexNow, sitemaps and feeds, WebSub), link edits, content cleanups and prunes on your sites"),
      h("div", { class: "muted tiny", text: "While paused the engine only measures, Autonomous mode included. Approved changes wait. Undo requests still run." }),
      field("Daily run time on your PC", time, "The engine checks every 10 minutes and runs once a day after this time. Google's inspection quota resets at midnight Pacific (10:00 in Greece)."),
      field("Request-indexing list size, all sites together", queueTotal, "The pages a day you are willing to request by hand in Search Console. 0 turns the list off."),
      field("Request-indexing pages per site, at most", queue, "Search Console allows roughly 10 manual requests a day per property."),
      field("Max URL inspections per site per run", inspect, "Leave empty to use the full daily quota (about 1,950)."),
      h("label", { class: "chk" }, freshChk, "Fresh-content autopilot: every 10 minutes, find new or updated posts and get them audited, inspected and submitted within minutes"),
      h("label", { class: "chk" }, retry, "Retry Google inspections that failed for a passing reason (a network error), on quiet checks"),
      h("label", { class: "chk" }, hidden, "Run without a console window"),
      h("div", { class: "muted tiny", text: "On unless you turn it off. Your PC's scheduled task then starts the engine with pythonw.exe, so no console window opens: " +
        "closing that window, or clicking into it, stopped runs before. The engine first checks that a hidden start works and keeps the console window if it does not. " +
        "If hidden runs stop checking in for 3 hours, it switches the task back to a console window by itself and raises an alert." }),
      save()),
    h("div", { class: "card stack" }, h("h2", { text: "Autonomous mode" }),
      h("label", { class: "chk" }, autonomous, "Apply proposed internal links and content cleanups without waiting for my approval"),
      h("div", { class: "muted tiny", text: "Within the daily caps below. Each change is backed up, verified in WordPress and on the live page, logged, and can be undone. " +
        "Per site, until one cleanup is confirmed gone from the live page, at most one autonomous cleanup runs a day; two failures in a row stop autonomous cleanups on that site for 24 hours and raise an urgent alert. " +
        "It never noindexes, redirects, merges or deletes pages (prunes always wait for you), and never writes text." }),
      h("label", { class: "chk" }, strictSites, "Include gearuptofit (its AGENTS.md asks for your click on every change; tick only if you are overriding that rule)"),
      field("Cleanups applied per site per day (max 30)", cleanCap, "Cleanups beyond this wait for the next day. Each one saves and re-dates a post. 0 pauses cleanups."),
      field("Prunes applied per site per day (max 100)", pruneCap, "Noindex and 301 rules from the prune queue. They never apply without your approval, even in Autonomous mode; this only spreads approved ones over days. 0 pauses them."),
      field("Control group: share of pages held back (0 to 30%)", holdPct, "A fixed share of the pages a link or cleanup could go to waits 31 days, so Results can show what the change itself does. 0 switches the experiment off."),
      save()),
    h("div", { class: "card stack" }, h("h2", { text: "Internal links" }),
      field("Links applied per site per day (max 10)", linkCap, "Approved links beyond this wait for a free slot. Keep it low: your portfolio guardrails forbid bulk edits, and every saved post is re-dated. 0 pauses link changes."),
      h("label", { class: "chk" }, autopilot, "Link autopilot: apply the best-ranked link proposals without waiting for approval (always on in Autonomous mode; gearuptofit only if included above)"),
      h("div", { class: "muted tiny", text: "Every applied link is backed up, verified on the live page, logged, and can be undone from the Links page." }),
      save()),
    notifications,
    websites,
    h("div", { class: "card stack" }, h("h2", { text: "Engine updates" }),
      h("label", { class: "chk" }, autoUpdate, "Update the engine on my PC by itself: new code from the main branch is adopted only after the full test suite passes on the PC, and rolled back if it keeps failing"),
      h("div", { class: "muted tiny", text: running ? `Running version ${running}. Updates are checked at most once an hour.` : "The PC has not reported its version yet." }),
      save()),
    h("div", { class: "card stack" }, h("h2", { text: "About" }),
      h("p", { class: "small muted", text: "The engine runs on your PC with your Google and Bing credentials; they are never uploaded here. " +
        "This dashboard stores results, your decisions (ignored URLs, requests done, fixes) and the run queue. " +
        "Google's Indexing API is never used for articles: Google limits it to job-posting and livestream pages." }),
      h("div", { class: "row" }, h("button", { class: "btn", type: "button", onclick: () => { const b = document.getElementById("theme-btn"); if (b) b.click(); } }, "Switch theme"),
        h("button", { class: "btn", type: "button", onclick: () => { const b = document.getElementById("logout"); if (b) b.click(); } }, "Sign out"))));
}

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

function viewConnections() {
  const r = S.health;
  const queueCheck = async (btn) => {
    if (btn) btn.disabled = true;
    try {
      const result = await api.post("/api/command", { kind: "doctor" });
      toast(result.note || "Connection check queued: your PC runs it within 10 minutes and uploads the result.", 7000);
      await loadAll(); render();
    } catch (e) { if (btn) btn.disabled = false; toast("Cannot queue the check: " + e.message, 7000); }
  };
  const checkBtn = h("button", { class: "btn primary", type: "button", onclick: (e) => queueCheck(e.currentTarget) }, "Check connections now");
  if (!r) return h("div", { class: "stack" }, pageHead("Connections", checkBtn), setupCard(),
    h("div", { class: "card stack" }, h("h2", { text: "No connection report yet" }),
      h("p", { class: "muted small", text: "Check connections now asks your PC to test Google, Bing, Cloudflare and each WordPress login with read-only calls. The report carries no credential values." })));
  const tone = (v) => (["ok", "login_ok", "not_needed", "not_applicable"].includes(v) ? "s-ok" : ["missing", "error", "login_failed", "failed", "no_credentials_folder"].includes(v) ? "s-bad" : "s-warn");
  const status = (v) => h("span", { class: `chip ${tone(v)}`, text: String(v || "unverified").replace(/_/g, " ") });
  const howto = (v, fix) => h("div", { class: "small muted", text: fix ? `Fix: ${fix}` : STATUS_HOWTO[v] || "" });
  const NAME = { credential_file: "Credential file", google: "Google", bing: "Bing", dashboard_engine_token: "Dashboard token", cloudflare_cache_purge: "Cloudflare cache purge",
    cloudflare_analytics: "Cloudflare analytics", cloudflare_dns: "Cloudflare DNS", pc: "This PC" };
  const sourceCards = Object.entries(r.sources || {}).map(([name, info]) => h("article", { class: "qcard" },
    h("div", { class: "qcard-head" }, h("span", { text: NAME[name] || name.replace(/_/g, " ") }), status(info.status)),
    info.detail ? h("div", { class: "qcard-why", text: info.detail }) : null, howto(info.status, info.fix)));
  // ga4: engine/doctor.py's Google Analytics column (what the last full run found: ok, no_property, ambiguous, no_access,
  // api_disabled, error, or unverified before the first look).
  const COLS = [["google", "Google"], ["bing", "Bing"], ["indexnow", "IndexNow"], ["wordpress", "WordPress"], ["cf_analytics", "Cloudflare analytics"],
    ["cf_dns", "Cloudflare DNS"], ["ga4", "Google Analytics"]];
  const WORD = { no_property: "none found", ambiguous: "more than one property", no_access: "no access", api_disabled: "switched off" };
  const word = (v) => WORD[v] || String(v || "unverified").replace(/_/g, " ");
  const cols = COLS.filter(([k]) => (r.sites || []).some((s) => s[k] !== undefined));
  const siteCard = (s) => {
    const bad = cols.filter(([k]) => tone(s[k] || "unverified") !== "s-ok");
    return h("article", { class: `qcard ${bad.some(([k]) => tone(s[k]) === "s-bad") ? "s-warn" : ""}` },
      h("div", { class: "qcard-head" }, h("span", { text: s.site }), bad.length ? null : h("span", { class: "chip s-ok", text: "all working" })),
      h("div", { class: "row small", style: { gap: "4px 6px" } }, ...cols.map(([k, label]) => h("span", { class: `chip ${tone(s[k] || "unverified")}`, text: `${label}: ${word(s[k])}` }))),
      ...bad.map(([k, label]) => h("div", { class: "small" }, h("b", { text: `${label}: ` }),
        ((s.detail || {})[k] ? `${s.detail[k]}. ` : ""), (s.fix || {})[k] ? `Fix: ${s.fix[k]}` : STATUS_HOWTO[s[k] || "unverified"] || "")));
  };
  const sites = [...(r.sites || [])].sort((a, b) => cols.filter(([k]) => tone(b[k]) === "s-bad").length - cols.filter(([k]) => tone(a[k]) === "s-bad").length);
  return h("div", { class: "stack" }, pageHead("Connections", checkBtn),
    h("div", { class: "row small" }, h("span", { class: `pill ${daysSince(r.checked_at) > 2 ? "warn" : ""}` }, h("span", { class: `dot ${daysSince(r.checked_at) > 2 ? "warn" : "ok"}` }),
      `Checked ${r.checked_at ? rel(r.checked_at) : "at an unknown time"}`), h("span", { class: "pill", text: `Mode: ${r.mode || "unknown"}` })),
    h("p", { class: "muted small", style: { margin: 0 }, text: "Read-only checks from your PC; configured is not the same as working. No credential values are in this report." }),
    setupCard(),
    h("h3", { text: "Services" }), h("div", { class: "grid", style: { gridTemplateColumns: "repeat(auto-fill, minmax(min(100%, 300px), 1fr))" } }, ...sourceCards),
    h("h3", { text: "Websites" }), h("div", { class: "stack" }, ...sites.map(siteCard)));
}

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
function viewCleanups(params) {
  const v = (S.view.__cleanups ||= { tab: "proposed", site: "", shown: SHOW_STEP, preview: {} });
  v.site = params.get("site") || "";
  const all = S.st.cleanups || [];
  const rows = all.filter((c) => !v.site || c.site === v.site);
  const { node: bar, shown } = queueBar("cleanup", v, rows, all);
  const cap = QUEUES.cleanup.cap();
  const auto = setting("autonomous", false) === true;
  return h("div", { class: "stack" }, pageHead("Cleanups"),
    h("p", { class: "muted small", style: { margin: 0 }, text: "Whole sections the engine would cut: numbered template sections, pipeline leftovers, and boilerplate blocks that are near-identical on 5+ posts " +
      "(a section with the same heading but its own content is kept). Nothing else on the post changes. Your PC applies approved posts with a backup, checks WordPress " +
      `and the live page, and restores the original if WordPress did not store the change. Up to ${cap} posts per site a day. ` +
      (auto ? "Autonomous mode applies the rest itself; what is listed here waits for you." : "") }),
    bar,
    pagedList(v, "shown", shown, (c) => cleanupCard(c, v), h("div", { class: "card empty", text: v.tab === "proposed" ? "No cleanups waiting for you." : "Nothing here." })));
}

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

function viewRecovery(params, arg) {
  if (arg) return viewRecoveryPages(safeDecode(arg), params);
  if (!S.summary) return noData();
  const sites = S.summary.sites.filter((s) => !isPaused(s.site) && s.recovery);
  const intro = h("div", { class: "stack" }, pageTitle("Recovery"),
    h("p", { class: "muted", style: { margin: 0 }, text: "Is each engine still showing your sites at all? Recent impressions are compared with each site's own usual level over the past year, " +
      "not only with the month before, so a collapse that happened months ago is not read as “stable”. For a site Google judges as a whole, the lever is fewer, " +
      "better pages: every page gets one decision with its evidence. Nothing here edits a site." }));
  if (!sites.length) return h("div", { class: "stack" }, intro, h("div", { class: "card empty", text: "No recovery data yet. It appears after the next daily run of the updated engine." }));
  const v = (S.view.__recovery ||= { site: "" });
  preset(v, params, ["site"]);
  const rank = { collapsed: 0, severe_drop: 1, declining: 2, stable: 3, growing: 4, never_visible: 5, too_little_data: 6 };
  const order = [...sites].sort((a, b) => (rank[a.recovery.state] ?? 9) - (rank[b.recovery.state] ?? 9));
  const chosen = order.some((s) => s.site === v.site) ? v.site : order[0].site;
  const open = (site) => { location.hash = `#/recovery?site=${encodeURIComponent(site)}`; };
  const table = h("div", { class: "tablewrap" }, h("table", {},
    h("thead", {}, h("tr", {}, ...["Site", "Google", "Bing", "Fix", "Noindex", "Merge", "Templated posts"].map((x, i) => h("th", { class: i > 2 ? `n${i > 4 ? " hide-sm" : ""}` : (i === 2 ? "hide-sm" : null), text: x })))),
    h("tbody", {}, ...order.map((s) => {
      const r = s.recovery, t = r.totals || {};
      return h("tr", { class: `click ${s.site === chosen ? "sel" : ""}`, tabindex: "0", role: "button", "aria-label": `Show ${s.site}`, onclick: () => open(s.site),
        onkeydown: (e) => { if ((e.key === "Enter" || e.key === " ") && e.target === e.currentTarget) { e.preventDefault(); open(s.site); } } },
        siteCell(s.site), h("td", {}, visChip(r.google)), h("td", { class: "hide-sm" }, visChip(r.bing)),
        h("td", { class: "n", text: fmt(t.fix) }), h("td", { class: "n", text: fmt(t.noindex) }), h("td", { class: "n hide-sm", text: fmt(t.merge) }),
        h("td", { class: "n hide-sm", text: r.templates ? `${fmt(r.templates.pages)} / ${fmt(r.templates.scanned)}` : "–" }));
    }))));
  const s = order.find((x) => x.site === chosen);
  const r = s.recovery, t = r.totals || {};
  const steps = (r.steps || []).map((st) => h("li", {}, h("span", { text: st.what + " " }),
    st.href ? h("a", { href: st.href, target: st.href.startsWith("#") ? null : "_blank", rel: "noopener", text: st.cta || "Open" }) : null));
  const tp = r.templates || {};
  const boiler = (tp.boilerplate || []).slice(0, 6).map(([hd, n]) => h("li", { class: "small" }, h("span", { text: `“${hd}” ` }), h("span", { class: "muted", text: `on ${fmt(n)} posts` })));
  const waiting = (rows) => rows.filter((x) => x.site === chosen && x.status === "proposed").length;
  const toAct = ["fix", "noindex", "merge", "redirect", "review"].reduce((n, k) => n + (t[k] || 0), 0);
  const card = h("div", { class: "card stack" },
    h("h2", { text: s.site, style: { margin: 0 } }),
    r.headline ? h("p", { style: { margin: 0 }, text: r.headline }) : h("p", { class: "muted", style: { margin: 0 }, text: "No collapse or severe drop on either engine." }),
    visLine(r.google, "Google"), visLine(r.bing, "Bing"),
    r.breadth && r.breadth.pages_90d ? h("div", { class: "small muted", text: `Pages Google showed at all: ${fmt(r.breadth.pages_14d)} in the last 14 days, ${fmt(r.breadth.pages_90d)} in 90 days.` }) : null,
    steps.length ? h("ol", { class: "stack small", style: { margin: 0 } }, ...steps) : null,
    boiler.length ? h("details", { class: "why" }, h("summary", { text: `Headings repeated across its posts (${fmt(tp.pages)} of ${fmt(tp.scanned)} posts carry template signs)` }), h("ul", {}, ...boiler)) : null,
    r.inbound_known ? null : h("div", { class: "small muted", text: "Bing's inbound-link report has not been read for this site yet, so pages with outside links cannot be told apart: check backlinks before noindexing." }),
    h("div", { class: "qcard-actions" },
      h("a", { class: "btn primary", href: `#/recovery/${encodeURIComponent(chosen)}` }, `Page decisions (${fmt(toAct)})`),
      h("a", { class: "btn", href: `#/prune?site=${encodeURIComponent(chosen)}` }, `Prune queue (${fmt(waiting(S.st.prunes || []))})`),
      h("a", { class: "btn", href: `#/cleanups?site=${encodeURIComponent(chosen)}` }, `Cleanups (${fmt(waiting(S.st.cleanups || []))})`)));
  // The chosen site (the worst one at first) leads; tapping another row opens that one at the top.
  return h("div", { class: "stack" }, intro, card, h("h3", { text: "Every site", style: { margin: "6px 0 0" } }), table);
}

/** #/recovery/<site>: one decision per page, with its evidence and a CSV of all of them. */
async function viewRecoveryPages(site, params) {
  const meta = S.summary && S.summary.sites.find((s) => s.site === site);
  if (!meta) return h("div", { class: "card empty", text: `No data for ${site} yet.` });
  const v = (S.view[`__rec:${site}`] ||= { decision: "", shown: SHOW_STEP });
  preset(v, params, ["decision"]);
  const data = await loadSite(site, "prune");
  const all = (data && data.prune) || [];
  const counts = Object.fromEntries(Object.keys(DECISION).map((k) => [k, all.filter((x) => x.decision === k).length]));
  const dec = counts[v.decision] ? v.decision : "";
  const items = dec ? all.filter((x) => x.decision === dec) : all.filter((x) => x.decision !== "keep");
  const waiting = (S.st.prunes || []).filter((p) => p.site === site && p.status === "proposed").length;
  const card = (x) => h("article", { class: "qcard" },
    h("div", { class: "qcard-head" }, httpUrl(x.url) ? h("a", { href: x.url, target: "_blank", rel: "noopener", text: decodeEntities(x.title || "") || shortPath(x.url) }) : h("span", { text: x.title || x.url })),
    h("div", { class: "row small", style: { gap: "4px 6px" } }, h("span", { class: `chip ${x.decision === "keep" ? "s-ok" : x.decision === "fix" ? "s-warn" : "s-busy"}`, title: (DECISION[x.decision] || [])[1] || "", text: (DECISION[x.decision] || [x.decision])[0] }),
      h("span", { class: "muted tiny", text: shortPath(x.url) })),
    h("div", { class: "small muted", text: `${plural(x.google_clicks_90d + x.bing_clicks, "click")} · ${plural(x.google_impr_90d + x.bing_impr, "impression")} · ${fmt(x.words)} words` }),
    x.target ? h("div", { class: "small" }, h("span", { text: "→ " }), h("a", { href: x.target, target: "_blank", rel: "noopener", text: shortPath(x.target) })) : null,
    whyLine(x.why), ...(x.artifacts || []).map((a) => h("div", { class: "tiny muted", text: a })));
  return h("div", { class: "stack" },
    h("div", { class: "row small" }, h("a", { href: `#/recovery?site=${encodeURIComponent(site)}`, text: "← Recovery" })),
    pageHead(`${site}: page decisions`, dataPill(data && data.generated_at),
      all.length ? h("button", { class: "btn small", type: "button", onclick: () => pruneCsv(site, all) }, "Download CSV") : null),
    h("p", { class: "small muted", style: { margin: 0 }, text: "Clicks and impressions: Google's last 90 days plus Bing's page report. Apply one batch at a time, with a backup, and re-check two to four weeks later. " +
      "The clear-cut noindex and redirect cases wait in the prune queue for your approval." }),
    waiting ? h("div", {}, h("a", { class: "btn primary", href: `#/prune?site=${encodeURIComponent(site)}` }, `Prune queue: ${fmt(waiting)} waiting`)) : null,
    seg([["", `To act on ${fmt(all.length - (counts.keep || 0))}`], ...Object.entries(DECISION).filter(([k]) => counts[k]).map(([k, [label]]) => [k, `${label} ${fmt(counts[k])}`])],
      dec, (k) => { v.decision = k; v.shown = SHOW_STEP; render(); }, "Decision"),
    pagedList(v, "shown", items, card, h("div", { class: "card empty", text: data ? "No pages in this group." : "No page decisions uploaded for this site yet." })));
}

/* ------------------------------------------------------------------ hubs: Approvals, Sites, Activity (the phone's tabs) */
function hub(tabs, active, route, render_) {
  return h("div", { class: "stack" }, seg(tabs.map(([k, label, n]) => [k, n ? `${label} ${fmt(n)}` : label]), active,
    (k) => { location.hash = `#/${route}?tab=${k}`; }, "Section"), render_());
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
  return h("div", { class: "stack" }, pageTitle("Autopilot & results"),
    h("div", { class: "row" }, h("a", { class: "btn", href: "#/settings" }, "Autopilot settings"),
      h("a", { class: "btn", href: "#/connections" }, "Connections"),
      h("a", { class: "btn", href: "#/settings?section=notifications" }, "Notifications")), content);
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
async function viewPages(params) {
  if (!S.summary) return noData();
  const W = await loadModel();
  const v = (S.view.__pages ||= { site: null, group: "", mode: "review", q: "", focus: "", paused: false, ignored: false, shown: SHOW_STEP, open: null, notes: {} });
  preset(v, params, ["site", "group", "mode", "q", "focus"]);
  if (v.site === null || (v.site && !S.summary.sites.some((s) => s.site === v.site))) v.site = pagesDefaultSite();
  const errors = [];
  const tables = () => Object.fromEntries(S.summary.sites.map((s) => [s.site, S.sites[s.site]]).filter(([, t]) => t));
  if (v.site) await loadSite(v.site).catch((e) => errors.push(`${v.site}: ${e.message}`));
  let model = W.build(S.summary, { settings: S.st.settings, url_state: S.st.url_state }, v.site ? { [v.site]: S.sites[v.site] } : tables(), Date.now());
  const scopeOpts = () => ({ site: v.site, includePaused: v.paused || Boolean(v.site), includeIgnored: v.ignored });
  const options = () => ({ ...scopeOpts(), group: v.group, mode: v.focus ? "all" : v.mode, q: v.q, focus: v.focus });
  const metrics = h("div", { class: "kpi-grid" });
  const coverage = h("div", { class: "small muted", role: "status" });
  const listBox = h("div", { class: "stack" });
  const count = h("span", { class: "muted small" });
  const rebuild = () => {
    model = W.build(S.summary, { settings: S.st.settings, url_state: S.st.url_state }, v.site ? { [v.site]: S.sites[v.site] } : tables(), Date.now());
  };
  const paintMetrics = () => {
    const c = W.counts(W.select(model.items, { ...scopeOpts(), mode: "all" }));
    // Out-of-date answers only when there are some (or that filter is open): the engine re-checks them by itself.
    const tiles = FOCUS.filter(([k]) => k !== "contradictions" || c[k] || v.focus === k);
    metrics.replaceChildren(...tiles.map(([k, label, tip]) => h("button", { class: "kpi-tile", type: "button", title: tip, "aria-pressed": String(v.focus === k),
      style: { border: v.focus === k ? "1px solid var(--accent)" : "1px solid transparent", textAlign: "left", cursor: "pointer", font: "inherit" },
      onclick: () => { v.focus = v.focus === k ? "" : k; v.shown = SHOW_STEP; v.open = null; draw(); } },
      h("span", { class: `v ${c[k] ? (k === "broken" ? "bad" : "") : ""}`, text: fmt(c[k]) }), h("span", { class: "l" }, h("b", { text: label })))));
    const loaded = model.coverage.filter((x) => x.loaded);
    const missing = model.coverage.filter((x) => !x.loaded && (!v.site || x.site === v.site)).map((x) => x.site);
    coverage.textContent = v.site ? (loaded.length ? `${v.site}: ${fmt(loaded[0].count)} URLs from the upload of ${rel(loaded[0].generatedAt)}.` : `No URL table for ${v.site} yet.`)
      : `${loaded.length} of ${S.summary.sites.length} sites loaded${missing.length && !v.loadingAll ? `; unavailable: ${missing.join(", ")}` : ""}.`;
    if (errors.length) coverage.textContent += ` ${errors.join(" ")}`;
  };
  const save = async (row, action, extra = {}, msg) => {
    try {
      const res = await api.post("/api/url", { url: row.url, site: row.site, action, ...extra });
      S.urlState.set(res.url_state.url, res.url_state);
      S.st.url_state = (S.st.url_state || []).filter((x) => x.url !== res.url_state.url).concat(res.url_state);
      if (action === "note") delete v.notes[row.url];
      toast(msg || "Saved.");
      rebuild(); draw();
    } catch (e) { toast(`Not saved: ${e.message}`, 7000); }
  };
  const detail = (row) => {
    const issued = gscReportLink(row.gsc_link);
    const gsc = issued || (row.meta.gsc_property ? gscLink(row.meta.gsc_property, row.url) : null);
    const note = h("textarea", { "aria-label": "Note for this URL", maxlength: "2000", oninput: (e) => { v.notes[row.url] = e.target.value; } });
    note.value = v.notes[row.url] !== undefined ? v.notes[row.url] : row.owner.note || "";
    const val = (x) => (x === "" || x === null || x === undefined ? "Not supplied" : String(x));
    const date = (x) => (Number.isFinite(Date.parse(x)) ? new Date(x).toLocaleString() : "Not supplied");
    const pull = (n, at) => (n === "" || n === undefined || n === null ? "Not supplied" : `${val(n)} / ${date(at)}`);
    const facts = [["Crawl audit", date(row.checked_at)], ["HTTP response", val(row.http_status)], ["Canonical", val(row.canonical)],
      ["Google robots", row.robots_google === 1 ? "Allowed in audit" : row.robots_google === 0 ? "Blocked in audit" : "Not supplied"],
      ["Google inspection", date(row.inspected_at)], ["Google verdict", val(row.google_verdict)], ["Coverage", val(row.google_coverage)],
      ["Google canonical", val(row.google_canonical)], ["Google last crawl", date(row.last_crawl)],
      ["Latest API error", row.google_error ? "The last inspection failed; the earlier evidence is kept" : "None"],
      ["Requested by you", date(row.owner.requested_at)], ["Link applied", date(row.linked_at)],
      ["Google clicks / pulled", pull(row.gsc_clicks, row.gsc_at)], ["Bing clicks / pulled", pull(row.bing_clicks, row.bing_at)]];
    return h("div", { class: "stack", style: { borderTop: "1px solid var(--line)", paddingTop: "10px" } },
      h("div", { class: "note card small", style: { padding: "8px 12px" } }, h("b", { text: "Next action: " }), row.next),
      row.reason ? h("div", { class: "small", text: row.reason }) : null,
      row.stale ? h("div", { class: "small warn", text: "Evidence needs refreshing: the last audit or upload is old. Re-audit the site before treating this as current." }) : null,
      h("div", { class: "qcard-actions" },
        h("a", { class: "btn", href: row.url, target: "_blank", rel: "noopener" }, "Open page"),
        gsc ? h("a", { class: "btn", href: gsc, target: "_blank", rel: "noopener" }, "Inspect in Search Console") : h("a", { class: "btn", href: "#/connections" }, "Search Console access")),
      h("div", { class: "row small" }, h("a", { href: `#/links?target=${encodeURIComponent(row.url)}`, text: "Links to this page" }),
        h("a", { href: `#/revival?site=${encodeURIComponent(row.site)}`, text: "Traffic recovery" })),
      h("div", { class: "qcard-actions" },
        h("a", { class: "btn", href: `#/site/${encodeURIComponent(row.site)}?q=${encodeURIComponent(shortPath(row.url))}` }, "Full analysis"),
        h("button", { class: "btn", type: "button", disabled: row.paused || null, onclick: (e) => {
          if (!confirm(`Queue a measure-only audit for ${row.site}? It re-fetches its pages without submitting URLs or editing WordPress.`)) return;
          queueCommand("run", { site: row.site, no_submit: true, force_audit: true }, e.currentTarget);
        } }, "Re-audit website")),
      h("dl", { class: "small", style: { display: "grid", gridTemplateColumns: "minmax(0, 11em) minmax(0, 1fr)", gap: "2px 12px", margin: 0 } },
        ...facts.flatMap(([k, x]) => [h("dt", { class: "muted", text: k }), h("dd", { style: { margin: 0 }, text: x })])),
      globalThis.IEPanels ? IEPanels.render("urlDetail", { site: row.site, row, h, loadSite }) : null,
      h("div", { class: "small" }, h("b", { text: "Follow-up: " }), row.followup.label, h("span", { class: "muted", text: ". A later observation does not prove the action caused it." })),
      h("div", { class: "qcard-actions" },
        h("button", { class: "btn", type: "button", onclick: () => save(row, row.ignored ? "unignore" : "ignore", {}, row.ignored ? "No longer ignored." : "Ignored: hidden from work lists and never submitted.") },
          row.ignored ? "Stop ignoring" : "Ignore this URL"),
        row.owner.requested_at ? h("button", { class: "btn", type: "button", onclick: () => save(row, "unrequested", {}, "Request record removed.") }, "Undo request record")
          : gsc ? h("button", { class: "btn", type: "button", onclick: () => {
            if (confirm("Record that you used Request indexing in Search Console for this URL? This sends nothing to Google.")) save(row, "requested", {}, "Recorded as requested. A later inspection shows whether it worked.");
          } }, "Record manual request") : null),
      h("label", { class: "stack small" }, "Note (kept in the dashboard)", note),
      h("div", {}, h("button", { class: "btn", type: "button", onclick: () => save(row, "note", { note: note.value }, "Note saved.") }, "Save note")));
  };
  // The open row is built once and reused while its row is unchanged, so scrolling it out of a windowed list and back
  // (or a redraw) keeps its note, focus and panels. A save rebuilds the rows, and with them this card.
  let openEl = null, openRow = null, vl = null;
  const card = (row) => {
    const open = v.open === row.url;
    if (open && openEl && openRow === row) return openEl;
    const el = cardOf(row, open);
    if (open) { openEl = el; openRow = row; }
    return el;
  };
  const cardOf = (row, open) => {
    const head = h("button", { class: "btn ghost", type: "button", "aria-expanded": String(open), style: { display: "grid", justifyItems: "start", gap: "2px",
      textAlign: "left", whiteSpace: "normal", padding: "0", color: "var(--fg)", fontWeight: "600", width: "100%" },
      onclick: () => { v.open = open ? null : row.url; draw(); } },
      h("span", { text: decodeEntities(row.title) || row.url }), h("span", { class: "muted tiny", style: { fontWeight: "400" }, text: row.url }));
    return h("article", { class: `qcard ${row.tier <= 1 ? "s-warn" : ""}`, "data-url": row.url }, head,
      h("div", { class: "row small", style: { gap: "4px 6px" } }, h("span", { class: "chip s-busy", text: row.label }),
        v.site ? null : h("span", { class: "chip", text: row.site }),
        row.paused ? h("span", { class: "chip s-warn", text: "Paused" }) : null, row.ignored ? h("span", { class: "chip s-warn", text: "Ignored" }) : null,
        h("span", { class: `chip ${row.stale ? "s-warn" : "s-ok"}`, text: row.stale ? "Refresh evidence" : "Recent audit" }),
        h("span", { class: "muted tiny", text: row.clicksKnown ? `${fmt(row.clicks)} clicks` : "clicks not supplied" })),
      open ? detail(row) : null);
  };
  const draw = () => {
    paintMetrics();
    const rows = W.select(model.items, options());
    count.textContent = `${fmt(rows.length)} URLs`;
    if (v.open && !rows.some((r) => r.url === v.open)) v.open = null;
    if (windowed(rows.length)) {
      if (vl) vl.update(rows);
      else { listBox.className = ""; vl = ActionsUI.vlist(listBox, rows, card, { estimate: 100, overscan: 8, keyOf: (r) => r.url }); }
      return;
    }
    if (vl) { vl.detach(); vl = null; listBox.className = "stack"; }
    const n = Math.min(rows.length, v.shown || SHOW_STEP);
    fill(listBox, ...(rows.length ? rows.slice(0, n).map(card) : [h("div", { class: "card empty", text: v.loadingAll ? "Loading website tables…"
      : model.coverage.some((x) => !x.loaded && (!v.site || x.site === v.site)) ? "No matching URLs in the loaded tables. Some tables are unavailable, so this is not proof of no issues."
        : "No URLs match these filters." })]), moreButton(v, "shown", rows.length, draw));
  };
  const loadEverySite = async (seq) => {
    v.loadingAll = true;
    for (const s of S.summary.sites) {
      if (v.site !== "" || seq !== S.renderSeq) break;
      await loadSite(s.site).catch((e) => errors.push(`${s.site}: ${e.message}`));
      rebuild(); draw();
    }
    v.loadingAll = false;
    if (seq === S.renderSeq) draw();
  };
  let timer = null;
  const search = h("input", { type: "search", id: "pages-search", placeholder: "Find a URL or title", value: v.q, "aria-label": "Find a URL or title", autocomplete: "off",
    oninput: (e) => { clearTimeout(timer); timer = setTimeout(() => { v.q = e.target.value; v.shown = SHOW_STEP; draw(); }, 160); } });
  const GROUPS = [["", "All types"], ["technical", "Availability"], ["recovery", "Broken pages"], ["exclusions", "Review exclusions"], ["discovery", "Discovery / canonical"],
    ["content", "Content review"], ["evidence", "Missing evidence"], ["monitor", "Monitor indexed pages"]];
  const select = (label, value, items, on) => h("select", { "aria-label": label, onchange: (e) => on(e.target.value) },
    ...items.map(([k, text]) => h("option", { value: k, selected: k === value, text })));
  const filters = h("div", { class: "row" },
    select("Website", v.site, [["", "All sites (loads every table)"], ...S.summary.sites.map((s) => [s.site, `${s.site}${isPaused(s.site) ? " (paused)" : ""}`])],
      (x) => { v.site = x; v.open = null; v.shown = SHOW_STEP; location.hash = x ? `#/pages?site=${encodeURIComponent(x)}` : "#/pages?site="; }),
    select("Issue type", v.group, GROUPS, (x) => { v.group = x; v.shown = SHOW_STEP; draw(); }),
    select("Workflow", v.mode, [["review", "Needs review"], ["followup", "Tracked follow-up"], ["all", "All loaded URLs"]], (x) => { v.mode = x; v.shown = SHOW_STEP; draw(); }),
    search,
    v.site ? null : h("label", { class: "chk small" }, h("input", { type: "checkbox", checked: v.paused, onchange: (e) => { v.paused = e.target.checked; draw(); } }), "Include paused sites"),
    h("label", { class: "chk small" }, h("input", { type: "checkbox", checked: v.ignored, onchange: (e) => { v.ignored = e.target.checked; draw(); } }), "Include ignored"),
    h("button", { class: "btn small", type: "button", onclick: () => {
      saveFile("pages-evidence.csv", ["﻿", W.csv(W.select(model.items, options()))], "text/csv;charset=utf-8");
    } }, "Export CSV"));
  draw();
  if (v.site === "") { const seq = S.renderSeq; setTimeout(() => loadEverySite(seq), 0); }
  return h("div", { class: "stack" },
    pageHead("Pages", count),
    h("p", { class: "muted small", style: { margin: 0 }, text: "Every URL that needs a look, worst first: availability, then broken pages and exclusions, then by recorded clicks. Tap one for its evidence and next action. " +
      "The counts come from the last upload, not from Google live." }),
    metrics, coverage, filters,
    v.focus ? h("div", { class: "row small" }, h("span", { text: `Showing: ${FOCUS.find((f) => f[0] === v.focus)[1]}` }),
      h("button", { class: "btn small", type: "button", onclick: () => { v.focus = ""; draw(); render(); } }, "Show all")) : null,
    listBox);
}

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

loadAll().then(render).then(() => { if (globalThis.IEPanels && IEPanels.ensure) setTimeout(IEPanels.ensure, 0); }).catch((e) => {
  S.loadError = e.message;
  document.getElementById("app").replaceChildren(h("div", { class: "card empty-state" }, h("div", { class: "es-t", text: "Could not load the dashboard" }),
    h("div", { class: "small", text: e.message }),
    h("button", { class: "btn primary", type: "button", onclick: async (ev) => { ev.currentTarget.disabled = true; await refresh(); if (!S.st) location.reload(); } }, "Try again")));
});
