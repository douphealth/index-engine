// The cheap poll (about 1 KB): is the PC alive, how is it doing, has anything in /api/state changed, and how much
// waits for the owner. GET /api/status ->
// {engine_last_seen, engine_health, state_etag, counts: {alerts_high, alerts_warn, prunes_proposed, cleanups_proposed,
//  cleanups_owner_only, links_proposed, strict_waiting, undo_failed, fixes_open}}
// state_etag is the ETag /api/state sends now: fetch /api/state only when it changes. The alert counts include only
// alerts that are neither acknowledged nor cleared. The counts are cached per state version, so a poll with no change
// costs a few row reads.
import { handle, json, stateEtag, stateVersion } from "../../lib/http.js";
import { STRICT_SITES } from "./engine/state.js";

const OPEN = "acked = 0 AND resolved_at IS NULL";
const COUNTS = `SELECT
  (SELECT COUNT(*) FROM alerts WHERE ${OPEN} AND severity = 'high') AS alerts_high,
  (SELECT COUNT(*) FROM alerts WHERE ${OPEN} AND severity = 'warn') AS alerts_warn,
  (SELECT COUNT(*) FROM prune_proposals WHERE status = 'proposed') AS prunes_proposed,
  (SELECT COUNT(*) FROM cleanup_proposals WHERE status = 'proposed') AS cleanups_proposed,
  (SELECT COUNT(*) FROM cleanup_proposals WHERE status = 'proposed' AND owner_only = 1) AS cleanups_owner_only,
  (SELECT COUNT(*) FROM link_proposals WHERE status = 'proposed') AS links_proposed,
  (SELECT COUNT(*) FROM link_proposals WHERE status = 'proposed' AND site IN (SELECT value FROM json_each(?)))
    + (SELECT COUNT(*) FROM cleanup_proposals WHERE status = 'proposed' AND site IN (SELECT value FROM json_each(?))) AS strict_waiting,
  (SELECT COUNT(*) FROM link_proposals WHERE status = 'undo_failed')
    + (SELECT COUNT(*) FROM cleanup_proposals WHERE status = 'undo_failed')
    + (SELECT COUNT(*) FROM prune_proposals WHERE status = 'undo_failed') AS undo_failed,
  (SELECT COUNT(*) FROM fixes WHERE status = 'open') AS fixes_open`;

function parse(text) {
  try { return text ? JSON.parse(text) : null; } catch { return null; }
}

const KEYS = ["alerts_high", "alerts_warn", "prunes_proposed", "cleanups_proposed", "cleanups_owner_only", "links_proposed",
  "strict_waiting", "undo_failed", "fixes_open"];

async function counts(env, row) {
  if (row && row.counts && row.counts_n === row.n) {
    const cached = parse(row.counts);
    if (cached && KEYS.every((k) => Number.isInteger(cached[k]))) return { counts: cached, row };
  }
  // Counted and versioned in one transaction, then cached for that version only (a write since then moved it on).
  const strict = JSON.stringify(STRICT_SITES);
  const [c, ver] = await env.DB.batch([env.DB.prepare(COUNTS).bind(strict, strict), stateVersion(env)]);
  const fresh = c.results[0], now = ver.results[0];
  if (now) {
    await env.DB.prepare("UPDATE state_version SET counts_n = ?, counts = ? WHERE id = 1 AND n = ?")
      .bind(now.n, JSON.stringify(fresh), now.n).run();
  }
  return { counts: fresh, row: now };
}

export const onRequestGet = handle(async ({ env }) => {
  const [seen, ver] = await env.DB.batch([
    env.DB.prepare("SELECT key, value FROM settings WHERE key IN ('engine_last_seen', 'engine_health')"),
    stateVersion(env),
  ]);
  const v = {};
  for (const r of seen.results) v[r.key] = parse(r.value);
  const { counts: n, row } = await counts(env, ver.results[0]);
  return json({
    engine_last_seen: v.engine_last_seen || null,
    engine_health: v.engine_health || null,
    // Without a version row (migration missing) every poll looks like a change, so the page still refreshes.
    state_etag: stateEtag(row) || `"t${Date.now()}"`,
    counts: n,
  });
});
