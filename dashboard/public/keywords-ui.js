// keywords-ui.js: search topics on the Growth and site pages (engine/keywords.py, package K).
// Three opportunity kinds with their own cards (split_topic, fan_out, topic_gap), a "Topics" table on each site's page
// (from the site's opportunities part), and a Growth note for sites whose Google clicks are too few to judge
// click-through. Text the searchers typed goes through ctx.h as text only. No timers, no polling: the one fetch is
// ctx.loadSite(site, "opportunities") when a site page with topics is drawn.
(function () {
  "use strict";
  const P = globalThis.IEPanels;
  if (!P) return;
  const STEP = 20;                                   // topics shown, then "Show 20 more"
  const GAP_LINE = "Nothing is created automatically; a new page is your decision.";
  const num = (n) => (n === null || n === undefined || !Number.isFinite(Number(n)) ? "–" : Number(n).toLocaleString());
  const plural = (n, one, many) => `${num(n)} ${Number(n) === 1 ? one : many || `${one}s`}`;
  const path = (u) => { try { return new URL(u).pathname; } catch { return String(u || ""); } };
  const web = (u) => typeof u === "string" && /^https:\/\//i.test(u);
  const quote = (s) => `“${s}”`;
  const share = (x) => `${Math.round(Number(x || 0) * 100)}%`;
  const pos = (p) => (p === null || p === undefined ? "–" : String(Math.round(Number(p))));
  const pageLink = (h, url, title) => (web(url)
    ? h("a", { href: url, target: "_blank", rel: "noopener", text: title || path(url) || "/" })
    : h("span", { text: title || path(url) || "/" }));
  const tip = (h, x) => (x.advice ? h("details", { class: "why" }, h("summary", { text: "What to do" }), h("div", { text: x.advice })) : null);
  const chips = (h, x, ...more) => h("div", { class: "row small", style: { gap: "4px 6px" } },
    h("span", { class: "chip", text: (P.kindLabel(x.kind) || ["Opportunity"])[0] }), ...more);
  const demand = (h, x, extra) => h("div", { class: "small muted",
    text: `${plural(x.impr, "impression")} in about 4 weeks on this topic${extra || ""} · clicks not estimated` });

  P.registerKind("split_topic", "Two pages share one topic",
    "Two or more of your articles each hold a real share of one topic's searches and none reaches the top 3. Engines often rotate between near-equal pages instead of ranking one well.");
  P.registerKind("fan_out", "Searchers ask what the page doesn't say",
    "The page that leads a topic is shown for words it never says, or says only in the text under no heading.");
  P.registerKind("topic_gap", "Topic without its own page",
    "Searchers look for a topic, your best page for it sits beyond position 10, and no page of yours is named for it. Advice only.");

  P.registerCard("split_topic", (x, ctx) => {
    const h = ctx.h;
    const led = x.led || {};
    return h("article", { class: "qcard" }, h("div", { class: "qcard-head" }, h("span", { text: `Topic ${quote(x.head || "")}` })),
      chips(h, x), demand(h, x, ` shared by ${plural((x.pages || []).length, "page")}`),
      ...(x.pages || []).map((p) => h("div", { class: "small" }, pageLink(h, p.url, p.title),
        h("span", { class: "muted tiny", text: `  ${share(p.share)} of the topic · position ${pos(p.pos)} · ${plural(p.n_queries, "search", "searches")}` +
          ((led[p.url] || []).length ? ` · leads ${quote(led[p.url][0])}` : "") }))),
      tip(h, x));
  });

  const words = (h, label, list) => (list && list.length ? h("div", { class: "small" }, h("b", { text: label }),
    ...list.map((m) => h("div", { class: "small" }, h("span", { text: quote(m.word || "") }),
      h("span", { class: "muted tiny", text: `  as in ${quote(m.example_query || "")}, ${plural(m.impr, "impression")}` })))) : null);

  P.registerCard("fan_out", (x, ctx) => {
    const h = ctx.h;
    const read = x.text_read !== false;
    return h("article", { class: "qcard" }, h("div", { class: "qcard-head" }, pageLink(h, x.url, x.title)),
      chips(h, x), demand(h, x, ` (${quote(x.head || "")}), page at about position ${pos(x.pos)}`),
      words(h, read ? "Words the page never says" : "Words the title and main heading never say", x.missing),
      words(h, "In the text but under no heading", x.unheaded),
      x.questions && x.questions.length ? h("div", { class: "small" }, h("b", { text: "Questions searchers ask" }),
        ...x.questions.map((q) => h("div", { class: "small" }, h("span", { text: quote(q.query || "") }),
          h("span", { class: "muted tiny", text: `  position ${pos(q.pos)}, ${plural(q.impr, "impression")}` })))) : null,
      read ? null : h("div", { class: "muted tiny", text: "Text not read for this site: only the title and main heading were compared." }),
      tip(h, x));
  });

  P.registerCard("topic_gap", (x, ctx) => {
    const h = ctx.h;
    const qs = x.queries || [];
    const close = x.closest || {};
    const query = (q) => h("div", { class: "small" }, h("span", { text: quote(q.query || "") }),
      h("span", { class: "muted tiny", text: `  position ${pos(q.pos)}, ${plural(q.impr, "impression")}` }));
    return h("article", { class: "qcard" }, h("div", { class: "qcard-head" }, h("span", { text: quote(x.head || "") })),
      chips(h, x, h("span", { class: "chip", text: x.state === "section_only" ? "Only a section covers it" : "No page covers it" })),
      demand(h, x, `, best page at about position ${pos(x.pos)}`),
      close.url ? h("div", { class: "small" }, h("span", { class: "muted", text: "Closest page: " }), pageLink(h, close.url, close.title),
        h("span", { class: "muted tiny", text: `  position ${pos(close.pos)}` })) : null,
      x.section ? h("div", { class: "small" }, h("span", { class: "muted", text: "Section: " }), h("span", { text: quote(x.section.heading || "") }),
        h("span", { class: "muted", text: " on " }), pageLink(h, x.section.url, path(x.section.url))) : null,
      ...qs.slice(0, 3).map(query),
      qs.length > 3 ? h("details", { class: "why" }, h("summary", { text: plural(qs.length - 3, "more search", "more searches") }), ...qs.slice(3).map(query)) : null,
      h("div", { class: "small", text: GAP_LINE }),
      tip(h, x));
  });

  // A site's topics: the 40 biggest, from its opportunities part, in a collapsible table paged 20 at a time.
  P.register("site", "keywords-topics", (ctx) => {
    const h = ctx.h;
    const o = (ctx.s && ctx.s.opportunities) || null;
    if (!o || !o.topics || typeof ctx.loadSite !== "function") return null;      // an older payload has no topics
    const box = h("div", { class: "stack" });
    const row = (c) => h("tr", {}, h("td", { text: c.head || "" }), h("td", { class: "n", text: num(c.n_queries) }),
      h("td", { class: "n", text: num(c.impr) }), h("td", { class: "page" }, pageLink(h, c.lead, c.lead_title)),
      h("td", { class: "n", text: pos(c.lead_pos) }),
      h("td", { class: "n hide-sm", text: num(c.n_pages || (c.pages || []).length) }));
    Promise.resolve(ctx.loadSite(ctx.site, "opportunities")).then((data) => {
      const list = (((data && data.opportunities) || {}).clusters) || [];
      if (!list.length) return;
      const body = h("tbody", {}, ...list.slice(0, STEP).map(row));
      let shown = Math.min(STEP, list.length);
      const more = h("button", { class: "btn small", type: "button", text: `Show ${Math.min(STEP, list.length - shown)} more`,
        onclick: () => {
          body.append(...list.slice(shown, shown + STEP).map(row));
          shown = Math.min(list.length, shown + STEP);
          if (shown >= list.length) more.remove();
          else more.textContent = `Show ${Math.min(STEP, list.length - shown)} more`;
        } });
      box.append(h("details", { class: "card" },
        h("summary", { text: `Topics: ${plural(o.topics, "group", "groups")} of related searches (${num(o.topics_impr)} impressions in about 4 weeks)` }),
        h("p", { class: "muted small", text: "Searches grouped by the words they share, across your pages and both engines. The biggest " +
          `${list.length} are listed; the leading page holds the most of each topic's impressions.` }),
        h("div", { class: "tablewrap" }, h("table", {},
          h("thead", {}, h("tr", {}, ...["Topic", "Searches", "Impressions", "Leading page", "Its position", "Pages"].map((t, i) =>
            h("th", { class: i === 5 ? "n hide-sm" : i === 0 || i === 3 ? null : "n", text: t })))),
          body)),
        shown < list.length ? more : null));
    }).catch((err) => {
      try { console.error("[keywords] topics could not be loaded", err); } catch { /* no console */ }
      box.append(h("div", { class: "muted small", text: "Topics could not be loaded." }));
    });
    return box;
  });

  // Growth: where the click data is too thin to judge click-through on Google, say so instead of guessing.
  P.register("growth", "keywords-ctr-data", (ctx) => {
    const h = ctx.h;
    const sites = (ctx.sites || []).filter((s) => s && s.opportunities && (s.opportunities.ctr_insufficient || []).includes("google"));
    if (!sites.length) return null;
    return h("div", { class: "card stack" }, h("h2", { text: "Not enough Google clicks to judge click-through" }),
      h("p", { class: "muted small", text: "\"Ranks well, rarely clicked\" needs enough clicks to tell a real shortfall from luck. On these sites Google's searches " +
        "brought too few in the last 4 weeks, so no page is judged there; topics are still listed." }),
      h("ul", { class: "plain small" }, ...sites.map((s) => {
        const o = s.opportunities;
        const n = (o.ctr_clicks || {}).google;
        return h("li", {}, h("b", { text: `${s.site}: ` }),
          h("span", { text: `Not enough Google clicks to judge click-through (${plural(n === undefined ? 0 : n, "click")} in 4 weeks)` }),
          h("span", { class: "muted", text: o.topics ? ` · ${plural(o.topics, "topic")}` : " · no topics yet" }));
      })));
  });
})();
