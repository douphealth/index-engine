// Quota shared by every runner of this engine (migration 0011): reserve before calling, settle after.
// POST {action: "reserve", id, op, property, day, want, limit, ttl_s}
//   -> {ok, granted}: at most want, and never more than limit - used - reserved - external for that day.
// POST {action: "settle", id, used}                  -> {ok}: the reservation is closed and `used` is counted.
// POST {action: "external", op, property, day, n}    -> {ok}: what sibling engines report they spent (kept as a maximum).
// Reservations a runner never settled expire after ttl_s and count as fully used (the calls may have been made).
// Retrying a reserve with the same id answers the first grant again: it is never counted twice.
import { handle, HttpError, json, now, readJson } from "../../../lib/http.js";

const OPS = ["inspect"];
const PROP_RE = /^(sc-domain:[a-z0-9.-]{3,80}|https?:\/\/[a-z0-9.-]{3,80}\/)$/;
const DAY_RE = /^\d{4}-\d{2}-\d{2}$/;
const ID_RE = /^[A-Za-z0-9_-]{8,64}$/;
const int = (v, lo, hi) => Number.isInteger(v) && v >= lo && v <= hi;

export function expireReservations(env, at = now()) {
  return [
    env.DB.prepare(`UPDATE quota_ledger SET
        used = used + COALESCE((SELECT SUM(granted) FROM quota_reservations r WHERE r.status = 'open' AND r.expires_at <= ?
                                AND r.op = quota_ledger.op AND r.property = quota_ledger.property AND r.day = quota_ledger.day), 0),
        reserved = reserved - COALESCE((SELECT SUM(granted) FROM quota_reservations r WHERE r.status = 'open' AND r.expires_at <= ?
                                AND r.op = quota_ledger.op AND r.property = quota_ledger.property AND r.day = quota_ledger.day), 0),
        updated_at = ?
      WHERE EXISTS (SELECT 1 FROM quota_reservations r WHERE r.status = 'open' AND r.expires_at <= ?
                    AND r.op = quota_ledger.op AND r.property = quota_ledger.property AND r.day = quota_ledger.day)`)
      .bind(at, at, at, at),
    env.DB.prepare("UPDATE quota_reservations SET status = 'expired', used = granted WHERE status = 'open' AND expires_at <= ?").bind(at),
  ];
}

export const onRequestPost = handle(async ({ request, env }) => {
  const b = await readJson(request, 4096);
  if (!b || typeof b !== "object" || Array.isArray(b)) throw new HttpError(400, "expected an object");
  const t = now();
  const runner = String(request.headers.get("X-Runner-Id") || request.headers.get("X-Engine-Host") || "unknown").slice(0, 80);
  const fence = Number(request.headers.get("X-Runner-Fence")) || null;
  if (b.action === "reserve" || b.action === "external") {
    if (!OPS.includes(b.op)) throw new HttpError(400, "invalid op");
    if (typeof b.property !== "string" || !PROP_RE.test(b.property)) throw new HttpError(400, "invalid property");
    if (typeof b.day !== "string" || !DAY_RE.test(b.day)) throw new HttpError(400, "invalid day");
  }
  if (b.action === "external") {
    if (!int(b.n, 0, 100000)) throw new HttpError(400, "invalid n");
    await env.DB.prepare(`INSERT INTO quota_ledger (op, property, day, external, updated_at) VALUES (?, ?, ?, ?, ?)
       ON CONFLICT(op, property, day) DO UPDATE SET external = MAX(external, excluded.external), updated_at = excluded.updated_at`)
      .bind(b.op, b.property, b.day, b.n, t).run();
    return json({ ok: true });
  }
  if (b.action === "reserve") {
    if (typeof b.id !== "string" || !ID_RE.test(b.id)) throw new HttpError(400, "invalid id");
    if (!int(b.want, 0, 100000) || !int(b.limit, 0, 100000)) throw new HttpError(400, "invalid want or limit");
    const ttl = int(b.ttl_s, 60, 6 * 3600) ? b.ttl_s : 3 * 3600;
    const exp = new Date(Date.now() + ttl * 1000).toISOString();
    // One transaction: expire lapsed grants, make sure the day's row exists, write the reservation with what is left,
    // and add it to `reserved` once (counted), so a retried id adds nothing.
    const out = await env.DB.batch([
      ...expireReservations(env, t),
      env.DB.prepare("INSERT OR IGNORE INTO quota_ledger (op, property, day, updated_at) VALUES (?, ?, ?, ?)").bind(b.op, b.property, b.day, t),
      env.DB.prepare(`INSERT INTO quota_reservations (id, op, property, day, runner_id, fence, granted, status, created_at, expires_at)
         SELECT ?, op, property, day, ?, ?, MAX(0, MIN(?, ? - used - reserved - external)), 'open', ?, ? FROM quota_ledger
         WHERE op = ? AND property = ? AND day = ? ON CONFLICT(id) DO NOTHING`)
        .bind(b.id, runner, fence, b.want, b.limit, t, exp, b.op, b.property, b.day),
      env.DB.prepare(`UPDATE quota_ledger SET reserved = reserved + (SELECT granted FROM quota_reservations WHERE id = ?), updated_at = ?
         WHERE op = ? AND property = ? AND day = ? AND EXISTS (SELECT 1 FROM quota_reservations WHERE id = ? AND counted = 0 AND status = 'open'
           AND op = ? AND property = ? AND day = ?)`)
        .bind(b.id, t, b.op, b.property, b.day, b.id, b.op, b.property, b.day),
      env.DB.prepare("UPDATE quota_reservations SET counted = 1 WHERE id = ? AND counted = 0").bind(b.id),
      env.DB.prepare("SELECT r.granted, r.status, l.used, l.reserved, l.external FROM quota_reservations r JOIN quota_ledger l USING (op, property, day) WHERE r.id = ?").bind(b.id),
    ]);
    const row = out[out.length - 1].results[0];
    if (!row) throw new HttpError(409, "reservation id belongs to another quota");
    return json({ ok: true, granted: row.status === "open" ? row.granted : 0, status: row.status,
      day_total: { used: row.used, reserved: row.reserved, external: row.external } });
  }
  if (b.action === "settle") {
    if (typeof b.id !== "string" || !ID_RE.test(b.id)) throw new HttpError(400, "invalid id");
    if (!int(b.used, 0, 100000)) throw new HttpError(400, "invalid used");
    const out = await env.DB.batch([
      env.DB.prepare(`UPDATE quota_ledger SET
           reserved = reserved - (SELECT granted FROM quota_reservations WHERE id = ?),
           used = used + MIN(?, (SELECT granted FROM quota_reservations WHERE id = ?)), updated_at = ?
         WHERE (op, property, day) = (SELECT op, property, day FROM quota_reservations WHERE id = ? AND status = 'open')`)
        .bind(b.id, b.used, b.id, t, b.id),
      env.DB.prepare("UPDATE quota_reservations SET status = 'settled', used = MIN(?, granted) WHERE id = ? AND status = 'open' RETURNING id")
        .bind(b.used, b.id),
    ]);
    return json({ ok: out[1].results.length > 0 });
  }
  throw new HttpError(400, "unknown action");
});
