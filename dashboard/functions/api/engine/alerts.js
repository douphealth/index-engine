// The engine pushes new alerts (deduplicated by engine id + time) and the ones that have cleared since:
// {alerts: [{engine_id, at, site, url, kind, severity, message}], resolved: [{engine_id, at, resolved_at, reason}]}.
// A resolved alert stays in the history but no longer counts as open or urgent.
import { handle, HttpError, json, now, readJson } from "../../../lib/http.js";

const SEVERITY = new Set(["high", "warn", "good", "info"]);
const MAX = 500;
const httpUrl = (u) => (typeof u === "string" && /^https?:\/\//i.test(u) ? u.slice(0, 600) : null);   // only real page URLs are stored
const engineKey = (a) => `${Number(a.engine_id)}@${String(a.at).slice(0, 40)}`;
const isIso = (v) => typeof v === "string" && v.length <= 40 && Number.isFinite(Date.parse(v));

export const onRequestPost = handle(async ({ request, env }) => {
  const body = await readJson(request, 512 * 1024);
  if (!body || typeof body !== "object" || Array.isArray(body)) throw new HttpError(400, "expected an object");
  const alerts = body.alerts === undefined ? [] : body.alerts;
  const resolved = body.resolved === undefined || body.resolved === null ? [] : body.resolved;
  if (!Array.isArray(alerts) || alerts.length > MAX) throw new HttpError(400, "alerts must be an array of at most 500");
  if (!Array.isArray(resolved) || resolved.length > MAX) throw new HttpError(400, "resolved must be an array of at most 500");
  const stmts = alerts.filter((a) => a && typeof a === "object").map((a) =>
    env.DB.prepare(
      "INSERT OR IGNORE INTO alerts (engine_key, at, site, url, kind, severity, message) VALUES (?, ?, ?, ?, ?, ?, ?)"
    ).bind(engineKey(a), String(a.at).slice(0, 40), a.site ? String(a.site).slice(0, 80) : null,
      httpUrl(a.url), String(a.kind).slice(0, 40),
      SEVERITY.has(a.severity) ? a.severity : "info", String(a.message).slice(0, 1000))
  );
  // After the inserts, so an alert raised and cleared between two pushes is stored as cleared.
  const closes = [];
  for (const r of resolved) {
    if (!r || !Number.isSafeInteger(Number(r.engine_id)) || r.at === undefined || r.at === null) continue;
    // RETURNING counts the rows closed (D1's meta.changes also counts the state-version trigger's write).
    closes.push(env.DB.prepare("UPDATE alerts SET resolved_at = ?, resolved_reason = ? WHERE engine_key = ? AND resolved_at IS NULL RETURNING id")
      .bind(isIso(r.resolved_at) ? r.resolved_at : now(), r.reason ? String(r.reason).slice(0, 300) : null, engineKey(r)));
  }
  let closed = 0;
  const all = stmts.concat(closes);
  for (let i = 0; i < all.length; i += 50) {
    const res = await env.DB.batch(all.slice(i, i + 50));
    res.forEach((x, j) => { if (i + j >= stmts.length) closed += (x.results || []).length; });
  }
  return json({ ok: true, received: stmts.length, resolved: closed });
});
