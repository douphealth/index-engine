// aeo-ui.js: AI answer readiness, an estimate from each page's HTML, and the llms.txt check (engine/aeo.py).
//   * Growth, "AI answer readiness (estimate)": per site, pages scored, the median, the three bands, pages worth a look,
//     flags and the llms.txt state, from summary.sites[].aeo.
//   * Growth, "Observed AI activity": nothing is measured yet, and it says so with no numbers.
//   * A site's page, "AI answers": the pages worth a look with what each misses (hover a chip for the evidence), crawler
//     access, and the llms.txt check with a corrected preview to copy by hand, from the site's 'aeo' part.
// The engine never publishes llms.txt, so nothing here offers to. Text only through ctx.h, existing CSS classes only.
(function () {
  "use strict";
  const str = (v) => (v === null || v === undefined ? "" : String(v));
  const num = (v) => (v === null || v === undefined || v === "" || !Number.isFinite(Number(v)) ? null : Number(v));
  const fmt = (n) => (num(n) === null ? "–" : num(n).toLocaleString("en-US"));
  const plural = (n, one, many) => `${fmt(n)} ${num(n) === 1 ? one : many || `${one}s`}`;
  const obj = (v) => (v && typeof v === "object" && !Array.isArray(v) ? v : null);
  const list = (v) => (Array.isArray(v) ? v : []);
  const path = (u) => { try { return new URL(u).pathname; } catch { return str(u); } };
  const day = (iso) => { const t = Date.parse(str(iso)); return Number.isFinite(t) ? new Date(t).toISOString().slice(0, 10) : ""; };
  const NOT_SCORED = "Not scored yet: pages are scored as the audit reads them (within 7 days)";
  const NOT_MEASURED_WHY = "No AI crawler or referral data is read yet";

  // What each signal checks, in the owner's words (engine/aeo.py SIGNALS).
  const SIGNAL = {
    A1: "Short opening answer", A2: "Says what it is", A3: "Answers questions", A4: "Lists or tables",
    B1: "Links to trusted sources", B2: "Sources for its numbers", B3: "Sources section",
    C: "Uses the searchers' words", D1: "Named author", D2: "Date shown", D3: "Own images",
    E1: "Readable structured data", E2: "Page type in structured data", E3: "Clear headings", claims: "Claims to verify"
  };
  const FLAG = {
    unsourced_stats: "numbers without a source", future_schema_dates: "a future date", foreign_site_schema: "names another of your sites",
    team_author: "a team or website as author", trust_claims: "claims to verify"
  };
  const LLMS = {
    file: "Found", html: "The address shows a web page, not the file", missing: "None on the site", error: "Could not be read"
  };

  /** One line about a site's llms.txt from the summary: its state and what is wrong with it. */
  function llmsLine(l) {
    if (!obj(l)) return "Not checked yet";
    const parts = [LLMS[l.kind] || "Unknown"];
    if (num(l.noindex_listed)) parts.push(`lists ${plural(l.noindex_listed, "noindexed page")}`);
    if (num(l.broken_listed)) parts.push(`lists ${plural(l.broken_listed, "page")} that do not open`);
    if (num(l.missing_top) && l.kind === "file") parts.push(`misses ${plural(l.missing_top, "well-visited page")}`);
    return parts.join("; ");
  }

  function flagsText(flags) {
    const f = obj(flags) || {};
    const on = Object.keys(FLAG).filter((k) => num(f[k]) > 0).map((k) => `${FLAG[k]} ${fmt(f[k])}`);
    return on.length ? on.join(" · ") : "None";
  }

  /** Growth: the readiness estimate per site. */
  function readiness(ctx) {
    const h = ctx.h;
    const sites = list(ctx.sites);
    const head = h("div", { class: "stack" }, h("h2", { text: "AI answer readiness (estimate)" }),
      h("p", { class: "muted small", text: "Scored from each page's HTML: how easily an answer engine can quote it. Not a measurement of AI citations." }));
    const scored = sites.filter((s) => obj(s.aeo) && num(s.aeo.pages_scored) > 0);
    if (!scored.length) return h("div", { class: "card stack" }, head, h("div", { class: "empty", text: NOT_SCORED }));
    const row = (s) => {
      const a = obj(s.aeo);
      if (!a || !(num(a.pages_scored) > 0)) {
        return h("tr", {}, h("td", { text: s.site }), h("td", { class: "muted small", colspan: "5", text: NOT_SCORED }),
          h("td", { class: "small", text: llmsLine(a && a.llms) }));
      }
      const b = obj(a.bands) || {};
      const waiting = num(a.pages_without_features);
      return h("tr", {}, h("td", { text: s.site }),
        h("td", { class: "n", title: waiting ? `${plural(waiting, "page")} not read by the audit yet` : null,
          text: fmt(a.pages_scored) + (waiting ? ` (+${fmt(waiting)} waiting)` : "") }),
        h("td", { class: "n", title: "Median estimate, out of 100", text: fmt(a.median) }),
        h("td", { class: "n small", title: "Weak (under 40) / partial (40 to 69) / strong (70 and up)",
          text: `${fmt(b.weak)} / ${fmt(b.partial)} / ${fmt(b.strong)}` }),
        h("td", { class: "n", title: "Pages scoring under 50 with 100 or more search impressions", text: fmt(a.worth_a_look_n) }),
        h("td", { class: "small", text: flagsText(a.flags) }),
        h("td", { class: "small", text: llmsLine(a.llms) }));
    };
    return h("div", { class: "card stack" }, head,
      h("div", { class: "tablewrap" }, h("table", {},
        h("thead", {}, h("tr", {}, ...["Site", "Pages scored", "Median", "Weak / partial / strong", "Worth a look", "Flags", "llms.txt"]
          .map((x, i) => h("th", { class: i >= 1 && i <= 4 ? "n" : null, text: x })))),
        h("tbody", {}, ...sites.map(row)))),
      h("p", { class: "muted small", text: "Open a site for the pages worth a look and what each one misses." }));
  }

  /** Growth: what AI crawlers and AI answers actually did. Nothing reads that yet, so no number is shown. */
  function observed(ctx) {
    const h = ctx.h;
    const why = list(ctx.sites).map((s) => obj(s.aeo) && obj(s.aeo.observed)).find((o) => o && o.why);
    const text = `Not measured: ${str(why && why.why) || NOT_MEASURED_WHY}`;
    return h("div", { class: "card stack" }, h("h2", { text: "Observed AI activity" }),
      h("p", { class: "muted small", text: "Visits from AI crawlers and from links in AI answers, kept apart from the estimate above." }),
      h("div", { class: "note small muted", "data-counts": "observed" },
        h("div", { text: `AI crawler visits: ${text}` }), h("div", { text: `Visits from AI answers: ${text}` })));
  }

  function chips(h, page) {
    const ev = obj(page.evidence) || {};
    return list(page.failed).map((k) => h("span", { class: "chip s-warn", title: str(ev[k]) || null, text: SIGNAL[k] || str(k) }));
  }

  function worthTable(h, a, site) {
    const rows = list(a.worth_a_look);
    if (!rows.length) return h("p", { class: "muted small", text: "No page scores under 50 with 100 or more search impressions." });
    return h("div", { class: "stack" }, h("h3", { text: "Pages worth a look" }),
      h("p", { class: "muted small", text: "Pages people search for that would be hard to quote. Hover a chip to see what the estimate found." }),
      h("div", { class: "tablewrap" }, h("table", {},
        h("thead", {}, h("tr", {}, ...["Page", "Impressions", "Estimate", "What it misses", "Search words not on the page"]
          .map((x, i) => h("th", { class: i === 1 || i === 2 ? "n" : null, text: x })))),
        h("tbody", {}, ...rows.map((p) => h("tr", {},
          h("td", {}, h("a", { href: `#/site/${encodeURIComponent(site)}?q=${encodeURIComponent(path(p.url))}`, text: str(p.title) || path(p.url) || "/" })),
          h("td", { class: "n", text: fmt(p.impr) }),
          h("td", { class: "n", text: fmt(p.score) }),
          h("td", { class: "small" }, ...chips(h, p)),
          h("td", { class: "small", text: list(p.missing_terms).map((t) => (Array.isArray(t) ? `${str(t[0])} (${fmt(t[1])})` : str(t))).join(", ") || "–" })))))));
  }

  function accessLine(h, acc) {
    const a = obj(acc);
    if (!a) return null;
    const parts = [];
    const blocked = Object.entries(obj(a.pages_blocked) || {}).filter(([, n]) => num(n) > 0);
    if (!a.robots_read) parts.push("robots.txt not read yet");
    else if (blocked.length) parts.push("robots.txt keeps " + blocked.map(([bot, n]) => `${bot} out of ${plural(n, "page")}`).join(", "));
    else parts.push(`robots.txt lets every search and AI-answer crawler read the ${plural(a.pages_checked, "page")}`);
    const home = list(a.search_blocked);
    if (home.length) parts.push(`home-page check blocked for ${home.join(", ")}`);
    return h("div", { class: `small ${blocked.length || home.length ? "warn" : "muted"}`, text: `Crawler access: ${parts.join("; ")}.` });
  }

  function issueList(h, title, items, show) {
    if (!items.length) return null;
    return h("div", { class: "small" }, h("b", { text: `${title} (${fmt(items.length)})` }),
      h("ul", { class: "small" }, ...items.slice(0, 50).map((x) => h("li", { text: show(x) }))));
  }

  function llmsPanel(h, l, site) {
    const head = h("h3", { text: "llms.txt" });
    if (!obj(l)) return h("div", { class: "stack" }, head, h("p", { class: "muted small", text: "Not checked yet: the next daily run reads it." }));
    const live = obj(l.live) || {};
    const when = day(live.fetched_at);
    const state = `${LLMS[live.kind] || "Unknown"}${when ? `, checked ${when}` : ""}` +
      (live.kind === "file" ? `; lists ${plural(live.links, "page")} of this site` : "");
    const i = obj(l.issues) || {};
    const nodes = [head, h("div", { class: "small", text: state })];
    nodes.push(issueList(h, "Listed but set to noindex", list(i.noindex), path));
    nodes.push(issueList(h, "Listed but do not open", list(i.broken), path));
    nodes.push(issueList(h, "Listed but shown under another address", list(i.canonical_other), path));
    nodes.push(issueList(h, "Listed but redirected", list(i.redirected), (x) => (Array.isArray(x) ? `${path(x[0])} → ${path(x[1])}` : path(x))));
    if (num(i.unknown)) nodes.push(h("div", { class: "small muted", text: `${plural(i.unknown, "listed page")} the engine has not checked.` }));
    if (live.kind === "file") {
      nodes.push(issueList(h, "Well-visited pages it leaves out", list(l.missing), (m) => `${path(m.url)} (${plural(m.clicks, "click")})`));
    }
    const preview = str(l.preview);
    if (preview) {
      const copy = h("button", { class: "btn small", type: "button", onclick: (e) => {
        const btn = e && e.currentTarget;
        try {
          Promise.resolve(globalThis.navigator.clipboard.writeText(preview))
            .then(() => { if (btn) btn.textContent = "Copied"; }, () => { if (btn) btn.textContent = "Copy failed"; });
        } catch { if (btn) btn.textContent = "Copy failed"; }
      } }, "Copy");
      nodes.push(h("div", { class: "small" }, h("b", { text: live.kind === "file" ? "Corrected copy" : "A draft to start from" })),
        h("div", { class: "row small" }, copy, h("span", { class: "muted", text: str(l.note) })),
        h("pre", { class: "code", "data-preview": site, text: preview }));
      if (str(l.diff)) nodes.push(h("details", { class: "why" }, h("summary", { text: "What changes" }), h("pre", { class: "code", text: str(l.diff) })));
    } else if (str(l.note)) {
      nodes.push(h("p", { class: "muted small", text: str(l.note) }));
    }
    return h("div", { class: "stack" }, ...nodes.filter(Boolean));
  }

  /** The site page's 'AI answers' section from the site's aeo part (or the full table, which carries it too). */
  function sitePanelBody(h, part, site) {
    const a = obj(part) && obj(part.aeo);
    if (!a) return [h("div", { class: "empty", text: NOT_SCORED })];
    const b = obj(a.bands) || {};
    const scored = num(a.pages_scored) || 0;
    const head = scored
      ? `Estimate: median ${fmt(a.median)} of 100 across ${plural(scored, "page")} (${fmt(b.weak)} weak, ${fmt(b.partial)} partial, ${fmt(b.strong)} strong).`
      : NOT_SCORED;
    const waiting = num(a.pages_without_features);
    return [h("div", { class: "small", text: head }),
      waiting ? h("div", { class: "small muted", text: `${plural(waiting, "indexable page")} not read by the audit yet.` }) : null,
      scored ? worthTable(h, a, site) : null,
      accessLine(h, a.access),
      llmsPanel(h, a.llms, site)].filter(Boolean);
  }

  function sitePanel(ctx) {
    const h = ctx.h;
    const box = h("div", { class: "stack" }, h("div", { class: "small muted", text: "Loading…" }));
    const fill = (nodes) => { if (typeof box.replaceChildren === "function") box.replaceChildren(...nodes); };
    const card = h("div", { class: "card stack" }, h("h2", { text: "AI answers" }),
      h("p", { class: "muted small", text: "An estimate from each page's HTML of how easily an answer engine can quote it, not a measurement of AI citations." }),
      box);
    if (typeof ctx.loadSite !== "function") fill([h("div", { class: "empty", text: NOT_SCORED })]);
    else {
      card.ready = Promise.resolve().then(() => ctx.loadSite(ctx.site, "aeo"))
        .then((p) => fill(sitePanelBody(h, p, ctx.site)),
          () => fill([h("div", { class: "small muted", text: "Could not be loaded. Reload the page to try again." })]));
    }
    return card;
  }

  globalThis.IEAeo = Object.freeze({ readiness, observed, sitePanel, sitePanelBody, llmsLine, SIGNAL });
  if (globalThis.IEPanels) {
    globalThis.IEPanels.register("growth", "aeo", readiness);
    globalThis.IEPanels.register("growth", "aeo-observed", observed);
    globalThis.IEPanels.register("site", "aeo", sitePanel);
  }
})();
