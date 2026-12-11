// Small helpers shared by every Pages Function.

export const SECURITY_HEADERS = {
  "X-Content-Type-Options": "nosniff",
  "X-Frame-Options": "DENY",
  "Referrer-Policy": "no-referrer",
  "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
  "Content-Security-Policy":
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; " +
    "frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
};

export function json(data, status = 200, headers = {}) {
  return new Response(JSON.stringify(data), {
    status,
    headers: { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store", ...headers },
  });
}

export function withSecurityHeaders(response) {
  const r = new Response(response.body, response);
  for (const [k, v] of Object.entries(SECURITY_HEADERS)) r.headers.set(k, v);
  return r;
}

// Parse a JSON body, refusing anything larger than `limit` bytes.
export async function readJson(request, limit = 64 * 1024) {
  const len = Number(request.headers.get("Content-Length") || 0);
  if (len > limit) throw new HttpError(413, "body too large");
  const text = await request.text();
  if (text.length > limit) throw new HttpError(413, "body too large");
  try {
    return JSON.parse(text || "{}");
  } catch {
    throw new HttpError(400, "invalid JSON");
  }
}

export class HttpError extends Error {
  constructor(status, message) {
    super(message);
    this.status = status;
  }
}

export function handle(fn) {
  return async (ctx) => {
    try {
      return await fn(ctx);
    } catch (e) {
      if (e instanceof HttpError) return json({ error: e.message }, e.status);
      console.error(e);
      return json({ error: "internal error" }, 500);
    }
  };
}

export const now = () => new Date().toISOString();
export const ago = (ms) => new Date(Date.now() - ms).toISOString();
export const HOUR_MS = 3600 * 1000;

// A run the engine claimed but never reported on (PC switched off, process killed) must not block the queue for ever:
// after this long it is closed as failed so the owner can queue another. A command the PC never picked up expires
// after a day, so a PC that comes back after a long time off does not run a stale request.
export const STUCK_RUN_HOURS = 3;
export const PENDING_EXPIRY_HOURS = 24;
export const MAX_ATTEMPTS = 2;
export function sweepStuckCommands(env) {
  // A claim with a lease (an engine with the runner lease) is judged by it: lapsed and tried fewer than MAX_ATTEMPTS
  // times, it goes back to pending for whichever runner holds the lease next; otherwise it fails. A claim without one
  // (an older engine) keeps the STUCK_RUN_HOURS rule.
  return env.DB.prepare(
    `UPDATE commands SET
       status = CASE WHEN status = 'running' AND lease_until IS NOT NULL AND lease_until < ? AND attempts < ? THEN 'pending' ELSE 'failed' END,
       finished_at = CASE WHEN status = 'running' AND lease_until IS NOT NULL AND lease_until < ? AND attempts < ? THEN NULL ELSE ? END,
       picked_at = CASE WHEN status = 'running' AND lease_until IS NOT NULL AND lease_until < ? AND attempts < ? THEN NULL ELSE picked_at END,
       result = CASE WHEN status = 'pending' THEN 'expired: PC offline'
                     WHEN lease_until IS NOT NULL AND attempts < ? THEN 'retry: the runner that claimed it stopped renewing (' || COALESCE(picked_by, '?') || ')'
                     WHEN lease_until IS NOT NULL THEN 'The runner stopped before finishing, ' || attempts || ' attempts.'
                     ELSE ? END
     WHERE (status = 'running' AND lease_until IS NULL AND picked_at < ?)
        OR (status = 'running' AND lease_until IS NOT NULL AND lease_until < ?)
        OR (status = 'pending' AND created_at < ?)`
  ).bind(now(), MAX_ATTEMPTS, now(), MAX_ATTEMPTS, now(), now(), MAX_ATTEMPTS, MAX_ATTEMPTS,
    `The engine stopped before finishing (no report for ${STUCK_RUN_HOURS} hours).`,
    ago(STUCK_RUN_HOURS * HOUR_MS), now(), ago(PENDING_EXPIRY_HOURS * HOUR_MS));
}

export const SITE_RE = /^[a-z0-9.-]{3,80}$/;

// Who is calling: the engine's host name, version (a git sha) and what it can do, from its request headers.
export function engineIdentity(request) {
  const v = request.headers.get("X-Engine-Version") || "";
  return {
    host: (request.headers.get("X-Engine-Host") || "").slice(0, 80),
    version: /^[0-9a-f]{7,40}$/.test(v) ? v : null,
    capabilities: (request.headers.get("X-Engine-Capabilities") || "").split(",").map((x) => x.trim())
      .filter((x) => ["run", "doctor"].includes(x)),
  };
}

// The engine's last heartbeat ({at, host, version, capabilities, busy}) as stored in settings, or {}.
export function parseSeen(record) {
  try {
    const v = JSON.parse((record && record.value) || "{}");
    return v && typeof v === "object" && !Array.isArray(v) ? v : {};
  } catch {
    return {};
  }
}

// Milliseconds since an ISO time; Infinity when it is missing, invalid or in the future.
export function ageMs(at) {
  const t = Date.parse(at || "");
  const age = Date.now() - t;
  return Number.isFinite(age) && age >= 0 ? age : Infinity;
}

// "12 min", "3 h", "2 days"
export function humanAge(ms) {
  if (!Number.isFinite(ms)) return "a long time";
  const min = Math.round(ms / 60000);
  if (min < 90) return `${min} min`;
  const h = Math.round(ms / HOUR_MS);
  return h < 48 ? `${h} h` : `${Math.round(h / 24)} days`;
}

// /api/state's version: one row kept current by the triggers in migration 0007 (every write to a table /api/state
// returns adds one; the engine heartbeat does not). SHAPE changes when /api/state's response format changes.
const STATE_SHAPE = 2;
export const stateVersion = (env) => env.DB.prepare("SELECT n, epoch, counts_n, counts FROM state_version WHERE id = 1");
export function stateEtag(row) {
  return row && row.epoch ? `"s${STATE_SHAPE}-${row.epoch}-${row.n}"` : null;
}

// Owner decisions on a queue (link, cleanup, prune proposals): move the listed rows that are in one of the `from`
// statuses to `to`, in one statement, and return how many moved. Counted with RETURNING, because D1's meta.changes
// also counts the state-version trigger's write (migration 0007).
export async function transition(env, table, ids, from, to) {
  if (!ids.length) return 0;
  const { results } = await env.DB.prepare(
    `UPDATE ${table} SET status = ?, updated_at = ? WHERE id IN (SELECT value FROM json_each(?))
       AND status IN (SELECT value FROM json_each(?)) RETURNING id`
  ).bind(to, now(), JSON.stringify(ids), JSON.stringify(from)).all();
  return results.length;
}

// Does an If-None-Match header name this ETag (strong or weak)?
export function etagMatches(header, etag) {
  if (!header || !etag) return false;
  return header.split(",").some((t) => t.trim().replace(/^W\//, "") === etag);
}
