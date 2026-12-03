/* The Decision Center (#/actions) and the card every recommendation shares with Today: one card with what a change
   would gain (unit and confidence, or "Impact not estimated"), the effort, the risk, how fresh its evidence is, where it
   stands up to "verified" (a later inspection; causation unproven), and only the controls its guard rails allow.
   The cards come from ActionModel (actions-model.js); the buttons reuse app.js (queueAct, saveSettings) and today.js
   (the prune sheet, the bottom sheet). Long lists draw only what is on screen (vlist): no timers of their own, so the
   60-second poll in app.js stays the only timer. */
const ActionsUI = (() => {
  const AM = () => globalThis.ActionModel;
  const FAMILY_ICON = { engine: "engine", site: "site", alert: "alert", prune: "prune", cleanup: "cleanup", link: "links", request: "requests",
    growth: "site", content: "setup", technical: "fixes", setup: "setup", aeo: "requests", keyword: "site", revenue: "site", indexation: "requests",
    recovery: "site", other: "alert" };
  const LIFE_TONE = { proposed: "s-none", approved: "s-busy", applied: "s-ok", verified: "s-ok", reverted: "s-none", failed: "s-bad", dismissed: "s-none" };
  const RISK_TONE = { medium: "warn", high: "bad" };
  const SORTS = [["priority", "Priority"], ["impact", "Impact"], ["effort", "Effort"], ["fresh", "Freshest"]];
  const icon = (kind) => {
    const icons = (typeof TodayModel === "object" && TodayModel.ICONS) || {};
    const paths = icons[kind] || icons.alert || [];
    return svg("svg", { class: "ico", viewBox: "0 0 20 20", "aria-hidden": "true" }, ...paths.map((d) => svg("path", { d })));
  };
  const wide = () => typeof matchMedia === "function" && matchMedia("(min-width: 1100px)").matches;
  const decode = (t) => (typeof decodeEntities === "function" ? decodeEntities(String(t || "")) : String(t || ""));
  const when = (iso) => (iso && typeof rel === "function" ? rel(iso) : iso || "");
  const dayText = (iso) => { const t = Date.parse(iso || ""); return Number.isFinite(t) ? new Date(t).toLocaleDateString([], { day: "numeric", month: "short" }) : ""; };

  /* ------------------------------------------------------------------ the model, once per data version and minute */
  let memo = null;
  function model(needs) {
    const now = Date.now();
    const sig = `${typeof signature === "function" ? signature() : ""}|${Math.floor(now / 60000)}`;
    if (!needs && memo && memo.sig === sig && memo.summary === S.summary && memo.st === S.st) return memo.model;
    const m = AM().build(S.summary, S.st, now, needs ? { needs } : {});
    memo = { sig, summary: S.summary, st: S.st, model: m };
    return m;
  }

  /* ------------------------------------------------------------------ a windowed list
     Only the items near the screen are in the page; spacers keep the scroll height. Heights are measured once drawn,
     and kept by item (opts.keyOf) when the list is given new items, so an update does not move what is on screen.
     A passive scroll listener (one frame at most) and a ResizeObserver redraw it; both let go once the list leaves
     the page. */
  function vlist(container, items, renderItem, opts = {}) {
    const est = opts.estimate || 168, over = opts.overscan === undefined ? 6 : opts.overscan, gap = opts.gap === undefined ? 10 : opts.gap;
    const raf = typeof requestAnimationFrame === "function" ? requestAnimationFrame : (f) => setTimeout(f, 16);
    const heights = [], live = new Map(), keyOf = opts.keyOf || null, known = new Map();
    const top = h("div", { class: "vl-pad", "aria-hidden": "true" }), body = h("div", { class: `vl-body ${opts.bodyClass || ""}` });
    const bottom = h("div", { class: "vl-pad", "aria-hidden": "true" });
    container.replaceChildren(top, body, bottom);
    let range = [-1, -1], frame = 0, gone = false, lastWidth = 0, ro = null;
    const viewport = () => (typeof window !== "undefined" && window.innerHeight) || (document.documentElement && document.documentElement.clientHeight) || 900;
    const offsets = () => AM().offsetsOf(heights, items.length, est + gap);
    function measure() {
      let moved = false;
      for (const [i, el] of live) {
        const r = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
        if (r && r.height > 0 && Math.abs((heights[i] || 0) - (r.height + gap)) > 0.5) {
          heights[i] = r.height + gap; moved = true;
          if (keyOf) known.set(keyOf(items[i]), heights[i]);
        }
      }
      return moved;
    }
    function pads(o) {
      top.style.height = `${o[range[0]] || 0}px`;
      bottom.style.height = `${Math.max(0, o[items.length] - o[range[1]] - (range[1] === items.length ? gap : 0))}px`;
    }
    function draw(force) {
      if (gone) return;
      let o = offsets();
      const rect = container.getBoundingClientRect ? container.getBoundingClientRect() : { top: 0 };
      const [a, b] = AM().windowRange(Math.max(0, -rect.top), viewport(), o, over);
      if (force || a !== range[0] || b !== range[1]) {
        range = [a, b];
        for (const i of [...live.keys()]) if (i < a || i >= b) live.delete(i);
        const kids = [];
        for (let i = a; i < b; i++) {
          let el = live.get(i);
          if (!el) { el = renderItem(items[i], i); el.setAttribute("data-vi", String(i)); live.set(i, el); }
          kids.push(el);
        }
        // Only what enters or leaves the window is inserted or removed. An item that stays is never taken out of the
        // page, so it keeps keyboard focus, and maybeRender's "not while typing" guard still sees the note being typed.
        const keep = new Set(kids);
        for (const n of [...body.childNodes]) if (!keep.has(n)) body.removeChild(n);
        let ref = null;
        for (let k = kids.length - 1; k >= 0; k--) {      // from the end: each new item goes before the one after it
          if (kids[k].parentNode !== body) body.insertBefore(kids[k], ref);
          ref = kids[k];
        }
      }
      if (measure()) o = offsets();
      pads(o);
    }
    function seed() {
      heights.length = 0;
      if (keyOf && known.size) for (let i = 0; i < items.length; i++) { const k = known.get(keyOf(items[i])); if (k) heights[i] = k; }
    }
    function schedule() { if (!frame) frame = raf(() => { frame = 0; if (!container.isConnected && container.isConnected !== undefined) return detach(); draw(); }); }
    function detach() {
      gone = true;
      if (typeof window !== "undefined" && window.removeEventListener) window.removeEventListener("scroll", schedule);
      if (ro) ro.disconnect();
    }
    if (typeof window !== "undefined" && window.addEventListener) window.addEventListener("scroll", schedule, { passive: true });
    if (typeof ResizeObserver === "function") {
      ro = new ResizeObserver((entries) => {
        if (!container.isConnected) return detach();
        const w = entries[0] && entries[0].contentRect ? Math.round(entries[0].contentRect.width) : 0;
        if (w && w !== lastWidth) { lastWidth = w; heights.length = 0; known.clear(); schedule(); }
      });
      ro.observe(container);
    }
    draw(true);
    schedule();                    // once in the page: measure against the real scroll position
    return {
      get range() { return range.slice(); },
      update(next) { items = next; seed(); live.clear(); draw(true); },
      redraw(i) { if (live.has(i)) { const el = renderItem(items[i], i); el.setAttribute("data-vi", String(i)); live.get(i).replaceWith(el); live.set(i, el); } schedule(); },
      detach,
    };
  }

  /* ------------------------------------------------------------------ one card */
  function chips(c, compact) {
    const M = AM();
    const f = c.freshness;
    const imp = M.impactText(c.impact);
    const out = [
      h("span", { class: `chip ${c.impact.value === null ? "" : "gain"} ac-impact`, title: c.impact.basis || "", text: imp }),
      c.effort.minutes === null && compact ? null : h("span", { class: "chip ac-effort", title: "Your time; your PC does the rest", text: `⏱ ${c.effort.text}` }),
      compact ? null : h("span", { class: `chip ac-risk ${RISK_TONE[c.risk.level] || ""}`, text: c.risk.text }),
      h("span", { class: `chip ac-fresh ${f.state}`, title: f.source ? `${M.SOURCE_NAME[f.source] || f.source}, ${dayText(f.at)}` : "No dated evidence" },
        h("span", { class: "dot", "aria-hidden": "true" }), M.freshText(f)),
    ];
    return h("div", { class: "ac-chips" }, ...out);
  }
  function lifeChip(c) {
    const M = AM();
    if (c.hidden) {
      return h("span", { class: "chip s-none", text: c.hidden.status === "snoozed" ? `Snoozed until ${dayText(c.hidden.until)}` : c.hidden.via === "url" ? "Page ignored" : "Dismissed" });
    }
    if (c.auto && c.status === "proposed") return h("span", { class: "chip s-busy", text: "Autopilot applies it" });
    if (c.status === "proposed") return null;                          // the "To decide" tab says it already
    return h("span", { class: `chip ${LIFE_TONE[c.status] || "s-none"}`, text: M.LIFECYCLE_LABEL[c.status] || c.status });
  }
  function controlNode(c, x) {
    const cls = `btn ${x.cls || ""}`.trim();
    if (x.href) return h("a", { class: cls, href: x.href, ...(/^https?:/i.test(x.href) ? { target: "_blank", rel: "noopener" } : {}) }, x.label);
    return h("button", { class: cls, type: "button", disabled: x.disabled || null, title: x.reason || null, "data-control": x.id,
      onclick: (e) => act(c, x, e.currentTarget) }, x.label);
  }
  /** The setup card's one line per action (one token change for 8 sites is one line), the optional ones marked. */
  const setupSteps = (actions) => h("ul", { class: "qcard-list" }, ...actions.map((a) => h("li", { "data-action": a.key },
    h("span", { title: a.title, text: a.title }), a.needed ? null : h("span", { class: "chip s-none", text: a.optional ? "optional" : "in progress" }))));
  /** A card. compact (Today): the inbox card's own title, reason and buttons, with the impact, effort and freshness chips
      and an Evidence button; full (#/actions): everything, with the card's own controls. */
  function card(c, opts = {}) {
    const need = opts.need || null;
    const title = need ? need.title : c.title;
    const why = need ? need.why : c.why;
    const tone = need ? `s-${need.severity}` : c.tier === 0 || c.status === "failed" ? "s-bad" : c.family === "alert" || c.kind === "fix" ? "s-warn" : "s-info";
    const site = c && c.site && !(need && need.sites) ? h("span", { class: "chip ac-site", text: c.site }) : null;
    const strictNote = c && c.gate && c.segment === "proposed" && (c.gate.paused || c.gate.ownerOnly)
      ? h("div", { class: "tiny warn ac-gate", text: c.gate.reason }) : null;
    const steps = !opts.compact && c.need && c.need.kind === "setup" && Array.isArray(c.need.actions) && c.need.actions.length ? setupSteps(c.need.actions) : null;
    const v = S.view.__actions || {};
    const open = !opts.compact && v.open === (c && c.key) && wide();
    const controls = opts.compact ? [...(opts.actions || []), c ? h("button", { class: "btn ghost", type: "button", "data-control": "evidence",
      onclick: () => openEvidence(c) }, "Evidence") : null]
      : c.controls.map((x) => controlNode(c, x));
    return h("article", { class: `qcard ac-card ${tone} ${open ? "is-open" : ""}`, "data-key": need ? need.key : c.key, "data-segment": c ? c.segment : null,
      "data-kind": c ? c.family : null },
      h("div", { class: "qcard-top" }, h("span", { class: "qcard-icon", "aria-hidden": "true" }, icon(need ? need.kind : FAMILY_ICON[c.family] || c.kind)),
        h("div", { class: "qcard-body" },
          h("div", { class: "qcard-head" }, h("span", { text: title })),
          opts.compact ? (site ? h("div", { class: "ac-meta" }, site) : null)
            : h("div", { class: "ac-meta" }, site, lifeChip(c), c.label && c.segment === "proposed" ? h("span", { class: "chip", text: c.label }) : null),
          opts.steps || steps ? null : why ? h("div", { class: "qcard-why clamp", title: why, text: why }) : null,
          opts.extra || steps,
          c ? chips(c, opts.compact) : null,
          !opts.compact && c.verification ? h("div", { class: "tiny ac-ver", text: c.verification.label }) : null,
          !opts.compact ? h("div", { class: "tiny muted ac-money", text: AM().moneyText(c.money) }) : null,
          opts.compact ? null : strictNote)),
      h("div", { class: "qcard-actions" }, ...controls.filter(Boolean)));
  }

  /* ------------------------------------------------------------------ what a control does */
  // After every write the model is built again (memo = null), whatever the signature says.
  async function actionPost(c, action, days) {
    const body = { key: c.key, site: c.site || null, action, ...(action === "snooze" ? { days } : {}) };
    const r = await api.post("/api/action", body);
    if (r && Array.isArray(r.action_state)) S.st.action_state = r.action_state;
    memo = null;
    return r;
  }
  /** One page's mark through /api/url. The server keeps the URL as new URL(url).toString(): its answer's url is the row's key. */
  async function urlPost(c, action) {
    const r = await api.post("/api/url", { url: c.url, site: c.site, action });
    if (r && r.url_state) {
      const url = r.url_state.url || c.url;
      const list = S.st.url_state || (S.st.url_state = []);
      const i = list.findIndex((u) => u.url === url);
      if (i >= 0) list[i] = r.url_state; else list.push(r.url_state);
      if (S.urlState) S.urlState.set(url, r.url_state);
    }
    memo = null;
    return r;
  }
  /** Dismiss or snooze: the card's key only, through /api/action. It never ignores the page (which would stop its
      submissions) and never touches a queue row. */
  async function hide(c, x, btn) {
    if (btn) btn.disabled = true;
    try { await actionPost(c, x.id, x.days || 7); }
    catch (e) { if (btn) btn.disabled = false; toast(`Not saved: ${e.message}`, 7000); return; }
    const undo = async () => {
      try { await actionPost(c, "restore"); render(); }
      catch (e) { toast(`Not saved: ${e.message}`, 7000); }
    };
    const msg = x.id === "snooze" ? `Snoozed for ${x.days || 7} days. It is under “Reverted & closed” until then.`
      : "Dismissed. It is under “Reverted & closed”.";
    if (typeof TodayUI === "object") TodayUI.undoToast(msg, undo, 8000); else toast(msg);
    renderChrome();
    render();
  }
  async function restore(c, x, btn) {
    if (btn) btn.disabled = true;
    try { if (x.via === "url") await urlPost(c, "unignore"); else await actionPost(c, "restore"); }
    catch (e) { if (btn) btn.disabled = false; toast(`Not saved: ${e.message}`, 7000); return; }
    toast(x.via === "url" ? "The page is no longer ignored: the engine checks and submits it again." : "Back in the list.");
    render();
  }
  function bulkQuestion(c, x) {
    const q = QUEUES[c.queue.kind], n = x.ids.length, many = plural(n, q.one, q.many);
    const where = c.site ? ` on ${c.site}` : "";
    if (x.action === "approve") return `Approve all ${many}${where}?\n\nYour PC applies up to ${q.cap()} per site a day, with a backup and a check of the live page. Each one can be undone.`;
    if (x.action === "reject") return `${c.queue.kind === "prune" ? "Keep" : "Reject"} all ${many}${where}? They leave the waiting list; Reopen brings one back.`;
    if (x.action === "undo") return `Undo ${many}${where}?\n\nYour PC removes each change and checks the live page.`;
    return `${x.label}${where}?`;
  }
  function act(c, x, btn) {
    if (x.disabled) return null;
    if (x.id === "evidence" || x.id === "review") return openEvidence(c);
    if (x.id === "sheet") return typeof TodayUI === "object" ? TodayUI.openPruneSheet(c.site || "") : null;
    if (x.id === "restore") return restore(c, x, btn);
    if (x.id === "dismiss" || x.id === "snooze") return hide(c, x, btn);
    if (x.via === "queue") {
      if (x.ids.length > 1 && !confirm(bulkQuestion(c, x))) return null;
      return queueAct(c.queue.kind, x.ids, x.action, btn);
    }
    if (x.id === "cta" && x.action) {
      if (x.action === "resume") return (async () => { if (btn) btn.disabled = true; if (await saveSettings({ submit_paused: false }, "Resumed: your PC applies changes again from its next check.")) render(); })();
      if (typeof TodayUI === "object" && TodayUI.act) return TodayUI.act(x.action, c.need || c.guide || c, btn);
    }
    return null;
  }

  /* ------------------------------------------------------------------ evidence: a sheet on a phone, a side pane on a desk */
  function evidenceRows(c) {
    const M = AM(), now = Date.now();
    const rows = c.queue ? c.queue.rows : c.requests || [];
    if (!rows.length) return null;
    const kind = c.queue ? c.queue.kind : "request";
    const shown = rows.slice(0, c.gate && c.gate.ownerOnly ? 50 : 20);
    const vers = c.queue ? c.queue.vers : rows.map(() => null);
    const list = h("ul", { class: "ac-rows" }, ...shown.map((r, i) => {
      const ver = c.queue ? vers[rows.indexOf(r)] : (c.verificationRows || [])[i];
      const v = ["applied", "undo_failed"].includes(r.status) || kind === "request" ? M.verificationOf(kind, r, ver, now) : null;
      const label = decode(r.title) || String(r.url || r.target || "").replace(/^https?:\/\//, "");
      const href = r.url || r.target || null;
      const btns = c.queue ? M.rowButtons(kind, r.status).filter(([a]) => !(a === "approve" && c.gate.paused)).map(([a, text, cls]) => {
        const b = h("button", { class: `btn small ${cls}`, type: "button" }, text);
        b.addEventListener("click", async () => {
          const changed = await queueAct(kind, [r.id], a, b);
          if (changed) b.parentNode.replaceChildren(h("span", { class: "chip s-busy", text: a === "approve" ? "Approved" : a === "reject" ? (kind === "prune" ? "Kept" : "Rejected") : "Saved" }));
        });
        return b;
      }) : [];
      return h("li", {}, h("div", { class: "ac-row-main" },
        href ? h("a", { href, target: "_blank", rel: "noopener", text: label }) : h("span", { text: label }),
        v ? h("div", { class: "tiny muted", text: v.label }) : null,
        r.result ? h("div", { class: `tiny ${/fail/.test(r.status) ? "bad" : "muted"}`, text: r.result }) : null),
      btns.length ? h("div", { class: "ac-row-btns" }, ...btns) : null);
    }));
    return h("div", { class: "stack" }, h("h3", { text: c.gate && c.gate.ownerOnly ? "Each change, one at a time" : `The ${plural(rows.length, kind === "request" ? "page" : QUEUES[kind].one, kind === "request" ? "pages" : QUEUES[kind].many)}` }),
      list, rows.length > shown.length ? h("a", { class: "btn small", href: c.href }, `Open all ${fmt(rows.length)}`) : null);
  }
  function evidenceNode(c) {
    const M = AM();
    const line = (k, v, cls = "", sub = null) => (v ? h("div", { class: `ac-kv ${cls}` }, h("span", { class: "muted", text: k }),
      h("span", {}, v, sub ? h("span", { class: "tiny muted ac-basis", text: sub }) : null)) : null);
    const basis = c.impact.basis ? `${c.impact.basis[0].toUpperCase()}${c.impact.basis.slice(1)}.` : null;
    const items = c.evidence.map((e) => {
      const f = M.freshness(e.at, e.source, Date.now());
      return h("li", { class: `ac-ev ${f.state}` }, h("span", { class: "dot", "aria-hidden": "true" }),
        h("div", {}, h("div", {}, h("b", { text: e.label }), e.value ? ` · ${e.value}` : ""),
          h("div", { class: "tiny muted", text: [M.SOURCE_NAME[e.source] || e.source, e.at ? `${dayText(e.at)} (${when(e.at)})` : "no date"].join(" · ") }),
          e.href ? h("a", { class: "tiny", href: e.href, ...(/^https?:/.test(e.href) ? { target: "_blank", rel: "noopener" } : {}) }, "Open the source") : null));
    });
    return h("div", { class: "stack ac-evidence", "data-evidence": c.key },
      c.why ? h("p", { class: "small", style: { margin: 0 }, text: c.why }) : null,
      h("div", { class: "ac-kvs" },
        line("Impact", M.impactText(c.impact), "", basis),
        line("Money", M.moneyText(c.money)),
        line("Effort", c.effort.text),
        line("Risk", c.risk.text),
        line("Evidence", M.freshText(c.freshness), `ac-fresh-line ${c.freshness.state}`),
        c.verification ? line("Checked", c.verification.label) : null,
        c.gate && c.gate.reason ? line("Guard rail", c.gate.reason, "warn") : c.gate && c.gate.approvalOnly ? line("Guard rail", "Always waits for your click") : null),
      h("h3", { text: "What it rests on" }),
      items.length ? h("ul", { class: "ac-evlist" }, ...items) : h("p", { class: "small muted", text: "No dated evidence: the engine's last upload only." }),
      c.url ? h("a", { class: "small", href: c.url, target: "_blank", rel: "noopener", text: c.url.replace(/^https?:\/\//, "") }) : null,
      evidenceRows(c));
  }
  function openEvidence(c) {
    const v = (S.view.__actions ||= { status: "proposed", kind: "", site: "", sort: "priority", open: "" });
    if (wide() && document.querySelector(".ac-pane")) {
      v.open = c.key;
      paintPane(c);
      for (const el of document.querySelectorAll(".ac-card")) el.classList.toggle("is-open", el.getAttribute("data-key") === c.key);
      return null;
    }
    if (typeof TodayUI !== "object") return null;
    const foot = c.controls.filter((x) => !["evidence", "review", "open"].includes(x.id) && !(x.id === "cta" && x.href === c.href)).map((x) => controlNode(c, x));
    const sheet = TodayUI.openSheet(c.title, evidenceNode(c), [h("button", { class: "btn", type: "button", onclick: () => sheet.close() }, "Close"),
      c.href ? h("a", { class: "btn", href: c.href, onclick: () => sheet.close() }, c.queue ? "Open the queue" : "Open") : null, ...foot].filter(Boolean));
    return sheet;
  }
  function paintPane(c, pane = document.querySelector(".ac-pane")) {
    if (!pane) return;
    if (!c) {
      pane.replaceChildren(h("div", { class: "card empty-state" }, h("div", { class: "es-t", text: "Evidence" }),
        h("div", { class: "small", text: "Choose Evidence on a card to see what it rests on and how fresh it is." })));
      return;
    }
    pane.replaceChildren(h("section", { class: "card stack", "aria-label": `Evidence: ${c.title}` },
      h("div", { class: "sec-head" }, h("h2", { text: c.title })), evidenceNode(c),
      h("div", { class: "qcard-actions" }, ...c.controls.filter((x) => x.id !== "evidence" && x.id !== "review").map((x) => controlNode(c, x)))));
  }

  /* ------------------------------------------------------------------ #/actions */
  function sorted(cards, how) {
    const M = AM();
    const unit = (c) => { const i = M.UNIT_ORDER.indexOf(c.impact.unit); return i < 0 ? 99 : i; };
    const by = {
      impact: (a, b) => (a.impact.value === null) - (b.impact.value === null) || unit(a) - unit(b) || (b.impact.value || 0) - (a.impact.value || 0),
      effort: (a, b) => (a.effort.minutes === null) - (b.effort.minutes === null) || (a.effort.minutes || 0) - (b.effort.minutes || 0),
      fresh: (a, b) => (a.freshness.days === null) - (b.freshness.days === null) || (a.freshness.days || 0) - (b.freshness.days || 0),
    }[how];
    return by ? cards.map((c, i) => [c, i]).sort(([a, ia], [b, ib]) => by(a, b) || ia - ib).map(([c]) => c) : cards;
  }
  function view(params) {
    if (!S.st) return noData();
    const M = AM();
    // The hash's own filters (#/actions?key=..., ?kind=..., ?site=...) apply when it is opened, not on every redraw.
    const fresh = !S.view.__actions || S.shownHash !== location.hash;
    const v = (S.view.__actions ||= { status: "proposed", kind: "", site: "", sort: "priority", open: "" });
    const m = model();
    const asked = fresh && params && params.get("key");
    if (asked) {
      const c = m.byKey.get(asked) || m.cards.find((x) => x.aliases.includes(asked));
      if (c) { v.status = c.segment; v.kind = ""; v.site = ""; v.open = c.key; if (!wide()) setTimeout(() => openEvidence(c), 0); }
    }
    if (fresh && !asked && params) for (const k of ["status", "kind", "site", "sort"]) if (params.get(k) !== null) v[k] = params.get(k);
    if (!M.STATUSES.some(([k]) => k === v.status)) v.status = "proposed";
    if (!SORTS.some(([k]) => k === v.sort)) v.sort = "priority";
    const inSeg = m.cards.filter((c) => c.segment === v.status);
    const families = [...new Set(inSeg.map((c) => c.family))];
    if (v.kind && !families.includes(v.kind)) v.kind = "";
    const sites = [...new Set(inSeg.map((c) => c.site).filter(Boolean))].sort();
    if (v.site && !sites.includes(v.site)) v.site = "";
    const list = sorted(inSeg.filter((c) => (!v.kind || c.family === v.kind) && (!v.site || c.site === v.site)), v.sort);
    const redraw = () => render();
    const pick = (key) => (e) => { v[key] = e.target.value; redraw(); };
    const select = (label, key, options) => h("label", { class: "ac-filter" }, h("span", { class: "visually-hidden", text: label }),
      h("select", { "aria-label": label, onchange: pick(key) }, ...options.map(([val, text]) => h("option", { value: val, selected: val === v[key] || null, text }))));
    const filters = h("div", { class: "ac-filters" },
      select("Kind", "kind", [["", `All kinds (${fmt(inSeg.length)})`], ...families.map((f) => [f, `${M.FAMILY_LABEL[f] || f} (${fmt(inSeg.filter((c) => c.family === f).length)})`])]),
      select("Website", "site", [["", "All websites"], ...sites.map((s) => [s, s])]),
      select("Sort", "sort", SORTS.map(([k, t]) => [k, `Sort: ${t}`])));
    const tabs = seg(M.STATUSES.map(([k, label]) => [k, `${label} ${fmt(m.counts[k])}`]), v.status, (k) => { v.status = k; v.kind = ""; v.site = ""; redraw(); }, "Status");
    tabs.classList.add("ac-status");
    const box = h("div", { class: "ac-list" });
    const EMPTY = { proposed: "Nothing waits for your decision.", approved: "Nothing in progress.", applied: "Nothing applied and waiting for a check.",
      verified: "Nothing verified yet: a change counts as verified once a later Google inspection finds the expected result.",
      closed: "Nothing undone, rejected, dismissed or snoozed." };
    if (list.length) vlist(box, list, (c) => card(c), { estimate: 190, overscan: 6 });
    else box.append(h("div", { class: "card empty-state" }, h("div", { class: "es-t", text: EMPTY[v.status] }),
      v.kind || v.site ? h("button", { class: "btn small", type: "button", onclick: () => { v.kind = ""; v.site = ""; redraw(); } }, "Show every kind and site") : null));
    const pane = h("aside", { class: "ac-pane", "aria-label": "Evidence" });
    const layout = h("div", { class: "ac-layout" }, box, pane);
    const openCard = list.find((c) => c.key === v.open) || (wide() ? list[0] : null);
    if (openCard && wide()) v.open = openCard.key;
    paintPane(wide() ? openCard : null, pane);
    return h("div", { class: "stack ac-page" },
      pageHead("Actions", h("span", { class: "muted small", text: `${plural(m.counts.proposed, "decision")} waiting` })),
      h("p", { class: "muted small", style: { margin: 0 }, text: "Everything the engine recommends, in one list: what it may gain, your time, the risk, and how fresh the evidence is. " +
        "Applied changes move to Verified only after a later Google inspection finds the expected result; that never proves the change caused it." }),
      tabs, filters, layout);
  }

  return { card, vlist, view, model, openEvidence, evidenceNode, act };
})();

/** The Decision Center. The router calls it for "#/actions". */
function viewActions(params) { return ActionsUI.view(params); }
