// One active command across devices. The INSERT, not a prior SELECT, owns deduplication.
import { ageMs, handle, HttpError, humanAge, json, now, parseSeen, readJson, SITE_RE, sweepStuckCommands } from "../../lib/http.js";

const MIN_MS = 60 * 1000;
const ONLINE_MIN = 25;            // a heartbeat this recent means the PC is on and ticking
const BUSY_MIN = 150;             // a busy heartbeat (a run holds the lock) counts for this long
const OFFLINE_NOTE_MIN = 30;      // a run queued after this long without a heartbeat gets a note

function cleanOptions(o = {}) {
  if (!o || typeof o !== "object" || Array.isArray(o)) throw new HttpError(400, "invalid options");
  const out = {};
  if (o.site) {
    if (typeof o.site !== "string" || !SITE_RE.test(o.site)) throw new HttpError(400, "invalid site");
    out.site = o.site;
  }
  for (const k of ["no_submit", "force_audit", "dry_run"]) {
    if (o[k] !== undefined && typeof o[k] !== "boolean") throw new HttpError(400, `invalid ${k}`);
    if (o[k] === true) out[k] = true;
  }
  return out;
}

export const onRequestPost = handle(async ({ request, env }) => {
  const body = await readJson(request);
  if (!body || typeof body !== "object" || Array.isArray(body)) throw new HttpError(400, "expected an object");
  if (body.cancel !== undefined) {
    const id = Number(body.cancel);
    if (!Number.isSafeInteger(id) || id <= 0) throw new HttpError(400, "invalid command id");
    const r = await env.DB.prepare("UPDATE commands SET status = 'cancelled', finished_at = ? WHERE id = ? AND status = 'pending'")
      .bind(now(), id).run();
    return json({ ok: Boolean(r.meta.changes) });
  }
  if (!["run", "doctor"].includes(body.kind)) throw new HttpError(400, "unknown command");
  const options = body.kind === "doctor" ? {} : cleanOptions(body.options);
  if (options.site) {
    const record = await env.DB.prepare("SELECT value FROM settings WHERE key = 'sites_disabled'").first();
    let disabled = [];
    try { disabled = JSON.parse(record?.value || "[]"); } catch { throw new HttpError(503, "Cannot verify site settings"); }
    if (!Array.isArray(disabled)) throw new HttpError(503, "Cannot verify site settings");
    if (disabled.includes(options.site)) throw new HttpError(409, "This website is paused in Settings");
  }
  const seen = parseSeen(await env.DB.prepare("SELECT value FROM settings WHERE key = 'engine_last_seen'").first());
  const age = ageMs(seen.at);
  if (body.kind === "doctor") {
    // A PC in the middle of a long run sends busy heartbeats; the check waits in the queue until the run ends.
    const capabilities = Array.isArray(seen.capabilities) ? seen.capabilities : [];
    const fresh = age <= ONLINE_MIN * MIN_MS || (seen.busy && typeof seen.busy === "object" && age <= BUSY_MIN * MIN_MS);
    if (!capabilities.includes("doctor") || !fresh)
      throw new HttpError(409, "Compatible local engine has not checked in recently; update and start the engine first");
  }
  await sweepStuckCommands(env).run();
  // SQLite evaluates this guard and insert in the same write statement, including concurrent requests.
  const r = await env.DB.prepare(
    "INSERT INTO commands (created_at, kind, options) SELECT ?, ?, ? WHERE NOT EXISTS " +
    "(SELECT 1 FROM commands WHERE status IN ('pending', 'running'))"
  ).bind(now(), body.kind, JSON.stringify(options)).run();
  if (r.meta.changes) {
    const out = { ok: true, id: r.meta.last_row_id, kind: body.kind, status: "pending" };
    if (body.kind === "run" && age > OFFLINE_NOTE_MIN * MIN_MS) {
      out.note = Number.isFinite(age)
        ? `Your PC was last seen ${humanAge(age)} ago; the run starts when it is back`
        : "Your PC has not checked in yet; the run starts when it is back";
    }
    return json(out);
  }
  const pending = await env.DB.prepare("SELECT * FROM commands WHERE status IN ('pending', 'running') ORDER BY id LIMIT 1").first();
  if (pending) return json({ ok: true, command: pending, note: "A " + pending.kind + " command is already queued or running; no duplicate was created" });
  throw new HttpError(409, "Queue changed during the request; refresh before retrying");
});
