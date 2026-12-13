/* Learning loop (package LRN): which model sets the odds and how it did against Google's later verdicts (Plan, inside
   "How estimates work"), and what each kind of change measurably did (Results). Reads only the summary
   (summary.model, summary.results.ledger, summary.experiment); builds every node through ctx.h; no timers, no fetches.
   The words AUC, Brier and ECE appear only inside the "Technical details" disclosures. These are comparisons with
   similar untouched pages, so the text never says a change caused a difference. */
(function () {
  "use strict";
  if (!globalThis.IEPanels) return;
  const MIN_N = 15;                                     // engine/results.py MIN_CALIBRATION
  const MODEL = {
    "base-v1": "Standard",
    "calib-v1": "Standard, calibrated on the last 7 days of Google verdicts",
    "agepost-v1": "Age by page type",
    "agepost-calib-v1": "Age by page type, calibrated",
  };
  const KINDS = [
    ["link", "Internal links the engine added"],
    ["cleanup", "Content cleanups"],
    ["request", "Manual indexing requests"],
    ["prune", "Pages taken out of Google (noindex or redirect)"],
    ["external", "Changes made outside the engine (recorded interventions)"],
  ];
  const H = ["7", "28", "56"];
  const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

  const num = (x) => typeof x === "number" && Number.isFinite(x);
  const fmt = (n) => (num(n) ? Number(n).toLocaleString("en-US") : "–");
  const day = (iso) => {
    const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(iso || ""));
    return m ? `${Number(m[3])} ${MONTHS[Number(m[2]) - 1]} ${m[1]}` : null;
  };
  const pct = (x) => `${Math.round(x * 100)}%`;
  const signed = (v, unit) => `${v > 0 ? "+" : v < 0 ? "-" : ""}${Math.abs(v)}${unit}`;
  const pts = (x) => signed(Math.round(x * 100), " points");
  const rel = (x) => signed(Math.round(x * 100), "%");
  const range = (ci, f) => (Array.isArray(ci) && num(ci[0]) && num(ci[1]) ? ` (90% range ${f(ci[0])} to ${f(ci[1])})` : "");
  const modelName = (name) => MODEL[name] || "a newer model";

  /* ------------------------------------------------------------------ Plan: the model check */
  // The check's baseline is ONE flat guess for every page of every site (the share of all pages indexed before then),
  // not each site's own share (engine/modeleval.py daily, 'baseline' row).
  const FLAT = "a flat guess for every page (the share of all pages indexed before then)";
  function forecastLine(f) {
    if (!f || !num(f.skill) || !num(f.n)) return "Not checked against later verdicts yet.";
    const head = `Checked against ${fmt(f.n)} pages Google judged after ${day(f.cut) || "the last check"}: `;
    const x = Math.round(f.skill * 100);
    const drift = f.drift && f.drift.state === "drift" && typeof f.drift.why === "string" ? ` Warning: ${f.drift.why}.` : "";
    if (f.skill <= 0) return `${head}no better than ${FLAT}${x < 0 ? `, ${-x}% worse` : ""}.${drift}`;
    return `${head}${x}% better than ${FLAT}.${drift}`;
  }

  function candidateLine(c) {
    const name = modelName(c.name);
    switch (c.decision) {
      case "waiting": return `${name}: waiting (${fmt(c.n || 0)} later verdicts so far` +
        `${c.one_site ? ", most of them from one site, so it waits for more days of verdicts" : ""}).`;
      case "confirming": return `${name}: passed a first check; it must pass again on later verdicts before it may replace the live model.`;
      case "rejected": return `${name}: rejected, it did not forecast Google's later verdicts better than the live model.`;
      case "passed_needs_owner": return `${name}: passed, waiting for your approval of the new odds meaning.`;
      case "promoted": return `${name}: promoted on ${day(c.evaluated_at) || "the last check"}.`;
      default: return `${name}: not checked yet.`;
    }
  }

  function technical(h, m) {
    const f = m.forecast, rows = [];
    const r4 = (x) => (num(x) ? x.toFixed(4) : "–");
    const r3 = (x) => (num(x) ? x.toFixed(3) : "–");
    if (f) rows.push(`Live model on ${fmt(f.n)} later verdicts (${fmt(f.indexed)} indexed) from ${f.cut || "–"}: Brier ${r4(f.brier)} ` +
      `against ${r4(f.base_rate_brier)} for one flat rate for all sites, ECE ${r4(f.ece)}, AUC ${r3(f.auc)}, within-site AUC ${r3(f.auc_within_site)}.`);
    if (m.oof) rows.push(`Random 5-fold check on all verdicts: Brier ${r4(m.oof.brier)}, ECE ${r4(m.oof.ece)}.`);
    const live = m.live || {};
    if (live.calibrated && live.calibrator) rows.push(`Calibrator a=${r3(live.calibrator.a)}, b=${r3(live.calibrator.b)} ` +
      `on ${fmt(live.calibrator.n)} verdicts from ${live.calibrator.from || "–"} to ${live.calibrator.to || "–"}.`);
    for (const c of m.shadow || []) {
      rows.push(`${c.name || "–"} (from ${day(c.cut) || "–"}): ${num(c.brier) ? `Brier ${r4(c.brier)}, difference ${num(c.diff) ? c.diff.toFixed(4) : "–"}` +
        ` (${num(c.lo) ? c.lo.toFixed(4) : "–"} to ${num(c.hi) ? c.hi.toFixed(4) : "–"}), ECE ${r4(c.ece)}, AUC ${r3(c.auc)}. ` : ""}${c.reason || ""}`);
    }
    if (!rows.length) return null;
    return h("details", {}, h("summary", { class: "muted tiny", text: "Technical details" }),
      h("ul", { class: "plain tiny" }, ...rows.map((t) => h("li", { text: t }))));
  }

  function planPanel(ctx) {
    const h = ctx.h, m = (ctx.summary && ctx.summary.model) || {};
    if (!m.live && !m.forecast && !(m.shadow || []).length) return null;
    const live = m.live || { name: "base-v1" };
    const since = day(live.since);
    const head = `Live model: ${modelName(live.name)}${since ? ` since ${since}` : ""}.${live.why ? ` ${live.why}` : ""}`;
    const shadow = m.shadow || [];
    return h("div", { class: "stack" },
      h("p", { class: "small", style: { margin: 0 }, text: head }),
      h("p", { class: "small", style: { margin: 0 }, text: forecastLine(m.forecast) }),
      shadow.length ? h("div", { class: "stack" },
        h("p", { class: "muted tiny", style: { margin: 0 }, text: "Other models checked on the same pages, before any of them may replace it:" }),
        h("ul", { class: "plain small" }, ...shadow.map((c) => h("li", { text: candidateLine(c) })))) : null,
      technical(h, m));
  }

  /* ------------------------------------------------------------------ Results: what each action did */
  function cellsOf(led, kind, hz) {
    const kinds = (led && led.kinds) || {};
    const pick = kind === "prune" ? ["prune_noindex", "prune_redirect"] : [kind];
    const out = [];
    for (const k of pick) for (const [metric, c] of Object.entries((kinds[k] || {})[hz] || {})) out.push([k, metric, c || {}]);
    return out;
  }

  const LABEL = { index: true, refetch: true, google_impr: "Google impressions" };
  const labelOf = (kind, metric, hz) => `${kind === "request" ? "requested → " : ""}` + (metric === "index"
    ? `indexed at Google's first look after ${hz} days` : metric === "refetch" ? "Googlebot came back within 7 days" : LABEL[metric]);

  function metricLine(kind, metric, c, hz) {
    const n = fmt(c.n);
    if (metric === "index") {
      const pair = num(c.treated) && num(c.control) ? `${pct(c.treated)} against ${pct(c.control)} for similar pages` : "";
      const what = `${kind === "request" ? "requested → " : ""}indexed at Google's first look after ${hz} days`;
      return `${what}: ${pair}; difference ${num(c.effect) ? pts(c.effect) : "–"}${range(c.ci, pts)} (${n} pages)`;
    }
    if (metric === "refetch") {
      const pair = num(c.treated) && num(c.control) ? `${pct(c.treated)} against ${pct(c.control)} for similar pages` : "";
      return `${kind === "request" ? "requested → " : ""}Googlebot came back within 7 days: ${pair}; difference ` +
        `${num(c.effect) ? pts(c.effect) : "–"}${range(c.ci, pts)} (${n} pages)`;
    }
    const what = { google_impr: "Google impressions", google_clicks: "Google clicks", google_pos: "average position" }[metric];
    if (!what) return null;
    if (metric === "google_pos") return null;               // position moves are shown in the older Results cards
    return `${kind === "request" ? "requested → " : ""}${what}: ${num(c.effect) ? rel(c.effect) : "–"} for the typical page, beyond similar pages` +
      `${range(c.ci, rel)} (${n} pages)${c.site_swing ? `; ${fmt(c.site_swing)} more left out: measured during a site-wide swing` : ""}`;
  }

  function cell(h, led, kind, hz) {
    const cells = cellsOf(led, kind, hz).filter(([, metric]) => metric !== "google_clicks" && metric !== "google_pos");
    const most = Math.max(0, ...cells.map(([, , c]) => (num(c.n) ? c.n : 0)));
    const due = ((led.next_due || {})[kind] || {})[hz];
    // the earliest reading still ahead of this summary (a past due date is a reading waiting for the next run)
    const first = due ? Object.values(due).filter((d) => d && (!led.at || d > led.at)).sort()[0] : null;
    if (most < MIN_N) {
      return h("td", { class: "small" }, h("div", { text: `not enough data yet (${fmt(most)} of ${MIN_N})` }),
        first && most === 0 ? h("div", { class: "muted tiny", text: `first readings from ${day(first)}` }) : null);
    }
    // A metric below MIN_N inside a measured cell says so on its own line instead of vanishing.
    const lines = cells.map(([k, metric, c]) => {
      const enough = num(c.n) && c.n >= MIN_N;
      const t = enough ? metricLine(kind, metric, c, hz)
        : LABEL[metric] ? `${labelOf(kind, metric, hz)}: not enough data yet (${fmt(num(c.n) ? c.n : 0)} of ${MIN_N})` : null;
      if (!t) return null;
      const rebuilt = enough && num(c.reconstructed) && c.reconstructed > 0 ? `; ${fmt(c.reconstructed)} with a reconstructed baseline` : "";
      const mixed = num(c.confounded) && c.confounded > 0 ? `; ${fmt(c.confounded)} left out (another change in the same window)` : "";
      return `${kind === "prune" ? `${k === "prune_noindex" ? "noindex" : "redirect"}: ` : ""}${t}${rebuilt}${mixed}`;
    }).filter(Boolean);
    return h("td", { class: "small" }, ...lines.map((t) => h("div", { text: t })));
  }

  function experimentLines(exp) {
    const NAME = { link: "Internal links", cleanup: "Content cleanups" };
    const out = [];
    for (const k of Object.keys(NAME)) {
      const x = (exp || {})[k];
      if (!x || !x.compliance) continue;
      const ct = x.compliance.treat, ch = x.compliance.hold;
      // The effect divides by the share among the MEASURED pages (compliance_measured); when it differs from the share
      // of every enrolled page, both are said.
      const m = x.compliance_measured || {}, mt = m.treat, mh = m.hold;
      const differs = num(mt) && (Math.round(mt * 100) !== Math.round((num(ct) ? ct : -1) * 100) ||
        Math.round((num(mh) ? mh : 0) * 100) !== Math.round((num(ch) ? ch : 0) * 100));
      const got = (num(ct) ? `${pct(ct)} of the offered pages got the change${num(ch) ? ` (held back: ${pct(ch)})` : ""}` : "no offered page measured yet") +
        (differs ? `; of the pages measured so far, ${pct(mt)}${num(mh) ? ` (held back: ${pct(mh)})` : ""}` : "");
      // Compliance is known before any outcome: a gap under the minimum is said at once, not only once measured.
      const minComp = num(((exp || {})._meta || {}).min_compliance) ? exp._meta.min_compliance : 0.2;
      const gt = num(mt) ? mt : ct, gh = num(mt) ? mh : ch;
      const low = num(gt) && gt - (num(gh) ? gh : 0) < minComp;
      const LOW = "too few offered pages got the change", NONE = "not measured yet";
      let tail;
      if (num(x.cace)) tail = `effect on the pages that got it: ${pts(x.cace)}${range(x.cace_ci, pts)}` +
        `${x.cace_reason ? `; not used yet: ${x.cace_reason}` : ""}.`;
      else if (x.cace_reason === LOW || low) tail = `too few offered pages got the change (${num(gt) ? pct(gt) : "–"}), so it cannot say what the change does yet.`;
      else if (x.cace_reason && x.cace_reason !== NONE) tail = `${x.cace_reason}.`;
      else tail = `not measured yet${x.next ? `; first pages measurable from ${day(x.next)}` : ""}.`;
      out.push(`${NAME[k]}: ${got}; ${tail}`);
    }
    return out;
  }

  function resultsPanel(ctx) {
    const h = ctx.h, S = ctx.summary || {};
    const led = (S.results && S.results.ledger) || null;
    const title = h("h2", { text: "What each action did" });
    const counts = (led && led.counts) || {};
    const any = Object.values(counts).some((c) => c && c.rows);
    if (!led || !any) {
      return h("div", { class: "card stack" }, title, h("p", { class: "muted small", text: "No action measured yet." }));
    }
    const has = (kind) => (kind === "prune" ? counts.prune_noindex || counts.prune_redirect : counts[kind]);
    const rows = KINDS.filter(([kind]) => has(kind)).map(([kind, label]) => {
      const c = kind === "prune" ? { rows: ((counts.prune_noindex || {}).rows || 0) + ((counts.prune_redirect || {}).rows || 0) } : counts[kind];
      return h("tr", {}, h("td", { class: "small" }, h("div", { text: label }), h("div", { class: "muted tiny", text: `${fmt(c.rows)} changes` })),
        ...H.map((hz) => cell(h, led, kind, hz)));
    });
    const sub = led.submissions;
    const subRow = sub && num(sub.share) ? h("tr", {}, h("td", { class: "small", text: "Submissions to IndexNow and Bing" }),
      h("td", { class: "small", colspan: "3", text: `sent (no comparison possible: ${pct(sub.share)} of pages were sent)` })) : null;
    const expLines = experimentLines(S.experiment);
    return h("div", { class: "card stack" }, title,
      h("p", { class: "muted small", text: "Each change is compared with similar pages of the same site that got no change in the same weeks, " +
        "read the same way at fixed times after it. A difference here is a comparison, not proof that the change caused it." }),
      h("div", { class: "tablewrap" }, h("table", {},
        h("thead", {}, h("tr", {}, ...["Change", "After 7 days", "After 28 days", "After 56 days"].map((t) => h("th", { text: t })))),
        h("tbody", {}, ...rows, subRow))),
      h("p", { class: "muted tiny", text: "A reconstructed baseline: the change was made before this record existed, so the page's state " +
        "before it was rebuilt from Google's inspection history." }),
      expLines.length ? h("div", { class: "stack" }, h("h3", { text: "Controlled experiment" }),
        ...expLines.map((t) => h("p", { class: "small", style: { margin: 0 }, text: t }))) : null);
  }

  globalThis.IEPanels.register("plan", "learning-model", planPanel);
  globalThis.IEPanels.register("results", "learning-ledger", resultsPanel);
})();
