/* The dashboard's one reading of the data: is everything OK, what needs the owner, what the engine did.
   Pure functions on the uploaded summary and the /api/state payload. No network calls, no DOM, no clock of their own:
   every function takes `now` (ms). The Today screen, the badges, the status chip and the other views use these, and
   tests/guide.test.cjs and tests/today.test.cjs check them. */
(function (root) {
  "use strict";
  // Page buckets. Broken pages are errors to fix; excluded ones are kept out of Google on purpose (or by a rule).
  const BROKEN_SET = ["FETCH_FAILED", "BROKEN", "SERVER_ERROR"];
  const EXCLUDED_SET = ["NOINDEX", "REDIRECTS", "CANONICAL_ELSEWHERE", "ROBOTS_BLOCKED", "NOT_HTML"];
  const BLOCKERS = [...BROKEN_SET, ...EXCLUDED_SET];
  const KNOWN = ["INDEXED", "CRAWLED_NOT_INDEXED", "DISCOVERED_NOT_INDEXED", "UNKNOWN_TO_GOOGLE", "GOOGLE_STALE", "GOOGLE_PICKED_OTHER"];
  const NOT_INDEXED = ["CRAWLED_NOT_INDEXED", "DISCOVERED_NOT_INDEXED", "UNKNOWN_TO_GOOGLE", "GOOGLE_STALE", "GOOGLE_PICKED_OTHER"];
  const NO_DATA = ["NOT_INSPECTED", "NOT_CHECKED"];
  // Sites whose own rules ask for the owner's click on every change (engine/cleanup.py STRICT_SITES).
  const STRICT_SITES = ["gearuptofit.com"];
  // Same pattern as engine/cleanup.py OWNER_ONLY: sources, disclosures, safety and responsible-use sections wait for the
  // owner even in Autonomous mode. Used only when a cleanup row has no owner_only field.
  const OWNER_ONLY = /source|reference|resource|further reading|citation|disclos|disclaim|safe|warning|caution|medical|legal|affiliate|checklist|responsib|grounded|prove/i;
  const ENGINE = { google: "Google", bing: "Bing" };
  const TIER = ["Urgent", "Quick win", "Technical", "Content"];
  const SILENT_MIN = 30;          // no heartbeat for this long: the PC is silent
  const URGENT_MIN = 60;          // ... and from here on: "Turn on your PC"
  const BUSY_FRESH_MIN = 15;      // a run reports every 5 minutes; after this its heartbeat counts as late
  const BUSY_MAX_MIN = 150;       // a busy heartbeat older than this counts as silent (the watchdog uses the same)
  const STALE_HOURS = 36;         // results older than this are out of date
  const STUCK_RUN_MIN = 120;      // a daily run still "running" after this stopped without reporting
  const LATE_MIN = 120;           // the daily run is late this long after its time
  const REQUEUE_DAYS = 14;
  const TRIGGER = { schedule: "daily run", dashboard: "run you queued", manual: "manual run", fresh: "fresh check", publish: "upload" };
  const STAGE = { discover: "finding pages", audit: "reading pages", analysis: "analysis", report: "report", submit: "submitting",
    "search data": "search data" };
  // Alert kinds that describe one event. Summary-derived conditions (traffic_*, bing_*, revival_duplicate_urls,
  // ai_search_*, googlebot_*) are never turned into items here: the summary items below already cover them.
  const EVENT_KINDS = new Set(["became_blocked", "pages_blocked", "pages_dropped", "dropped_from_google", "pages_redirected",
    "site_unavailable", "site_failing", "sitemap_shrank", "sitemap_unstable", "content_shrank", "autonomous_paused",
    "engine_rolled_back", "engine_run_killed", "inspection_errors", "fresh_site_unreachable", "upload_incomplete",
    "engine_offline", "engine_task_reverted", "engine_update_blocked", "database_damaged", "autonomous_blocked_no_login",
    "equity_at_risk", "content_churn", "rankings_collapsed"]);
  const isEventKind = (k) => EVENT_KINDS.has(k) || /^access_/.test(k || "");
  // Routine changes on pages with little search traffic, which engine/alerts.py and engine/audit.py rate warn (a page
  // that earns clicks is rated high) and group per site and kind: pages that left Google or stopped being indexable.
  // They ask for no decision, so Today shows them under "Worth a look" and never counts them as needing the owner. On
  // 30 Nov 2026 such groups were about a third of the cards under "Needs you". The value is the family whose pages are
  // counted together (see routineAlerts). Not among them: pages that now redirect (the engine groups a merge whatever
  // the page earns, so a page with 1,000 clicks redirected by mistake is one of them) and text that shrank (grouped
  // whatever the page earns, and a page that lost its text can be a broken page).
  const INFO_KINDS = { pages_dropped: "dropped", dropped_from_google: "dropped", pages_blocked: "blocked", became_blocked: "blocked" };
  // A site's routine alerts of one family that together hold this many pages are not routine: a theme or SEO plugin
  // change that noindexes a site arrives as one warning per run (each run pushes its group), and the engine raises only
  // a group that reaches 20 pages and 20% of the site's indexable pages to high (engine/audit.py _became_blocked).
  const ROUTINE_MAX_PAGES = 20;
  /** How many pages an alert is about: 1 for a page's own alert, else the count its grouped message starts with. */
  const pagesIn = (a) => {
    if (a.url) return 1;
    const m = /^([\d,]+) pages?\b/.exec(String(a.message || ""));
    return m ? Math.max(1, Number(m[1].replace(/,/g, "")) || 1) : 1;
  };
  /** The alerts of `alerts` (open ones) that Today folds under "Worth a look": warn-level routine changes (INFO_KINDS),
      while a site's alerts of that family hold fewer than ROUTINE_MAX_PAGES pages together. A Set of the alert objects. */
  function routineAlerts(alerts) {
    const list = array(alerts).filter((a) => a && a.severity === "warn" && Object.prototype.hasOwnProperty.call(INFO_KINDS, a.kind));
    const key = (a) => `${a.site || ""}|${INFO_KINDS[a.kind]}`;
    const pages = new Map();
    for (const a of list) pages.set(key(a), (pages.get(key(a)) || 0) + pagesIn(a));
    return new Set(list.filter((a) => pages.get(key(a)) < ROUTINE_MAX_PAGES));
  }
  /** Is this open alert routine? `open`: every open alert (openAlerts), which the count per site and family needs. */
  const isInfoAlert = (a, open) => Boolean(a) && routineAlerts(Array.isArray(open) ? (open.includes(a) ? open : [...open, a]) : [a]).has(a);

  /* ---------------------------------------------------------------- small helpers */
  const array = (v) => (Array.isArray(v) ? v : []);
  const num = (n) => (Number.isFinite(Number(n)) ? Math.max(0, Number(n)) : 0);
  /** Minutes for one item: the engine's own effort_min when it sent one, else this file's constant. */
  const effort = (x, d) => (x && typeof x.effort_min === "number" && Number.isFinite(x.effort_min) && x.effort_min >= 0 ? x.effort_min : d);
  /** " (about EUR 12-40)" for an item that carries money (only one whose site value is known does), else "". */
  const moneyNote = (x) => {
    if (!x || x.money === null || x.money === undefined || !Number.isFinite(Number(x.money)) || !/^[A-Z]{3}$/.test(x.currency || "")) return "";
    const lo = Number.isFinite(Number(x.money_lo)) && x.money_lo !== null ? Number(x.money_lo) : Number(x.money);
    const hi = Number.isFinite(Number(x.money_hi)) && x.money_hi !== null ? Number(x.money_hi) : Number(x.money);
    // value-ui.js's rule (cents below 10 or when an end is under 0.50; more digits under one cent), both ends alike.
    const ns = [lo, hi].map(Math.abs), top = Math.max(...ns), least = Math.min(Infinity, ...ns.filter((n) => n > 0));
    const d = least < 0.005 ? Math.min(6, Math.ceil(-Math.log10(least)) + 1) : top < 10 || least < 0.5 ? 2 : 0;
    const m = (n) => Number(n).toLocaleString("en-US", { minimumFractionDigits: Math.min(d, 2), maximumFractionDigits: d });
    return lo === hi ? ` (about ${x.currency} ${m(lo)})` : ` (about ${x.currency} ${m(lo)}-${m(hi)})`;
  };
  const fmt = (n) => Number(n || 0).toLocaleString("en-US");
  const fmtN = (n) => fmt(Math.round(n));
  const plural = (n, one, many) => `${fmt(n)} ${n === 1 ? one : many || `${one}s`}`;
  const setting = (state, name, fallback) => {
    const entry = ((state || {}).settings || {})[name];
    return entry && Object.prototype.hasOwnProperty.call(entry, "value") ? entry.value : fallback;
  };
  const stamp = (state, name) => (((state || {}).settings || {})[name] || {}).updated_at || null;
  const toMs = (iso) => (typeof iso === "string" && iso ? Date.parse(iso) : NaN);
  const ageMin = (iso, now) => { const t = toMs(iso); return Number.isFinite(t) ? Math.max(0, (now - t) / 60000) : null; };
  const nowOf = (now) => (Number.isFinite(now) ? now : Date.now());
  const clip = (text, max = 60) => (text.length <= max ? text : `${text.slice(0, max - 1).trimEnd()}…`);
  /** "4 min", "8 h", "3 days" */
  const dur = (min) => {
    if (min === null || min === undefined || !Number.isFinite(min)) return "";
    if (min < 1.5) return "1 min";
    if (min < 90) return `${Math.round(min)} min`;
    if (min < 48 * 60) return `${Math.round(min / 60)} h`;
    return `${Math.round(min / 1440)} days`;
  };
  /** Minutes east of UTC for the owner's clock: the PC's own offset from its heartbeat, else this browser's. */
  const tzOffset = (state, now) => {
    const pc = ((setting(state, "engine_health", null) || {}).pc || {});
    return Number.isFinite(pc.utc_offset_min) ? pc.utc_offset_min : -new Date(nowOf(now)).getTimezoneOffset();
  };
  const clock = (iso, tz) => {
    const t = toMs(iso);
    if (!Number.isFinite(t)) return "";
    const d = new Date(t + tz * 60000);
    return `${String(d.getUTCHours()).padStart(2, "0")}:${String(d.getUTCMinutes()).padStart(2, "0")}`;
  };
  const localMidnight = (now, tz) => Math.floor((now + tz * 60000) / 86400000) * 86400000 - tz * 60000;
  /** Paused sites: Settings now; only without settings, what the published results recorded when they were made. */
  const disabledSet = (state, summary) => {
    const now = setting(state, "sites_disabled", null);
    if (Array.isArray(now)) return new Set(now);
    return new Set(array((summary || {}).sites).filter((s) => s && s.disabled === true).map((s) => s.site));
  };
  const counts = (s) => (s && s.counts) || {};
  const sumOf = (c, keys) => keys.reduce((n, k) => n + num(c[k]), 0);
  const bySite = (list) => list.reduce((m, x) => ((m[x.site || ""] ||= []).push(x), m), {});
  const crawlBad = (st) => Object.entries(st || {}).reduce((a, [k, n]) => a + ((+k >= 500 || +k === 429) ? num(n) : 0), 0);
  const siteHref = (route, site, extra = "") => `#/${route}?site=${encodeURIComponent(site)}${extra}`;
  const ownerOnly = (c) => (typeof c.owner_only === "boolean" || typeof c.owner_only === "number"
    ? Boolean(c.owner_only) : array(c.sections).some((x) => OWNER_ONLY.test((x && x.heading) || "")));

  /* ---------------------------------------------------------------- the engine on the PC */
  /** {level: 'ok'|'busy'|'warn'|'bad', text, short, detail, age, urgent}. One rule for the whole dashboard: a heartbeat
      under 30 minutes old is fine, a run in progress counts as busy while its heartbeat is under 150 minutes old (its
      heartbeat is late after 15), and 30 minutes of silence is bad, with "Turn on your PC" from 60 minutes. */
  function engineStatus(state, now) {
    now = nowOf(now);
    const seen = setting(state, "engine_last_seen", null);
    const health = setting(state, "engine_health", null) || {};
    if (!seen || !seen.at) {
      return { level: "bad", text: "The engine on your PC has not connected yet.", short: "Not connected", age: null, urgent: true,
        detail: "Start it on your PC (python indexengine.py tick) or check its scheduled task." };
    }
    const age = ageMin(seen.at, now);
    const busy = seen.busy || null;
    if (busy && age < BUSY_MAX_MIN) {
      const ran = ageMin(busy.started_at, now);
      const stage = busy.stage ? STAGE[busy.stage] || busy.stage : null;
      const parts = [TRIGGER[busy.trigger] || "run", stage, ran === null ? null : dur(ran)].filter(Boolean);
      return { level: "busy", text: `Working: ${parts.join(" · ")}`, short: ran === null ? "Working" : `Working · ${dur(ran)}`, age, busy,
        detail: age >= BUSY_FRESH_MIN ? `No heartbeat for ${dur(age)}: a long step can hold it. After 150 minutes it counts as silent.`
          : `Last heartbeat ${dur(age)} ago.` };
    }
    const running = array((state || {}).commands).find((c) => c.status === "running");
    if (running && age < SILENT_MIN) {
      const ran = ageMin(running.picked_at || running.created_at, now);
      return { level: "busy", text: `Working: run you queued${ran === null ? "" : ` · ${dur(ran)}`}`, short: "Working", age, busy: null,
        detail: `Last heartbeat ${dur(age)} ago.` };
    }
    if (age < SILENT_MIN) {
      const errors = num(health.consecutive_errors);
      if (errors >= 3) {
        const tick = health.last_tick || {};
        return { level: "warn", text: `Your PC is on, but its last ${errors} checks failed.`, short: `${errors} checks failed`, age,
          detail: tick.error ? String(tick.error).slice(0, 200) : "The Runs page has the log." };
      }
      return { level: "ok", text: `Your PC checked in ${dur(age)} ago.`, short: age < 1.5 ? "just now" : `${dur(age)} ago`, age, detail: "" };
    }
    const since = clock(seen.at, tzOffset(state, now));
    return { level: "bad", text: `Your PC has been silent since ${since} (${dur(age)}). Nothing runs until it is back.`,
      short: `PC silent ${dur(age)}`, age, urgent: age >= URGENT_MIN,
      detail: age >= URGENT_MIN ? "Turn on your PC, or wake it, and log in: the engine runs from its scheduled task."
        : "It may be asleep or between checks. The engine checks in every 10 minutes." };
  }

  /** The newest run that is not a 10-minute fresh check: {status: 'done'|'late'|'failed'|'stopped'|'running'|'waiting'|'none',
      text, run, today}. 'today' says whether that run started today on the PC's clock. */
  const FULL_TRIGGERS = ["schedule", "dashboard", "manual"];
  function dailyRunStatus(runs, settings, now) {
    now = nowOf(now);
    const state = { settings: settings || {} };
    const tz = tzOffset(state, now);
    const time = String(setting(state, "daily_run_time", "10:30") || "10:30");
    const [hh, mm] = time.split(":").map(Number);
    const midnight = localMidnight(now, tz);
    const due = midnight + ((hh || 0) * 60 + (mm || 0)) * 60000;
    // Full runs only, as engine/publish.py FULL_TRIGGERS counts them: a 'publish' re-upload after a failed scheduled
    // run is no daily run, and must not turn a failed day green (SIG-8). A row without a trigger predates them.
    const list = array(runs).filter((r) => r && (!r.trigger || FULL_TRIGGERS.includes(r.trigger)))
      .sort((a, b) => (toMs(b.started_at) || 0) - (toMs(a.started_at) || 0));
    const run = list[0] || null;
    if (!run) return { status: "none", text: "No daily run yet", run: null, today: false };
    const started = toMs(run.started_at);
    const today = !Number.isFinite(started) || started >= midnight;
    const at = clock(run.finished_at || run.started_at, tz);
    if (run.status === "running") {
      const ran = ageMin(run.started_at, now);
      return ran !== null && ran >= STUCK_RUN_MIN
        ? { status: "stopped", text: "Stopped", detail: `Started ${clock(run.started_at, tz)} and stopped without reporting.`, run, today }
        : { status: "running", text: `Running${ran === null ? "" : ` · ${dur(ran)}`}`, run, today };
    }
    if (run.status === "failed") return { status: "failed", text: `Failed ${at}`.trim(), detail: run.error || "", run, today };
    if (run.status === "killed" || run.status === "interrupted") {
      return { status: "stopped", text: `Stopped ${at}`.trim(), detail: run.error || "It stopped before finishing.", run, today };
    }
    if (today) return { status: "done", text: `Done ${at}`.trim(), run, today };
    if (now > due + LATE_MIN * 60000) return { status: "late", text: `Late (due ${time})`, run, today };
    return { status: "waiting", text: `Next at ${time}`, run, today };
  }

  /** How old the last full run's results are. full_run_at is set only by full runs; generated_at moves with every
      10-minute fresh check, so it stands in only while the engine does not send full_run_at yet. */
  function dataFreshness(summary, now) {
    now = nowOf(now);
    summary = summary || {};
    const basis = summary.full_run_at ? "full_run_at" : "generated_at";
    const at = summary.full_run_at || summary.generated_at || null;
    const age = ageMin(at, now);
    if (age === null) return { state: "none", fresh: false, text: "No results uploaded yet", at: null, basis, ageHours: null };
    const stale = age > STALE_HOURS * 60;
    return { state: stale ? "out of date" : "fresh", fresh: !stale, at, basis, ageHours: age / 60,
      text: stale ? `The last full run finished ${dur(age)} ago` : `Results from ${dur(age)} ago` };
  }

  /** Alerts that still need a look: not acknowledged, not resolved by the engine, and high or warn. The badge, the
      Today screen and the Alerts header all count these. good/info alerts never count as unread. */
  function openAlerts(state, opts = {}) {
    const order = { high: 0, warn: 1 };
    return array((state || {}).alerts)
      .filter((a) => a && !Number(a.acked) && !a.resolved_at && (a.severity === "high" || a.severity === "warn")
        && (!opts.site || a.site === opts.site))
      .sort((a, b) => order[a.severity] - order[b.severity] || (a.at < b.at ? 1 : a.at > b.at ? -1 : 0));
  }

  /** The same alerts grouped by site and kind, most severe first: [{site, kind, severity, alerts, ids, at}]. */
  function groupAlerts(alerts) {
    const groups = new Map();
    for (const a of array(alerts)) {
      const key = `${a.site || ""}|${a.kind}`;
      if (!groups.has(key)) groups.set(key, { site: a.site || "", kind: a.kind, severity: a.severity, alerts: [], ids: [], at: a.at });
      const g = groups.get(key);
      g.alerts.push(a); g.ids.push(a.id);
      if (a.severity === "high") g.severity = "high";
      if (a.at > g.at) g.at = a.at;
    }
    return [...groups.values()].sort((a, b) => (a.severity === "high" ? 0 : 1) - (b.severity === "high" ? 0 : 1) || (a.at < b.at ? 1 : -1));
  }

  /* ---------------------------------------------------------------- portfolio numbers */
  /** One set of totals for every page. Every column adds up: indexed + notIndexed + noData + broken + excluded = urls
      (stale and "Google picked another URL" count as not indexed). scope 'enabled' leaves paused sites out and lists them. */
  function portfolioTotals(summary, opts = {}) {
    const scope = opts.scope === "all" ? "all" : "enabled";
    const disabled = opts.disabled ? new Set(opts.disabled) : disabledSet(opts.state, summary);
    const all = array((summary || {}).sites).filter((s) => s && s.site);
    const sites = scope === "all" ? all : all.filter((s) => !disabled.has(s.site));
    const t = { scope, sites: sites.length, urls: 0, indexed: 0, notIndexed: 0, crawled: 0, discovered: 0, unknown: 0, stale: 0, noData: 0,
      broken: 0, excluded: 0, conflicts: 0, known: 0, earners: 0 };
    for (const s of sites) {
      const c = counts(s);
      t.urls += num(s.urls);
      t.indexed += num(c.INDEXED);
      t.notIndexed += sumOf(c, NOT_INDEXED);
      t.crawled += num(c.CRAWLED_NOT_INDEXED);
      t.discovered += num(c.DISCOVERED_NOT_INDEXED);
      t.unknown += num(c.UNKNOWN_TO_GOOGLE);
      t.stale += num(c.GOOGLE_STALE) + num(c.GOOGLE_PICKED_OTHER);
      t.noData += sumOf(c, NO_DATA);
      t.broken += sumOf(c, BROKEN_SET);
      t.excluded += sumOf(c, EXCLUDED_SET);
      t.conflicts += num(s.conflicts);
      t.known += sumOf(c, KNOWN);
      t.earners += num(s.bing_earners);
    }
    t.share = t.known >= 10 ? t.indexed / t.known : null;
    t.excludedSites = scope === "all" ? [] : all.filter((s) => disabled.has(s.site)).map((s) => ({ site: s.site, urls: num(s.urls) }));
    const left = t.excludedSites.reduce((n, s) => n + s.urls, 0);
    t.footnote = t.excludedSites.length ? `Excludes ${plural(t.excludedSites.length, "paused site")} (${plural(left, "URL")}).` : "";
    return t;
  }

  /** Broken (4xx, 5xx, failed fetches) against kept-out-on-purpose pages, and the site with the most broken pages. */
  function blockers(summary, opts = {}) {
    const disabled = opts.disabled ? new Set(opts.disabled) : disabledSet(opts.state, summary);
    const sites = array((summary || {}).sites).filter((s) => s && s.site && !disabled.has(s.site));
    let broken = 0, excluded = 0, worst = null;
    for (const s of sites) {
      const b = sumOf(counts(s), BROKEN_SET);
      broken += b;
      excluded += sumOf(counts(s), EXCLUDED_SET);
      if (b > 0 && (!worst || b > worst.broken)) worst = { site: s.site, broken: b };
    }
    return { broken, excluded, worst, href: worst ? `#/site/${encodeURIComponent(worst.site)}?bucket=BROKEN` : "#/fixes" };
  }

  /* ---------------------------------------------------------------- shared context */
  function context(summary, state, now) {
    summary = summary || {};
    state = state || {};
    now = nowOf(now);
    const disabled = disabledSet(state, summary);
    const sites = array(summary.sites).filter((s) => s && s.site);
    const live = sites.filter((s) => !disabled.has(s.site));
    const autonomous = setting(state, "autonomous", false) === true;
    const strictIncluded = autonomous && setting(state, "autonomous_strict_sites", false) === true;
    const linkAutopilot = autonomous || setting(state, "link_autopilot", false) === true;
    const strict = (site) => STRICT_SITES.includes(site) && !strictIncluded;   // one click per change (own rules)
    const optOut = setting(state, "strict_opt_out", []);
    const optedOut = (site) => Array.isArray(optOut) && optOut.includes(site);   // no auto work until named (P0 pacing)
    return {
      summary, state, now, disabled, sites, live, liveSet: new Set(live.map((s) => s.site)),
      engine: engineStatus(state, now), daily: dailyRunStatus(state.runs, state.settings, now), data: dataFreshness(summary, now),
      alerts: openAlerts(state), autonomous, strict,
      cleanAuto: (site) => autonomous && !strict(site) && optedOut(site),
      linkAuto: (site) => linkAutopilot && !strict(site) && optedOut(site),
      paused: setting(state, "submit_paused", false) === true,
    };
  }

  /** Today's Request-indexing list: not ignored, not marked done in the last 14 days, not on a paused or demoted site,
      and not a page the prune queue takes out of Google (proposed, approved or applied): one of the ~10 daily manual
      requests must never go to a page about to be noindexed (UI-4). The Requests page and the Approvals hub use it too. */
  function openRequests(c) {
    const urls = new Map(array(c.state.url_state).map((u) => [u.url, u]));
    const demoted = new Set(c.live.filter((s) => s.recovery && s.recovery.engine === "google"
      && ["collapsed", "severe_drop"].includes(s.recovery.state)).map((s) => s.site));
    const pruned = new Set(array(c.state.prunes).filter((p) => p && ["proposed", "approved", "applied"].includes(p.status)).map((p) => p.url));
    return array(c.summary.requests).filter((r) => {
      if (!r || !c.liveSet.has(r.site) || demoted.has(r.site) || pruned.has(r.url)) return false;
      const u = urls.get(r.url);
      return !(u && (Number(u.ignored) || (u.requested_at && ageMin(u.requested_at, c.now) < REQUEUE_DAYS * 1440)));
    });
  }

  /** Prune rows waiting for the owner, per live site: [{site, rows, ids, noindex, redirect}]. */
  function pruneGroups(c) {
    return Object.entries(bySite(array(c.state.prunes).filter((p) => p.status === "proposed" && c.liveSet.has(p.site))))
      .map(([site, rows]) => ({ site, rows, ids: rows.map((p) => p.id), noindex: rows.filter((p) => p.action !== "redirect").length,
        redirect: rows.filter((p) => p.action === "redirect").length }))
      .sort((a, b) => b.rows.length - a.rows.length);
  }

  /** One line of evidence for a site's prune rows, from their evidence fields only, plus the daily pace. */
  function pruneEvidence(rows, cap) {
    const ev = rows.map((p) => p.evidence || {});
    const impr = ev.map((e) => num(e.google_impr_90d) + num(e.bing_impr));
    const ages = ev.map((e) => e.age_days).filter((a) => Number.isFinite(Number(a)) && a !== null).map(Number);
    const parts = ["0 clicks in 90 days"];
    if (impr.length) parts.push(Math.max(...impr) < 20 ? "under 20 impressions" : `at most ${fmt(Math.max(...impr))} impressions`);
    if (ages.length) parts.push(Math.min(...ages) >= 120 ? "120+ days old" : `at least ${fmt(Math.min(...ages))} days old`);
    const noindex = rows.filter((p) => p.action !== "redirect");
    const redirects = rows.length - noindex.length;
    if (noindex.length && noindex.every((p) => (p.evidence || {}).inbound_links === 0)) parts.push("no inbound links");
    let line = parts.join(", ") + ".";
    if (redirects) line += ` ${plural(redirects, "page")} other sites link to ${redirects === 1 ? "gets" : "get"} a 301 instead.`;
    cap = Number(cap);
    line += cap > 0 ? ` Applied ${fmt(cap)} a day, about ${plural(Math.max(1, Math.ceil(rows.length / cap)), "day")}. Undo any time.`
      : " Prunes are paused in Settings (0 a day). Undo any time.";
    return line;
  }

  /* ---------------------------------------------------------------- the ranked to-do list */
  const ALERT_TEXT = {
    became_blocked: (n, s) => (n === 1 ? `A page became blocked on ${s}` : `${fmt(n)} pages became blocked on ${s}`),
    pages_blocked: (n, s) => `Pages became blocked on ${s}`,
    dropped_from_google: (n, s) => (n === 1 ? `A page left Google on ${s}` : `${fmt(n)} pages left Google on ${s}`),
    pages_dropped: (n, s) => `Pages left Google on ${s}`,
    pages_redirected: (n, s) => `Pages now redirect on ${s}`,
    site_unavailable: (n, s) => `${s} stopped answering`,
    site_failing: (n, s) => `${s} keeps failing`,
    sitemap_shrank: (n, s) => `The ${s} sitemaps lost URLs`,
    sitemap_unstable: (n, s) => `The ${s} sitemaps keep changing`,
    content_shrank: (n, s) => (n === 1 ? `Text shrank on a page of ${s}` : `Text shrank on ${fmt(n)} pages of ${s}`),
    autonomous_paused: (n, s) => `Auto cleanups stopped on ${s}`,
    autonomous_blocked_no_login: (n, s) => `WordPress login needed on ${s}`,
    engine_rolled_back: () => "The engine rolled back an update",
    engine_run_killed: () => "A daily run stopped before finishing",
    engine_task_reverted: () => "The engine's task went back to a console window",
    engine_update_blocked: () => "An engine update is on hold",
    database_damaged: () => "The engine's database needs a look",
    inspection_errors: () => "Google inspections are failing",
    fresh_site_unreachable: (n, s) => `${s} missed the fresh check`,
    upload_incomplete: () => "The last upload to the dashboard was incomplete",
    access_google: () => "Google access failed",
    access_bing: () => "Bing access failed",
    access_wordpress: (n, s) => `WordPress login failed for ${s}`,
    equity_at_risk: (n, s) => `Pages with search history are out of search on ${s}`,
    content_churn: (n, s) => `Something keeps rewriting posts on ${s}`,
    rankings_collapsed: (n, s) => `${s} lost most of its rankings (retired check)`,
  };
  const ALERT_GO = {      // kind -> [button, href(site)]
    became_blocked: ["See pages", (s) => `#/site/${encodeURIComponent(s)}?bucket=NOINDEX`],
    pages_blocked: ["See pages", (s) => `#/site/${encodeURIComponent(s)}?bucket=NOINDEX`],
    dropped_from_google: ["See pages", (s) => `#/site/${encodeURIComponent(s)}`],
    pages_dropped: ["See pages", (s) => `#/site/${encodeURIComponent(s)}`],
    pages_redirected: ["See pages", (s) => `#/site/${encodeURIComponent(s)}?bucket=REDIRECTS`],
    site_unavailable: ["See pages", (s) => `#/site/${encodeURIComponent(s)}?bucket=SERVER_ERROR`],
    site_failing: ["See pages", (s) => `#/site/${encodeURIComponent(s)}?bucket=SERVER_ERROR`],
    sitemap_shrank: ["See site", (s) => `#/site/${encodeURIComponent(s)}`],
    sitemap_unstable: ["See site", (s) => `#/site/${encodeURIComponent(s)}`],
    content_shrank: ["See alerts", (s) => siteHref("alerts", s)],
    autonomous_paused: ["See cleanups", (s) => siteHref("cleanups", s)],
    autonomous_blocked_no_login: ["Connections", () => "#/connections"],
    fresh_site_unreachable: ["See site", (s) => `#/site/${encodeURIComponent(s)}`],
    access_wordpress: ["Connections", () => "#/connections"],
    access_google: ["Connections", () => "#/connections"],
    access_bing: ["Connections", () => "#/connections"],
    inspection_errors: ["See runs", () => "#/runs"],
    equity_at_risk: ["See alerts", (s) => siteHref("alerts", s)],
    content_churn: ["See alerts", (s) => siteHref("alerts", s)],
    rankings_collapsed: ["See Recovery", (s) => siteHref("recovery", s)],
  };
  const ALERT_RANK = { became_blocked: 4, pages_blocked: 4, dropped_from_google: 4, pages_dropped: 4, site_unavailable: 2, site_failing: 2,
    engine_rolled_back: 0, engine_run_killed: 0, engine_task_reverted: 0, database_damaged: 0, upload_incomplete: 0,
    access_google: 0, access_bing: 0 };

  /** The portfolio's ranked to-do list: [{key, tier, rank, site, title, why, href, cta, gain, minutes, clicks, kind, label}].
      Tier 0 (Urgent) holds only: the engine offline, paused or behind (rank 0), a site an engine has (nearly) stopped
      showing (1), a site that does not answer (2), Googlebot or Bingbot blocked (3), a page that earns clicks blocked or
      dropped (4), anything else the engine rated high (5). The engine's 'warn' is tier 2. Approvals and quick wins are
      tier 1, technical fixes tier 2, content work tier 3. Sorted by tier, then rank, then expected gain. */
  function priorities(summary, state, now) {
    const c = context(summary, state, now);
    const out = [];
    const add = (o) => out.push({ gain: null, minutes: 5, rank: 5, site: null, label: TIER[o.tier], ...o });
    const { live } = c;
    const es = c.engine;
    const seen = setting(c.state, "engine_last_seen", null);

    // ---- the engine itself
    if (es.level === "bad") {
      add({ key: "engine:silent", kind: "engine", tier: 0, rank: 0, minutes: 1, cta: "See runs", href: "#/runs",
        title: es.age === null ? "Connect the engine on your PC" : es.urgent ? "Turn on your PC" : `Your PC has been silent for ${dur(es.age)}`,
        why: es.age === null ? es.detail : `${es.text} ${es.urgent ? "" : es.detail}`.trim() });
    } else if (es.level === "warn") {
      add({ key: "engine:errors", kind: "engine", tier: 2, rank: 0, cta: "See runs", href: "#/runs", title: es.text.replace(/\.$/, ""), why: es.detail });
    }
    if (es.level !== "bad" && seen && !seen.version) {
      add({ key: "engine:version", kind: "engine", tier: 2, rank: 0, minutes: 2, cta: "Settings", href: "#/settings",
        title: "Update the engine on your PC (one time)",
        why: "Your PC runs an engine from before self-update. In Command Prompt run: cd D:\\Claude\\SEO-Setup\\index-engine, then " +
          "git pull origin main, then python indexengine.py update. After that it updates itself." });
    }
    if (c.paused) {
      add({ key: "engine:paused", kind: "paused", tier: 0, rank: 0, minutes: 1, cta: "Resume", action: "resume", href: "#/settings",
        title: "Everything is paused", why: "Submissions, links, cleanups and prunes are switched off, so the engine only measures. Undo requests still run." });
    }
    if (es.level !== "bad" && c.data.state === "out of date") {
      add({ key: "engine:stale", kind: "engine", tier: 0, rank: 0, cta: "See runs", href: "#/runs", title: "The results are out of date",
        why: `${c.data.text} although your PC is online. The run log shows what stopped it.` });
    }
    const d = c.daily;
    if (d.status === "failed" || d.status === "stopped") {
      add({ key: "engine:daily", kind: "engine", tier: 0, rank: 0, cta: "See log", href: "#/runs",
        title: d.status === "failed" ? "The last daily run failed" : "The last daily run stopped before finishing",
        why: String(d.detail || "The Runs page has the log.").slice(0, 160) });
    } else if (d.status === "late" && es.level !== "bad") {
      add({ key: "engine:late", kind: "engine", tier: 0, rank: 0, cta: "See runs", href: "#/runs", title: "Today's daily run has not happened",
        why: `It was due at ${setting(c.state, "daily_run_time", "10:30")} and your PC is online. The run log shows why it did not start.` });
    }

    // ---- sites an engine has (nearly) stopped showing, sites that do not answer, blocked search crawlers
    const covered = new Set();          // "site|cause" already shown from the summary, so its alerts add nothing
    for (const s of live) {
      const r = s.recovery;
      if (r && (r.state === "collapsed" || r.state === "severe_drop")) {
        const t = r.totals || {};
        covered.add(`${s.site}|collapse`);
        add({ key: `site:collapse:${s.site}`, kind: "collapse", tier: 0, rank: 1, site: s.site, minutes: 30, cta: "Open Recovery",
          href: siteHref("recovery", s.site),
          title: `${ENGINE[r.engine] || "Search"} has ${r.state === "collapsed" ? "almost stopped showing" : "sharply cut"} ${s.site}`,
          short: `${ENGINE[r.engine] || "Search"} ${r.state === "collapsed" ? "almost stopped showing" : "sharply cut"} ${s.site}`,
          why: `${r.headline || ""} First rule out a manual action; then the prune plan: ${plural(num(t.fix), "page")} to fix, ` +
            `${fmt(t.noindex)} to noindex, ${fmt(t.merge)} to merge. Requesting indexing will not change a site-wide judgment.`.trim() });
      }
    }
    for (const s of live) {
      const c2 = counts(s);
      const down = num(c2.SERVER_ERROR) + num(c2.FETCH_FAILED);
      if (down && down / Math.max(1, num(s.urls)) >= 0.05) {
        covered.add(`${s.site}|down`);
        add({ key: `site:down:${s.site}`, kind: "down", tier: 0, rank: 2, site: s.site, minutes: 15, cta: "See pages",
          href: `#/site/${encodeURIComponent(s.site)}?bucket=${num(c2.SERVER_ERROR) ? "SERVER_ERROR" : "FETCH_FAILED"}`,
          title: `${plural(down, "page")} on ${s.site} do not answer`,
          why: "Server errors and timeouts make Google slow down crawling of the whole site. Fix the server first." });
      }
      const cr = s.crawl || {};
      const bad = crawlBad(cr.status_7d);
      if (num(cr.googlebot_7d) >= 20 && bad / num(cr.googlebot_7d) >= 0.1) {
        covered.add(`${s.site}|down`);
        add({ key: `site:crawl:${s.site}`, kind: "down", tier: 0, rank: 2, site: s.site, minutes: 15, cta: "See crawlers",
          href: siteHref("crawl", s.site), title: `Googlebot gets server errors on ${s.site}`,
          why: `${fmt(bad)} of ${fmt(cr.googlebot_7d)} Googlebot fetches in 7 days got a server error or "too many requests". Google slows its crawling of a site that does this.` });
      }
      // Only from a check in the last 48 hours, the same rule as the Growth card: an old check does not prove a block today.
      const aiAge = c.now - Date.parse((s.ai_access || {}).checked_at || "");
      const aiFresh = Number.isFinite(aiAge) && aiAge >= -300000 && aiAge <= 48 * 3600000;
      const blocked = aiFresh ? array((s.ai_access || {}).search_blocked) : [];
      const search = blocked.filter((b) => /googlebot|bingbot/i.test(b));
      const other = blocked.filter((b) => !/googlebot|bingbot/i.test(b));
      if (search.length) {
        add({ key: `site:bots:${s.site}`, kind: "bots", tier: 0, rank: 3, site: s.site, minutes: 10, cta: "See access", href: siteHref("growth", s.site),
          title: `${search.join(" and ")} ${search.length === 1 ? "is" : "are"} blocked on ${s.site}`,
          why: "A blocked search crawler cannot read the site, so its pages drop out of that engine. Check robots.txt, then Cloudflare's bot settings." });
      }
      if (other.length) {
        add({ key: `site:ai:${s.site}`, kind: "ai", tier: 2, site: s.site, minutes: 10, cta: "See access", href: siteHref("growth", s.site),
          title: `${other.slice(0, 2).join(" and ")}${other.length > 2 ? ` and ${other.length - 2} more` : ""} ${other.length === 1 ? "is" : "are"} blocked on ${s.site}`,
          why: "That AI search engine cannot read or cite the site. Google and Bing are not affected. Check robots.txt, then Cloudflare's bot settings." });
      }
    }
    // Traffic drops: urgent only where the engine would rate it high (40% or more, from at least 300 clicks).
    for (const s of live) {
      for (const k of ["google", "bing"]) {
        const t = s.traffic && s.traffic[k];
        if (!t || !t.clicks || t.clicks.verdict !== "declining") continue;
        const high = Number(t.clicks.pct) <= -40 && num(t.clicks_prev) >= 300;       // engine/revival.py's rule for 'high'
        add({ key: `site:traffic:${k}:${s.site}`, kind: "traffic", tier: high ? 0 : 2, rank: 5, site: s.site, minutes: 20, cta: "See Revival",
          href: siteHref("revival", s.site), title: `${ENGINE[k]} clicks fell ${Math.abs(Math.round(Number(t.clicks.pct) || 0))}% on ${s.site}`,
          why: `${fmt(t.clicks_prev)} to ${fmt(t.clicks_now)} clicks in the latest 28 days against the 28 before (${t.clicks.confidence || "low"} confidence). ` +
            "Revival shows which pages lost them." });
      }
    }
    // Alert-derived items: one per site and kind, from per-event alerts only.
    const routine = routineAlerts(c.alerts);
    for (const grp of groupAlerts(c.alerts.filter((a) => isEventKind(a.kind)))) {
      if (grp.kind === "engine_offline" && es.level === "bad") continue;
      if (grp.kind === "engine_run_killed" && (d.status === "stopped" || d.status === "failed")) continue;
      if ((grp.kind === "site_unavailable" || grp.kind === "site_failing") && covered.has(`${grp.site}|down`)) continue;
      if (grp.site && c.disabled.has(grp.site)) continue;
      // The urgent card counts and quotes the high alerts only; the warnings of the same site and kind keep their own
      // tier-2 card. One high alert must not make 88 routine warnings read as urgent (SIG-4).
      const highs = grp.alerts.filter((a) => a.severity === "high"), rest = grp.alerts.filter((a) => a.severity !== "high");
      for (const members of [highs, rest]) {
        if (!members.length) continue;
        const g = { ...grp, alerts: members, ids: members.map((a) => a.id), severity: members[0].severity };
        const n = g.alerts.length;
        const text = ALERT_TEXT[g.kind] || ((m, s) => `${s ? `${s}: ` : ""}${g.kind.replace(/_/g, " ")}`);
        const [cta, href] = ALERT_GO[g.kind] || ["See alerts", (s) => (s ? siteHref("alerts", s) : "#/alerts")];
        const high = g.severity === "high";
        const info = !high && g.alerts.every((a) => routine.has(a));     // routine page changes: after the technical work
        add({ key: `alert:${g.site}:${g.kind}${!high && highs.length ? ":warn" : ""}`, kind: "alert", alertKind: g.kind, tier: high ? 0 : 2,
          rank: high ? (ALERT_RANK[g.kind] ?? 5) : info ? 6 : 5, info, site: g.site || null, cta, href: href(g.site), ids: g.ids, count: n, severity: g.severity,
          title: text(n, g.site || "your sites"), why: `${g.alerts[0].message || ""}${n > 1 ? ` (and ${n - 1} more like it)` : ""}` });
      }
    }

    // ---- approvals (tier 1): the prune queue, cleanups and links that wait for the owner
    const pruneCap = setting(c.state, "prunes_per_site_per_day", 25);
    for (const g of pruneGroups(c)) {
      const n = g.rows.length;
      add({ key: `prune:${g.site}`, kind: "prune", tier: 1, rank: 2, site: g.site, label: "Approval", count: n, ids: g.ids,
        minutes: Math.max(2, n / 20), cta: "Approve all", action: "approve_prunes", href: siteHref("prune", g.site),
        title: g.redirect ? `Prune ${plural(n, "page")} on ${g.site}` : `Noindex ${plural(n, "page")} on ${g.site}`,
        why: pruneEvidence(g.rows, pruneCap) });
    }
    const cleanups = array(c.state.cleanups).filter((x) => x.status === "proposed" && c.liveSet.has(x.site));
    const links = array(c.state.links).filter((l) => l.status === "proposed" && c.liveSet.has(l.site));
    for (const [site, cs] of Object.entries(bySite(cleanups.filter((x) => !c.strict(x.site) && (!c.cleanAuto(x.site) || ownerOnly(x)))))) {
      const owner = cs.filter(ownerOnly);
      const words = cs.reduce((n, x) => n + num(x.words), 0);
      const heads = [...new Set(owner.flatMap((x) => array(x.sections).map((s) => (s && s.heading) || "").filter((h) => OWNER_ONLY.test(h))))];
      const onlyOwner = owner.length === cs.length;
      add({ key: `cleanup:${site}`, kind: "cleanup", tier: 1, rank: 3, site, label: "Approval", count: cs.length, ids: cs.map((x) => x.id),
        minutes: Math.max(2, cs.length * 0.5), cta: "Review", href: siteHref("cleanups", site), headings: heads,
        title: onlyOwner ? `Review ${plural(cs.length, "owner-only cleanup")} on ${site}` : `Approve ${plural(cs.length, "cleanup")} on ${site}`,
        why: onlyOwner || (c.cleanAuto(site) && owner.length)
          ? `They cut sections only you may remove: ${heads.slice(0, 2).map((h) => `“${h}”`).join(", ")}${heads.length > 2 ? ` and ${plural(heads.length - 2, "more heading")}` : ""}.`
          : `${fmt(words)} words of numbered template sections, leftovers and repeated boilerplate. Each cut is backed up, checked on the live page and can be undone.` });
    }
    for (const site of STRICT_SITES.filter((s) => c.strict(s) && c.liveSet.has(s))) {
      const nl = links.filter((l) => l.site === site).length, nc = cleanups.filter((x) => x.site === site).length;
      if (!nl && !nc) continue;
      add({ key: `strict:${site}`, kind: "strict", tier: 1, rank: 3, site, label: "Approval", count: nl + nc, minutes: Math.max(2, (nl + nc) / 2),
        cta: nl ? "Review links" : "Review cleanups", href: nl ? siteHref("links", site) : siteHref("cleanups", site),
        secondary: nl && nc ? { label: "Cleanups", href: siteHref("cleanups", site) } : null,
        title: `${site} needs your click: ${[nl ? plural(nl, "link") : "", nc ? plural(nc, "cleanup") : ""].filter(Boolean).join(", ")}`,
        why: "Its own rules ask for your click on every change, so nothing here is applied automatically. Each change is backed up and can be undone." });
    }
    const waitingLinks = links.filter((l) => !c.strict(l.site) && !c.linkAuto(l.site));
    if (waitingLinks.length) {
      const sites = Object.keys(bySite(waitingLinks));
      add({ key: "links", kind: "links", tier: 1, rank: 4, site: sites.length === 1 ? sites[0] : null, label: "Approval", count: waitingLinks.length,
        minutes: Math.max(1, waitingLinks.length * 0.5), cta: "Review links", href: sites.length === 1 ? siteHref("links", sites[0]) : "#/links",
        title: `Approve ${plural(waitingLinks.length, "internal link")}${sites.length === 1 ? ` on ${sites[0]}` : ` on ${plural(sites.length, "site")}`}`,
        why: "Each points at a page Google has not indexed, from a page it already indexes, with anchor text already on the page. Link autopilot is off." });
    }
    // ---- quick wins (tier 1)
    const reqs = openRequests(c);
    if (reqs.length) {
      const r0 = ((c.summary.impact || {}).requests) || {};
      const rate = r0.measured >= 20 ? Math.max(0.03, r0.indexed / r0.measured) : 0.1;
      const gain = reqs.reduce((g, r) => g + rate * (1 - (r.odds === "" || r.odds === null || r.odds === undefined ? 0.2 : Number(r.odds))), 0);
      const sitesIn = Object.keys(bySite(reqs));
      add({ key: "requests", kind: "requests", tier: 1, rank: 5, optional: true, site: sitesIn.length === 1 ? sitesIn[0] : null, gain,
        minutes: reqs.reduce((m, r) => m + effort(r, 1), 0), cta: "Request", href: "#/requests", count: reqs.length, items: reqs,
        title: `Request indexing for ${plural(reqs.length, "page")} today`,
        why: "Today's best pages across all sites: Google has not crawled them, or they changed since it did. Optional, about a minute each." });
    }
    for (const s of live) {
      const o = s.opportunities;
      if (o && o.gain >= 5) {
        const n = num(o.close_to_top) + num(o.low_ctr) + num(o.long_tail);
        const top = array(o.top).find((x) => x.kind !== "split");
        const per = (kind, d) => effort(array(o.top).find((x) => x.kind === kind), d);
        add({ key: `opps:${s.site}`, kind: "opportunities", tier: 1, rank: 5, site: s.site, clicks: o.gain,
          minutes: num(o.close_to_top) * per("close_to_top", 30) + num(o.long_tail) * per("long_tail", 30) + num(o.low_ctr) * per("low_ctr", 10),
          cta: "See opportunities", href: siteHref("growth", s.site),
          title: `${plural(n, "page")} on ${s.site} close to the top or rarely clicked`,
          why: top ? `Biggest: “${top.query}” on ${ENGINE[top.src] || top.src}, position ${top.pos}, ${fmt(top.impr)} impressions in 4 weeks (about +${fmt(Math.round(num(top.gain)))} clicks)${moneyNote(top)}.`
            : "Pages already shown for these searches, where one specific change is most likely to pay." });
      }
      if (o && o.engine_gap) {
        const un = num(o.engine_gap_unindexed);
        add({ key: `gap:${s.site}`, kind: "engine_gap", tier: 1, rank: 5, site: s.site, cta: "See pages",
          minutes: o.engine_gap * effort(array(o.top).find((x) => x.kind === "engine_gap"), 15),
          href: siteHref("growth", s.site, "&kind=engine_gap"),
          title: `${plural(o.engine_gap, "page")} on ${s.site} rank${o.engine_gap === 1 ? "s" : ""} on Bing but not on Google`,
          why: `Bing shows ${o.engine_gap === 1 ? "it" : "them"} in its top 8 for a search` + (un ? `; Google has not indexed ${un === o.engine_gap ? (un === 1 ? "it" : "any of them") : `${un} of them`}` : "") +
            ". One engine already ranks these pages, so they can rank: get them indexed and linked from related pages." });
      }
    }

    // ---- technical (tier 2)
    for (const s of live) {
      const tried = (engine) => { const o = (s.onboarding || {})[engine]; return o && o.state !== "done" && o.note ? ` The engine tried: ${o.note}.` : ""; };
      if (!s.gsc_property) {
        add({ key: `setup:gsc:${s.site}`, kind: "setup", tier: 2, site: s.site, minutes: 10, cta: "Open Search Console", href: "https://search.google.com/search-console/welcome",
          title: `Add ${s.site} to Google Search Console`,
          why: "Without it the engine cannot see what Google thinks of these pages or submit the sitemap. It does this itself when the domain's DNS is on Cloudflare." + tried("google") });
      }
      if (!s.bing_site) {
        add({ key: `setup:bing:${s.site}`, kind: "setup", tier: 2, site: s.site, minutes: 5, cta: "Open Bing", href: "https://www.bing.com/webmasters",
          title: `Add ${s.site} to Bing Webmaster Tools`,
          why: "IndexNow already works without it, but Bing clicks and crawl data need it. The engine adds it itself when the domain's DNS is on Cloudflare." + tried("bing") });
      }
    }
    for (const f of array(c.state.fixes).filter((x) => x.status === "open")) {
      add({ key: `fix:${f.id}`, kind: "fix", tier: 2, site: f.site, title: f.title, why: String(f.detail || "").slice(0, 180), cta: "Open fix", href: "#/fixes", id: f.id });
    }
    const worst = blockers(c.summary, { disabled: c.disabled }).worst;
    for (const s of live) {
      const c2 = counts(s);
      const broken = sumOf(c2, BROKEN_SET);
      if (broken && !covered.has(`${s.site}|down`)) {
        add({ key: `broken:${s.site}`, kind: "broken", tier: 2, rank: worst && worst.site === s.site ? 4 : 5, site: s.site, minutes: 10, cta: "See pages",
          href: `#/site/${encodeURIComponent(s.site)}?bucket=BROKEN`, title: `${plural(broken, "page")} on ${s.site} are broken (4xx/5xx)`,
          why: "A page that errors for crawlers cannot be indexed. Fix it, redirect it, or take it out of the sitemap." });
      }
      if (s.conflicts) {
        add({ key: `conflicts:${s.site}`, kind: "conflicts", tier: 2, site: s.site, minutes: 10, cta: "See diagnosis", href: `#/site/${encodeURIComponent(s.site)}`,
          title: `${plural(s.conflicts, "URL")} in the ${s.site} sitemaps ${s.conflicts === 1 ? "is" : "are"} blocked`,
          why: "Each one is listed in a sitemap but noindexed, redirected, broken or canonical elsewhere. Mixed signals waste crawl budget." });
      }
      const fl = s.flags || {};
      if (fl.NOT_IN_SITEMAP) {
        add({ key: `nositemap:${s.site}`, kind: "sitemap", tier: 2, site: s.site, minutes: 10, cta: "See pages", href: `#/site/${encodeURIComponent(s.site)}?flag=NOT_IN_SITEMAP`,
          title: `${plural(fl.NOT_IN_SITEMAP, "indexable page")} missing from the ${s.site} sitemaps`,
          why: "Google finds pages much faster through the sitemap. Check the SEO plugin's sitemap settings for these." });
      }
      if (s.schema_errors) {
        add({ key: `schema:${s.site}`, kind: "schema", tier: 2, site: s.site, minutes: num(s.schema_errors) * 5, cta: "See pages", href: `#/site/${encodeURIComponent(s.site)}?flag=SCHEMA_ERROR`,
          title: `Fix broken structured data on ${plural(s.schema_errors, "page")} of ${s.site}`,
          why: "Their JSON-LD does not parse, so Google, Bing and AI answer engines ignore it." });
      }
      const FINDING = { index_bloat: () => `Bing holds ${(s.bing_health || {}).ratio}× more pages than ${s.site} has URLs`,
        robots_blocked: () => `Bing keeps requesting URLs that ${s.site}'s robots.txt blocks`, server_errors: () => `Bing meets server errors on ${s.site}`,
        missing_pages: () => `Bing hits missing pages on ${s.site}`, duplicate_urls: (f) => `${s.site} serves ${f.count} pages at two addresses` };
      for (const f of [...array((s.bing_health || {}).findings), ...array(s.revival_findings)]) {
        add({ key: `finding:${s.site}:${f.kind}`, kind: "finding", tier: 2, site: s.site, minutes: 15, cta: "See details", href: siteHref("revival", s.site),
          title: (FINDING[f.kind] || (() => `${s.site}: ${String(f.kind).replace(/_/g, " ")}`))(f), why: f.message || "" });
      }
    }

    // ---- content (tier 3)
    for (const s of live) {
      const tp = (s.recovery || {}).templates;
      if (tp && tp.pages >= Math.max(3, 0.1 * num(tp.scanned)) && !["collapsed", "severe_drop"].includes((s.recovery || {}).state)) {
        add({ key: `templates:${s.site}`, kind: "templates", tier: 3, site: s.site, minutes: tp.pages * 10, cta: "See pages", href: `#/site/${encodeURIComponent(s.site)}?flag=TEMPLATE_ARTIFACT`,
          title: `Remove automated-content leftovers from ${plural(tp.pages, "post")} on ${s.site}`,
          why: "Numbered template headings, pipeline leftovers or the same headings repeated across posts: what Google's scaled-content policy targets." });
      }
    }
    const CONTENT = {
      fix_trust: ["Source or remove unverified claims", "Phrasings that read as invented first-hand tests, ratings or statistics. Google weighs this across the whole site."],
      differentiate: ["Merge or differentiate near-duplicates", "Pages sharing most of their text with another page are what Google most often leaves crawled, not indexed."],
      expand: ["Add real substance to short pages", "The main content is short. Add real, checkable substance, not filler and never invented experience."],
      add_links: ["Add internal links by hand", "No natural anchor was found automatically. Link to these from related pages Google already indexes."],
    };
    const MIN_PER_PAGE = { add_links: 3, fix_trust: 10, differentiate: 30, expand: 45 };
    for (const s of live) {
      const pot = s.potential || {};
      const linked = new Set(array(c.state.links).filter((l) => l.site === s.site && ["proposed", "approved", "applied"].includes(l.status)).map((l) => l.target));
      for (const [action, [title, why]] of Object.entries(CONTENT)) {
        const p = pot[action];
        if (!p || !p.n) continue;
        const n = action === "add_links" ? Math.max(0, p.n - linked.size) : p.n;
        const gain = num(p.pages) * (n / p.n);
        if (!n || gain < 0.2) continue;
        const flag = { fix_trust: "TRUST_RISK", differentiate: "NEAR_DUPLICATE" }[action];
        add({ key: `content:${action}:${s.site}`, kind: "content", tier: 3, site: s.site, gain, minutes: n * effort(p, MIN_PER_PAGE[action]),
          title: `${title}: ${plural(n, "page")} on ${s.site}`, why, cta: flag ? "See pages" : "Top pages",
          href: flag ? `#/site/${encodeURIComponent(s.site)}?flag=${flag}` : siteHref("plan", s.site, `&action=${action}`) });
      }
    }

    const perMin = (x) => (x.gain === null ? 0 : x.gain / Math.max(1, x.minutes));
    const big = (x) => ((x.clicks || 0) >= 10 ? x.clicks : 0);
    return out.map((x, i) => [x, i]).sort(([a, ia], [b, ib]) => a.tier - b.tier || a.rank - b.rank
      || (a.tier === 1 ? (big(b) - big(a)) || (perMin(b) - perMin(a)) || ((b.clicks || 0) - (a.clicks || 0)) : 0)
      || (a.tier === 3 ? (b.gain || 0) - (a.gain || 0) : 0) || ia - ib).map(([x]) => x);
  }

  /* ---------------------------------------------------------------- what needs the owner */
  const CARD_KIND = { engine: "engine", paused: "engine", collapse: "site", down: "site", bots: "site", traffic: "site", alert: "alert" };

  /** The Today inbox: grouped cards [{key, kind, severity, title, why, count, cta: {label, action|href}, secondary, site,
      optional, look, ...}] in this order: PC and engine problems, site collapses and outages, high alerts by site and
      kind, undo that failed, prunes per site, cleanups that wait for the owner, the strict site, links waiting, today's
      Request-indexing list, warnings by site and kind, open fixes, setup actions, fixes that look resolved.
      Optional cards never count as "needs you": the request list, fixes that look resolved, setup that is optional or
      in progress, and (look: true, shown under "Worth a look") warnings about routine page changes (routineAlerts). */
  function needsYou(summary, state, activity, now) {
    now = nowOf(now);
    const c = context(summary, state, now);
    const list = priorities(summary, state, now);
    const cards = [];
    const card = (o) => cards.push({ count: null, secondary: null, optional: false, ...o,
      title: clip(o.title.length > 60 && o.short ? o.short : o.title) });
    const go = (p) => (p.action ? { label: p.cta, action: p.action } : { label: p.cta, href: p.href });

    // Several sites with the same site-wide problem make one card (each site is a row on Recovery or its own page).
    const grouped = { collapse: list.filter((x) => x.tier === 0 && x.kind === "collapse"), down: list.filter((x) => x.tier === 0 && x.kind === "down") };
    const SAME = {
      collapse: (ps) => ({ title: `Search has nearly stopped showing ${ps.length} sites`, cta: { label: "Open Recovery", href: "#/recovery" },
        secondary: { label: "Prune queue", href: "#/prune" },
        why: `${ps.map((p) => `${p.site} (${p.title.split(" ")[0]}${/sharply cut/.test(p.title) ? ", sharp cut" : ""})`).join(", ")}. ` +
          "Rule out a manual action first, then work each site's prune plan. Requesting indexing will not change a site-wide judgment." }),
      down: (ps) => ({ title: `${ps.length} sites do not answer crawlers reliably`, cta: { label: "See crawlers", href: "#/crawl" }, secondary: null,
        why: `${ps.map((p) => p.site).join(", ")}. Server errors make Google slow down crawling of the whole site. Fix the server first.` }),
    };
    const done = new Set();
    for (const p of list.filter((x) => x.tier === 0)) {
      const same = grouped[p.kind];
      if (same && same.length > 1) {
        if (done.has(p.kind)) continue;
        done.add(p.kind);
        const sites = [...new Set(same.map((x) => x.site))];
        if (sites.length > 1) {
          card({ key: `site:${p.kind}`, kind: "site", severity: "bad", count: sites.length, sites, ...SAME[p.kind](same) });
          continue;
        }
      }
      const kind = CARD_KIND[p.kind] || p.kind;
      card({ key: p.key, kind, severity: p.kind === "paused" ? "warn" : "bad", title: p.title, short: p.short, why: p.why, site: p.site, count: p.count || null,
        cta: go(p), secondary: p.kind === "alert" ? { label: "Review", href: p.site ? siteHref("alerts", p.site) : "#/alerts" }
          : p.kind === "collapse" && p.site ? { label: "Prune queue", href: siteHref("prune", p.site) } : null, ids: p.ids, alertKind: p.alertKind });
    }

    // Undo that did not go through: the change is still live.
    const undoFailed = { link: [], cleanup: [], prune: [] };
    for (const [kind, rows] of [["link", c.state.links], ["cleanup", c.state.cleanups], ["prune", c.state.prunes]]) {
      for (const r of array(rows)) if (r.status === "undo_failed") undoFailed[kind].push(r.id);
    }
    for (const s of array((activity || {}).sites)) {
      for (const it of array(s.items)) {
        if (it.status === "undo_failed" && undoFailed[it.kind] && !undoFailed[it.kind].includes(it.id)) undoFailed[it.kind].push(it.id);
      }
    }
    const nUndo = undoFailed.link.length + undoFailed.cleanup.length + undoFailed.prune.length;
    if (nUndo) {
      card({ key: "undo_failed", kind: "undo_failed", severity: "bad", count: nUndo, title: `Undo failed on ${plural(nUndo, "change")}: still live`,
        why: "Your PC could not remove these changes, so they are still on your sites. Retry, or undo them by hand in WordPress.",
        cta: { label: "Retry undo", action: "retry_undo" }, secondary: { label: "Review", href: "#/approvals" }, groups: undoFailed });
    }

    for (const p of list.filter((x) => x.tier === 1 && ["prune", "cleanup", "strict", "links"].includes(x.kind))) {
      card({ key: p.key, kind: p.kind, severity: "info", title: p.title, why: p.why, site: p.site, count: p.count, ids: p.ids,
        cta: p.kind === "prune" ? { label: "Approve all", action: "approve_prunes" } : { label: p.cta, href: p.href },
        secondary: p.kind === "prune" ? { label: "Review", href: p.href } : p.secondary || null, headings: p.headings });
    }
    const req = list.find((x) => x.kind === "requests");
    if (req) {
      card({ key: "requests", kind: "requests", severity: "info", optional: true, title: req.title, count: req.count,
        why: "Search Console has no API for this. Open each page there, click Request indexing, and it is marked done here.",
        cta: { label: "Open the list", href: "#/requests" }, items: req.items });
    }
    for (const p of list.filter((x) => x.tier === 2 && x.kind === "alert")) {
      card({ key: p.key, kind: "alert", severity: p.info ? "info" : "warn", optional: p.info, look: p.info, title: p.title, why: p.why, site: p.site,
        count: p.count, ids: p.ids, alertKind: p.alertKind,
        cta: { label: p.cta, href: p.href }, secondary: { label: "Review", href: p.site ? siteHref("alerts", p.site) : "#/alerts" } });
    }
    const passing = (f) => Boolean(f.verified_note) || num(f.check_passes) > 0;
    const fixes = array(c.state.fixes).filter((f) => f.status === "open");
    const openFixes = fixes.filter((f) => !passing(f));
    if (openFixes.length) {
      card({ key: "fixes", kind: "fixes", severity: "warn", count: openFixes.length,
        title: openFixes.length === 1 ? clip(openFixes[0].title) : `${plural(openFixes.length, "fix", "fixes")} on your sites wait for you`,
        why: openFixes.length === 1 ? String(openFixes[0].detail || "").slice(0, 160) : openFixes.slice(0, 3).map((f) => f.title).join(" · "),
        cta: { label: "Open fixes", href: "#/fixes" } });
    }
    // One card for the one-time setup, counted in actions: one token change that fixes 8 sites is one thing to do.
    const actions = setupActions(c);
    const todo = actions.filter((a) => a.needed), extra = actions.filter((a) => !a.needed);
    if (actions.length) {
      const side = extra.map((a) => `${a.optional ? "optional" : "in progress"}: ${a.title}`);
      card({ key: "setup", kind: "setup", severity: todo.length ? "warn" : "info", optional: !todo.length, actions,
        count: todo.length || extra.length,
        title: todo.length ? `Setup: ${plural(todo.length, "one-time action")}`
          : extra.length === 1 ? `${extra[0].optional ? "Optional setup" : "Setup in progress"}: ${extra[0].short}`
            : extra.every((a) => a.optional) ? `Optional setup: ${plural(extra.length, "action")}`
              : extra.every((a) => a.waiting) ? `Setup in progress: ${plural(extra.length, "action")}`
                : `Setup: ${fmt(extra.length)} optional or in progress`,
        why: [...todo.map((a) => a.title), ...side].join(" · "),
        cta: { label: "Open checklist", href: "#/connections" } });
    }
    for (const f of fixes.filter(passing)) {
      card({ key: `resolved:${f.id}`, kind: "resolved", severity: "info", optional: true, title: `Looks resolved: ${f.title}`, id: f.id, site: f.site,
        why: f.verified_note || `Its check passed ${plural(num(f.check_passes), "time")}. Confirm to close it.`,
        cta: { label: "Confirm", action: "confirm_fix" }, secondary: { label: "Review", href: "#/fixes" } });
    }
    return cards;
  }

  /* ---------------------------------------------------------------- one-time setup, by the action that fixes it */
  // Each setup gap the engine reports (summary.sites[].setup rows {kind, status, detail, fix, path?}, from
  // engine/publish.py setup_gaps) belongs to the action that fixes it, and one action can cover many sites: adding
  // Zone > Cache Purge to the one Index Engine Cloudflare token fixes every site's cache purge. fix is the text used
  // when the engine's rows carry none or differ from site to site (each WordPress login names its own folder).
  // An optional action changes nothing the engine needs and never counts as needing the owner.
  const SETUP = {
    gsc_access: { order: 0, label: "Search Console access", title: (w) => `Search Console access for ${w}`,
      fix: "Add the engine's service account as a user of each site's Search Console property (Settings > Users and permissions), or let onboarding verify the domain (it needs the DNS token)." },
    bing_access: { order: 1, label: "Bing access", title: (w) => `Bing Webmaster Tools access for ${w}`,
      fix: "Add and verify each site in Bing Webmaster Tools under the account the engine's key belongs to (onboarding does it when the DNS token covers the zone)." },
    wp_login: { order: 2, label: "WordPress login", title: (w) => `WordPress application password for ${w}`,
      fix: "In each site's wp-admin go to Users > Profile > Application Passwords, create one, and save it with the user name in that site's credentials.txt on the PC." },
    cache_purge: { order: 3, label: "Cache purge", one: true, title: (w) => `Add Cache Purge to the Cloudflare token (${w})`,
      fix: "Add Zone > Cache Purge to the Index Engine Cloudflare token, with every listed site's zone among its zone resources." },
    indexnow_key: { order: 5, label: "IndexNow key file", optional: true, title: (w) => `IndexNow key file on ${w}`,
      note: "Optional: Bing already gets every URL through its own API (within its daily allowance, the rest on the next days). A key file adds Yandex, Seznam and Naver.",
      fix: "Upload <key>.txt, holding only the key, to each site's root; or turn IndexNow on in Rank Math or the official IndexNow plugin." },
  };
  const SETUP_STATUS = { failed: "failed", error: "failed", login_failed: "failed", waiting: "in progress" };
  // Onboarding that has been 'waiting' this long is not going to finish by itself: a TXT record written to a Cloudflare
  // zone Google never reads (pending, or not the domain's live DNS) is retried every 6 hours for ever.
  const SETUP_STUCK_HOURS = 48;
  const trimmed = (v) => (typeof v === "string" ? v.trim() : "");

  /** The open setup, one entry per action: [{key, kind, label, title, short, fix, note, detail, count, sites: [{site,
      status, detail, path}], optional, waiting, stuck, needed}], what needs the owner first. From the engine's own
      checklist (summary.sites[].setup) where it is published, else from the sites missing a Search Console property or a
      Bing site. A row may name its action (action) and whether it is optional (optional); an unknown kind is its own
      action. An action whose every site is 'waiting' is in progress (onboarding does it) and, like an optional one, not
      needed, until a site has waited SETUP_STUCK_HOURS (the row's since, sent by the engine since 1 Dec 2026): it is
      then 'waiting N days' and needed. */
  function setupActions(c) {
    const groups = new Map();
    const push = (site, r) => {
      const kind = trimmed(r.kind) || "other";
      const key = trimmed(r.action) || kind;
      if (!groups.has(key)) groups.set(key, { key, kind, rows: [] });
      const since = r.status === "waiting" ? toMs(r.since) : NaN;
      const hours = Number.isFinite(since) ? (c.now - since) / 3600000 : 0;
      const stuck = hours >= SETUP_STUCK_HOURS;
      groups.get(key).rows.push({ site, status: stuck ? `waiting ${plural(Math.floor(hours / 24), "day")}` : SETUP_STATUS[r.status] || "missing",
        stuck, detail: trimmed(r.detail), fix: trimmed(r.fix), path: trimmed(r.path), optional: typeof r.optional === "boolean" ? r.optional : null });
    };
    for (const s of c.live) {
      if (Array.isArray(s.setup)) {
        for (const r of s.setup) if (r && typeof r === "object" && r.status !== "ok" && r.status !== "done") push(s.site, r);
        continue;
      }
      if (!s.gsc_property) push(s.site, { kind: "gsc_access", status: "missing", detail: "Not in the last report's Search Console properties" });
      if (!s.bing_site) push(s.site, { kind: "bing_access", status: "missing", detail: "Not in the last report's Bing sites" });
    }
    return [...groups.values()].map(({ key, kind, rows }) => {
      const def = SETUP[kind] || {};
      const label = def.label || `${kind.charAt(0).toUpperCase()}${kind.slice(1).replace(/_/g, " ")}`;
      const n = new Set(rows.map((r) => r.site)).size;
      const where = n === 1 ? rows[0].site : plural(n, "site");
      const same = (k) => (rows.every((r) => r[k] && r[k] === rows[0][k]) ? rows[0][k] : "");
      const optional = rows.every((r) => (r.optional === null ? def.optional === true : r.optional));
      const waiting = !optional && rows.every((r) => r.status === "in progress");
      const stuck = !optional && rows.some((r) => r.stuck);
      return { key, kind, label, count: n, sites: rows.map(({ site, status, detail, path }) => ({ site, status, detail, path })),
        title: (def.title || ((w) => `${label} for ${w}`))(where), short: `${label} on ${where}`,
        fix: same("fix") || def.fix || (rows.find((r) => r.fix) || {}).fix || "Check connections now, on Connections, gives the exact fix.",
        detail: same("detail"), optional, waiting, stuck, needed: !optional && !waiting, order: def.order ?? 4,
        note: optional ? def.note || "Optional: the engine works without it." : waiting ? "The engine started this itself and finishes it on a later run."
          : stuck ? `The engine started this itself, but it has not finished in ${SETUP_STUCK_HOURS / 24} days: the reason is with each site.`
            : def.one && n > 1 ? `One change covers all ${n} sites.` : "" };
    }).sort((a, b) => Number(b.needed) - Number(a.needed) || a.order - b.order || b.count - a.count || a.key.localeCompare(b.key))
      .map(({ order, ...a }) => a);
  }

  /* ---------------------------------------------------------------- sites, worst first */
  const shortTitle = (title, site) => String(title || "").replace(` on ${site}`, "").replace(` in the ${site} sitemaps`, " in its sitemaps")
    .replace(` from the ${site} sitemaps`, " from its sitemaps").replace(` of ${site}`, "").replace(`${site} `, "");

  /** [{site, state: 'bad'|'warn'|'ok'|'new'|'paused', chip, next: {label, href}, spark, clicks}] sorted worst first:
      collapsed, sharply cut, broken or not answering, then dropping, then waiting approvals, then healthy, new, paused. */
  function siteHealth(summary, state, now, opts = {}) {
    now = nowOf(now);
    const c = context(summary, state, now);
    const todo = opts.priorities || priorities(summary, state, now);
    const waiting = new Map();
    for (const p of todo) if (p.site && p.tier <= 1 && ["prune", "cleanup", "strict", "links"].includes(p.kind)) waiting.set(p.site, (waiting.get(p.site) || 0) + num(p.count));
    const rows = c.sites.map((s) => {
      const cn = counts(s);
      const known = sumOf(cn, KNOWN);
      const share = known >= 10 ? num(cn.INDEXED) / known : null;
      const broken = sumOf(cn, BROKEN_SET) / Math.max(1, num(s.urls));
      const down = (num(cn.SERVER_ERROR) + num(cn.FETCH_FAILED)) / Math.max(1, num(s.urls));
      const r = s.recovery || {};
      const t = s.traffic || {};
      const drops = ["google", "bing"].map((k) => ({ k, t: t[k] })).filter((x) => x.t && x.t.clicks && x.t.clicks.verdict === "declining")
        .sort((a, b) => Number(a.t.clicks.pct) - Number(b.t.clicks.pct));
      const clicks = ["google", "bing"].reduce((n, k) => n + num((t[k] || {}).clicks_now), 0);
      const first = todo.find((p) => p.site === s.site);
      let row;
      if (c.disabled.has(s.site)) row = { state: "paused", order: 9, chip: "Paused" };
      else if (r.state === "collapsed") row = { state: "bad", order: 0, chip: `Collapsed on ${ENGINE[r.engine] || "search"}` };
      else if (r.state === "severe_drop") row = { state: "bad", order: 1, chip: `Sharp drop on ${ENGINE[r.engine] || "search"}` };
      else if (down >= 0.05) row = { state: "bad", order: 2, chip: "Not answering" };
      else if (broken > 0.05) row = { state: "bad", order: 2, chip: `${Math.round(broken * 100)}% of pages broken` };
      else if (drops.length) row = { state: "warn", order: 3, chip: `Dropping ${Math.round(Number(drops[0].t.clicks.pct))}% clicks` };
      else if (r.state === "declining") row = { state: "warn", order: 3, chip: `Declining on ${ENGINE[r.engine] || "search"}` };
      else if (share === null) row = { state: "new", order: 6, chip: "New · too little data" };
      else row = { state: "ok", order: 5, chip: share >= 0.5 ? `Healthy · ${Math.round(share * 100)}% indexed` : `${Math.round(share * 100)}% indexed so far` };
      if (row.state === "ok" && waiting.get(s.site)) Object.assign(row, { state: "warn", order: 4 });
      const next = c.disabled.has(s.site) ? { label: "Paused in Settings", href: "#/settings" }
        : first ? { label: ["collapse", "down", "bots"].includes(first.kind) ? first.cta : shortTitle(first.title, s.site), href: first.href }
        : { label: "Nothing pending", href: `#/site/${encodeURIComponent(s.site)}` };
      return { site: s.site, ...row, share, clicks, next, waiting: waiting.get(s.site) || 0, spark: sparkOf(s, opts.tables && opts.tables[s.site]) };
    });
    return rows.sort((a, b) => a.order - b.order || b.clicks - a.clicks || a.site.localeCompare(b.site)).map(({ order, ...x }) => x);
  }

  /** Clicks for a 28-day sparkline: a published daily series when there is one (summary or a loaded site table),
      else the previous and the latest 28-day totals. Google and Bing together. */
  function sparkOf(s, table) {
    const t = s.traffic || {};
    if (Array.isArray(t.spark) && t.spark.length > 1) return t.spark.map(num);
    const series = table && Array.isArray(table.traffic_series) ? table.traffic_series.slice(-28) : null;
    if (series && series.length > 1) return series.map((d) => num(d[1]) + num(d[3]));
    const prev = ["google", "bing"].reduce((n, k) => n + num((t[k] || {}).clicks_prev), 0);
    const cur = ["google", "bing"].reduce((n, k) => n + num((t[k] || {}).clicks_now), 0);
    return prev || cur ? [prev, cur] : [];
  }

  /* ---------------------------------------------------------------- the verdict and the chrome */
  /** {level: 'bad'|'warn'|'busy'|'ok', text, short, detail}. Red: the PC silent for 30 minutes, a daily run that failed
      or stopped today, or an unresolved high alert. Amber: something needs the owner. Busy: a run is in progress. */
  function verdict(summary, state, now, cards) {
    now = nowOf(now);
    cards = cards || needsYou(summary, state, null, now);
    const es = engineStatus(state, now);
    const daily = dailyRunStatus((state || {}).runs, (state || {}).settings, now);
    const need = cards.filter((x) => !x.optional).length;
    const high = openAlerts(state).filter((a) => a.severity === "high").length;
    const needText = need === 1 ? "1 thing needs you" : `${fmt(need)} things need you`;
    if (es.level === "bad") return { level: "bad", text: es.text, short: es.short, detail: es.detail };
    if (daily.today && (daily.status === "failed" || daily.status === "stopped")) {
      return { level: "bad", text: daily.status === "failed" ? "Today's daily run failed." : "Today's daily run stopped before finishing.",
        short: "Daily run failed", detail: daily.detail || "" };
    }
    if (high) {
      return { level: "bad", text: need ? `${needText}.` : "An urgent alert is open.", short: need ? `${fmt(need)} need you` : "Urgent alert",
        detail: `${plural(high, "alert")} the engine rated urgent ${high === 1 ? "is" : "are"} open.` };
    }
    if (es.level === "busy") return { level: "busy", text: es.text, short: es.short, detail: need ? `${needText} below.` : es.detail };
    if (need) return { level: "warn", text: `${needText}.`, short: `${fmt(need)} need you`, detail: "" };
    if (es.level === "warn") return { level: "warn", text: es.text, short: es.short, detail: es.detail };
    return { level: "ok", text: "All good. Nothing needs you.", short: `All good · ${es.short}`, detail: "" };
  }

  /** How the open alerts weigh: 'bad' with an urgent one, 'warn' with a warning that is not routine, 'none' when every
      open alert is a routine page change (Today folds those under "Worth a look"), 'ok' with none open. */
  function alertsTone(state) {
    const open = openAlerts(state);
    if (!open.length) return "ok";
    if (open.some((a) => a.severity === "high")) return "bad";
    const routine = routineAlerts(open);
    return open.every((a) => routine.has(a)) ? "none" : "warn";
  }

  /** Badge numbers: today = cards that need the owner; approvals = rows waiting in the approval queues; alerts = every
      open alert, and alertsTone how they weigh (the Alerts badge is soft when they are all routine). */
  function badges(summary, state, now, cards) {
    now = nowOf(now);
    cards = cards || needsYou(summary, state, null, now);
    const c = context(summary, state, now);
    const prunes = array(c.state.prunes).filter((p) => p.status === "proposed" && c.liveSet.has(p.site)).length;
    const cleanups = array(c.state.cleanups).filter((x) => x.status === "proposed" && c.liveSet.has(x.site) && (c.strict(x.site) || !c.cleanAuto(x.site) || ownerOnly(x))).length;
    const links = array(c.state.links).filter((l) => l.status === "proposed" && c.liveSet.has(l.site) && (c.strict(l.site) || !c.linkAuto(l.site))).length;
    const undo = ["links", "cleanups", "prunes"].reduce((n, k) => n + array(c.state[k]).filter((x) => x.status === "undo_failed").length, 0);
    return { today: cards.filter((x) => !x.optional).length, approvals: prunes + cleanups + links + undo, alerts: openAlerts(state).length,
      alertsTone: alertsTone(state) };
  }

  /* ---------------------------------------------------------------- portfolio summary (Analytics and older views) */
  function derive(summary, state, opts = {}) {
    summary = summary || {};
    state = state || {};
    const now = Number.isFinite(opts.now) ? opts.now : Date.now();
    const focus = typeof opts.focus === "string" ? opts.focus : "";
    const disabled = new Set(array(setting(state, "sites_disabled", [])));
    const sites = array(summary.sites).filter((s) => s && s.site && (!focus || s.site === focus)).map((s) => {
      const c = counts(s);
      const known = sumOf(c, KNOWN);
      return {
        site: s.site, enabled: !disabled.has(s.site), urls: num(s.urls),
        indexed: num(c.INDEXED), crawled: num(c.CRAWLED_NOT_INDEXED), discovered: num(c.DISCOVERED_NOT_INDEXED), unknown: num(c.UNKNOWN_TO_GOOGLE),
        stale: num(c.GOOGLE_STALE) + num(c.GOOGLE_PICKED_OTHER), broken: sumOf(c, BROKEN_SET), excluded: sumOf(c, EXCLUDED_SET),
        blockers: sumOf(c, BLOCKERS), known, share: known >= 10 ? num(c.INDEXED) / known : null,
        gsc: Boolean(s.gsc_property), bing: Boolean(s.bing_site), conflicts: num(s.conflicts), flags: s.flags || {},
        traffic: s.traffic || null, recovery: s.recovery || null,
      };
    });
    const enabled = sites.filter((s) => s.enabled);
    const sum = (key) => enabled.reduce((n, s) => n + num(s[key]), 0);
    const es = engineStatus(state, now);
    const data = dataFreshness(summary, now);
    const engine = setting(state, "engine_last_seen", null);
    const connected = es.level !== "bad";
    const fresh = data.fresh;
    const paused = setting(state, "submit_paused", false) === true;
    const c = context(summary, state, now);
    const requests = openRequests(c).filter((r) => !focus || r.site === focus);
    const links = array(state.links).filter((l) => (!focus || l.site === focus) && !disabled.has(l.site));
    const actions = array(summary.actions).filter((a) => (!focus || a.site === focus) && !disabled.has(a.site));
    const alerts = openAlerts(state).filter((a) => (!focus || a.site === focus || !a.site) && (!a.site || !disabled.has(a.site)));
    const highAlerts = alerts.filter((a) => a.severity === "high");
    const runs = array(state.runs);
    const lastSuccess = runs.find((r) => r.status === "ok") || null;
    const daily = dailyRunStatus(runs, state.settings, now);
    const queued = array(state.commands).find((x) => x.status === "pending" || x.status === "running") || null;
    const missingGsc = enabled.filter((s) => !s.gsc);
    const broken = sum("broken");
    const brokenSite = [...enabled].filter((s) => s.broken > 0).sort((a, b) => b.broken - a.broken)[0] || null;
    const conflicts = sum("conflicts");
    const toImprove = sum("crawled") + sum("discovered") + sum("unknown") + sum("stale");
    const proposed = links.filter((l) => l.status === "proposed").length;
    const drops = [];
    for (const s of enabled) {
      for (const src of ["bing", "google"]) {
        const t = s.traffic && s.traffic[src];
        if (t && t.clicks && t.clicks.verdict === "declining") {
          drops.push({ site: s.site, src, pct: t.clicks.pct, prev: num(t.clicks_prev), now: num(t.clicks_now), confidence: t.clicks.confidence });
        }
      }
    }
    drops.sort((a, b) => (b.prev - b.now) - (a.prev - a.now));
    const hasTraffic = enabled.some((s) => s.traffic && (s.traffic.bing || s.traffic.google));
    const worst = drops[0];
    const collapsed = enabled.filter((s) => s.recovery && (s.recovery.state === "collapsed" || s.recovery.state === "severe_drop"))
      .sort((a, b) => (a.recovery.state === "collapsed" ? 0 : 1) - (b.recovery.state === "collapsed" ? 0 : 1));
    const fall = collapsed[0];
    const runBad = daily.status === "failed" || daily.status === "stopped";
    const steps = [
      { number: 1, title: "Check connections & freshness", metric: connected && fresh ? "Engine reporting" : "Check data health",
        status: !connected || !fresh || missingGsc.length || runBad ? "attention" : "clear",
        detail: !connected ? es.text : !fresh ? `${data.text}. The latest full results are older than 36 hours or unavailable.`
          : runBad ? `The last daily run ${daily.status === "failed" ? "failed" : "stopped before finishing"}.`
          : missingGsc.length ? `${missingGsc.length} enabled site(s) lack a verified Search Console property in the last report.`
          : "Recent engine heartbeat and results available.",
        href: "#/runs", cta: "Review run health" },
      { number: 2, title: "Fix broken pages", metric: `${fmt(broken)} broken (4xx/5xx) · ${fmt(sum("excluded"))} kept out on purpose`,
        status: broken || conflicts ? "attention" : "clear",
        detail: "Broken pages answer 4xx or 5xx, or fail to load. Noindexed, redirected and canonicalised pages are kept out on purpose and are not counted as problems.",
        href: brokenSite ? `#/site/${encodeURIComponent(brokenSite.site)}?bucket=BROKEN` : "#/fixes", cta: broken ? "See broken pages" : "Review fixes" },
      { number: 3, title: "Recover lost search traffic",
        metric: fall ? `${collapsed.length} site${collapsed.length > 1 ? "s" : ""} shown far less than usual`
          : !hasTraffic ? "No traffic history yet" : drops.length ? `${drops.length} clear traffic drop${drops.length > 1 ? "s" : ""}` : "No clear traffic drop",
        status: fall || drops.length ? "attention" : hasTraffic ? "clear" : "ready",
        detail: fall ? `${fall.site}: ${ENGINE[fall.recovery.engine] || "Search"} ${fall.recovery.state === "collapsed" ? "has almost stopped showing it" : "has sharply cut it"}. Rule out a manual action first, then work the prune plan.`
          : worst ? `${worst.site}: ${ENGINE[worst.src]} clicks fell ${Math.abs(Math.round(worst.pct))}% (${fmt(worst.prev)} to ${fmt(worst.now)}) in the latest 28 days. Open Revival to see which pages lost clicks.`
          : hasTraffic ? "Compared with the previous 28 days, no site shows a drop that is both large and statistically clear. Small numbers are never called."
          : "The next engine run records daily clicks from Bing and Google.",
        href: fall ? siteHref("recovery", fall.site) : worst ? siteHref("revival", worst.site) : "#/revival",
        cta: fall ? "Open Recovery" : worst ? "See what lost traffic" : "Open Revival" },
      { number: 4, title: "Strengthen valuable pages", metric: `${fmt(toImprove)} not indexed yet`,
        status: toImprove || requests.length || proposed || actions.length ? "ready" : "clear",
        detail: proposed ? `${proposed} contextual link proposal(s) ready for review.` : "Use ranked page recommendations, internal links and relevant content repairs.",
        href: proposed ? "#/links" : "#/plan", cta: proposed ? "Review links" : "Open prioritized plan" },
      { number: 5, title: "Verify observed outcomes", metric: lastSuccess ? "Last successful run recorded" : "No completed run recorded",
        status: lastSuccess && fresh ? "ready" : "attention",
        detail: "See what the engine's links measurably did, against similar pages that got none. Submission is not proof of indexing.",
        href: "#/results", cta: "See measured results" },
    ];
    return {
      sites, enabled, activeSites: enabled.length, totalSites: sites.length, paused, connected, fresh,
      lastSeen: engine && engine.at, heartbeatAgeMinutes: es.age, dataAgeMinutes: data.ageHours === null ? null : data.ageHours * 60,
      lastRun: runs[0] || null, lastSuccess, queued, missingGsc, broken, brokenSite: brokenSite && brokenSite.site,
      excluded: sum("excluded"), problems: broken, conflicts, toImprove, requests: requests.length, proposed, actions: actions.length,
      highAlerts: highAlerts.length, alerts: alerts.length, indexed: sum("indexed"), known: sum("known"), urls: sum("urls"),
      impact: summary.impact || {}, steps, drops, hasTraffic, collapsed: collapsed.map((s) => s.site),
    };
  }

  const publicApi = Object.freeze({
    BROKEN_SET, EXCLUDED_SET, KNOWN, NOT_INDEXED, STRICT_SITES, TIER,
    derive, engineStatus, dailyRunStatus, dataFreshness, openAlerts, groupAlerts, portfolioTotals, blockers,
    priorities, needsYou, siteHealth, verdict, badges, pruneEvidence, ownerOnly, isInfoAlert, routineAlerts, alertsTone,
    openRequests: (summary, state, now) => openRequests(context(summary, state, now)),
    setupActions: (summary, state, now) => setupActions(context(summary, state, now)),
    fmt, plural, dur, clock: (iso, state, now) => clock(iso, tzOffset(state, nowOf(now))),
  });
  root.IndexGuide = publicApi;
  if (typeof module !== "undefined" && module.exports) module.exports = publicApi;
})(typeof globalThis === "object" ? globalThis : this);
