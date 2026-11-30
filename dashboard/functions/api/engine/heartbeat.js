// The engine's health report, sent at the end of every tick and every 5 minutes while a run holds the PC's lock.
// It keeps the "PC online" signal true during long runs (busy) and says how the last ticks went.
// Body (engine-lifecycle contract): {at, busy: null | {trigger, started_at, stage, pid}, last_tick: {at, outcome, ms,
// error} | null, consecutive_errors, last_ok_full_run_at, runs_7d: {ok, failed, killed, interrupted},
// pending_retries: {google_inspections}, update: {version, last_result, blocked}, pc: {utc_offset_min, boot_at,
// unexpected_shutdowns_7d, db_mb, disk_free_gb, task_action, task_logon}}. Every field may be left out; a field that is
// present must have the right type.
import { engineIdentity, handle, HttpError, json, now, ago, readJson } from "../../../lib/http.js";

const MAX_BYTES = 16 * 1024;
const KEEP_DAYS = 14;

const isObj = (v) => v !== null && typeof v === "object" && !Array.isArray(v);
const isIso = (v) => typeof v === "string" && v.length <= 40 && Number.isFinite(Date.parse(v));
const isInt = (v) => Number.isSafeInteger(v);
const isNum = (v) => typeof v === "number" && Number.isFinite(v);
const isToken = (v) => typeof v === "string" && /^[A-Za-z0-9_.-]{1,40}$/.test(v);
const isStr = (v) => typeof v === "string";                        // the 16 KB cap bounds its length
const or = (...fs) => (v) => fs.some((f) => f(v));
const isNull = (v) => v === null;

// field: check. Nested objects list their own fields.
const SHAPE = {
  at: isIso,
  busy: { nullable: true, fields: { trigger: isToken, started_at: isIso, stage: or(isNull, isStr), pid: isInt } },
  last_tick: { nullable: true, fields: { at: isIso, outcome: isToken, ms: isNum, error: or(isNull, isStr) } },
  consecutive_errors: isInt,
  last_ok_full_run_at: or(isNull, isIso),
  runs_7d: { fields: { ok: isInt, failed: isInt, killed: isInt, interrupted: isInt } },
  pending_retries: { fields: { google_inspections: isInt } },
  update: { fields: { version: or(isNull, isStr), last_result: or(isNull, isStr), blocked: or(isNull, isStr) } },
  pc: { fields: { utc_offset_min: isInt, boot_at: or(isNull, isIso), unexpected_shutdowns_7d: or(isNull, isInt),
    db_mb: isNum, disk_free_gb: isNum, task_action: isToken, task_logon: isToken } },
};

function check(shape, body, where = "") {
  for (const [k, rule] of Object.entries(shape)) {
    if (body[k] === undefined) continue;
    const v = body[k], name = where + k;
    if (typeof rule === "function") {
      if (!rule(v)) throw new HttpError(400, `invalid ${name}`);
    } else if (v === null) {
      if (!rule.nullable) throw new HttpError(400, `invalid ${name}`);
    } else {
      if (!isObj(v)) throw new HttpError(400, `invalid ${name}`);
      check(rule.fields, v, name + ".");
    }
  }
}

async function readBody(request) {
  try {
    return await readJson(request, MAX_BYTES);
  } catch (e) {
    if (e instanceof HttpError && e.status === 413) throw new HttpError(400, "heartbeat too large (at most 16 KB)");
    throw e;
  }
}

export const onRequestPost = handle(async ({ request, env }) => {
  const body = await readBody(request);
  if (!isObj(body)) throw new HttpError(400, "expected an object");
  check(SHAPE, body);
  const t = now();
  const busy = isObj(body.busy) ? body.busy : null;
  const outcome = isObj(body.last_tick) && isToken(body.last_tick.outcome) ? body.last_tick.outcome : null;
  const upsert = "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at";
  await env.DB.batch([
    env.DB.prepare(upsert).bind("engine_health", JSON.stringify({ ...body, received_at: t }), t),
    env.DB.prepare(upsert).bind("engine_last_seen", JSON.stringify({ at: t, ...engineIdentity(request), busy }), t),
    env.DB.prepare("INSERT INTO heartbeats (at, outcome, busy) VALUES (?, ?, ?)").bind(t, outcome, busy ? 1 : 0),
    env.DB.prepare("DELETE FROM heartbeats WHERE at < ?").bind(ago(KEEP_DAYS * 24 * 3600 * 1000)),
  ]);
  return json({ ok: true, received_at: t });
});
