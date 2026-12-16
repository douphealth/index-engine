// Today: within five seconds on a phone, is everything OK, what needs you, and what the engine did.
// Built on app.js's globals (h, svg, api, S, toast, loadAll, render) and IndexGuide (guide.js). TodayModel is plain
// functions, tested in tests/today.test.cjs; viewToday() draws the page and is what the router calls for "#/".
"use strict";

const TodayModel = {
  /** Owner-facing snapshot. Never turn missing analytics into zero or add different reporting windows. */
  commandCenter(summary, state, cards, priorities, now) {
    const all = Array.isArray(summary && summary.sites) ? summary.sites.filter(s => s && s.site) : [];
    const disabledNow = (state && state.settings && state.settings.sites_disabled || {}).value;
    const disabled = new Set(Array.isArray(disabledNow) ? disabledNow : all.filter(s => s.disabled === true).map(s => s.site));
    const sites = all.filter(s => !disabled.has(s.site));
    const valid = n => typeof n === "number" && Number.isFinite(n) && n >= 0;
    const freshness = IndexGuide.dataFreshness(summary, now);
    const totals = IndexGuide.portfolioTotals(summary, { state });
    const checked = sites.filter(s => s.counts && typeof s.counts === "object" &&
      IndexGuide.KNOWN.some(k => valid(s.counts[k]) && s.counts[k] > 0));
    // Report the latest complete 28-day window shared by reporting sites. Never sum unmatched dates.
    const windows = new Map();
    for (const s of sites) {
      const t = (s.traffic || {}).google;
      if (!t || !valid(t.clicks_now) || t.days_reported_now !== 28 ||
          typeof t.end !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(t.end) ||
          !Number.isFinite(Date.parse(t.end)) || Date.parse(t.end) > now) continue;
      if (!windows.has(t.end)) windows.set(t.end, []);
      windows.get(t.end).push(t);
    }
    const ends = [...windows.keys()].sort().reverse();
    const end = ends[0] || null, series = end ? windows.get(end) : [];
    const clicks = series.length ? series.reduce((n, t) => n + t.clicks_now, 0) : null;
    const comparable = series.length > 0 && series.every(t => t.days_reported_prev === 28 && valid(t.clicks_prev));
    const prev = comparable ? series.reduce((n,t) => n + t.clicks_prev, 0) : null;
    const ai = sites.filter(s => {
      const a = s.ai_access;
      const age = a ? now - Date.parse(a.checked_at || "") : NaN;
      return Number.isFinite(age) && age >= -300000 && age <= 48 * 3600000 && Array.isArray(a.search_blocked);
    });
    const required = (cards || []).filter(c => !c.optional);
    const routine = (cards || []).filter(c => c.optional);
    const decisionKeys = new Set(required.map(c => c.key));
    const growthKinds = new Set(["opportunities", "engine_gap", "content", "broken", "conflicts", "ai", "sitemap", "schema", "templates", "finding"]);
    const missions = (priorities || []).filter(p => growthKinds.has(p.kind) && !decisionKeys.has(p.key) &&
      typeof p.href === "string" && p.href.startsWith("#/")).slice(0, 3);
    return { freshness, sites: sites.length, checked: checked.length, indexed: checked.length ? totals.indexed : null,
      known: checked.length ? totals.known : null, broken: sites.some(s => s.counts && valid(s.urls)) ? totals.broken : null,
      clicks, previousClicks: prev, trafficEnd: end, trafficSites: series.length,
      aiChecked: ai.length, aiBlocked: ai.length ? ai.filter(s => s.ai_access.search_blocked.length > 0).length : null,
      required, routine, missions };
  },

  /** Visual comparison uses only comparable measured windows; unknown values stay unknown. */
  visualMetrics(m) {
    const valid = n => typeof n === "number" && Number.isFinite(n) && n >= 0;
    const clicks = valid(m.clicks) ? m.clicks : null;
    const previous = clicks !== null && valid(m.previousClicks) ? m.previousClicks : null;
    const max = Math.max(1, clicks || 0, previous || 0);
    const indexed = valid(m.indexed) && valid(m.known) && m.known > 0 && m.indexed <= m.known
      ? { count: m.indexed, total: m.known, share: m.indexed / m.known } : null;
    return { clicks, previous, currentWidth: clicks === null ? null : 100 * clicks / max,
      previousWidth: previous === null ? null : 100 * previous / max,
      delta: previous === null ? null : clicks - previous, indexed };
  },

  /** What the engine did in the last `days`, in the shape of GET /api/activity, rebuilt from the /api/state payload
      (approval queues and the run history) for a dashboard that does not serve that endpoint yet. */
  activityFromState(state, days, now) {
    state = state || {};
    const from = now - days * 86400000;
    const inWin = (iso) => { const t = Date.parse(iso || ""); return Number.isFinite(t) && t >= from && t <= now + 60000; };
    const KINDS = [["links", "link"], ["cleanups", "cleanup"], ["prunes", "prune"]];
    const blank = () => ({ applied: 0, undone: 0, failed: 0, undo_failed: 0 });
    const totals = { links: blank(), cleanups: blank(), prunes: blank(), submitted: null, indexed_delta: null, runs: { ok: 0, failed: 0 } };
    const sites = new Map();
    const siteOf = (s) => {
      if (!sites.has(s)) sites.set(s, { site: s, links: blank(), cleanups: blank(), prunes: blank(), submitted: null, indexed_delta: null, items: [] });
      return sites.get(s);
    };
    for (const [key, kind] of KINDS) {
      for (const r of Array.isArray(state[key]) ? state[key] : []) {
        const events = [];
        if (r.applied_at && inWin(r.applied_at)) events.push(["applied", r.applied_at]);
        if (r.status === "undone" && inWin(r.updated_at)) events.push(["undone", r.updated_at]);
        else if (r.status === "failed" && inWin(r.updated_at)) events.push(["failed", r.updated_at]);
        else if (r.status === "undo_failed") events.push(["undo_failed", r.updated_at]);
        if (!events.length) continue;
        const s = siteOf(r.site || "");
        for (const [what] of events) { totals[key][what] += 1; s[key][what] += 1; }
        const at = events[events.length - 1][1];
        s.items.push({ kind, id: r.id, url: r.url || r.target || "", status: r.status, at, auto: null, result: r.result || null });
      }
    }
    const runs = (Array.isArray(state.runs) ? state.runs : []).filter((r) => inWin(r.started_at));
    for (const r of runs) {
      if (r.trigger === "fresh") continue;
      if (r.status === "ok") totals.runs.ok += 1;
      else if (r.status === "failed" || r.status === "killed" || r.status === "interrupted") totals.runs.failed += 1;
    }
    const withTotals = runs.filter((r) => r.summary && r.summary.totals);
    if (withTotals.length) totals.submitted = withTotals.reduce((n, r) => n + (Number(r.summary.totals.submitted) || 0), 0);
    const indexed = runs.filter((r) => r.status === "ok" && r.summary && r.summary.totals && Number.isFinite(Number(r.summary.totals.indexed)))
      .sort((a, b) => Date.parse(a.started_at) - Date.parse(b.started_at));
    if (indexed.length >= 2) totals.indexed_delta = Number(indexed[indexed.length - 1].summary.totals.indexed) - Number(indexed[0].summary.totals.indexed);
    const list = [...sites.values()].map((s) => ({ ...s, items: s.items.sort((a, b) => (a.at < b.at ? 1 : -1)).slice(0, 20) }));
    return { from: new Date(from).toISOString(), to: new Date(now).toISOString(), days, totals, sites: list, source: "state" };
  },

  /** The six numbers of "What the engine did": [{key, value, label, sub, tone, href}]. */
  tiles(activity, health) {
    const t = (activity && activity.totals) || {};
    const n = (x) => (x === null || x === undefined || !Number.isFinite(Number(x)) ? null : Number(x));
    const show = (x) => (x === null ? "–" : x.toLocaleString("en-US"));
    const retry = n(((health || {}).pending_retries || {}).google_inspections);
    const delta = n(t.indexed_delta);
    const prunes = n((t.prunes || {}).applied) || 0;
    const failedRuns = n((t.runs || {}).failed) || 0;
    return [
      { key: "submitted", value: show(n(t.submitted)), label: "Submitted", sub: "", title: "URLs sent to Bing, IndexNow, sitemaps and feeds", href: "#/runs" },
      { key: "inspected", value: show(n(t.inspected)), label: "Inspected by Google", sub: retry ? `${retry.toLocaleString("en-US")} waiting for retry` : "", href: "#/runs" },
      { key: "links", value: show(n((t.links || {}).applied) || 0), label: "Links added", sub: "", href: "#/links" },
      { key: "cleanups", value: show(n((t.cleanups || {}).applied) || 0), label: "Cleanups applied", sub: prunes ? `and ${prunes.toLocaleString("en-US")} ${prunes === 1 ? "page" : "pages"} pruned` : "", href: "#/cleanups" },
      { key: "indexed", value: delta === null ? "–" : `${delta > 0 ? "+" : delta < 0 ? "−" : ""}${Math.abs(delta).toLocaleString("en-US")}`,
        label: "Indexed, net change", sub: "", title: "Net change in pages Google reports as indexed", tone: delta > 0 ? "good" : delta < 0 ? "bad" : "", href: "#/overview" },
      { key: "runs", value: show(n((t.runs || {}).ok) || 0), label: "Runs ok", sub: failedRuns ? `${failedRuns} failed` : "", tone: "", subTone: failedRuns ? "bad" : "", href: "#/runs" },
    ];
  },

  /** The prune sheet's rows: one per live site with waiting pages, biggest first. */
  pruneSites(prunes, liveSites, cap) {
    const live = new Set(liveSites);
    const by = {};
    for (const p of Array.isArray(prunes) ? prunes : []) if (p.status === "proposed" && live.has(p.site)) (by[p.site] ||= []).push(p);
    return Object.entries(by).map(([site, rows]) => ({ site, count: rows.length, ids: rows.map((p) => p.id), evidence: IndexGuide.pruneEvidence(rows, cap) }))
      .sort((a, b) => b.count - a.count);
  },
  /** Approving more than this many pages at once asks for one site at a time. */
  BULK_LIMIT: 50,
  chunks(ids, size) { const out = []; for (let i = 0; i < ids.length; i += size) out.push(ids.slice(i, i + size)); return out; },

  /** SVG path data for a 64x20 sparkline: {line, area, down}. */
  sparkPath(points, w = 64, hgt = 20) {
    const p = (points || []).map((v) => Math.max(0, Number(v) || 0));
    if (p.length < 2) return null;
    const max = Math.max(1, ...p);
    const x = (i) => ((i / (p.length - 1)) * w).toFixed(1);
    const y = (v) => (hgt - 2 - (v / max) * (hgt - 4)).toFixed(1);
    const line = p.map((v, i) => `${i ? "L" : "M"}${x(i)},${y(v)}`).join("");
    return { line, area: `${line}L${w},${hgt}L0,${hgt}Z`, down: p[p.length - 1] < p[0] * 0.8 };
  },

  /* 20x20 line icons for the inbox cards, by card kind. */
  ICONS: {
    engine: ["M3 4.5h14v9H3z", "M7 17h6M10 13.5V17"],
    paused: ["M7.5 5v10M12.5 5v10"],
    site: ["M3 5l4.5 5 3.5-3L17 15", "M12.5 15H17v-4.5"],
    alert: ["M5 14V9a5 5 0 0 1 10 0v5l1.5 1.5h-13z", "M8.5 17.5h3"],
    undo_failed: ["M5 8h7a4 4 0 0 1 0 8H8", "M8 4.5 4.5 8 8 11.5"],
    prune: ["M4 6h12", "M8 6V4.5h4V6", "M5.5 6l.8 10h7.4l.8-10", "M8.5 9v4.5M11.5 9v4.5"],
    cleanup: ["M8 7.2 16 13M8 12.8 16 7", "M6 3.8a2.2 2.2 0 1 0 0 4.4 2.2 2.2 0 1 0 0-4.4zM6 11.8a2.2 2.2 0 1 0 0 4.4 2.2 2.2 0 1 0 0-4.4z"],
    strict: ["M10 2.5 16 5v5c0 3.5-2.6 6.2-6 7.5-3.4-1.3-6-4-6-7.5V5z", "m7.5 10 2 2 3-3.5"],
    links: ["M8.5 11.5a3 3 0 0 0 4.2 0l3-3a3 3 0 0 0-4.2-4.2l-1 1", "M11.5 8.5a3 3 0 0 0-4.2 0l-3 3a3 3 0 0 0 4.2 4.2l1-1"],
    requests: ["M3 10 17 4l-4 13-3-5.5z", "m10 11.5 3-3.5"],
    fixes: ["M12 4a3.5 3.5 0 0 0-3.3 4.7L3.5 14 6 16.5l5.3-5.2A3.5 3.5 0 0 0 16 8l-2.2 2.2-2-2L14 6a3.5 3.5 0 0 0-2-2z"],
    setup: ["M5 5.5h1.5M5 10h1.5M5 14.5h1.5", "M9 5.5h6M9 10h6M9 14.5h6"],
    resolved: ["M10 3.5a6.5 6.5 0 1 0 0 13 6.5 6.5 0 1 0 0-13z", "m7 10 2 2 4-4"],
    check: ["m4.5 10.5 3.5 3.5 7.5-8"],
  },
};

