// value-ui.js (v3 package R): the ranked work and the revenue data, added to Growth and to a site's page through
// IEPanels (panels.js). It reads summary.ranked and summary.revenue (shared contracts 3i and 3j) and draws nothing when
// they are missing (an older engine).
//
// The hard rule of the engine holds here too: money is shown only for an item that carries it (x.money != null), which
// the engine allows only where Google Analytics or the owner's own revenue files report revenue for that site, in that
// site's currency. Everything else is in 'Revenue unknown (clicks)', with the reason. Nothing is ever converted.
// Builds every node through ctx.h (text through textContent), no timers, no fetches, existing CSS classes only.
(function () {
  "use strict";
  const P = globalThis.IEPanels;
  if (!P) return;

  const KIND = {
    close_to_top: "Close to the top", long_tail: "Many small searches, one topic", low_ctr: "Ranks well, rarely clicked",
    index_request: "Ask Google to index it", index_links: "Link to it from related pages",
    index_fix_trust: "Make it more trustworthy", index_differentiate: "Make it different from a similar page",
    index_expand: "Expand the page", recover_equity: "Bring back a page that earned clicks before",
  };
  const IF = { close_to_top: "if it reaches the top 3", long_tail: "if it reaches the top 3", low_ctr: "if it is clicked at the usual rate",
    recover_equity: "if it earns what it did over the last 16 months" };
  const ENGINE = { bing: "Bing", google: "Google" };
  const GA4_STATE = {
    ok: "Connected", no_property: "No property found", ambiguous: "More than one property", no_access: "No access",
    api_disabled: "Switched off", error: "Could not be read",
  };
  const IMPORT_STATE = { imported: "Imported", duplicate: "Already imported", rejected: "Rejected", replaced: "Replaced by a newer file" };
  const RISK = { high: "s-bad", medium: "s-warn", low: "s-ok" };

  const num = (v) => (typeof v === "number" && Number.isFinite(v) ? v : null);
  const clicks = (v) => { const n = num(v); return n === null ? "–" : n < 10 ? String(Math.round(n * 10) / 10) : String(Math.round(n)); };
  const plural = (n, one, many) => `${n} ${n === 1 ? one : many || one + "s"}`;
  const kindLabel = (k) => KIND[k] || ((P.kindLabel(k) || [])[0]) || "Opportunity";
  const condition = (k) => IF[k] || (String(k).startsWith("index_") ? "on Google if it gets indexed" : "if it works");
  const path = (u) => String(u || "").replace(/^https?:\/\/[^/]+/i, "") || "/";
  const ENT = { amp: "&", lt: "<", gt: ">", quot: '"', apos: "'", nbsp: " " };
  const decode = (s) => String(s || "").replace(/&(?:#x([0-9a-f]{1,6})|#(\d{1,7})|([a-z]+));/gi, (m, hex, dec, name) => {
    if (name) return ENT[name.toLowerCase()] || m;
    const n = hex ? parseInt(hex, 16) : parseInt(dec, 10);
    return n > 0 && n < 0x110000 ? String.fromCodePoint(n) : m;
  });
  const effort = (m) => { const n = num(m); return n === null ? null : n >= 60 ? `about ${Math.round(n / 6) / 10} h` : `about ${n} min`; };
  const reason = (why) => String(why || "no revenue data for this site").replace(/^no revenue data:\s*/i, "").replace(/\.$/, "");
  const ymd = (s) => (typeof s === "string" ? s.slice(0, 10) : "");
  const days = (V) => (V.window || {}).days || 90;
  // Imported revenue counts over the days its files cover: say so when that is less than the whole window.
  const covered = (V) => {
    const parts = Object.entries((V && V.coverage) || {}).filter(([, d]) => num(d) !== null && d < days(V));
    return parts.length ? `revenue files: ${parts.map(([s, d]) => `${s} ${d} of ${days(V)} days`).join(", ")}` : "";
  };
  // A known amount never reads as 0: the cents show below 10 and for any amount under 0.50, and an amount under one
  // cent (a value per click) gets the digits it needs. The ends of a range share one format (pass the other end).
  function digits(...vals) {
    const ns = vals.map(num).filter((n) => n !== null).map(Math.abs);
    const top = Math.max(0, ...ns), least = Math.min(Infinity, ...ns.filter((n) => n > 0));
    const d = least < 0.005 ? Math.min(6, Math.ceil(-Math.log10(least)) + 1) : top < 10 || least < 0.5 ? 2 : 0;
    return [Math.min(d, 2), d];
  }
  function money(v, cur, other) {
    const n = num(v);
    if (n === null || typeof cur !== "string" || !/^[A-Z]{3}$/.test(cur)) return null;
    try {
      const [min, max] = digits(n, other);
      return new Intl.NumberFormat(undefined, { style: "currency", currency: cur, minimumFractionDigits: min, maximumFractionDigits: max }).format(n);
    } catch { return null; }
  }
  const sourceChips = (value) => {
    const out = [];
    for (const s of (value && value.sources) || []) {
      const name = s && s.source === "ga4" ? "GA4" : "import";
      if (!out.includes(name)) out.push(name);
    }
    if (value && value.basis === "site_avg") out.push("site average");
    return out;
  };

  function card(x, ctx, why) {
    const { h } = ctx;
    const link = x.url ? h("a", { href: `#/site/${encodeURIComponent(x.site)}?q=${encodeURIComponent(path(x.url))}`, text: decode(x.title) || path(x.url) })
      : h("span", { text: x.query ? `“${x.query}”` : kindLabel(x.kind) });
    const chips = [ENGINE[x.src] ? h("span", { class: "chip", text: ENGINE[x.src] }) : null, h("span", { class: "chip", text: kindLabel(x.kind) }),
      h("span", { class: "chip", text: x.site })];
    const stake = (x.at_stake && num(x.at_stake.clicks)) || 0;
    const risk = RISK[x.risk] ? h("span", { class: `chip ${RISK[x.risk]}`, text: `Risk ${x.risk}: ${plural(stake, "click")} a month at stake` }) : null;
    const strict = x.strict ? h("span", { class: "chip s-warn", text: "Owner's click only" }) : null;
    const range = h("div", {},
      h("b", { class: "good small", text: `+${clicks(x.clicks_lo)}–${clicks(x.clicks_hi)} clicks / 4 wks ${condition(x.kind)}` }),
      h("span", { class: "muted tiny", text: `  about +${clicks(x.gain)}` }));
    let worth = null;
    if (x.money !== null && x.money !== undefined) {
      const lo = money(x.money_lo, x.currency, x.money_hi), hi = money(x.money_hi, x.currency, x.money_lo), mid = money(x.money, x.currency);
      if (mid) {
        worth = h("div", { class: "small" }, h("b", { text: lo && hi ? `${lo}–${hi} / 4 wks` : `${mid} / 4 wks` }),
          h("span", { class: "muted tiny", text: `  about ${mid}` }),
          ...sourceChips(x.value).map((s) => h("span", { class: "chip", text: s })));
      }
    }
    const odds = num(x.p_now) !== null && num(x.p_after) !== null
      ? h("div", { class: "muted tiny", text: `Chance Google indexes it: ${Math.round(x.p_now * 100)}% now, ${Math.round(x.p_after * 100)}% after` }) : null;
    const tail = [effort(x.effort_min) ? `Effort ${effort(x.effort_min)}` : null, x.query && x.url ? `“${x.query}”` : null].filter(Boolean).join(" · ");
    return h("article", { class: "qcard", "data-id": x.id },
      h("div", { class: "qcard-head" }, h("span", { class: "muted tiny", text: `#${x.rank || "–"} ` }), link),
      h("div", { class: "row small", style: { gap: "4px 6px" } }, ...chips, risk, strict),
      range, worth, odds,
      tail ? h("div", { class: "muted tiny", text: tail }) : null,
      why ? h("div", { class: "muted tiny", text: `Revenue unknown: ${reason(why)}.` }) : null);
  }

  function ranked(ctx) {
    const r = ctx.summary && ctx.summary.ranked;
    if (!r || typeof r !== "object") return null;
    const { h } = ctx;
    const sites = ((ctx.summary.revenue || {}).sites) || {};
    const listed = r.listed || {};
    const segments = [];
    for (const [cur, items] of Object.entries(r.money || {})) {
      if (!Array.isArray(items) || !items.length || !/^[A-Z]{3}$/.test(cur)) continue;
      const total = (listed.money || {})[cur];
      segments.push(h("section", { class: "stack", "data-list": `money:${cur}` },
        h("h3", { text: `Worth money (${cur})`, style: { margin: "6px 0 0" } }),
        h("div", { class: "muted small", text: `${items.length}${total > items.length ? ` of ${total}` : ""} items, ranked by the lower end of the money range per hour of work. ` +
          "The value per click comes from revenue Google Analytics or your revenue files reported for that site." }),
        ...items.map((x) => card(x, ctx, null))));
    }
    const list = Array.isArray(r.clicks) ? r.clicks : [];
    segments.push(h("section", { class: "stack", "data-list": "clicks" },
      h("h3", { text: "Revenue unknown (clicks)", style: { margin: "6px 0 0" } }),
      h("div", { class: "muted small", text: list.length
        ? `${list.length}${listed.clicks > list.length ? ` of ${listed.clicks}` : ""} items, ranked by the lower end of the click range per hour of work, then by lower risk. ` +
          "No revenue data backs these, so they show clicks, not money."
        : "Nothing to rank by clicks yet." }),
      ...list.map((x) => card(x, ctx, (sites[x.site] || {}).state === "ok" ? null : (sites[x.site] || {}).why || "no revenue data for this site"))));
    const noEst = num(r.no_estimate);
    return h("div", { class: "card stack" },
      h("h2", { text: "Ranked work", style: { margin: 0 } }),
      h("p", { class: "muted small", text: "Clicks are a 90% range from your site's own click-through by position, if the change works; nothing has measured " +
        "yet how often it does. Money appears only where real revenue data exists, in that site's currency, never estimated or converted." }),
      ...segments,
      noEst ? h("div", { class: "muted tiny", text: `${plural(noEst, "other item")} (pages competing with each other, Bing-only rankings, topics) have no click estimate and are listed above.` }) : null);
  }

  function revenueData(ctx) {
    const rev = ctx.summary && ctx.summary.revenue;
    if (!rev || typeof rev !== "object") return null;
    const { h } = ctx;
    const ga4 = rev.ga4 || {}, values = rev.sites || {};
    const sites = [...new Set([...Object.keys(ga4), ...Object.keys(values)])].sort();
    const tracked = (g) => (g.revenue_tracked === true ? "records revenue" : g.revenue_tracked === false ? "no revenue recorded" : "not checked yet");
    const total = (v) => (v && v.state === "ok" && money(v.revenue, v.currency) ? `${money(v.revenue, v.currency)} from search ${covered(v) ? `on the days your data covers (${covered(v)})` : `in ${days(v)} days`}` : null);
    const rows = sites.map((s) => {
      const g = ga4[s] || {}, v = values[s] || {};
      return h("tr", {},
        h("td", { text: s }),
        h("td", { text: g.state ? GA4_STATE[g.state] || "Could not be read" : "Not looked up yet", title: g.why || null }),
        h("td", { class: "hide-sm", text: g.state === "ok" ? tracked(g) : "–" }),
        h("td", { text: total(v) || (v.state === "zero" ? "none from search" : v.state === "too_little_traffic" ? "too few clicks" : "Revenue unknown") }));
    });
    const imports = (rev.imports || []).map((i) => h("div", { class: "small" },
      h("b", { text: i.name || "file" }),
      h("span", { text: `  ${IMPORT_STATE[i.status] || i.status || ""}` }),
      h("span", { class: "muted tiny", text: [`  ${plural(num(i.rows) || 0, "row")}`, num(i.rejected) ? `${i.rejected} rejected` : null,
        i.day_start ? `${ymd(i.day_start)} to ${ymd(i.day_end)}` : null, i.imported_at ? `read ${ymd(i.imported_at)}` : null].filter(Boolean).join(" · ") }),
      i.status === "rejected" && i.error ? h("div", { class: "bad tiny", text: i.error }) : null));
    return h("details", { class: "card small" },
      h("summary", { class: "muted", text: "Revenue data" }),
      h("p", { text: `Revenue files go in the ${rev.folder || "Index-Engine-Revenue"} folder next to the engine on the PC (CSV or JSON: date, site or ` +
        "page address, amount, currency). The engine reads them on each daily run and never changes them. Google Analytics is read only." }),
      sites.length ? h("div", { class: "tablewrap" }, h("table", {},
        h("thead", {}, h("tr", {}, ...["Site", "Google Analytics", "Revenue in Analytics", "Last 90 days"].map((t, i) =>
          h("th", { class: i === 2 ? "hide-sm" : null, text: t })))),
        h("tbody", {}, ...rows))) : null,
      h("div", { class: "small", text: imports.length ? "Last imports" : "No revenue file imported yet." }),
      ...imports);
  }

  function siteLine(ctx) {
    const v = ((ctx.summary && ctx.summary.revenue) || {}).sites;
    const V = v && v[ctx.site];
    if (!V || !V.state) return null;
    const { h } = ctx;
    let text;
    if (V.state === "ok" && money(V.per_click, V.currency)) {
      const lo = money(V.lo, V.currency, V.hi), hi = money(V.hi, V.currency, V.lo);
      text = `Revenue: about ${money(V.per_click, V.currency)} per search click` + (lo && hi ? ` (90% range ${lo} to ${hi})` : "") +
        `, from ${(V.sources || []).some((s) => s && s.source === "ga4") ? "Google Analytics" : "your revenue files"} ` +
        (covered(V) ? `over the days the data covers (${covered(V)}).` : `over ${days(V)} days.`);
    } else if (V.state === "zero") {
      text = "Revenue: tracked, and none came from search visitors in the last 90 days.";
    } else if (V.state === "too_little_traffic") {
      text = `Revenue: ${(V.why || "too few search clicks to judge a value per click").replace(/\.$/, "")}.`;
    } else {
      text = `Revenue unknown: ${reason(V.why)}.`;
    }
    return h("div", { class: "card small muted", text });
  }

  P.register("growth", "value-1-ranked", ranked);
  P.register("growth", "value-2-revenue", revenueData);
  P.register("site", "value-site", siteLine);
})();
