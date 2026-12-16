// Route views loaded on demand by app.js (loadRoutes / lazyView): every page except the Command Center, the hubs
// and Websites. Built from app.js's own view functions, unchanged; they use app.js's helpers (h, S, api, fmt, ...)
// through the page's shared global scope. Loaded after app.js; nothing here runs until a view is drawn.
(function () {
  "use strict";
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
  const autopilot = (site) => (setting("autonomous", false) === true || setting("link_autopilot", false) === true) && !noAutoWork(site);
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
  const autopilot = setting("link_autopilot", false) === true;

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
  const optOut = form.input("strict_opt_out", { type: "text", placeholder: "none: every site is strict",
    value: (Array.isArray(setting("strict_opt_out", [])) ? setting("strict_opt_out", []) : []).join(", ") },
    (el) => el.value.split(/[\s,]+/).map((x) => x.trim().toLowerCase()).filter(Boolean));
  const touchBudget = number("touches_per_site_per_week", 3, 0, 4);
  const touchGap = number("touch_spacing_hours", 48, 48, 336);
  const cleanCap = number("cleanups_per_site_per_day", 10, 0, 30);
  const pruneCap = number("prunes_per_site_per_day", 25, 0, 100);
  const holdPct = number("holdout_pct", 10, 0, 30);
  const linkCap = number("links_per_site_per_day", 5, 0, 10);
  const autopilot = box("link_autopilot", false);   // off unless turned on (P0 pacing, 16 Dec 2026)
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
      h("div", { class: "muted tiny", text: "Within the weekly budget and the daily caps below. Each change is backed up, verified in WordPress and on the live page, logged, and can be undone. " +
        "Per site, until one cleanup is confirmed gone from the live page, at most one autonomous cleanup runs a day; two failures in a row stop autonomous cleanups on that site for 24 hours and raise an urgent alert. " +
        "It never noindexes, redirects, merges or deletes pages (prunes always wait for you), and never writes text." }),
      field("Sites opted out of strict treatment (comma-separated)", optOut, "Every site is strict until you name it here: no autopilot link and no Autonomous cleanup without your click. Approved changes still apply within the weekly budget."),
      field("Changes per site per week, links + cleanups + prunes together (max 4)", touchBudget, "One budget for every change the engine makes to a site. Your gate is 2-3 a week; 0 pauses all changes."),
      field("Hours between two changes on one site (at least 48)", touchGap, "A second change on the same site waits at least this long."),
      field("Cleanups applied per site per day (max 30)", cleanCap, "Cleanups beyond this wait for the next day. Each one saves and re-dates a post. 0 pauses cleanups."),
      field("Prunes applied per site per day (max 100)", pruneCap, "Noindex and 301 rules from the prune queue. They never apply without your approval, even in Autonomous mode; this only spreads approved ones over days. 0 pauses them."),
      field("Control group: share of pages held back (0 to 30%)", holdPct, "A fixed share of the pages a link or cleanup could go to waits 31 days, so Results can show what the change itself does. 0 switches the experiment off."),
      save()),
    h("div", { class: "card stack" }, h("h2", { text: "Internal links" }),
      field("Links applied per site per day (max 10)", linkCap, "Approved links beyond this wait for a free slot. Keep it low: your portfolio guardrails forbid bulk edits, and every saved post is re-dated. 0 pauses link changes."),
      h("label", { class: "chk" }, autopilot, "Link autopilot: apply the best-ranked link proposals without waiting for approval (off by default; only on sites opted out of strict treatment above)"),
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

  globalThis.IERoutes = Object.freeze({ viewOverview, viewRevival, viewResults, viewGrowth, viewSite, viewPlan, viewLinks, viewAlerts, viewRequests, viewFixes, viewRuns, viewSettings, viewConnections, viewCleanups, viewRecovery, viewRecoveryPages, viewPages });
})();