/* ------------------------------------------------------------------ the page (one namespace, so no helper name meets another script's) */
const TodayUI = (() => {
  /* ------------------------------------------------------------------ page helpers */
  const todaySetting = (k, dflt) => ((S.st && S.st.settings && S.st.settings[k]) ? S.st.settings[k].value : dflt);
  const todayIcon = (kind) => {
    const paths = TodayModel.ICONS[kind] || TodayModel.ICONS.alert;
    return svg("svg", { class: "ico", viewBox: "0 0 20 20", "aria-hidden": "true" }, ...paths.map((d) => svg("path", { d })));
  };
  /** A JSON call that reports the status instead of throwing, for endpoints a dashboard may not have yet. */
  async function todayJson(path, body) {
    const opts = body === undefined ? { credentials: "same-origin" }
      : { method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
    let r;
    try { r = await fetch(path, opts); } catch { return { ok: false, status: 0, body: null }; }
    if (r.status === 401) { location.replace(`/login?next=${encodeURIComponent(location.pathname)}${location.hash}`); return { ok: false, status: 401, body: null }; }
    const json = (r.headers.get("Content-Type") || "").includes("json") ? await r.json().catch(() => null) : null;
    return { ok: r.ok && json !== null, status: r.status, body: json };
  }
  /** A toast with an Undo button, for one-tap actions. */
  function undoToast(message, onUndo, ms = 7000) {
    for (const old of document.querySelectorAll(".toast")) old.remove();
    const t = h("div", { class: "toast", role: "status" }, h("span", { text: message }),
      h("button", { type: "button", onclick: async () => { t.remove(); try { await onUndo(); } catch (e) { toast(e.message); } } }, "Undo"));
    document.body.append(t);
    setTimeout(() => t.remove(), ms);
  }
  /** A bottom sheet (a centred dialog on a desk). Returns {dialog, close}. */
  function openSheet(title, body, foot) {
    const dlg = h("dialog", { class: "sheet", "aria-label": title });
    const close = () => { if (dlg.open) dlg.close(); };
    dlg.append(h("div", { class: "sheet-grab", "aria-hidden": "true" }),
      h("div", { class: "sheet-head" }, h("h2", { text: title }),
        h("button", { class: "btn icon ghost", type: "button", "aria-label": "Close", onclick: close },
          svg("svg", { class: "ico", viewBox: "0 0 20 20", "aria-hidden": "true" }, svg("path", { d: "M5 5l10 10M15 5 5 15" })))),
      h("div", { class: "sheet-body" }, body), h("div", { class: "sheet-foot" }, foot));
    dlg.addEventListener("close", () => dlg.remove());
    dlg.addEventListener("click", (e) => { if (e.target === dlg) close(); });
    document.body.append(dlg);
    dlg.showModal();
    return { dialog: dlg, close };
  }

  /* ------------------------------------------------------------------ one-tap actions */
  async function todaySetPaused(on, btn) {
    if (btn) btn.disabled = true;
    const stamp = (S.st.settings.submit_paused || {}).updated_at || null;
    let r = await todayJson("/api/settings", { submit_paused: on, _expected: { submit_paused: stamp } });
    if (r.status === 400 && /_expected/.test((r.body || {}).error || "")) r = await todayJson("/api/settings", { submit_paused: on });   // an older dashboard
    if (r.status === 409) { toast("Changed on another device; reloaded"); await loadAll(); render(); return; }
    if (!r.ok) { if (btn) btn.disabled = false; toast(`Not saved: ${(r.body || {}).error || `HTTP ${r.status}`}`, 6000); return; }
    await loadAll();
    toast(on ? "Paused: nothing on your sites changes until you resume. Undo requests still run." : "Resumed: your PC picks up approved changes on its next tick.", 6000);
    render();
  }

  async function todayApprovePrunes(ids, site, btn) {
    // Only the pages still waiting as the latest poll shows them: a sheet left open while the owner kept some pages on
    // another device must not approve those again (UI-2).
    const waiting = new Set(((S.st && S.st.prunes) || []).filter((p) => p.status === "proposed").map((p) => String(p.id)));
    ids = ids.filter((id) => waiting.has(String(id)));
    if (!ids.length) { await loadAll(); render(); toast("Nothing changed: those pages were decided meanwhile, so the list has been refreshed.", 7000); return; }
    if (btn) { btn.disabled = true; btn.textContent = "Saving…"; }
    let changed = 0, failed = null;
    for (const part of TodayModel.chunks(ids, 200)) {
      const r = await todayJson("/api/prune", { ids: part, action: "approve" });
      if (!r.ok) { failed = (r.body || {}).error || `HTTP ${r.status}`; break; }
      changed += Number(r.body.changed) || 0;
    }
    const cap = Number(todaySetting("prunes_per_site_per_day", 25));
    await loadAll();
    render();
    if (failed) {
      // Never the success text after a slice failed (UI-6).
      toast(changed ? `Approved ${changed.toLocaleString("en-US")} of ${ids.length.toLocaleString("en-US")}; ` +
        `${(ids.length - changed).toLocaleString("en-US")} not saved (${failed}). Try again.` : `Not saved: ${failed}`, 10000);
      return;
    }
    if (!changed) { toast("Nothing changed: the list was out of date.", 7000); return; }
    // Undo puts the rows that are still only approved back in the queue; any the PC already applied stay (their Undo is on Prune queue).
    undoToast(`Approved ${changed.toLocaleString("en-US")}${site ? ` on ${site}` : ""}. Your PC applies ${cap} a day per site, starting within 10 minutes when it is on.`, async () => {
      let back = 0;
      for (const part of TodayModel.chunks(ids, 200)) {
        const r = await todayJson("/api/prune", { ids: part, action: "cancel" });
        if (r.ok) back += Number(r.body.changed) || 0;
      }
      await loadAll();
      render();
      toast(back ? `Back in the queue: ${back.toLocaleString("en-US")}.` : "Nothing to take back: your PC already applied them. Undo them on Prune queue.", 6000);
    }, 10000);
  }

  /** 'Approve all' for prunes: a sheet with each site's count, evidence, pace and the undo note. More than 50 pages
      at once must be approved one site at a time. */
  function openPruneSheet(site) {
    const cap = Number(todaySetting("prunes_per_site_per_day", 25));
    const disabled = new Set(todaySetting("sites_disabled", []) || []);
    const live = ((S.summary && S.summary.sites) || []).map((s) => s.site).filter((s) => !disabled.has(s));
    const rows = TodayModel.pruneSites(S.st.prunes, live, cap);
    if (!rows.length) { toast("Nothing waiting in the prune queue."); return; }
    const total = rows.reduce((n, r) => n + r.count, 0);
    const all = total <= TodayModel.BULK_LIMIT;
    let chosen = rows.some((r) => r.site === site) ? site : rows.length === 1 ? rows[0].site : all ? "*" : "";
    const confirm = h("button", { class: "btn primary", type: "button" });
    const paint = () => {
      const pick = chosen === "*" ? { count: total, ids: rows.flatMap((r) => r.ids) } : rows.find((r) => r.site === chosen);
      confirm.disabled = !pick;
      confirm.textContent = !pick ? "Choose a site" : chosen === "*" ? `Approve all ${pick.count}` : `Approve ${pick.count.toLocaleString("en-US")} on ${chosen}`;
    };
    const choice = (value, title, count, sub) => h("label", { class: "choice" },
      h("input", { type: "radio", name: "prune-site", value, checked: value === chosen, onchange: () => { chosen = value; paint(); } }),
      h("span", { class: "c-title" }, h("span", { text: title }), h("span", { class: "chip s-busy", text: `${count.toLocaleString("en-US")} pages` })),
      h("span", { class: "c-sub", text: sub }));
    const body = [
      h("p", { class: "small muted", style: { margin: 0 }, text: `Each page gets “noindex, follow”, or a 301 where other sites link to it. Your PC applies ${cap} a day per site, ` +
        "checks each one on the live page, and Undo removes it. The posts themselves are not edited." }),
      all ? null : h("p", { class: "small", style: { margin: 0 }, text: `${total.toLocaleString("en-US")} pages are waiting. More than ${TodayModel.BULK_LIMIT} at once are approved one site at a time.` }),
      ...rows.map((r) => choice(r.site, r.site, r.count, r.evidence)),
      all && rows.length > 1 ? choice("*", "All sites", total, "Every site above, each at its own daily pace.") : null,
    ];
    const sheet = openSheet("Approve prunes", body, [h("button", { class: "btn", type: "button", onclick: () => sheet.close() }, "Cancel"), confirm]);
    confirm.addEventListener("click", async () => {
      const pick = chosen === "*" ? rows.flatMap((r) => r.ids) : (rows.find((r) => r.site === chosen) || {}).ids;
      if (!pick || !pick.length) return;
      await todayApprovePrunes(pick, chosen === "*" ? "" : chosen, confirm);
      sheet.close();
    });
    paint();
  }

  async function todayRetryUndo(groups, btn) {
    if (btn) btn.disabled = true;
    let changed = 0;
    for (const [kind, path, size] of [["link", "/api/link", 100], ["cleanup", "/api/cleanup", 200], ["prune", "/api/prune", 200]]) {
      for (const part of TodayModel.chunks((groups || {})[kind] || [], size)) {
        const r = await todayJson(path, { ids: part, action: "undo" });
        if (r.ok) changed += Number(r.body.changed) || 0;
      }
    }
    await loadAll();
    toast(changed ? `Undo queued again for ${changed}. Your PC retries within 10 minutes.` : "Nothing changed: the list was out of date.", 6000);
    render();
  }

  async function todayConfirmFix(id, btn) {
    if (btn) btn.disabled = true;
    const r = await todayJson("/api/fix", { id, status: "done" });
    if (!r.ok) { if (btn) btn.disabled = false; toast(`Not saved: ${(r.body || {}).error || `HTTP ${r.status}`}`); return; }
    await loadAll();
    undoToast("Fix closed.", async () => { await todayJson("/api/fix", { id, status: "open" }); await loadAll(); render(); });
    render();
  }

  /** Opens Search Console for a page (copying its URL) and marks it requested, with Undo. */
  function todayRequestButton(r, row) {
    const prop = ((S.summary.sites || []).find((s) => s.site === r.site) || {}).gsc_property;
    const href = typeof gscLink === "function" ? gscLink(prop, r.url, r.link)
      : (prop ? `https://search.google.com/search-console?resource_id=${encodeURIComponent(prop)}` : null);
    if (!href) return null;
    const mark = async (action) => {
      const res = await todayJson("/api/url", { url: r.url, site: r.site, action });
      if (!res.ok) { toast(`Not saved: ${(res.body || {}).error || `HTTP ${res.status}`}`); return false; }
      if (S.urlState && res.body.url_state) S.urlState.set(r.url, res.body.url_state);
      const list = S.st.url_state || [];
      const i = list.findIndex((u) => u.url === r.url);
      if (i >= 0) list[i] = res.body.url_state; else list.push(res.body.url_state);
      return true;
    };
    return h("a", { class: "btn small primary", href, target: "_blank", rel: "noopener", onclick: () => {
      try { navigator.clipboard.writeText(r.url); } catch { /* clipboard unavailable */ }
      mark("requested").then((ok) => {
        if (!ok) return;
        row.classList.add("done");
        undoToast("Marked as requested. The URL is copied: paste it into Search Console's inspect bar.", async () => {
          if (await mark("unrequested")) render();
        });
      });
    } }, "Request");
  }

  /** What a card's one-tap button does: the prune sheet, resume, a retried undo, or closing a fix that looks resolved. */
  function todayAct(action, item, btn) {
    if (action === "approve_prunes") openPruneSheet(item.site || "");
    else if (action === "resume") todaySetPaused(false, btn);
    else if (action === "retry_undo") todayRetryUndo(item.groups, btn);
    else if (action === "confirm_fix") todayConfirmFix(item.id, btn);
  }

  /* ------------------------------------------------------------------ the page */
  function todayCard(c) {
    const act = (btn) => todayAct(c.cta.action, c, btn);
    const external = (href) => /^https?:/i.test(href || "");
    const primary = c.cta.href
      ? h("a", { class: "btn primary", href: c.cta.href, ...(external(c.cta.href) ? { target: "_blank", rel: "noopener" } : {}) }, c.cta.label)
      : h("button", { class: "btn primary", type: "button", onclick: (e) => act(e.currentTarget) }, c.cta.label);
    const secondary = c.secondary ? h("a", { class: "btn", href: c.secondary.href }, c.secondary.label) : null;
    let extra = null;
    if (c.kind === "requests" && Array.isArray(c.items)) {
      const v = S.view.__today;
      const items = v.requestsAll ? c.items : c.items.slice(0, 3);
      extra = h("ul", { class: "qcard-list" }, ...items.map((r) => {
        const li = h("li", {});
        li.append(h("span", { title: r.url, text: decodeTitle(r.title) || r.url.replace(/^https?:\/\//, "") }), todayRequestButton(r, li));
        return li;
      }), c.items.length > 3 && !v.requestsAll
        ? h("li", {}, h("button", { class: "btn small", type: "button", onclick: () => { v.requestsAll = true; render(); } }, `Show all ${c.items.length}`)) : null);
    }
    // Setup: one line per action (one token change for 8 sites is one line), the optional ones marked.
    const steps = c.kind === "setup" && Array.isArray(c.actions) && c.actions.length ? c.actions : null;
    if (steps) {
      extra = h("ul", { class: "qcard-list" }, ...steps.map((a) => h("li", { "data-action": a.key }, h("span", { title: a.title, text: a.title }),
        a.needed ? null : h("span", { class: "chip s-none", text: a.optional ? "optional" : "in progress" }))));
    }
    // The card the Decision Center draws (ActionsUI.card, compact): the same chips and evidence as #/actions. A card that
    // groups several sites has no single card behind it, so it shows Today's own text and buttons only.
    if (typeof ActionsUI === "object" && typeof ActionModel === "object") {
      const m = S.view.__today && S.view.__today.model;
      const mc = m && !(Array.isArray(c.sites) && c.sites.length > 1) ? ActionModel.cardFor(m, c) : null;
      return ActionsUI.card(mc, { compact: true, need: c, actions: [primary, secondary], extra, steps: Boolean(steps) });
    }
    return h("article", { class: `qcard s-${c.severity}`, "data-key": c.key },
      h("div", { class: "qcard-top" }, h("span", { class: "qcard-icon", "aria-hidden": "true" }, todayIcon(c.kind)),
        h("div", { class: "qcard-body" }, h("div", { class: "qcard-head" }, h("span", { text: c.title })),
          steps ? null : h("div", { class: "qcard-why clamp", title: c.why, text: c.why }), extra)),
      h("div", { class: "qcard-actions" }, primary, secondary));
  }
  const decodeTitle = (t) => (typeof decodeEntities === "function" ? decodeEntities(t || "") : String(t || ""));

  function todayVerdict(vd, now) {
    const es = IndexGuide.engineStatus(S.st, now);
    const daily = IndexGuide.dailyRunStatus(S.st.runs, S.st.settings, now);
    const auto = todaySetting("autonomous", false) === true;
    const paused = todaySetting("submit_paused", false) === true;
    const tone = { ok: "s-ok", busy: "s-busy", warn: "s-warn", bad: "s-bad" };
    const dailyTone = { done: "s-ok", running: "s-busy", late: "s-warn", failed: "s-bad", stopped: "s-bad" }[daily.status] || "s-none";
    return h("section", { class: `verdict s-${vd.level}`, "aria-live": "polite" },
      h("div", { class: "verdict-line" }, h("span", { class: `vdot s-${vd.level}`, "aria-hidden": "true" }),
        h("div", {}, h("h1", { class: "verdict-text", text: vd.text }), vd.detail ? h("p", { class: "verdict-detail", text: vd.detail }) : null)),
      h("div", { class: "verdict-chips" },
        h("span", { class: `chip ${tone[es.level]}`, title: es.detail || es.text, text: `Engine · ${es.short.replace(/^PC /, "")}` }),
        h("span", { class: `chip ${dailyTone}`, title: daily.detail || "", text: `Daily run · ${daily.text}` }),
        h("span", { class: `chip ${auto ? (paused ? "s-warn" : "s-ok") : "s-none"}`, text: `Autonomous · ${auto ? (paused ? "Paused" : "On") : "Off"}` }),
        h("button", { class: `btn ${paused ? "primary" : ""}`, type: "button", onclick: (e) => todaySetPaused(!paused, e.currentTarget) },
          paused ? "Resume" : "Pause all changes")));
  }

  /** "Worth a look": routine page changes the engine noticed (IndexGuide.routineAlerts), folded, never counted. */
  function todayLook(cards) {
    const v = S.view.__today;
    return h("details", { class: "look", "data-section": "look", open: v.lookOpen || null, ontoggle: (e) => { v.lookOpen = e.currentTarget.open; } },
      h("summary", { class: "sec-head" }, h("h2", { text: "Worth a look" }), h("span", { class: "chip s-none", text: String(cards.length) }),
        h("span", { class: "muted small", text: "no decision needed" })),
      h("div", { class: "look-list" },
        h("p", { class: "small muted", style: { margin: 0 }, text: "A few pages per site, each with little search traffic, that left Google or stopped being indexable. " +
          "Often planned, and Google often takes such pages back by itself. Acknowledge them on Alerts once seen." }),
        ...cards.map(todayCard)));
  }

  function todayNeeds(cards) {
    const v = S.view.__today;
    const need = cards.filter(c => !c.optional);
    const shown = need.slice(0, 3);
    return h("section", { class: "card cc-decisions", "aria-labelledby": "needs-h" },
      h("div", { class: "cc-section-head" }, h("div", {}, h("span", { class: "cc-eyebrow", text: "Owner inbox" }),
        h("h2", { id: "needs-h", "data-count": String(need.length), text: need.length ? `${need.length} decisions need you` : "Nothing needs you" })),
        h("a", { class: "btn small", href: "#/actions?status=proposed&kind=&site=&sort=priority" }, "All decisions")),
      need.length ? h("p", { class: "muted small cc-copy", text: "Review only the highest-priority items. Existing approvals and safety rules remain in force." }) :
        h("p", { class: "muted small cc-copy", text: "No required decisions in the latest report. Check engine status above." }),
      ...shown.map(c => {
        const d = h("details", { class: "cc-decision", "data-key": c.key, open: v.decisionOpen && v.decisionOpen[c.key] || null });
        const content = h("div", { class: "cc-expanded" });
        const fill = () => {
          v.decisionOpen ||= {};
          v.decisionOpen[c.key] = d.open;
          if (d.open && !content.childNodes.length) content.append(todayCard(c));
        };
        d.append(h("summary", {}, h("span", { class: `dot s-${c.severity}`, "aria-hidden": "true" }),
          h("span", { class: "cc-decision-text" }, h("b", { text: c.title }),
            h("small", { text: c.why || "Open evidence and the next action." })),
          h("span", { class: "cc-review", text: "Review" })), content);
        d.addEventListener("toggle", fill);
        if (d.open) fill();
        return d;
      }),
      need.length > shown.length ? h("p", { class: "small muted cc-copy" }, `${need.length - shown.length} more in `,
        h("a", { href: "#/actions?status=proposed&kind=&site=&sort=priority" }, "Decisions")) : null);
  }

  function ccFold(title, key, build) {
    const v = S.view.__today;
    v.folds ||= {};
    const d = h("details", { class: "card cc-fold", "data-fold": key, open: v.folds[key] || null });
    const content = h("div", { class: "cc-fold-content" });
    d.append(h("summary", {}, h("span", { text: title }), h("span", { class: "cc-review", text: "Details" })), content);
    const fill = () => {
      v.folds[key] = d.open;
      if (d.open && !content.childNodes.length) content.append(...[].concat(build()).filter(Boolean));
    };
    d.addEventListener("toggle", fill);
    if (d.open) fill();
    return d;
  }

  function ccMetrics(m) {
    const num = n => n === null ? "—" : fmt(n);
    const covered = (n, all) => `${n} of ${all} enabled sites`;
    const coverage = m.known ? m.indexed / m.known : null;
    const delta = m.previousClicks === null ? null : m.clicks - m.previousClicks;
    const tile = (label, val, sub, href, detail) => h("a", { class: "card cc-kpi", href },
      h("span", { class: "cc-kpi-label", text: label }), h("strong", { class: "cc-kpi-value", text: val }),
      h("span", { class: "cc-kpi-sub", text: sub }), detail || null);
    return h("section", { class: "cc-metrics", "aria-label": "Measured outcomes" },
      tile("Google indexed", num(m.indexed), m.known === null ? "No verified index observations" :
        `${fmt(m.known)} checked URLs · ${covered(m.checked, m.sites)}`, "#/overview",
        coverage === null ? null : h("div", { class: "cc-progress", role: "progressbar", "aria-label": "Indexed share of checked URLs",
          "aria-valuemin": "0", "aria-valuemax": "100", "aria-valuenow": String(Math.round(100 * coverage)) },
          h("span", { style: { width: `${100 * coverage}%` } }))),
      tile("Google organic clicks · 28d", num(m.clicks), m.trafficEnd ? `To ${m.trafficEnd} · ${covered(m.trafficSites, m.sites)}` :
        "No complete 28-day window", "#/revival", delta === null ? null :
        h("span", { class: `cc-delta ${delta > 0 ? "good" : delta < 0 ? "bad" : ""}`,
          text: `${delta > 0 ? "+" : ""}${fmt(delta)} vs preceding 28d` })),
      tile("Broken URLs", num(m.broken), "Reported fetch errors / 4xx / 5xx", "#/fixes"),
      tile("AI search access blocks", num(m.aiBlocked), m.aiChecked ? `${covered(m.aiChecked, m.sites)} checked · not citations` :
        "No fresh crawler access evidence", "#/growth"));
  }

  function ccAnalytics(m) {
    const v = TodayModel.visualMetrics(m);
    const bar = (label, n, width, current) => h("div", { class: "os-bar-row" },
      h("div", { class: "os-bar-label" }, h("span", { text: label }), h("b", { text: n === null ? "Unavailable" : fmt(n) })),
      h("div", { class: "os-bar-track", "aria-hidden": "true" },
        width === null ? null : h("span", { class: current ? "os-bar-current" : "os-bar-previous", style: { width: width + "%" } })));
    const ring = v.indexed;
    const pct = ring ? Math.round(ring.share * 100) : null;
    return h("section", { class: "card os-analytics", "aria-label": "Search performance and index coverage" },
      h("div", { class: "cc-section-head" },
        h("div", {}, h("span", { class: "cc-eyebrow", text: "Portfolio analytics" }), h("h2", { text: "Search performance" })),
        h("a", { class: "btn small", href: "#/overview" }, "Analytics")),
      h("div", { class: "os-analytics-grid" },
        h("div", { class: "os-traffic" },
          h("div", { class: "os-traffic-head" }, h("span", { class: "muted small", text: "Google organic clicks" }),
            h("span", { class: "os-period", text: "28 days" })),
          h("div", { class: "os-traffic-total" }, h("strong", { text: v.clicks === null ? "—" : fmt(v.clicks) }),
            v.delta === null ? null : h("span", { class: "os-change " + (v.delta > 0 ? "good" : v.delta < 0 ? "bad" : ""), text: (v.delta > 0 ? "+" : "") + fmt(v.delta) + " clicks" })),
          v.clicks === null ? h("p", { class: "muted small", text: "No complete reporting window yet." }) :
            h("div", { class: "os-bars" }, bar("Current 28 days", v.clicks, v.currentWidth, true),
              bar("Previous 28 days", v.previous, v.previousWidth, false)),
          h("p", { class: "os-note", text: m.trafficEnd ? "Through " + m.trafficEnd + " · " + m.trafficSites + " of " + m.sites + " enabled websites" : "Awaiting comparable Search Console evidence" })),
        h("div", { class: "os-index" },
          h("span", { class: "muted small", text: "Index coverage" }),
          h("div", { class: "os-ring", style: { background: ring ? "conic-gradient(var(--os-violet) " + (ring.share * 100) + "%, var(--soft) 0)" : "var(--soft)" },
            role: "img", "aria-label": ring ? pct + "% of known URLs indexed" : "Index coverage unavailable" },
            h("div", { class: "os-ring-inner" }, h("strong", { text: pct === null ? "—" : pct + "%" }), h("span", { text: "Indexed" }))),
          h("div", { class: "os-index-count", text: ring ? fmt(ring.count) + " / " + fmt(ring.total) + " known URLs" : "No verified coverage" }),
          h("a", { href: "#/overview", class: "os-text-link" }, "Inspect coverage →"))));
  }

  function ccMissions(m) {
    return h("section", { class: "card cc-missions", "aria-labelledby": "cc-missions-h" },
      h("div", { class: "cc-section-head" }, h("div", {}, h("span", { class: "cc-eyebrow", text: "Growth plan" }),
        h("h2", { id: "cc-missions-h", text: "Next growth priorities" })), h("a", { href: "#/plan", class: "btn small" }, "Full plan")),
      h("p", { class: "muted small cc-copy", text: "Evidence-ranked recommendations, not completed actions or guaranteed gains." }),
      m.missions.length ? m.missions.map((p, i) => h("a", { class: "cc-mission", href: p.href },
        h("span", { class: "cc-rank", text: String(i + 1).padStart(2, "0") }),
        h("span", { class: "cc-mission-body" }, h("b", { text: p.title }),
          h("small", { text: p.site || p.label || "Portfolio" })),
        h("span", { class: "cc-review", text: "Open" }))) :
        h("p", { class: "muted small cc-copy", text: "No distinct growth recommendation in the current evidence." }));
  }

  /** One line offering phone notifications, until this phone is subscribed (or the owner says not now). */
  function todayNudge() {
    if (typeof Notify === "undefined") return null;
    let snoozed = 0;
    try { snoozed = Number(localStorage.getItem("ie-notify-snooze") || 0); } catch { /* private window */ }
    if (snoozed > Date.now()) return null;
    const box = h("div", { class: "nudge", hidden: true });
    const later = () => { try { localStorage.setItem("ie-notify-snooze", String(Date.now() + 30 * 86400000)); } catch { /* a preference only */ } box.remove(); };
    Notify.status().then((st) => {
      if (st.subscribed || st.configured === false) return;
      if (st.supported) {
        box.append(h("span", { text: "Get a notification on this phone when your PC goes silent or a run fails." }),
          h("button", { class: "btn primary small", type: "button", onclick: async (e) => {
            e.currentTarget.disabled = true;
            try { await Notify.subscribe(); toast("Notifications are on for this phone."); box.remove(); }
            catch (err) { e.currentTarget.disabled = false; toast(err.message, 7000); }
          } }, "Turn on"),
          h("button", { class: "btn ghost small", type: "button", onclick: later }, "Not now"));
      } else if (st.ios && !st.standalone) {
        box.append(h("span", { text: "For notifications on iPhone: Share > Add to Home Screen first, then open Index Engine from there." }),
          h("button", { class: "btn ghost small", type: "button", onclick: later }, "Not now"));
      } else return;
      box.hidden = false;
    }).catch(() => {});
    return box;
  }

  /** Activity for the 24 h | 7 d control: /api/activity when the dashboard has it, else rebuilt from the state. */
  async function todayActivity(days) {
    const v = S.view.__today;
    const hit = v.activity[days];
    if (hit && Date.now() - hit.at < 60000) return hit.data;
    const r = await todayJson(`/api/activity?days=${days}`);
    const data = r.ok && r.body && r.body.totals ? { ...r.body, source: "api" } : TodayModel.activityFromState(S.st, days, Date.now());
    v.activity[days] = { at: Date.now(), data };
    return data;
  }

  function todayDid() {
    const v = S.view.__today;
    const grid = h("div", { class: "kpi-grid" }, ...Array.from({ length: 6 }, () => h("span", { class: "skeleton", style: { minHeight: "76px" } })));
    const foot = h("div", { class: "foot" });
    const seg = h("div", { class: "seg", role: "group", "aria-label": "Period" });
    const fill = async () => {
      for (const b of seg.children) b.setAttribute("aria-pressed", String(Number(b.dataset.days) === v.days));
      const data = await todayActivity(v.days);
      const health = todaySetting("engine_health", null);
      grid.replaceChildren(...TodayModel.tiles(data, health).map((t) => h("a", { class: "kpi-tile", href: t.href, title: t.title || null },
        h("span", { class: `v ${t.tone || ""}`, text: t.value }), h("span", { class: "l" }, h("b", { text: t.label }),
          t.sub ? h("span", { class: t.subTone || "", text: ` · ${t.sub}` }) : null))));
      foot.textContent = data.source === "api" ? `Since ${new Date(data.from).toLocaleString([], { weekday: "short", hour: "2-digit", minute: "2-digit" })}. Each number opens its list; Undo lives there.`
        : "Counted from the approval queues and the recent runs. Each number opens its list; Undo lives there.";
    };
    for (const [days, label] of [[1, "24 h"], [7, "7 d"]]) {
      seg.append(h("button", { type: "button", "data-days": String(days), "aria-pressed": String(v.days === days), onclick: () => { v.days = days; fill(); } }, label));
    }
    fill().catch((e) => { foot.textContent = `Could not load: ${e.message}`; });
    return h("section", { class: "card did", "aria-labelledby": "did-h" },
      h("div", { class: "sec-head" }, h("h2", { id: "did-h", text: "What the engine did" }), h("span", { class: "spacer" }), seg), grid, foot);
  }

  function todaySites(cards, now) {
    const v = S.view.__today;
    if (!S.summary || !(S.summary.sites || []).length) {
      return h("section", { class: "card sites" }, h("div", { class: "sec-head" }, h("h2", { text: "Sites" })),
        h("div", { class: "empty-state" }, h("div", { class: "es-t", text: "No results uploaded yet." }), h("div", { class: "small", text: "They appear after the engine's first run." })));
    }
    const rows = IndexGuide.siteHealth(S.summary, S.st, now, { tables: S.sites });
    const shown = v.sitesAll ? rows : rows.slice(0, 3);
    const chev = () => svg("svg", { class: "chev", viewBox: "0 0 20 20", "aria-hidden": "true" }, svg("path", { d: "m8 5 5 5-5 5", fill: "none", stroke: "currentColor", "stroke-width": "1.8", "stroke-linecap": "round" }));
    const spark = (points) => {
      const p = TodayModel.sparkPath(points);
      if (!p) return h("span", { class: "spark", "aria-hidden": "true" });
      return svg("svg", { class: `spark ${p.down ? "down" : ""}`, viewBox: "0 0 64 20", width: "64", height: "20", "aria-hidden": "true" },
        svg("path", { class: "area", d: p.area }), svg("path", { class: "line", d: p.line }));
    };
    const toneOf = { bad: "s-bad", warn: "s-warn", ok: "s-ok", new: "s-none", paused: "s-none" };
    return h("section", { class: "card sites", "aria-labelledby": "sites-h" },
      h("div", { class: "sec-head" }, h("h2", { id: "sites-h", text: "Websites to watch" }), h("span", { class: "muted small", text: "Highest risk first" })),
      h("div", {}, ...shown.map((r) => h("a", { class: "list-row", href: r.next.href || `#/site/${encodeURIComponent(r.site)}`,
        "aria-label": `${r.site}: ${r.chip}. Next: ${r.next.label}` },
        h("span", { class: `dot s-${r.state}`, "aria-hidden": "true" }),
        h("span", { class: "lr-main" }, h("span", { class: "lr-title", text: r.site }),
          h("span", { class: "lr-sub" }, h("span", { class: `chip ${toneOf[r.state]}`, text: r.chip }), h("span", { text: r.next.label }))),
        spark(r.spark), chev()))),
      rows.length > shown.length ? h("div", { class: "pager" }, h("a", { class: "btn", href: "#/sites" }, `All ${rows.length} websites`)) : null,
      h("div", { class: "foot", text: "Each row opens its next step. The line is clicks on Google and Bing: the last two 28-day periods, or the last 28 days where the daily series is loaded." }));
  }

  function todayHow() {
    const on = todaySetting("autonomous", false) === true;
    const optOut = todaySetting("strict_opt_out", []);
    const named = Array.isArray(optOut) ? optOut : [];
    const li = (t) => h("li", { text: t });
    const toggle = async (btn) => {
      if (!on && !confirm("Turn on Autonomous mode?\n\nYour PC will apply internal links and content cleanups without waiting for your click, " +
        `on the sites you opted out of strict treatment in Settings, within ${todaySetting("touches_per_site_per_week", 3)} changes per site per week, 48 hours apart. ` +
        "Every change is backed up, verified and can be undone. Every other site stays manual. Prunes always wait for you.")) return;
      btn.disabled = true;
      try { await api.post("/api/settings", { autonomous: !on }); await loadAll(); toast(on ? "Autonomous mode off: changes wait for your approval again." : "Autonomous mode on. Your PC acts on its next tick (within 10 minutes)."); render(); }
      catch (e) { btn.disabled = false; toast(e.message); }
    };
    return h("details", { class: "card how" },
      h("summary", {}, h("span", { text: "How autonomy works" }), h("span", { class: `chip ${on ? "s-ok" : "s-none"}`, text: on ? "On" : "Off" })),
      h("p", { class: "small muted", text: on ? `Your PC finds, fixes and verifies on its own${named.length ? ` on ${named.join(", ")}` : ", on no site yet (every site is strict until you name it in Settings)"}, within ${todaySetting("touches_per_site_per_week", 3)} changes per site per week.`
        : "Off: the engine measures, submits and proposes, and waits for your approval before it changes a post." }),
      h("div", { class: "grid" },
        h("div", {}, h("b", { text: "Always, every 10 minutes or daily" }), h("ul", { class: "small" },
          li("Finds every URL, audits it, reads Google's and Bing's verdicts and traffic"),
          li("Submits new and changed indexable pages to Bing, IndexNow, sitemaps and feeds"),
          li("Detects a site Google stopped showing, and builds the prune plan"),
          li("Updates itself after the tests pass on your PC"))),
        h("div", {}, h("b", { text: on ? "Now also without your click" : "With Autonomous mode, without your click" }), h("ul", { class: "small" },
          li("Adds the best internal links (anchor already in the text)"),
          li("Cuts automated-content scaffolding: numbered template sections, leftovers, boilerplate repeated on 5+ posts"),
          li("Per site: a daily cap, a one-a-day canary until a cut is verified live, and a stop after 2 failures"))),
        h("div", {}, h("b", { text: "Never on its own" }), h("ul", { class: "small" },
          li("Noindexing, redirecting, merging or deleting pages: the prune queue is yours"),
          li("Sections about sources, safety or disclosures, and anything on gearuptofit unless you include it"),
          li("Writing or rewriting text, titles or claims"),
          li("Requesting indexing in Search Console, or Google's Indexing API")))),
      h("div", { class: "row" }, h("button", { class: `btn ${on ? "" : "primary"}`, type: "button", onclick: (e) => toggle(e.currentTarget) }, on ? "Turn off" : "Turn on"),
        h("a", { class: "btn", href: "#/settings" }, "Caps and options")));
  }

  async function view() {
    if (!S.st) return h("div", { class: "card empty-state" }, h("div", { class: "es-t", text: "Could not load the dashboard's data." }),
      h("button", { class: "btn", type: "button", onclick: () => location.reload() }, "Try again"));
    const now = Date.now();
    S.view.__today ||= { days: 1, all: false, sitesAll: false, requestsAll: false, activity: {} };
    const v = S.view.__today;
    const hit = v.activity[v.days];
    const all = IndexGuide.needsYou(S.summary, S.st, hit ? hit.data : null, now);
    v.model = typeof ActionsUI === "object" && typeof ActionModel === "object" && S.summary ? ActionsUI.model(all) : null;
    // What the owner dismissed or snoozed in Actions (or from a card's Evidence here) leaves Today and its counts too.
    const cards = v.model ? ActionModel.visibleNeeds(v.model, all) : all;
    const vd = IndexGuide.verdict(S.summary, S.st, now, cards);
    // Do not surface dismissed/snoozed recommendations again in the growth panel.
    // Exclude the whole owner inbox, including priorities that were grouped under one decision.
    const inboxKeys = new Set(all.map(c => c.key));
    const priorities = IndexGuide.priorities(S.summary, S.st, now).filter(p => {
      if (inboxKeys.has(p.key)) return false;
      const decision = v.model && ActionModel.cardFor(v.model, p);
      return !decision || !decision.hidden;
    });
    const m = TodayModel.commandCenter(S.summary, S.st, cards, priorities, now);
    const header = h("div", { class: "cc-heading" }, h("div", {}, h("span", { class: "cc-eyebrow", text: "INDEX ENGINE / GROWTH OS 2" }),
      h("h1", { text: "Command center" }), h("p", { text: "Search performance, autonomous work and decisions in one place." })),
      h("div", { class: "cc-heading-actions" }, h("span", { class: `chip ${m.freshness.fresh ? "s-ok" : "s-warn"}`, text: m.freshness.text }),
        h("a", { class: "btn primary", href: "#/settings" }, "Autopilot settings")));
    return h("div", { class: "cc-home" }, header, todayVerdict(vd, now), ccMetrics(m),
      h("div", { class: "cc-columns" },
        h("div", { class: "cc-stack" }, ccAnalytics(m), ccMissions(m)),
        h("div", { class: "cc-stack" }, todayNeeds(cards), todaySites(cards, now),
          h("section", { class: "card cc-results" }, h("span", { class: "cc-eyebrow", text: "Evidence" }),
            h("h2", { text: "Autopilot & results" }), h("p", { class: "muted small cc-copy", text: "Review measured outcomes separately from activity. Attribution requires adequate evidence." }),
            h("div", { class: "cc-result-links" }, h("a", { class: "btn primary", href: "#/results" }, "Measured results"),
              h("a", { class: "btn", href: "#/runs" }, "Run health"))))),
      ccFold("Recent activity & automation policy", "activity", () => [todayDid(), todayHow(), todayNudge()]),
      m.routine.length ? ccFold(`Optional follow-ups (${m.routine.length})`, "routine", () => {
        const optional = m.routine.filter(c => !c.look), look = m.routine.filter(c => c.look);
        return [...optional.map(todayCard), look.length ? todayLook(look) : null];
      }) : null);
  }

  /** A placeholder with the page's shape, shown while data loads. */
  function todaySkeleton() {
    return h("div", { class: "today", "aria-busy": "true" }, h("span", { class: "skeleton card sk-verdict" }),
      h("div", { class: "today-col" }, ...[0, 1, 2].map(() => h("span", { class: "skeleton card sk-card" }))));
  }

  return { view, skeleton: todaySkeleton, openSheet, undoToast, openPruneSheet, act: todayAct };
})();

/** The Today screen. The router calls it for "#/". */
async function viewToday() { return TodayUI.view(); }

if (typeof module !== "undefined") module.exports = TodayModel;
