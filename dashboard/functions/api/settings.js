// Engine settings the owner can change. The engine reads them at the start of every run.
//
// A page posts only the keys it changed, plus _expected: {key: updated_at | null}, the version of each key it was drawn
// from (null: the key was not set). When any of them changed since (another phone or tab saved first), nothing is
// written and the answer is 409 {error: 'changed elsewhere', current: {key: {value, updated_at}}}, so a stale form can
// never silently undo a pause or a switch made elsewhere. The check and the write are one SQL statement.
import { handle, HttpError, json, now, readJson, SITE_RE } from "../../lib/http.js";

const DOMAIN_RE = /^(?=.{4,80}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}$/;
const HHMM_RE = /^([01]\d|2[0-3]):[0-5]\d$/;
const NOTIFY_KINDS = new Set(["engine_silent", "engine_back", "daily_run_missing", "run_failed", "high_alerts", "digest"]);

const isHHMM = (v) => typeof v === "string" && HHMM_RE.test(v);
const isBool = (v) => typeof v === "boolean";
const siteList = (max) => (v) => Array.isArray(v) && v.length <= max && v.every((s) => typeof s === "string" && SITE_RE.test(s));

const VALIDATE = {
  sites_disabled: siteList(50),
  submit_paused: isBool,
  manual_queue_per_site: (v) => Number.isInteger(v) && v >= 0 && v <= 50,
  manual_queue_total: (v) => Number.isInteger(v) && v >= 0 && v <= 50,
  inspect_max_per_site: (v) => v === null || (Number.isInteger(v) && v >= 0 && v <= 2000),
  daily_run_time: isHHMM,
  fresh_check: isBool,
  link_autopilot: isBool,
  links_per_site_per_day: (v) => Number.isInteger(v) && v >= 0 && v <= 10,
  cleanups_per_site_per_day: (v) => Number.isInteger(v) && v >= 0 && v <= 30,
  prunes_per_site_per_day: (v) => Number.isInteger(v) && v >= 0 && v <= 5,  // engine/prune.py MAX_PER_DAY (noindex incident, Dec 2026)
  holdout_pct: (v) => Number.isInteger(v) && v >= 0 && v <= 30,
  // One weekly touch budget per site shared by links, cleanups and prunes, 48 h apart at least (engine/pacing.py).
  touches_per_site_per_week: (v) => Number.isInteger(v) && v >= 0 && v <= 4,
  touch_spacing_hours: (v) => Number.isInteger(v) && v >= 48 && v <= 336,
  // Every site is strict (owner's click on every change) until named here.
  strict_opt_out: siteList(50),
  autonomous: isBool,
  // Websites added from the dashboard (plain domain names); the engine adds them to its site list on the next tick.
  sites_extra: (v) => Array.isArray(v) && v.length <= 100 && v.every((s) => typeof s === "string" && DOMAIN_RE.test(s)),
  autonomous_strict_sites: isBool,
  auto_update: isBool,
  // Sites still measured but never changed (links, cleanups, prunes); undo requests still run.
  writes_paused_sites: siteList(50),
  // Run the scheduled task without a console window (pythonw.exe); the engine switches back if that stops working.
  run_hidden: isBool,
  // Retry Google inspections that failed for a passing reason on idle ticks.
  google_retry: isBool,
  // Where the engine may run (lib/runner.js): 'off' = only the PC; 'standby' = a hosted runner is the PC's fallback;
  // 'primary' = the hosted runner runs and the PC is the fallback. And whether a runner that lost the lease is refused.
  runner_hosted: (v) => ["off", "standby", "primary"].includes(v),
  runner_fencing: (v) => ["observe", "enforce"].includes(v),
  // Phone notifications from the dashboard's watchdog.
  notify_enabled: isBool,
  notify_quiet_hours: (v) => v === null || (v && typeof v === "object" && !Array.isArray(v) &&
    Object.keys(v).length === 2 && isHHMM(v.from) && isHHMM(v.to)),
  notify_digest_time: isHHMM,
  notify_kinds: (v) => Array.isArray(v) && v.length <= NOTIFY_KINDS.size && new Set(v).size === v.length &&
    v.every((k) => NOTIFY_KINDS.has(k)),
};

const isObj = (v) => v !== null && typeof v === "object" && !Array.isArray(v);

function cleanExpected(e) {
  if (e === undefined) return {};
  if (!isObj(e) || Object.keys(e).length > 50) throw new HttpError(400, "invalid _expected");
  for (const [k, v] of Object.entries(e)) {
    if (!Object.hasOwn(VALIDATE, k)) throw new HttpError(400, `unknown setting ${k} in _expected`);
    if (v !== null && !(typeof v === "string" && v.length <= 40)) throw new HttpError(400, `invalid _expected for ${k}`);
  }
  return e;
}

// One condition that holds only while every expected key still has the version the page was drawn from.
function guard(expected) {
  const sql = [], args = [];
  for (const [k, v] of Object.entries(expected)) {
    if (v === null) { sql.push("NOT EXISTS (SELECT 1 FROM settings WHERE key = ?)"); args.push(k); }
    else { sql.push("EXISTS (SELECT 1 FROM settings WHERE key = ? AND updated_at = ?)"); args.push(k, v); }
  }
  return { sql: sql.length ? sql.join(" AND ") : "1", args };
}

export const onRequestPost = handle(async ({ request, env }) => {
  const body = await readJson(request);
  if (!isObj(body)) throw new HttpError(400, "expected an object");
  const { _expected, ...values } = body;
  const expected = cleanExpected(_expected);
  for (const [k, v] of Object.entries(values)) {
    if (!Object.hasOwn(VALIDATE, k)) throw new HttpError(400, `unknown setting ${k}`);
    if (!VALIDATE[k](v)) throw new HttpError(400, `invalid value for ${k}`);
  }
  const t = now();
  const keys = Object.keys(values);
  if (!keys.length) return json({ ok: true, saved: 0, updated_at: t });
  const rows = {};
  for (const k of keys) rows[k] = JSON.stringify(values[k]);
  const g = guard(expected);
  // The guard's subqueries do not depend on the row, so SQLite evaluates them once, before the first row is written.
  const write = env.DB.prepare(
    `INSERT INTO settings (key, value, updated_at) SELECT j.key, j.value, ? FROM json_each(?) AS j WHERE ${g.sql}
     ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at`
  ).bind(t, JSON.stringify(rows), ...g.args);
  const watched = [...new Set([...keys, ...Object.keys(expected)])];
  const [res, current] = await env.DB.batch([
    write,
    env.DB.prepare("SELECT key, value, updated_at FROM settings WHERE key IN (SELECT value FROM json_each(?))").bind(JSON.stringify(watched)),
  ]);
  if ((res.meta.changes || 0) === 0) {
    const cur = {};
    for (const k of Object.keys(expected)) cur[k] = { value: null, updated_at: null };
    for (const r of current.results) {
      if (!Object.hasOwn(expected, r.key)) continue;
      let value = null;
      try { value = JSON.parse(r.value); } catch { /* unreadable: reported as null */ }
      cur[r.key] = { value, updated_at: r.updated_at };
    }
    return json({ error: "changed elsewhere", current: cur }, 409);
  }
  return json({ ok: true, saved: keys.length, updated_at: t });
});
