/* One card type for every recommendation the dashboard shows: the guide's to-do list (IndexGuide.priorities), the
   approval queues grouped per site and state, the engine's decisions (summary.decisions) and what was applied,
   verified or undone (summary.verification). Each card carries its impact (with a unit and a confidence, or an
   explicit "not estimated"), its effort, its risk, how fresh its evidence is, where it stands, what guards it and the
   controls it offers.
   Pure functions on the uploaded summary and the /api/state payload, in the style of guide.js: no DOM, no network, no
   clock of their own (every function takes `now`). The Actions page and Today draw from it (actions.js), and
   tests/actions-model.test.cjs checks it. Honesty rules: 'submitted' is never 'indexed'; a later inspection never
   claims the change caused it; 'high' confidence needs a randomized holdout with 30+ pages per arm; money shows only
   from the owner's own revenue data. */
(function (root) {
  "use strict";
  const DAY = 86400000;
  const BULK_LIMIT = 50;              // more prunes than this at once are approved one site at a time (TodayModel.BULK_LIMIT)
  const VERIFY_DAYS = 14;             // a change Google has not re-crawled after this long is overdue (REQUEUE_DAYS)
  const array = (v) => (Array.isArray(v) ? v : []);
  const num = (n) => (Number.isFinite(Number(n)) ? Math.max(0, Number(n)) : 0);
  const isNum = (n) => n !== null && n !== undefined && n !== "" && typeof n !== "boolean" && Number.isFinite(Number(n));
  const toMs = (iso) => (typeof iso === "string" && iso ? Date.parse(iso) : NaN);
  const fmt = (n) => Number(n || 0).toLocaleString("en-US");
  const plural = (n, one, many) => `${fmt(n)} ${Number(n) === 1 ? one : many || `${one}s`}`;
  const guide = () => root.IndexGuide;
  const setting = (state, name, fallback) => {
    const entry = ((state || {}).settings || {})[name];
    return entry && Object.prototype.hasOwnProperty.call(entry, "value") ? entry.value : fallback;
  };
  const later = (a, b) => Number.isFinite(toMs(a)) && (!Number.isFinite(toMs(b)) || toMs(a) > toMs(b));
  const bare = (host) => String(host || "").toLowerCase().replace(/\.$/, "").replace(/^www\./, "");
  const httpsOn = (url, site) => {
    try { const u = new URL(url); return u.protocol === "https:" && bare(u.hostname) === bare(site); } catch { return false; }
  };
  /** A URL as /api/url stores it (new URL(u).toString()), so a decision's URL and an ignored page compare alike. */
  const normUrl = (u) => { try { return new URL(String(u)).href; } catch { return String(u || ""); } };

  /* ---------------------------------------------------------------- freshness */
  // Days: [fresh up to, aging up to]; older is stale. Inspections and audits are re-run every two weeks (REQUEUE_DAYS),
  // search data daily, crawl logs every day, AI access weekly; the model and the summary every day (STALE_DATA_H 36 h).
  const FRESH = { gsc_inspection: [7, 14], audit: [7, 14], gsc_search: [3, 7], bing: [3, 7], crawl_logs: [2, 7], ai_access: [7, 30],
    model: [1.5, 1.5], summary: [1.5, 1.5] };
  const FRESH_OTHER = [7, 30];        // sitemap, holdout, owner_revenue, serp_observed, llms_txt: no rule of their own
  const SOURCE_LABEL = { gsc_inspection: "Google checked", gsc_search: "Google search data", bing: "Bing data", audit: "Audited",
    crawl_logs: "Crawl logs", ai_access: "Access checked", model: "Model trained", holdout: "Holdout measured", sitemap: "Sitemap read",
    owner_revenue: "Revenue data", serp_observed: "Search results seen", llms_txt: "llms.txt read", summary: "Results uploaded" };
  const SOURCE_NAME = { gsc_inspection: "Google inspection", gsc_search: "Google Search Console", bing: "Bing Webmaster Tools", audit: "Page audit",
    crawl_logs: "Crawl logs", ai_access: "Crawler access check", model: "The engine's model", holdout: "Randomized holdout", sitemap: "Sitemap",
    owner_revenue: "Your revenue data", serp_observed: "Search results", llms_txt: "llms.txt", summary: "The engine's last upload" };
  const RANK = { fresh: 0, aging: 1, stale: 2 };

  /** {state: 'fresh'|'aging'|'stale'|'none', days}. */
  function freshness(at, source, now) {
    const t = toMs(at);
    if (!Number.isFinite(t)) return { state: "none", days: null };
    const days = Math.max(0, (now - t) / DAY);
    const [a, b] = FRESH[source] || FRESH_OTHER;
    return { state: days <= a ? "fresh" : days <= b ? "aging" : "stale", days };
  }
  /** The worst state among the evidence items (the oldest of equals): {state, days, source, at}. */
  function worstFreshness(evidence, now) {
    let worst = null;
    for (const e of array(evidence)) {
      const f = freshness(e.at, e.source, now);
      if (f.state === "none") continue;
      if (!worst || RANK[f.state] > RANK[worst.state] || (RANK[f.state] === RANK[worst.state] && f.days > worst.days)) {
        worst = { ...f, source: e.source, at: e.at };
      }
    }
    return worst || { state: "none", days: null, source: null, at: null };
  }
  const agoText = (days) => (days === null || days === undefined ? "" : days < 1 / 24 ? "just now" : days < 1 ? `${Math.round(days * 24)} h ago`
    : `${Math.round(days)} d ago`);
  function freshText(f) {
    if (!f || f.state === "none") return "No dated evidence";
    return `${SOURCE_LABEL[f.source] || "Checked"} ${agoText(f.days)}`;
  }

  /* ---------------------------------------------------------------- impact, money, effort, risk */
  const UNIT_ORDER = ["clicks_28d", "pages_indexed", "pages_deindexed", "impressions_28d", "ai_citations_28d"];
  const CONF = ["low", "medium", "high"];
  const impact = (value, unit, confidence, basis, low = null, high = null, label = null) =>
    ({ value: isNum(value) ? Number(value) : null, unit: isNum(value) ? unit : null, low: isNum(low) ? Number(low) : null,
      high: isNum(high) ? Number(high) : null, confidence: CONF.includes(confidence) ? confidence : "low", basis, label });
  const notEstimated = (why) => impact(null, null, "low", `Not estimated: ${why}`);
  /** 'high' only for an outcome a randomized holdout measured with 30+ pages per arm; none qualifies today. */
  const capConfidence = (c, ctx) => (c === "high" && !ctx.holdoutOk ? "medium" : CONF.includes(c) ? c : "low");

  function siteDrop(s, engine) {
    const t = s && s.traffic && s.traffic[engine];
    if (!t || !isNum(t.clicks_prev) || !isNum(t.clicks_now) || Number(t.clicks_prev) - Number(t.clicks_now) < 1) return null;
    return { lost: Number(t.clicks_prev) - Number(t.clicks_now), t };
  }
  const OPP_KINDS = new Set(["close_to_top", "low_ctr", "long_tail", "split_topic", "fan_out", "topic_gap", "engine_gap"]);

  /** The impact of one IndexGuide.priorities item. */
  function impactOf(p, ctx) {
    const s = ctx.site(p.site);
    switch (p.kind) {
      case "content":
        return impact(p.gain, "pages_indexed", ctx.modelConf,
          `the engine's model (${ctx.modelQuality} quality); a prediction, not a measured result`);
      case "requests": {
        const r0 = ((ctx.summary.impact || {}).requests) || {};
        if (num(r0.measured) < 20) return impact(p.gain, "pages_indexed", "low", "assumed 10% success rate; not measured yet");
        const rate = Math.max(0.03, num(r0.indexed) / num(r0.measured));
        return impact(p.gain, "pages_indexed", "medium", `measured ${Math.round(rate * 100)}% success rate (${fmt(r0.indexed)} of ${fmt(r0.measured)} requests)`);
      }
      case "opportunities": {
        const o = (s && s.opportunities) || {};
        const top = array(o.top).find((x) => x && x.kind !== "split") || null;
        const conf = top && num(top.impr) >= 200 ? "medium" : "low";
        const hit = top && ctx.ranked.find((x) => x.site === p.site && x.url === top.url && x.kind === top.kind);
        if (hit && isNum(hit.clicks_lo) && isNum(hit.clicks_hi)) {
          return impact(isNum(hit.gain) ? hit.gain : top.gain, "clicks_28d", conf,
            `the biggest one, “${top.query || "its top search"}”, if it reaches the top 3; success odds not measured`, hit.clicks_lo, hit.clicks_hi);
        }
        return impact(isNum(p.clicks) ? p.clicks : o.gain, "clicks_28d", conf, "all of them together, if each reaches the top 3; success odds not measured");
      }
      case "traffic": {
        const engine = String(p.key || "").split(":")[2];
        const d = siteDrop(s, engine);
        if (!d) return notEstimated("no fall in clicks against the 28 days before");
        return impact(d.lost, "clicks_28d", capConfidence((d.t.clicks || {}).confidence, ctx),
          `${fmt(d.t.clicks_prev)} to ${fmt(d.t.clicks_now)} clicks against the 28 days before; clicks at stake, not a forecast`, null, null, "at stake");
      }
      case "collapse": {
        const d = siteDrop(s, (s && s.recovery && s.recovery.engine) || "google");
        if (!d) return notEstimated("the fall is in how often search shows the site; clicks have not fallen yet");
        return impact(d.lost, "clicks_28d", capConfidence((d.t.clicks || {}).confidence, ctx),
          `${fmt(d.t.clicks_prev)} to ${fmt(d.t.clicks_now)} clicks against the 28 days before; clicks at stake, not a forecast`, null, null, "at stake");
      }
      case "engine_gap": return notEstimated("these pages rank on Bing; getting them indexed on Google comes first");
      case "templates": return notEstimated("the effect of removing leftovers is not measured");
      case "engine": case "paused": return notEstimated("the engine itself; nothing to gain until it runs");
      case "setup": return notEstimated("a one-time setup that lets the engine see or act");
      default: return notEstimated("the engine has no estimate for this kind of work");
    }
  }
  const cleanupImpact = (ctx) => {
    const next = ((ctx.summary.experiment || {}).cleanup || {}).next;
    return notEstimated(next ? `holdout result due ${next}` : "no holdout result yet");
  };
  const pruneImpact = (n) => impact(n, "pages_deindexed", "medium", "pages with 0 clicks in 90 days on both engines; no traffic effect expected");
  function linkImpact(rows, ctx) {
    const gains = rows.map((r) => r.gain).filter(isNum);
    if (!gains.length) return notEstimated("the links carry no model estimate");
    return impact(gains.reduce((a, b) => a + Number(b), 0), "pages_indexed", ctx.modelConf,
      `the engine's model (${ctx.modelQuality} quality); a prediction, not a measured result`);
  }

  function impactText(i) {
    if (!i || i.value === null) return "Impact not estimated";
    const v = i.value, conf = i.confidence;
    const round = (x) => (x < 1 ? Number(x).toFixed(1) : fmt(Math.round(x)));
    const range = i.low !== null && i.high !== null && i.high >= i.low ? `${fmt(Math.round(i.low))}-${fmt(Math.round(i.high))}` : null;
    switch (i.unit) {
      case "pages_indexed": return `≈ +${round(v)} ${v >= 0.95 && v < 1.5 ? "page" : "pages"} indexed · ${conf}`;
      case "clicks_28d":
        if (i.label === "at stake") return `${plural(Math.round(v), "click")}/4 wks at stake · ${conf}`;
        return range ? `+${range} clicks/4 wks · ${conf}` : `≈ +${round(v)} clicks/4 wks · ${conf}`;
      case "pages_deindexed": return `${plural(Math.round(v), "page")} out of Google · ${conf}`;
      case "impressions_28d": return `≈ +${round(v)} impressions/4 wks · ${conf}`;
      case "ai_citations_28d": return `≈ +${round(v)} AI citations/4 wks · ${conf}`;
      default: return "Impact not estimated";
    }
  }

  /** Money: only from the owner's own revenue data, and only while that site's value per click is known ('ok'). */
  const revenueOk = (ctx, site) => ((((ctx.summary.revenue || {}).sites || {})[site]) || {}).state === "ok";
  /** A ranked money item for this site and url (summary.ranked.money), as a card's money; null otherwise. */
  function rankedMoney(ctx, site, url, kind) {
    const hit = ctx.ranked.find((x) => x.currency && x.site === site && (!url || x.url === url) && (!kind || x.kind === kind) && isNum(x.money));
    return hit ? { value: Number(hit.money), low: isNum(hit.money_lo) ? Number(hit.money_lo) : null, high: isNum(hit.money_hi) ? Number(hit.money_hi) : null,
      currency: hit.currency, basis: "your own revenue per click; success odds not measured" } : null;
  }
  // value-ui.js's rule, so an amount reads the same everywhere: cents below 10 and whenever an end is under 0.50, and
  // an amount under one cent gets the digits it needs. Returns [min, max] fraction digits for all the values given.
  function moneyDigits(...vals) {
    const ns = vals.map(Number).filter(Number.isFinite).map(Math.abs);
    const top = Math.max(0, ...ns), least = Math.min(Infinity, ...ns.filter((n) => n > 0));
    const d = least < 0.005 ? Math.min(6, Math.ceil(-Math.log10(least)) + 1) : top < 10 || least < 0.5 ? 2 : 0;
    return [Math.min(d, 2), d];
  }
  function moneyText(m) {
    if (!m) return "Revenue unknown";
    const both = isNum(m.low) && isNum(m.high);
    // Both ends of a range share one format, so a known 0.30 is never "€0".
    const [lo, d] = both ? moneyDigits(m.low, m.high) : moneyDigits(m.value);
    let f;
    try { f = new Intl.NumberFormat("en-US", { style: "currency", currency: m.currency, minimumFractionDigits: lo, maximumFractionDigits: d }); }
    catch { f = { format: (x) => `${m.currency} ${d ? Number(x).toFixed(d) : fmt(Math.round(x))}` }; }
    const range = both ? `${f.format(m.low)}-${f.format(m.high)}` : f.format(m.value);
    return `About ${range} / 4 wks · ${m.basis}`;
  }

  /** Minutes from the guide item, or the engine's own effort_min when present. */
  const effortText = (m) => (m === null ? "Effort unknown" : m <= 0 ? "Nothing to do" : m < 60 ? `${Math.max(1, Math.round(m))} min` : `about ${Math.round(m / 60)} h`);
  function effortOf(p, who = "you") {
    const m = isNum(p && p.effort_min) ? Number(p.effort_min) : isNum(p && p.minutes) ? Number(p.minutes) : null;
    return { minutes: m, who, text: m === null ? "Effort unknown" : m <= 0 ? "Nothing to do" : `${effortText(m)} · ${who}` };
  }

  const RISK_LEVEL = { request: "none", requests: "none", engine: "none", paused: "none", setup: "none", link: "low", links: "low", strict: "low",
    cleanup: "low", prune: "medium", opportunities: "low", engine_gap: "low", content: "low", templates: "low", sitemap: "low", schema: "low" };
  /** {level: none|low|medium|high|unknown, reversible, text}. A request changes nothing; a link and a cleanup are low and
      undone with one tap (owner-only cleanups medium); a noindex is medium and a 301 high, both undoable; anything the
      engine cannot judge (fixes, findings, alerts) is unknown. */
  function riskOf(kind, opts = {}) {
    let level = RISK_LEVEL[kind] || "unknown";
    if (kind === "cleanup" && opts.ownerOnly) level = "medium";
    if (kind === "prune" && opts.redirect) level = "high";
    const reversible = ["link", "links", "strict", "cleanup", "prune"].includes(kind);
    const text = level === "none" ? "No risk" : level === "unknown" ? "Risk unknown"
      : `${level[0].toUpperCase()}${level.slice(1)} risk${reversible ? " · reversible" : ""}`;
    return { level, reversible, text };
  }

  /* ---------------------------------------------------------------- lifecycle and verification */
  /** Google's state (engine/actioncards.py _GOOGLE) that a later inspection shows once the change did its job: a link or
      a cleanup 'indexed'; a noindex prune 'noindex'; a redirect prune 'other', where Google's "Page with redirect" lands. */
  const wantOf = (kind, row) => (kind !== "prune" ? "indexed" : (row || {}).action === "redirect" ? "other" : "noindex");
  /** proposed | approved | applied | verified | reverted | failed | dismissed, from a queue row and its verification
      row. 'verified' needs a Google inspection after the change that found the state wantOf names. */
  function lifecycle(kind, row, ver) {
    switch ((row || {}).status) {
      case "approved": case "undo": return "approved";
      case "applied": return ver && ver.google === wantOf(kind, row) && later(ver.inspected_at, row.applied_at || ver.applied_at)
        ? "verified" : "applied";
      case "undone": return "reverted";
      case "rejected": return "dismissed";
      case "failed": case "undo_failed": return "failed";
      default: return "proposed";
    }
  }
  const GOOGLE_LABEL = { indexed: "Indexed in a later inspection; causation unproven", not_indexed: "Not indexed in a later inspection",
    out: "Out of Google in a later inspection; causation unproven", still_indexed: "Still in Google at a later inspection",
    awaiting: "Awaiting a later Google inspection", overdue: `Google has not re-crawled it in the ${VERIFY_DAYS} days since` };
  /** A prune that a later inspection finds neither indexed nor in the state it aims at (crawled, discovered, unknown, or
      no state at all): out of the index or not known, but not yet shown as the noindex or redirect. Never "still in Google". */
  const notShownLabel = (row, google) => `${google ? "Not indexed in a later inspection" : "Inspected again"}; Google has not shown the ${
    (row || {}).action === "redirect" ? "redirect" : "noindex"} yet`;
  /** {live: true|false|null, google: indexed|not_indexed (links, cleanups) | out|still_indexed|not_shown (prunes) |
      awaiting|overdue|null, at, label}. A request (or an IndexNow submission) is only ever 'submitted'. */
  function verificationOf(kind, row, ver, now) {
    row = row || {};
    const applied = row.applied_at || (ver && ver.applied_at) || null;
    const live = !ver || ver.live === null || ver.live === undefined ? null : ver.live === 1 || ver.live === true;
    const want = wantOf(kind, row);
    let google = null, at = null;
    if (ver && later(ver.inspected_at, applied)) {
      at = ver.inspected_at;
      if (kind !== "prune") google = ver.google === want ? want : `not_${want}`;
      else google = ver.google === want ? "out" : ver.google === "indexed" ? "still_indexed" : "not_shown";
    } else if (Number.isFinite(toMs(applied))) google = (now - toMs(applied)) / DAY < VERIFY_DAYS ? "awaiting" : "overdue";
    const parts = [];
    if (kind === "request") parts.push("Submitted");
    else if (live === true) parts.push(kind === "prune" ? "Rule served on the live page" : "Live on the page");
    else if (live === false) parts.push(kind === "prune" ? "Rule not seen on the live page" : "Not seen on the live page");
    if (google) parts.push(google === "not_shown" ? notShownLabel(row, ver.google) : GOOGLE_LABEL[google]);
    return { live, google, at, label: parts.join(" · ") || "Not checked yet" };
  }
  /** One line for a group of changes: "12 of 14 live · 3 indexed in a later inspection (causation unproven) · 9 awaiting". */
  function groupVerification(kind, rows, vers, now) {
    const v = rows.map((r, i) => verificationOf(kind, r, vers[i], now));
    const n = v.length, c = (f) => v.filter(f).length;
    const prune = kind === "prune";
    const parts = [];
    if (kind === "request") parts.push(`${plural(n, "page")} submitted`);
    else if (v.some((x) => x.live !== null)) parts.push(`${fmt(c((x) => x.live === true))} of ${fmt(n)} ${prune ? "served on the live page" : "live"}`);
    const ok = c((x) => x.google === (prune ? "out" : "indexed"));
    if (ok) parts.push(`${fmt(ok)} ${prune ? "out of Google" : "indexed"} in a later inspection (causation unproven)`);
    const not = c((x) => x.google === (prune ? "still_indexed" : "not_indexed"));
    if (not) parts.push(`${fmt(not)} ${prune ? "still in Google" : "not indexed"} at a later inspection`);
    const pending = prune ? c((x) => x.google === "not_shown") : 0;
    if (pending) parts.push(`${fmt(pending)} where Google has not shown the rule yet`);
    if (c((x) => x.google === "awaiting")) parts.push(`${fmt(c((x) => x.google === "awaiting"))} awaiting a later Google inspection`);
    if (c((x) => x.google === "overdue")) parts.push(`${fmt(c((x) => x.google === "overdue"))} not re-crawled by Google in ${VERIFY_DAYS} days`);
    const ats = v.map((x) => x.at).filter(Boolean).sort();
    return { n, live: c((x) => x.live === true), notLive: c((x) => x.live === false), google: ok, at: ats[ats.length - 1] || null,
      label: parts.join(" · ") || "Not checked yet", rows: v };
  }

  /* ---------------------------------------------------------------- guard rails */
  /** approvalOnly: prunes and strict sites always wait for a click; ownerOnly: the strict-site rule of app.js isStrict;
      paused: the site is paused in Settings now; inBulk: may be part of an 'Approve all'. */
  function gate(card, ctx) {
    const site = card.site || "";
    const ownerOnly = Boolean(ctx.strict(site)) || card.ownerOnlyFlag === true;
    const paused = Boolean(site) && ctx.disabled.has(site);
    const approvalOnly = card.kind === "prune" || ownerOnly;
    const reason = paused ? `${site} is paused in Settings: resume it to approve`
      : ownerOnly ? `${site}'s own rules ask for your click on each change` : null;
    return { approvalOnly, ownerOnly, paused, inBulk: !ownerOnly && !paused, auto: Boolean(card.auto), reason };
  }

  // The owner transitions per row status, as app.js rowButtons and the queue endpoints allow them.
  function rowButtons(kind, status) {
    const keep = kind === "prune" ? "Keep the page" : "Reject";
    return ({ proposed: [["approve", "Approve", "primary"], ["reject", keep, ""]], approved: [["cancel", "Cancel", ""]],
      failed: [["approve", "Retry", "primary"], ["reject", keep, ""]], applied: [["undo", "Undo", ""]], undo_failed: [["undo", "Retry undo", "primary"]],
      rejected: [["reopen", "Reopen", ""]], undone: [["reopen", "Reopen", ""]] })[status] || [];
  }
  const BULK_LABEL = { approve: (n) => `Approve all ${fmt(n)}`, Retry: (n) => `Retry all ${fmt(n)}`, reject: (n, kind) => `${kind === "prune" ? "Keep" : "Reject"} all ${fmt(n)}`,
    cancel: (n) => `Cancel all ${fmt(n)}`, undo: (n) => `Undo all ${fmt(n)}`, "Retry undo": (n) => `Retry undo (${fmt(n)})`, reopen: (n) => `Reopen all ${fmt(n)}` };
  // The key format POST /api/action accepts (functions/api/action.js).
  const KEY_RE = /^[a-z_]{2,24}(:[A-Za-z0-9._~:/?#=&%-]{1,300})?$/;
  const DISMISSABLE = new Set(["opportunities", "engine_gap", "content", "templates", "finding", "conflicts", "sitemap", "schema", "broken", "ai", "traffic", "setup"]);

  /** What a card offers: [{id, label, cls, action, ids, disabled, reason, href, via, days}]. Queue cards get the row
      buttons of their state (in bulk only when inBulk; a strict site's rows one at a time), more than 50 prunes the
      site-by-site sheet, a paused site's approval is disabled with its reason. Every card gets Evidence; cards outside
      the queues can be dismissed or snoozed, except urgent ones. */
  function controls(card) {
    const out = [];
    const g = card.gate || {};
    if (card.queue) {
      const { kind, ids, status } = card.queue;
      const n = ids.length;
      if ((status === "proposed" || status === "failed") && g.ownerOnly) {
        out.push({ id: "review", label: n === 1 ? "Review and approve" : `Review each of ${fmt(n)}`, cls: "primary" });
      } else {
        for (const [action, label, cls] of rowButtons(kind, status)) {
          if (g.auto && action === "approve") continue;
          const c = { id: action, via: "queue", action, ids, cls, label: n > 1 ? (BULK_LABEL[label] || BULK_LABEL[action])(n, kind) : label };
          if (action === "approve" && g.paused) Object.assign(c, { disabled: true, reason: g.reason });
          else if (action === "approve" && kind === "prune" && n > BULK_LIMIT) Object.assign(c, { id: "sheet", via: "sheet", label: `Approve all ${fmt(n)}…` });
          out.push(c);
        }
      }
    } else if (card.cta && card.cta.label) {
      out.push({ id: "cta", label: card.cta.label, href: card.cta.href || null, action: card.cta.action || null, cls: "primary" });
    }
    if (card.href && !(card.cta && card.cta.href === card.href)) out.push({ id: "open", label: card.queue ? "Open the queue" : "Open", href: card.href });
    out.push({ id: "evidence", label: "Evidence" });
    // Dismiss and snooze act on the card's own key only (/api/action): never on the page (its submissions) or a queue.
    // A card hidden because its page was ignored in Pages says so: bringing it back un-ignores that page.
    if (card.hidden) out.push({ id: "restore", label: card.hidden.via === "url" ? "Stop ignoring the page" : "Restore", via: card.hidden.via });
    else if (card.dismiss) {
      out.push({ id: "snooze", label: "Snooze 7 days", via: "action", days: 7 });
      out.push({ id: "dismiss", label: "Dismiss", via: "action" });
    }
    return out;
  }

  /* ---------------------------------------------------------------- decisions (summary.decisions), checked again */
  const D_KINDS = ["indexation", "links", "content", "technical", "aeo", "keyword", "revenue", "recovery", "setup"];
  const D_SOURCES = ["gsc_inspection", "gsc_search", "bing", "audit", "crawl_logs", "ai_access", "model", "holdout", "sitemap", "owner_revenue",
    "serp_observed", "llms_txt"];
  const D_RISK = ["none", "low", "medium", "high"];
  const D_EXEC = ["manual", "queue:link", "queue:cleanup", "queue:prune", "request"];
  const text = (v, max, required = true) => (v === null || v === undefined ? (required ? false : null)
    : typeof v !== "string" || v.length > max || (required && !v.trim()) ? false : v);
  const hrefOk = (v) => (v === null || v === undefined ? null : typeof v === "string" && v.length <= 500 && (v.startsWith("#/") || v.startsWith("https://")) ? v : false);
  const isoOk = (v) => (v === null || v === undefined ? null : typeof v === "string" && v.length <= 40 && Number.isFinite(Date.parse(v)) ? v : false);
  /** One decision as the engine's contract allows it (engine/actioncards.py), or null: anything that breaks it is left
      out rather than repaired. */
  function cleanDecision(d, sites) {
    if (!d || typeof d !== "object") return null;
    const { producer, site, id } = d;
    if (typeof producer !== "string" || !/^[a-z_]{2,20}$/.test(producer) || !sites.has(site)) return null;
    if (typeof id !== "string" || id.length > 120 || !id.startsWith(`${producer}:${site}:`) || id.length === `${producer}:${site}:`.length) return null;
    if (d.url !== null && d.url !== undefined && (typeof d.url !== "string" || d.url.length > 2000 || !httpsOn(d.url, site))) return null;
    const tier = d.tier === undefined || d.tier === null ? 2 : d.tier;
    const title = text(d.title, 120), why = text(d.why, 400), href = hrefOk(d.href);
    if (!D_KINDS.includes(d.kind) || ![1, 2, 3].includes(tier) || title === false || why === false || href === false) return null;
    const ev = array(d.evidence);
    if (!ev.length || ev.length > 8) return null;
    const evidence = [];
    for (const e of ev) {
      if (!e || !D_SOURCES.includes(e.source)) return null;
      const value = typeof e.value === "number" && Number.isFinite(e.value) ? String(e.value) : e.value;
      const label = text(e.label, 60), v = text(value, 120), at = isoOk(e.at), eh = hrefOk(e.href);
      if (label === false || v === false || at === false || eh === false) return null;
      evidence.push({ label, value: v, source: e.source, at, href: eh });
    }
    let imp = d.impact === null || d.impact === undefined ? { value: null, unit: null, low: null, high: null, confidence: "low", basis: null } : d.impact;
    if (typeof imp !== "object") return null;
    const bad = (x) => x !== null && x !== undefined && !(isNum(x) && Number(x) >= 0);
    if (bad(imp.value) || bad(imp.low) || bad(imp.high) || !CONF.includes(imp.confidence)) return null;
    if (isNum(imp.value) && (!UNIT_ORDER.includes(imp.unit) || text(imp.basis, 160) === false)) return null;
    if (imp.unit !== null && imp.unit !== undefined && !UNIT_ORDER.includes(imp.unit)) return null;
    if (imp.basis !== null && imp.basis !== undefined && text(imp.basis, 160, false) === false) return null;
    const risk = d.risk === undefined ? "low" : d.risk, execution = d.execution === undefined ? "manual" : d.execution;
    const queueIds = d.queue_ids === undefined || d.queue_ids === null ? [] : d.queue_ids;
    if (!D_RISK.includes(risk) || !D_EXEC.includes(execution) || !Array.isArray(queueIds) || queueIds.length > 50
      || !queueIds.every((q) => typeof q === "string" && /^[A-Za-z0-9_-]{1,64}$/.test(q))) return null;
    const rev = d.revenue && typeof d.revenue === "object" && evidence.some((e) => e.source === "owner_revenue" && e.at)
      && isNum(d.revenue.value) && typeof d.revenue.currency === "string" && /^[A-Z]{3}$/.test(d.revenue.currency) && d.revenue.period === "28d"
      && text(d.revenue.basis, 160) ? { value: Number(d.revenue.value), currency: d.revenue.currency, basis: d.revenue.basis } : null;
    const effort = Number.isInteger(d.effort_minutes) && d.effort_minutes >= 0 && d.effort_minutes <= 1440 ? d.effort_minutes : null;
    return { id, producer, kind: d.kind, tier, site, url: d.url || null, title, why, evidence, href,
      impact: { value: isNum(imp.value) ? Number(imp.value) : null, unit: isNum(imp.value) ? imp.unit : null, low: isNum(imp.low) ? Number(imp.low) : null,
        high: isNum(imp.high) ? Number(imp.high) : null, confidence: imp.confidence, basis: imp.basis || null },
      revenue: rev, effort_minutes: effort, risk, reversible: d.reversible === true, execution, queue_ids: queueIds, owner_only: d.owner_only === true };
  }
  /** summary.decisions that still keep the contract, one per id, on sites the summary knows. */
  function cleanDecisions(summary) {
    const sites = new Set(array((summary || {}).sites).map((s) => s && s.site).filter(Boolean));
    const out = [], seen = new Set();
    for (const d of array((summary || {}).decisions)) {
      const c = cleanDecision(d, sites);
      if (c && !seen.has(c.id)) { seen.add(c.id); out.push(c); }
    }
    return out.slice(0, 300);
  }

  /* ---------------------------------------------------------------- context */
  function context(summary, state, now) {
    summary = summary || {};
    state = state || {};
    const G = guide();
    const sites = array(summary.sites).filter((s) => s && s.site);
    const bySite = new Map(sites.map((s) => [s.site, s]));
    const disabledNow = setting(state, "sites_disabled", null);
    const disabled = new Set(Array.isArray(disabledNow) ? disabledNow : sites.filter((s) => s.disabled === true).map((s) => s.site));
    const autonomous = setting(state, "autonomous", false) === true;
    const strictIncluded = autonomous && setting(state, "autonomous_strict_sites", false) === true;
    const strictSites = (G && G.STRICT_SITES) || ["gearuptofit.com"];
    const strict = (site) => strictSites.includes(site) && !strictIncluded;   // one click per change (own rules)
    const optOut = setting(state, "strict_opt_out", []);
    const optedOut = (site) => Array.isArray(optOut) && optOut.includes(site);   // no auto work until named (P0 pacing)
    const linkAutopilot = autonomous || setting(state, "link_autopilot", false) === true;
    const model = summary.model || {};
    const modelGood = ["good", "fair"].includes(model.quality) && model.used_for_actions === true;
    const holdoutOk = Object.values(summary.experiment || {}).some((e) => e && e.treat && e.hold && num(e.treat.n) >= 30 && num(e.hold.n) >= 30);
    const rk = summary.ranked || {};
    const ranked = [...array(rk.clicks), ...Object.entries(rk.money || {}).flatMap(([cur, list]) => array(list).map((x) => ({ currency: cur, ...x })))]
      .filter((x) => x && typeof x === "object");
    const ver = new Map();
    const vt = summary.verification || {};
    const cols = array(vt.cols);
    for (const r of array(vt.rows)) {
      if (!Array.isArray(r)) continue;
      const o = Object.fromEntries(cols.map((c, i) => [c, r[i]]));
      ver.set(o.kind === "request" ? `request:${o.url}` : `${o.kind}:${o.id}`, o);
    }
    const actionState = new Map(array(state.action_state).filter((a) => a && typeof a.key === "string").map((a) => [a.key, a]));
    const ignored = new Set(array(state.url_state).filter((u) => u && Number(u.ignored) === 1).map((u) => normUrl(u.url)));
    return { summary, state, now, sites, site: (s) => bySite.get(s) || null, disabled, strict, autonomous,
      cleanAuto: (s) => autonomous && !strict(s) && optedOut(s), linkAuto: (s) => linkAutopilot && !strict(s) && optedOut(s),
      modelConf: modelGood ? "medium" : "low", modelQuality: model.quality || "unknown", holdoutOk, ranked, ver, actionState, ignored,
      generatedAt: summary.generated_at || null, cap: (k, d) => Number(setting(state, k, d)) };
  }

  /* ---------------------------------------------------------------- cards */
  const FAMILY = { engine: "engine", paused: "engine", collapse: "site", down: "site", bots: "site", ai: "site", traffic: "site",
    alert: "alert", undo_failed: "alert", prune: "prune", cleanup: "cleanup", link: "link", links: "link", strict: "link", requests: "request",
    request: "request", opportunities: "growth", engine_gap: "growth", content: "content", templates: "content", fix: "technical",
    fixes: "technical", resolved: "technical", finding: "technical", broken: "technical", conflicts: "technical", sitemap: "technical",
    schema: "technical", setup: "setup", indexation: "indexation", technical: "technical", aeo: "aeo", keyword: "keyword", revenue: "revenue",
    recovery: "recovery", site: "site" };
  const FAMILY_LABEL = { engine: "Engine", site: "Site health", alert: "Alerts", prune: "Prunes", cleanup: "Cleanups", link: "Links",
    request: "Request indexing", growth: "Growth", content: "Content", technical: "Technical", setup: "Setup", aeo: "AI answers",
    keyword: "Keywords", revenue: "Revenue", indexation: "Indexation", recovery: "Recovery", other: "Other" };
  const STATUSES = [["proposed", "To decide"], ["approved", "In progress"], ["applied", "Applied"], ["verified", "Verified"], ["closed", "Reverted & closed"]];
  const SEGMENT = { proposed: "proposed", failed: "proposed", approved: "approved", applied: "applied", verified: "verified", reverted: "closed", dismissed: "closed" };
  const LIFECYCLE_LABEL = { proposed: "To decide", approved: "In progress", applied: "Applied", verified: "Verified", reverted: "Undone",
    failed: "Failed", dismissed: "Closed" };

  const baseEvidence = (ctx) => (ctx.generatedAt ? [{ label: "Results uploaded", value: "the engine's last run", source: "summary", at: ctx.generatedAt, href: null }] : []);
  /** What a guide item rests on, with dates: the upload, plus the site's own search, audit, access or crawl dates. */
  function guideEvidence(p, ctx) {
    const s = ctx.site(p.site) || {};
    const fr = s.freshness || {};
    const out = baseEvidence(ctx);
    const add = (label, value, source, at) => { if (at) out.push({ label, value, source, at, href: null }); };
    if (["opportunities", "engine_gap", "traffic", "collapse"].includes(p.kind)) {
      add("Google search data", "clicks and impressions", "gsc_search", fr.gsc_at);
      add("Bing data", "clicks and impressions", "bing", fr.bing_at);
    }
    if (["broken", "conflicts", "sitemap", "schema", "templates", "down"].includes(p.kind)) add("Page audit", "status, sitemap and markup", "audit", fr.audit_at);
    if (p.kind === "finding") add("Bing data", "Bing's own report", "bing", fr.bing_at);
    if (["bots", "ai"].includes(p.kind)) add("Crawler access check", "robots.txt and live probes", "ai_access", (s.ai_access || {}).checked_at);
    if (p.kind === "content") add("Model", `${(ctx.summary.model || {}).quality || "unknown"} quality`, "model", (ctx.summary.model || {}).trained_at);
    if (p.kind === "requests") {
      const ats = array(p.items).map((r) => (r.evidence_at || {}).inspection).filter((x) => Number.isFinite(toMs(x))).sort();
      if (ats.length) add("Oldest Google inspection", `${plural(ats.length, "page")} inspected`, "gsc_inspection", ats[0]);
    }
    if (p.kind === "alert") {
      const al = array(ctx.state.alerts).filter((a) => array(p.ids).includes(a.id)).map((a) => a.at).filter(Boolean).sort();
      add("Noticed", plural(array(p.ids).length || 1, "alert"), "audit", al[al.length - 1]);
    }
    if (p.kind === "fix") {
      const f = array(ctx.state.fixes).find((x) => String(x.id) === String(p.id)) || {};
      add("Fix recorded", f.status || "open", "audit", f.updated_at || f.created_at);
    }
    return out.slice(0, 8);
  }

  /** The parts every card gets the same way: freshness, guard rails, money, dismiss state, segment and controls. */
  function finish(card, ctx) {
    card.family = FAMILY[card.kind] || "other";
    card.freshness = worstFreshness(card.evidence, ctx.now);
    card.gate = gate(card, ctx);
    card.money = card.money && revenueOk(ctx, card.site) ? card.money : null;
    // An urgent card is never hidden: a snooze or dismissal waits until it is no longer urgent. An approval-queue card is
    // never hidden either: its rows are decided only through the queue's own buttons, whatever action_state holds.
    const st = card.tier === 0 || card.queue ? null : ctx.actionState.get(card.key);
    card.hidden = null;
    if (card.tier > 0 && !card.queue && card.url && ctx.ignored.has(normUrl(card.url))) card.hidden = { status: "dismissed", via: "url", at: null, until: null };
    else if (st && st.status === "dismissed") card.hidden = { status: "dismissed", via: "action", at: st.updated_at || null, until: null };
    else if (st && st.status === "snoozed" && toMs(st.until) > ctx.now) card.hidden = { status: "snoozed", via: "action", at: st.updated_at || null, until: st.until };
    card.dismiss = !card.queue && card.tier > 0 && KEY_RE.test(card.key) && (card.source === "decision" || DISMISSABLE.has(card.kind))
      ? "action" : null;
    card.segment = card.hidden ? "closed" : card.auto && card.status === "proposed" ? "approved" : SEGMENT[card.status] || "proposed";
    card.controls = controls(card);
    return card;
  }

  function guideCard(p, ctx) {
    const aliases = [];
    if (p.kind === "collapse" && p.tier === 0) aliases.push("site:collapse");
    if (p.kind === "down" && p.tier === 0) aliases.push("site:down");
    if (p.kind === "fix") {
      const f = array(ctx.state.fixes).find((x) => String(x.id) === String(p.id)) || {};
      aliases.push(f.verified_note || num(f.check_passes) > 0 ? `resolved:${p.id}` : "fixes");
    }
    return finish({ key: p.key, aliases, source: "guide", kind: p.kind, tier: p.tier, rank: p.rank, label: p.label || null, site: p.site || null,
      url: null, title: p.title, why: p.why || "", href: p.href || null,
      cta: p.cta ? { label: p.cta, href: p.action ? null : p.href || null, action: p.action || null } : null,
      status: "proposed", count: p.count || null, impact: impactOf(p, ctx), effort: effortOf(p), risk: riskOf(p.kind),
      money: p.kind === "opportunities" ? (() => { const top = array(((ctx.site(p.site) || {}).opportunities || {}).top).find((x) => x && x.kind !== "split");
        return top ? rankedMoney(ctx, p.site, top.url, top.kind) : null; })() : null,
      evidence: guideEvidence(p, ctx), verification: null, queue: null, guide: p }, ctx);
  }

  const NOUN = { prune: ["page", "pages"], cleanup: ["cleanup", "cleanups"], link: ["internal link", "internal links"] };
  const ROUTE = { prune: "prune", cleanup: "cleanups", link: "links" };

  /** The approval queues, one card per kind, site and state. Proposed rows keep the guide's key (prune:<site>,
      cleanup:<site>; links link:<site>), so Today's cards and the guide's items find them. */
  function queueCards(ctx, guideByKey) {
    const groups = new Map();
    for (const [kind, key] of [["prune", "prunes"], ["cleanup", "cleanups"], ["link", "links"]]) {
      for (const r of array(ctx.state[key])) {
        if (!r || !r.site || r.id === undefined || r.id === null) continue;
        const ver = ctx.ver.get(`${kind}:${r.id}`) || null;
        const lc = lifecycle(kind, r, ver);
        const owner = kind === "cleanup" && guide() ? guide().ownerOnly(r) : false;
        const auto = lc === "proposed" && !ctx.disabled.has(r.site)
          && (kind === "link" ? ctx.linkAuto(r.site) : kind === "cleanup" ? ctx.cleanAuto(r.site) && !owner : false);
        const gk = `${kind}:${r.site}${lc === "proposed" ? (auto ? ":auto" : "") : `:${lc === "verified" ? "verified" : r.status}`}`;
        if (!groups.has(gk)) groups.set(gk, { key: gk, kind, site: r.site, lc, status: r.status, auto, rows: [], vers: [] });
        const g = groups.get(gk);
        g.rows.push(r); g.vers.push(ver);
      }
    }
    // Requests the owner marked in Search Console: verification rows of kind 'request', by site and outcome.
    for (const o of ctx.ver.values()) {
      if (o.kind !== "request" || !o.site) continue;
      const verified = o.google === "indexed" && later(o.inspected_at, o.applied_at);
      const gk = `request:${o.site}:${verified ? "verified" : "applied"}`;
      if (!groups.has(gk)) groups.set(gk, { key: gk, kind: "request", site: o.site, lc: verified ? "verified" : "applied", status: "applied", rows: [], vers: [] });
      groups.get(gk).rows.push({ id: null, site: o.site, url: o.url, title: o.url, status: "applied", applied_at: o.applied_at });
      groups.get(gk).vers.push(o);
    }
    return [...groups.values()].map((g) => groupCard(g, ctx, guideByKey));
  }

  function groupCard(g, ctx, guideByKey) {
    const n = g.rows.length, site = g.site;
    const noun = g.kind === "request" ? ["page", "pages"] : NOUN[g.kind];
    const many = plural(n, noun[0], noun[1]);
    const strict = ctx.strict(site);
    const aliases = [];
    let gItem = null;
    if (g.lc === "proposed" && !g.auto) {
      gItem = guideByKey.get(`${g.kind}:${site}`) || null;
      if (strict && guideByKey.has(`strict:${site}`)) { aliases.push(`strict:${site}`); gItem = gItem || guideByKey.get(`strict:${site}`); }
      if (g.kind === "link" && !strict && guideByKey.has("links")) { aliases.push("links"); gItem = gItem || guideByKey.get("links"); }
    }
    if (g.status === "undo_failed") aliases.push("undo_failed");
    const redirect = g.kind === "prune" && g.rows.some((r) => r.action === "redirect");
    const owner = g.kind === "cleanup" && guide() && g.rows.some((r) => guide().ownerOnly(r));
    const cap = { prune: ctx.cap("prunes_per_site_per_day", 25), cleanup: ctx.cap("cleanups_per_site_per_day", 10), link: ctx.cap("links_per_site_per_day", 5) }[g.kind];
    const verification = ["applied", "verified"].includes(g.lc) || g.kind === "request" ? groupVerification(g.kind, g.rows, g.vers, ctx.now) : null;
    const first = (f) => (g.rows.find(f) || {});
    let title, why;
    switch (g.auto ? "auto" : g.lc === "failed" ? g.status : g.lc) {
      case "proposed":
        title = strict ? `${site} needs your click: ${many}` : gItem && gItem.kind !== "links" ? gItem.title
          : g.kind === "prune" ? `${redirect ? "Prune" : "Noindex"} ${many} on ${site}` : `Approve ${many} on ${site}`;
        why = gItem ? gItem.why : g.kind === "prune" && guide() ? guide().pruneEvidence(g.rows, cap)
          : g.kind === "link" ? "Each points at a page Google has not indexed, from a page it already indexes, with anchor text already on the page."
            : "Numbered template sections, leftovers and repeated boilerplate. Each cut is backed up, checked on the live page and can be undone.";
        break;
      case "auto": title = `${many} on ${site} for your PC to apply`; why = `Autopilot applies them, up to ${cap} per site a day, each backed up and checked live. Reject any you do not want.`; break;
      case "approved": title = g.status === "undo" ? `Undo queued for ${many} on ${site}` : `${many} approved on ${site}`;
        why = g.status === "undo" ? "Your PC removes each change and checks the live page." : `Your PC applies up to ${cap} per site a day, with a backup and a check of the live page.`; break;
      case "applied": title = g.kind === "request" ? `${many} on ${site} requested in Search Console` : `${many} applied on ${site}`;
        why = verification ? verification.label : ""; break;
      case "verified": title = g.kind === "prune" ? `${many} on ${site} out of Google at a later inspection` : `${many} on ${site} indexed at a later inspection`;
        why = "A later Google inspection found the expected result. That does not prove the change caused it: Google may have done it anyway."; break;
      case "reverted": title = `${many} undone on ${site}`; why = "Removed again. Reopen puts one back in the waiting list."; break;
      case "dismissed": title = g.kind === "prune" ? `${many} kept on ${site}` : `${many} rejected on ${site}`; why = "You decided against these. Reopen brings one back."; break;
      case "undo_failed": title = `Undo failed on ${many} on ${site}: still live`;
        why = "Your PC could not remove these changes, so they are still on the site. Retry, or undo them by hand in WordPress."; break;
      default: title = `${many} failed on ${site}`; why = first((r) => r.result).result || "Your PC could not apply them. Retry, or reject them."; break;
    }
    const ats = (f) => g.rows.map(f).filter((x) => Number.isFinite(toMs(x))).sort();
    const updated = ats((r) => r.updated_at || r.created_at);
    const evidence = [];
    const fr = ((ctx.site(site) || {}).freshness) || {};
    if (g.kind === "prune") {
      const impr = g.rows.map((r) => num((r.evidence || {}).google_impr_90d) + num((r.evidence || {}).bing_impr));
      evidence.push({ label: "Clicks in 90 days", value: "0 on Google and Bing", source: "gsc_search", at: fr.gsc_at || updated[0] || null, href: null },
        { label: "Impressions in 90 days", value: impr.length ? `at most ${fmt(Math.max(...impr))}` : "–", source: "bing", at: fr.bing_at || updated[0] || null, href: null });
    } else if (g.kind === "cleanup") {
      evidence.push({ label: "Words to cut", value: fmt(g.rows.reduce((a, r) => a + num(r.words), 0)), source: "audit", at: updated[0] || null, href: null });
      if (owner) evidence.push({ label: "Owner-only sections", value: plural(g.rows.filter((r) => guide().ownerOnly(r)).length, "post"), source: "audit", at: updated[0] || null, href: null });
    } else if (g.kind === "link") {
      evidence.push({ label: "Proposed by the model", value: many, source: "model", at: updated[0] || ctx.generatedAt, href: null });
    }
    if (verification) {
      const applied = ats((r) => r.applied_at);
      if (applied.length) evidence.push({ label: g.kind === "request" ? "Requested" : "Applied", value: verification.label.slice(0, 120), source: "audit", at: applied[applied.length - 1], href: null });
      const insp = g.vers.map((v) => v && v.inspected_at).filter((x) => Number.isFinite(toMs(x))).sort();
      if (insp.length) evidence.push({ label: "Latest later inspection", value: `${fmt(verification.google)} confirmed`, source: "gsc_inspection", at: insp[insp.length - 1], href: null });
    }
    if (!evidence.length) evidence.push(...baseEvidence(ctx));
    const decide = g.lc === "proposed" || g.lc === "failed";
    const minutes = g.kind === "request" ? 0 : decide ? (g.kind === "prune" ? Math.max(2, n / 20) : g.kind === "cleanup" ? Math.max(2, n * 0.5) : Math.max(1, n * 0.5)) : 1;
    const imp = g.kind === "prune" ? pruneImpact(n) : g.kind === "cleanup" ? cleanupImpact(ctx) : g.kind === "link" ? linkImpact(g.rows, ctx)
      : notEstimated("a request only asks Google to look; its effect is not measured");
    const latest = updated[updated.length - 1] || null;
    return finish({ key: g.key, aliases, source: "queue", kind: g.kind, tier: decide ? 1 : 2, rank: g.status === "undo_failed" ? 0 : 2,
      label: decide ? "Approval" : null, site, url: n === 1 ? g.rows[0].url || null : null, title, why,
      href: g.kind === "request" ? `#/requests?site=${encodeURIComponent(site)}` : `#/${ROUTE[g.kind]}?site=${encodeURIComponent(site)}`, cta: null,
      status: g.lc, auto: g.auto, count: n, impact: imp,
      effort: effortOf({ minutes }, g.kind === "request" ? "you" : decide ? "you, then your PC" : "you"),
      risk: riskOf(g.kind, { redirect, ownerOnly: owner }), evidence: evidence.slice(0, 8), verification,
      queue: g.kind === "request" ? null : { kind: g.kind, ids: g.rows.map((r) => r.id), status: g.status, rows: g.rows, vers: g.vers },
      requests: g.kind === "request" ? g.rows : null, verificationRows: g.kind === "request" ? g.vers : null, updatedAt: latest }, ctx);
  }

  function decisionCard(d, ctx) {
    const route = { "queue:link": "links", "queue:cleanup": "cleanups", "queue:prune": "prune" }[d.execution];
    const holdout = d.evidence.some((e) => e.source === "holdout");
    const imp = { ...d.impact, label: null, confidence: d.impact.confidence === "high" && !holdout ? "medium" : capConfidence(d.impact.confidence, ctx),
      basis: d.impact.basis || (d.impact.value === null ? "Not estimated: the engine gave no estimate" : null) };
    return finish({ key: d.id, aliases: [], source: "decision", kind: d.kind, tier: d.tier, rank: 5, label: null, site: d.site, url: d.url,
      title: d.title, why: d.why, href: d.href || (route ? `#/${route}?site=${encodeURIComponent(d.site)}` : null),
      cta: route ? { label: "Open the queue", href: `#/${route}?site=${encodeURIComponent(d.site)}`, action: null } : null,
      status: "proposed", count: null, impact: imp, money: d.revenue ? { value: d.revenue.value, low: null, high: null, currency: d.revenue.currency, basis: d.revenue.basis } : null,
      effort: effortOf({ minutes: d.effort_minutes }), risk: { level: d.risk, reversible: d.reversible,
        text: d.risk === "none" ? "No risk" : `${d.risk[0].toUpperCase()}${d.risk.slice(1)} risk${d.reversible ? " · reversible" : ""}` },
      evidence: d.evidence, verification: null, queue: null, ownerOnlyFlag: d.owner_only, decision: d }, ctx);
  }

  /** A Today card that has no card of its own (the setup checklist, an undo that failed in the activity only, ...). */
  function needCard(c, ctx) {
    return finish({ key: c.key, aliases: [], source: "need", kind: c.kind, tier: c.severity === "bad" ? 0 : c.optional ? 3 : 2, rank: 5, label: null,
      site: c.site || null, url: null, title: c.title, why: c.why || "", href: (c.cta && c.cta.href) || null,
      cta: c.cta ? { label: c.cta.label, href: c.cta.href || null, action: c.cta.action || null } : null, status: "proposed", count: c.count || null,
      impact: notEstimated(c.kind === "setup" ? "a one-time setup that lets the engine see or act" : "a check for you, not a change"),
      effort: effortOf({ minutes: c.kind === "setup" ? 10 * Math.max(1, array(c.actions).filter((a) => a.needed).length) : 5 }),
      risk: riskOf(c.kind), evidence: baseEvidence(ctx), verification: null, queue: null, need: c }, ctx);
  }

  /** Every card, in priority order: the guide's order (tier, rank, its gain-per-minute rule), each queue group where its
      guide item was, decisions after the guide's items of their tier (and among themselves by impact per minute only
      within the same unit), then the queue groups that are not waiting for a decision.
      Returns {cards, byKey, counts: {proposed, approved, applied, verified, closed}}. */
  function build(summary, state, now, opts = {}) {
    now = Number.isFinite(now) ? now : Date.now();
    const ctx = context(summary, state, now);
    const G = guide();
    const items = G && summary ? G.priorities(summary, state, now) : [];
    const guideByKey = new Map(items.map((p) => [p.key, p]));
    const queue = queueCards(ctx, guideByKey);
    const placed = new Set();
    const ordered = [];
    const REPLACED = new Set(["prune", "cleanup", "links", "strict"]);
    for (const p of items) {
      if (REPLACED.has(p.kind)) {
        for (const q of queue) {
          if (!placed.has(q) && (q.key === p.key || q.aliases.includes(p.key))) { placed.add(q); ordered.push(q); }
        }
        continue;
      }
      ordered.push(guideCard(p, ctx));
    }
    // Waiting queue groups the guide does not list (a paused site, a failed change), urgent first.
    const waiting = queue.filter((q) => !placed.has(q) && q.segment === "proposed")
      .sort((a, b) => a.rank - b.rank || b.count - a.count || (a.key < b.key ? -1 : 1));
    for (const q of waiting) { placed.add(q); ordered.push(q); }
    // Decisions: by tier; among one tier, by impact per minute only between cards of the same unit.
    const decisions = cleanDecisions(summary).map((d) => decisionCard(d, ctx));
    const byTier = new Map();
    for (const d of decisions) (byTier.get(d.tier) || byTier.set(d.tier, []).get(d.tier)).push(d);
    for (const list of byTier.values()) {
      const units = [...new Set(list.map((d) => d.impact.unit))];
      const perMin = (d) => (d.impact.value === null ? -1 : d.impact.value / Math.max(1, d.effort.minutes || 1));
      list.splice(0, list.length, ...units.flatMap((u) => list.filter((d) => d.impact.unit === u).sort((a, b) => perMin(b) - perMin(a))));
    }
    const merged = [...ordered, ...[...byTier.keys()].sort().flatMap((t) => byTier.get(t))]
      .map((c, i) => [c, i]).sort(([a, ia], [b, ib]) => a.tier - b.tier || ia - ib).map(([c]) => c);
    // Today's cards that have no card of their own yet.
    const needs = opts.needs || (G && summary ? G.needsYou(summary, state, null, now) : []);
    const has = (k) => merged.some((c) => c.key === k || c.aliases.includes(k));
    for (const c of needs) if (!has(c.key)) merged.push(needCard(c, ctx));
    // The rest of the queue (in progress, applied, verified, closed): the newest first.
    const rest = queue.filter((q) => !placed.has(q)).sort((a, b) => (toMs(b.updatedAt) || 0) - (toMs(a.updatedAt) || 0) || (a.key < b.key ? -1 : 1));
    const cards = [...merged, ...rest];
    const counts = Object.fromEntries(STATUSES.map(([k]) => [k, cards.filter((c) => c.segment === k).length]));
    return { cards, byKey: new Map(cards.map((c) => [c.key, c])), counts, ctx };
  }

  /** The card behind one of Today's cards (IndexGuide.needsYou): the same key, or a card that stands in for it. */
  function cardFor(model, need) {
    if (!model || !need) return null;
    return model.byKey.get(need.key) || model.cards.find((c) => c.aliases.includes(need.key)) || null;
  }
  /** Today's cards without the ones the owner dismissed or snoozed (their card here is hidden), so Today, its badge and
      #/actions agree. An urgent card always stays: finish() never hides tier 0, and a 'bad' one is kept whatever it maps to. */
  function visibleNeeds(model, needs) {
    return array(needs).filter((n) => {
      if (!n || n.severity === "bad") return true;
      const c = cardFor(model, n);
      return !(c && c.hidden);
    });
  }
  /** The ids an 'Approve all' over these cards may send: waiting queue rows of one kind that may go in bulk. */
  function bulkIds(cards, kind) {
    return array(cards).filter((c) => c.queue && c.queue.kind === kind && c.queue.status === "proposed" && c.gate.inBulk && !c.gate.auto)
      .flatMap((c) => c.queue.ids);
  }

  /* ---------------------------------------------------------------- the windowed list's arithmetic */
  /** Offsets [0, h0, h0+h1, ...] (length n+1) from heights (undefined: the estimate). */
  function offsetsOf(heights, n, estimate) {
    const out = new Array(n + 1);
    out[0] = 0;
    for (let i = 0; i < n; i++) out[i + 1] = out[i] + (isNum(heights[i]) ? Number(heights[i]) : estimate);
    return out;
  }
  /** [start, end) of the items to draw for a viewport [scrollTop, scrollTop + viewportH] over items at `offsets`,
      plus `overscan` items each side. */
  function windowRange(scrollTop, viewportH, offsets, overscan = 6) {
    const n = Math.max(0, array(offsets).length - 1);
    if (!n) return [0, 0];
    const top = Math.max(0, Number(scrollTop) || 0), bottom = top + Math.max(0, Number(viewportH) || 0);
    let lo = 0, hi = n - 1;
    while (lo < hi) { const mid = (lo + hi) >> 1; if (offsets[mid + 1] > top) hi = mid; else lo = mid + 1; }
    const first = lo;
    lo = first; hi = n;
    while (lo < hi) { const mid = (lo + hi) >> 1; if (offsets[mid] >= bottom) hi = mid; else lo = mid + 1; }
    return [Math.max(0, first - overscan), Math.min(n, Math.max(lo, first + 1) + overscan)];
  }

  const api = Object.freeze({
    BULK_LIMIT, VERIFY_DAYS, FRESH, STATUSES, FAMILY_LABEL, LIFECYCLE_LABEL, SOURCE_LABEL, SOURCE_NAME, UNIT_ORDER, KEY_RE,
    freshness, worstFreshness, freshText, agoText, impactOf, impactText, moneyText, effortOf, effortText, riskOf, lifecycle, verificationOf,
    groupVerification, gate, controls, rankedMoney, rowButtons, cleanDecision, cleanDecisions, context, build, cardFor, visibleNeeds, bulkIds, offsetsOf, windowRange,
  });
  root.ActionModel = api;
  if (typeof module !== "undefined" && module.exports) module.exports = api;
})(typeof globalThis === "object" ? globalThis : this);
