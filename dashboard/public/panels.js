// IEPanels: where the v3 area modules (diagnosis-ui.js, aeo-ui.js, keywords-ui.js, value-ui.js, learning-ui.js) add
// their parts to the existing views, without editing app.js. A module registers at load time; app.js asks for a slot's
// nodes while it draws a view, through calls guarded with `globalThis.IEPanels ?`, so the views are unchanged when no
// module (or this file) is loaded.
//
// Slots and what each panel gets (ctx):
//   growth     {summary, sites, h, loadSite}           after the crawler-access card on Growth
//   site       {site, s, summary, h, loadSite, params} after the sections of a site's page
//   siteRow    {site, row, h, loadSite}                at the end of a URL's opened row on a site's page (row: by column)
//   urlDetail  {site, row, h, loadSite}                after the facts of a page opened on Pages
//   plan       {summary, h}                            inside "How estimates work" on Plan
//   results    {summary, h}                            at the end of Results
// Panels of a slot render in id order. One that throws shows a single muted line and never breaks the view.
// registerCard(kind, fn) draws a Growth opportunity of that kind; registerKind(kind, label, explanation) names it.
// No DOM access here at load: every node is built through ctx.h when a view is drawn.
(function () {
  "use strict";
  const SLOTS = Object.freeze(["growth", "site", "siteRow", "urlDetail", "plan", "results"]);
  const panels = new Map(SLOTS.map((s) => [s, new Map()]));
  const cards = new Map();
  const kinds = new Map();

  const failed = (ctx, id, err) => {
    try { console.error(`[panels] ${id} could not be shown`, err); } catch { /* no console */ }
    const h = ctx && typeof ctx.h === "function" ? ctx.h : null;
    if (h) return h("div", { class: "muted small", text: `${id} could not be shown` });
    const node = document.createElement("div");
    node.className = "muted small";
    node.textContent = `${id} could not be shown`;
    return node;
  };
  const nodes = (out) => (Array.isArray(out) ? out.flat(Infinity) : [out]).filter((n) => n !== null && n !== undefined && n !== false);

  function register(slot, id, fn) {
    if (!panels.has(slot)) throw new Error(`IEPanels: unknown slot ${slot}`);
    if (typeof id !== "string" || !id) throw new Error("IEPanels: a panel needs an id");
    if (typeof fn !== "function") throw new Error(`IEPanels: panel ${id} is not a function`);
    if (panels.get(slot).has(id)) throw new Error(`IEPanels: duplicate panel ${id} in ${slot}`);
    panels.get(slot).set(id, fn);
  }

  function render(slot, ctx) {
    const list = panels.get(slot);
    if (!list) return [];
    const out = [];
    for (const id of [...list.keys()].sort()) {
      try {
        out.push(...nodes(list.get(id)(ctx)));
      } catch (err) {
        out.push(failed(ctx, id, err));
      }
    }
    return out;
  }

  function registerCard(kind, fn) {
    if (typeof kind !== "string" || !kind) throw new Error("IEPanels: a card needs a kind");
    if (typeof fn !== "function") throw new Error(`IEPanels: card ${kind} is not a function`);
    if (cards.has(kind)) throw new Error(`IEPanels: duplicate card ${kind}`);
    cards.set(kind, fn);
  }

  function card(kind, item, ctx) {
    const fn = cards.get(kind);
    if (!fn) return null;
    try {
      return fn(item, ctx) || null;
    } catch (err) {
      return failed(ctx, kind, err);
    }
  }

  function registerKind(kind, label, explanation) {
    if (typeof kind !== "string" || !kind || typeof label !== "string" || !label) throw new Error("IEPanels: a kind needs a label");
    kinds.set(kind, [label, typeof explanation === "string" ? explanation : ""]);
  }

  const kindLabel = (kind) => (kinds.has(kind) ? [...kinds.get(kind)] : null);

  globalThis.IEPanels = Object.freeze({ SLOTS, register, render, registerCard, card, registerKind, kindLabel });
})();
