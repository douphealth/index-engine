// What the engine changed in the last 24 hours or 7 days, per site, and what came of it. D1 only.
// GET /api/activity?days=1|7[&site=<domain>] ->
// {from, to, days,
//  totals: {links: {applied, undone, failed, undo_failed}, cleanups: {...}, prunes: {...}, submitted, indexed_delta, runs: {ok, failed}},
//  sites: [{site, links, cleanups, prunes, submitted, indexed_delta,
//           items: [{kind: 'link'|'cleanup'|'prune', id, url, status, at, auto, result}]}]}
// applied counts changes made in the window (even if undone since); undone, failed and undo_failed count rows that
// reached that status in the window. items: the newest 20 rows per site, each once, with its current status (Undo is
// possible when it is 'applied') and the time of its latest event; url is the page that was changed (for a link, the
// page the link was added to); auto: made by Autonomous mode or the autopilot (true), after the owner's click (false),
// or not known (null, changes from before 30 Nov 2026). submitted sums the runs' summary.submitted_by_site; indexed_delta is the change
// in Google-indexed pages between the first and the last ok run in the window. Both are null when the runs in the
// window do not carry the numbers (never 0 for "unknown").
import { ago, handle, HOUR_MS, HttpError, json, now, SITE_RE } from "../../lib/http.js";

const KINDS = [
  { kind: "link", key: "links", table: "link_proposals", url: "source", auto: "auto" },
  { kind: "cleanup", key: "cleanups", table: "cleanup_proposals", url: "url", auto: "auto" },
  { kind: "prune", key: "prunes", table: "prune_proposals", url: "url", auto: "0" },      // prunes are approval-only
];
const ITEMS = 20;

const zero = () => ({ applied: 0, undone: 0, failed: 0, undo_failed: 0 });

function parse(text) {
  try { return text ? JSON.parse(text) : null; } catch { return null; }
}

function queries(env, from, to, site) {
  const bySite = site ? " AND site = ?" : "";
  const extra = site ? [site] : [];
  const out = [];
  for (const k of KINDS) {
    const cols = `id, site, ${k.url} AS url, status, result, ${k.auto} AS auto`;
    out.push(env.DB.prepare(`SELECT ${cols}, applied_at AS at, 'applied' AS event FROM ${k.table}
                             WHERE applied_at >= ? AND applied_at <= ?${bySite}`).bind(from, to, ...extra));
    out.push(env.DB.prepare(`SELECT ${cols}, updated_at AS at, status AS event FROM ${k.table}
                             WHERE status IN ('undone', 'failed', 'undo_failed') AND updated_at >= ? AND updated_at <= ?${bySite}`)
      .bind(from, to, ...extra));
  }
  out.push(env.DB.prepare("SELECT id, started_at, status, summary FROM runs WHERE started_at >= ? AND started_at <= ? ORDER BY started_at")
    .bind(from, to));
  return out;
}

// Per-site and total submissions and indexed change from the run summaries (oldest run first).
function fromRuns(runs) {
  const submitted = new Map(), first = new Map(), last = new Map();
  let anySubmitted = false, firstTotal = null, lastTotal = null, okRuns = 0;
  const counts = { ok: 0, failed: 0 };
  for (const r of runs) {
    if (r.status === "ok") counts.ok += 1;
    else if (r.status === "failed") counts.failed += 1;
    const s = parse(r.summary);
    if (!s) continue;
    if (s.submitted_by_site && typeof s.submitted_by_site === "object") {
      anySubmitted = true;
      for (const [site, ch] of Object.entries(s.submitted_by_site)) {
        const n = Object.values(ch || {}).reduce((a, v) => a + (Number(v) || 0), 0);
        submitted.set(site, (submitted.get(site) || 0) + n);
      }
    }
    if (r.status !== "ok" || !s.sites || typeof s.sites !== "object") continue;
    okRuns += 1;
    for (const [site, v] of Object.entries(s.sites)) {
      if (!v || !Number.isFinite(v.indexed)) continue;
      if (!first.has(site)) first.set(site, v.indexed);
      last.set(site, v.indexed);
    }
    const total = s.totals && Number.isFinite(s.totals.indexed) ? s.totals.indexed : null;
    if (total !== null) { if (firstTotal === null) firstTotal = total; lastTotal = total; }
  }
  const twoRuns = okRuns >= 2;
  return {
    counts,
    submittedFor: (site) => (anySubmitted ? submitted.get(site) || 0 : null),
    submittedTotal: anySubmitted ? [...submitted.values()].reduce((a, v) => a + v, 0) : null,
    deltaFor: (site) => (twoRuns && first.has(site) ? last.get(site) - first.get(site) : null),
    deltaTotal: twoRuns && firstTotal !== null ? lastTotal - firstTotal : null,
    sites: [...new Set([...submitted.keys(), ...first.keys()])],
  };
}

export const onRequestGet = handle(async ({ request, env }) => {
  const q = new URL(request.url).searchParams;
  const days = Number(q.get("days") || 1);
  if (days !== 1 && days !== 7) throw new HttpError(400, "days must be 1 or 7");
  const site = q.get("site") || null;
  if (site !== null && !SITE_RE.test(site)) throw new HttpError(400, "invalid site");
  const to = now(), from = ago(days * 24 * HOUR_MS);
  const res = await env.DB.batch(queries(env, from, to, site));
  const runs = fromRuns(res[res.length - 1].results);

  const totals = { links: zero(), cleanups: zero(), prunes: zero() };
  const sites = new Map();
  const siteRow = (s) => {
    if (!sites.has(s)) sites.set(s, { site: s, links: zero(), cleanups: zero(), prunes: zero(), submitted: runs.submittedFor(s),
      indexed_delta: runs.deltaFor(s), items: [] });
    return sites.get(s);
  };
  KINDS.forEach((k, i) => {
    const items = new Map();          // one item per row: its current status, at its latest event in the window
    for (const r of [...res[2 * i].results, ...res[2 * i + 1].results]) {
      totals[k.key][r.event] += 1;
      siteRow(r.site)[k.key][r.event] += 1;
      const prev = items.get(r.id);
      if (prev && prev.at >= r.at) continue;
      items.set(r.id, { site: r.site, kind: k.kind, id: r.id, url: r.url, status: r.status, at: r.at,
        auto: r.auto === null || r.auto === undefined ? null : Boolean(Number(r.auto)), result: r.result || null });
    }
    for (const { site: s, ...item } of items.values()) siteRow(s).items.push(item);
  });
  for (const s of runs.sites) if (!site || s === site) siteRow(s);
  const list = [...sites.values()].map((row) => {
    row.items.sort((a, b) => (a.at < b.at ? 1 : a.at > b.at ? -1 : 0));
    row.items = row.items.slice(0, ITEMS);
    return row;
  }).sort((a, b) => (b.items.length - a.items.length) || (a.site < b.site ? -1 : 1));
  return json({
    from, to, days,
    totals: { ...totals,
      submitted: site ? runs.submittedFor(site) : runs.submittedTotal,
      indexed_delta: site ? runs.deltaFor(site) : runs.deltaTotal,
      runs: runs.counts },
    sites: list,
  });
});
