// Everything the owner manages, in one call: settings, URL decisions, fixes, command queue, run history,
// alerts and the link, cleanup and prune queues.
//
// The response carries an ETag (the state version kept by migration 0007's triggers). The browser keeps its copy
// (private, no-cache) and asks again with If-None-Match; when nothing changed the answer is an empty 304 that costs
// one row read. The engine's heartbeat is not a change here: /api/status reports it.
//
// A GET never writes: stuck or expired commands and week-old good news are closed by the watchdog cron
// (lib/notify.js runWatchdog, every 15 minutes), so reading the dashboard leaves D1 as it was. The only GETs that write
// are GET /api/engine/state (the engine_last_seen heartbeat) and GET /api/status (status.js caches its counts in
// state_version for the version they were counted at; that UPDATE does not move the version).
import { ago, etagMatches, handle, HOUR_MS, json, stateEtag, stateVersion } from "../../lib/http.js";

const ALERT_COLS = "id, at, site, url, kind, severity, message, acked, resolved_at, resolved_reason";
const OPEN = "acked = 0 AND resolved_at IS NULL";
const FULL_SUMMARIES = 5;           // runs[].summary in full for the newest runs; older ones keep only the totals
const CACHE = { "Cache-Control": "private, no-cache" };

function parse(text, fallback) {
  try { return text ? JSON.parse(text) : fallback; } catch { return fallback; }
}

function runRow(r, i) {
  const summary = parse(r.summary, null);
  const slim = summary && i >= FULL_SUMMARIES ? (summary.totals ? { totals: summary.totals } : null) : summary;
  return { ...r, options: parse(r.options, {}), summary: slim };
}

export const onRequestGet = handle(async ({ request, env }) => {
  const etag = stateEtag(await stateVersion(env).first());
  if (etag && etagMatches(request.headers.get("If-None-Match"), etag)) {
    return new Response(null, { status: 304, headers: { ...CACHE, ETag: etag } });
  }
  const [settings, urls, fixes, commands, runs, high, warn, good, seen, active, proposed, history, cleanups, prunes, actionState, ver2] = await env.DB.batch([
    env.DB.prepare("SELECT key, value, updated_at FROM settings"),
    env.DB.prepare("SELECT url, site, ignored, requested_at, note, updated_at FROM url_state"),
    env.DB.prepare("SELECT * FROM fixes ORDER BY status = 'open' DESC, updated_at DESC"),
    env.DB.prepare("SELECT * FROM commands ORDER BY id DESC LIMIT 25"),
    env.DB.prepare("SELECT id, started_at, finished_at, status, trigger, options, summary, error FROM runs ORDER BY id DESC LIMIT 90"),
    // Alerts: every open urgent one (however old), the open warnings, this week's good news, then the recent history
    // (acknowledged or cleared on its own in the last 14 days).
    env.DB.prepare(`SELECT ${ALERT_COLS} FROM alerts WHERE ${OPEN} AND severity = 'high' ORDER BY at DESC LIMIT 500`),
    env.DB.prepare(`SELECT ${ALERT_COLS} FROM alerts WHERE ${OPEN} AND severity = 'warn' ORDER BY at DESC LIMIT 200`),
    env.DB.prepare(`SELECT ${ALERT_COLS} FROM alerts WHERE ${OPEN} AND severity IN ('good', 'info') ORDER BY at DESC LIMIT 50`),
    env.DB.prepare(`SELECT ${ALERT_COLS} FROM alerts WHERE (acked = 1 OR resolved_at IS NOT NULL) AND COALESCE(resolved_at, at) >= ?
                    ORDER BY COALESCE(resolved_at, at) DESC LIMIT 50`).bind(ago(14 * 24 * HOUR_MS)),
    // Links: what is in flight first, then the proposals (best first), then the newest history. Each part has its own
    // limit, so a long history never pushes proposals or recent results out of the list.
    env.DB.prepare("SELECT * FROM link_proposals WHERE status IN ('approved', 'undo', 'failed', 'undo_failed') ORDER BY updated_at DESC LIMIT 400"),
    env.DB.prepare("SELECT * FROM link_proposals WHERE status = 'proposed' ORDER BY gain DESC, score DESC LIMIT 600"),
    env.DB.prepare("SELECT * FROM link_proposals WHERE status IN ('applied', 'undone', 'rejected') ORDER BY updated_at DESC LIMIT 500"),
    // Cleanup queue: in flight and open first (most words to cut first), then the newest history.
    env.DB.prepare(`SELECT * FROM cleanup_proposals ORDER BY CASE status WHEN 'approved' THEN 0 WHEN 'undo' THEN 0 WHEN 'failed' THEN 1
                    WHEN 'undo_failed' THEN 1 WHEN 'proposed' THEN 2 ELSE 3 END, CASE WHEN status = 'proposed' THEN -words ELSE 0 END,
                    updated_at DESC LIMIT 1500`),
    // Prune queue: in flight first, then open (sites in order), then the newest history.
    env.DB.prepare(`SELECT * FROM prune_proposals ORDER BY CASE status WHEN 'approved' THEN 0 WHEN 'undo' THEN 0 WHEN 'failed' THEN 1
                    WHEN 'undo_failed' THEN 1 WHEN 'proposed' THEN 2 ELSE 3 END, site, updated_at DESC LIMIT 3000`),
    // Dismissed rows are never pruned: past 2000 the newest are the ones kept, so a fresh dismissal always arrives.
    env.DB.prepare("SELECT key, site, status, until, updated_at FROM action_state WHERE status='dismissed' OR until > ? ORDER BY updated_at DESC LIMIT 2000").bind(ago(0)),
    stateVersion(env),
  ]);
  const s = {};
  for (const r of settings.results) s[r.key] = { value: parse(r.value, null), updated_at: r.updated_at };
  const tag = stateEtag(ver2.results[0]);
  return json({
    settings: s,
    url_state: urls.results,
    fixes: fixes.results,
    commands: commands.results.map((c) => ({ ...c, options: parse(c.options, {}) })),
    runs: runs.results.map(runRow),
    alerts: [...high.results, ...warn.results, ...good.results, ...seen.results],
    links: [...active.results, ...proposed.results, ...history.results].map((l) => ({ ...l, auto: l.auto === null ? null : Boolean(l.auto) })),
    cleanups: cleanups.results.map((c) => ({ ...c, sections: parse(c.sections, []), owner_only: Boolean(c.owner_only),
      auto: c.auto === null ? null : Boolean(c.auto) })),
    prunes: prunes.results.map((p) => ({ ...p, evidence: parse(p.evidence, {}) })),
    action_state: actionState.results,
  }, 200, tag ? { ...CACHE, ETag: tag } : {});
});
