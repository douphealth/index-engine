// The watchdog: a Worker cron every 15 minutes (worker-entry.js, wrangler.worker.jsonc) that tells the owner's phone
// what needs them, without the dashboard being open and without any credential leaving the PC:
//   engine_silent      no heartbeat for 40 min (150 min while a run is in progress); once per outage, again at 3 h
//   engine_back        heartbeats resumed after an engine_silent
//   daily_run_missing  no ok daily run (schedule, dashboard or manual) by daily_run_time + 2 h, in the PC's local time
//   run_failed         a run that failed (not a fresh check), including one that stopped before finishing
//   high_alerts        new urgent alerts, batched into one message
//   digest             once a day at notify_digest_time (19:00): the last 24 hours and what waits for the owner
// Quiet hours (notify_quiet_hours, the PC's local time) hold everything back except engine_silent past 3 h; what is
// held goes out when they end, if it still applies. notify_enabled (default on) and notify_kinds (default all) come from
// settings. The watchdog also raises a system alert while the PC is silent (kind engine_offline, closed when it is
// back), acknowledges good news older than a week, closes runs left 'running' for 3 h and checks fixes
// (lib/fixcheck.js).
//
// decide() is pure: snapshot + time + the watchdog's state (settings key notify_state, which is not part of
// /api/state's version) -> what to send and the next state. runWatchdog() reads D1 and KV, calls it and delivers.
import { sweepStuckCommands } from "./http.js";
import { sendNotification } from "./webpush.js";
import { openData, readJson, runFixChecks } from "./fixcheck.js";
import { STRICT_SITES } from "../functions/api/engine/state.js";
import { onRequestGet as activityGet } from "../functions/api/activity.js";

const MIN = 60 * 1000, HOUR = 60 * MIN;
export const SILENT_AFTER = 40 * MIN;          // a tick every 10 minutes: four missed
export const BUSY_SILENT_AFTER = 150 * MIN;    // a run stops itself after 1 h 45 min
export const ESCALATE_AFTER = 3 * HOUR;
const MISSING_GRACE = 2 * HOUR;
const RUN_SLACK = 15 * MIN;                    // a daily run stamped this much before its due time still counts
const BACK_GRACE = 45 * MIN;                   // after an outage the PC needs a moment to start the day's run
const HOLD_MAX = 12 * HOUR;                    // what quiet hours held back and is older than this is dropped
const STUCK_RUN = 3 * HOUR;
export const KINDS = ["engine_silent", "engine_back", "daily_run_missing", "run_failed", "high_alerts", "digest"];
const DAILY_TRIGGERS = new Set(["schedule", "dashboard", "manual"]);
const DEFAULT_RUN_TIME = "10:30";              // engine/config.py DAILY_RUN_TIME
const DEFAULT_DIGEST_TIME = "19:00";
const HHMM = /^([01]\d|2[0-3]):[0-5]\d$/;

const iso = (ms) => new Date(ms).toISOString();
const time = (v) => { const t = Date.parse(v || ""); return Number.isFinite(t) ? t : null; };
const isObj = (v) => v !== null && typeof v === "object" && !Array.isArray(v);
const minutes = (s) => Number(s.slice(0, 2)) * 60 + Number(s.slice(3, 5));
const thousands = (n) => String(n).replace(/\B(?=(\d{3})+(?!\d))/g, ",");
const plural = (n, one, many = `${one}s`) => `${thousands(n)} ${n === 1 ? one : many}`;

// ---- Settings and the PC's clock ---------------------------------------------------------------------------------

export function config(settings = {}) {
  const s = settings || {};
  const q = s.notify_quiet_hours;
  return {
    enabled: s.notify_enabled !== false,
    kinds: new Set(Array.isArray(s.notify_kinds) ? s.notify_kinds : KINDS),
    quiet: isObj(q) && HHMM.test(q.from || "") && HHMM.test(q.to || "") && q.from !== q.to ? q : null,
    digestTime: HHMM.test(s.notify_digest_time || "") ? s.notify_digest_time : DEFAULT_DIGEST_TIME,
    runTime: HHMM.test(s.daily_run_time || "") ? s.daily_run_time : DEFAULT_RUN_TIME,
  };
}

// The PC's UTC offset in minutes from its heartbeat, else the last one seen; null when never reported.
export function utcOffset(engineHealth, state) {
  const pc = isObj(engineHealth) && isObj(engineHealth.pc) ? engineHealth.pc : null;
  // An engine from before BE-5 sends its default block ({utc_offset_min: 0, db_mb: 0, disk_free_gb: 0, ...}) when it
  // could not read the PC's facts: that 0 is no offset, and taking it moved quiet hours to UTC for that cron run.
  const placeholder = pc && pc.utc_offset_min === 0 && !Number(pc.db_mb) && !Number(pc.disk_free_gb);
  const v = pc && !placeholder ? pc.utc_offset_min : undefined;
  if (Number.isInteger(v) && Math.abs(v) <= 14 * 60) return v;
  return state && Number.isInteger(state.utc_offset_min) ? state.utc_offset_min : null;
}

const localDate = (ms, offset) => iso(ms + offset * MIN).slice(0, 10);
const localMinutes = (ms, offset) => { const d = new Date(ms + offset * MIN); return d.getUTCHours() * 60 + d.getUTCMinutes(); };

// The UTC instant of HH:MM on the PC's local date of `ms` (shifted by `days`).
function localAt(ms, offset, hhmm, days = 0) {
  const d = new Date(ms + offset * MIN);
  return Date.UTC(d.getUTCFullYear(), d.getUTCMonth(), d.getUTCDate() + days) + (minutes(hhmm) - offset) * MIN;
}

export function inQuietHours(ms, offset, quiet) {
  if (!quiet) return false;
  const m = localMinutes(ms, offset), a = minutes(quiet.from), b = minutes(quiet.to);
  return a < b ? m >= a && m < b : m >= a || m < b;
}

// "10:30" today, "29 Nov 22:12" another day (the PC's local time; "UTC" when its offset is unknown).
function clock(ms, now, offset) {
  const tz = offset === null ? 0 : offset;
  const d = new Date(ms + tz * MIN), hm = d.toISOString().slice(11, 16);
  const day = localDate(ms, tz) === localDate(now, tz) ? hm
    : `${d.getUTCDate()} ${["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"][d.getUTCMonth()]} ${hm}`;
  return offset === null ? `${day} UTC` : day;
}

// "45 min", "2 h 10 min", "3 days"
export function span(ms) {
  const m = Math.max(0, Math.round(ms / MIN));
  if (m < 90) return `${m} min`;
  if (m < 48 * 60) return m % 60 ? `${Math.floor(m / 60)} h ${m % 60} min` : `${m / 60} h`;
  return `${Math.round(m / 1440)} days`;
}

// The most recent digest time at or before now: {key: its local date, at}.
export function digestSlot(now, offset, hhmm) {
  let at = localAt(now, offset, hhmm);
  if (at > now) at = localAt(now, offset, hhmm, -1);
  return { key: localDate(at, offset), at };
}

// Is a digest to be sent now (so its numbers are worth reading)? Not during quiet hours: it waits for them to end.
export function digestDue(state, now, settings, offset) {
  const c = config(settings), tz = offset === null ? 0 : offset;
  if (!c.enabled || !c.kinds.has("digest") || inQuietHours(now, tz, c.quiet)) return false;
  const slot = digestSlot(now, tz, c.digestTime);
  return (state || {}).digest_slot !== slot.key && now - slot.at < HOLD_MAX;
}

// ---- The rules ---------------------------------------------------------------------------------------------------

// Is the engine silent? From its last heartbeat (engine_last_seen) and, for engines that send no busy heartbeat, a
// run still 'running' that started at or after that heartbeat. -> null when the engine was never seen.
export function engineCheck(snapshot, now) {
  const seen = snapshot.engine_last_seen;
  const seenAt = isObj(seen) ? time(seen.at) : null;
  if (seenAt === null) return null;
  let busySince = null, stage = null;
  if (isObj(seen.busy)) {
    busySince = time(seen.busy.started_at) ?? seenAt;
    stage = typeof seen.busy.stage === "string" ? seen.busy.stage : null;
  } else {
    const run = (snapshot.runs || []).find((r) => r.status === "running" && (time(r.started_at) ?? 0) >= seenAt - 10 * MIN);
    if (run) busySince = time(run.started_at);
  }
  const busy = busySince !== null;
  const since = busy ? Math.min(busySince, seenAt) : seenAt;
  const silent = busy ? now - since > BUSY_SILENT_AFTER : now - seenAt >= SILENT_AFTER;
  // Heartbeats still coming but one run going for hours: the run is stuck rather than the PC gone.
  return { seenAt, busy, since, silent, stuck: busy && now - seenAt < SILENT_AFTER, stage };
}

function silentNote(o, chk, now, offset, escalated) {
  if (o.stuck) {
    const since = clock(chk.since, now, offset), long = span(now - chk.since);
    return { title: escalated ? `A run has been stuck for ${long}` : "A run seems stuck",
      body: `One run has been going since ${since} (${long}${chk.stage ? `, at "${chk.stage}"` : ""}), though the ` +
        "engine stops a run after 1 h 45 min. Check the PC: if the engine's window is frozen, press Esc in it or close it." };
  }
  const since = clock(chk.seenAt, now, offset), long = span(now - chk.seenAt);
  const during = chk.busy ? ", during a run" : "";
  return escalated
    ? { title: `Your PC is still silent after ${long}`,
      body: `No heartbeat since ${since}${during}. Nothing runs until the PC is on and awake: no fresh checks, no daily ` +
        "run. The engine catches up by itself when it is back." }
    : { title: "Your PC has gone silent",
      body: `No heartbeat since ${since} (${long})${during}. The PC may be off, asleep or logged out; nothing runs until ` +
        "it is back." };
}

function engineRules(ctx) {
  const { snapshot, now, state, offset, gate, out, system } = ctx;
  const chk = engineCheck(snapshot, now);
  if (!chk) return;
  let o = isObj(state.outage) ? { ...state.outage } : null;
  if (chk.silent) {
    // An outage is known by its start: the last heartbeat, or the start of the run that was going then.
    const start = iso(chk.since);
    if (!o || o.start !== start || o.ended_at) {
      if (o && !o.ended_at) system.resolve.push({ engine_key: o.alert, reason: "Heartbeats came in again." });
      o = { start, alert: `sys:engine_offline@${start}`, handled: false, told: false, escalated: false };
      system.open = { engine_key: o.alert, message: chk.stuck
        ? `A run has been going since ${clock(chk.since, now, offset)} without finishing; the engine may be stuck.`
        : `No heartbeat from your PC since ${clock(chk.seenAt, now, offset)}. It may be off, asleep or logged out; nothing runs until it is back.` };
    }
    o.stuck = chk.stuck;
    o.seen = iso(chk.seenAt);
    const note = (escalated) => ({ kind: "engine_silent", severity: "high", urgency: "high", url: "/#/",
      priority: escalated ? 5 : 4, dedupe_key: `engine_silent${escalated ? "_3h" : ""}:${o.start}`,
      ...silentNote(o, chk, now, offset, escalated) });
    if (now - chk.since >= ESCALATE_AFTER && !o.escalated) {
      // Past 3 hours it goes out even in quiet hours, once; the first message is not sent on top of it.
      if (gate("engine_silent", true) === "send") { out.push(note(true)); o.told = true; }
      o.escalated = o.handled = true;
    } else if (!o.handled) {
      const g = gate("engine_silent");
      if (g === "send") { out.push(note(false)); o.told = true; }
      if (g !== "hold") o.handled = true;
    }
  } else if (o) {
    if (!o.ended_at) {
      o.ended_at = iso(now);
      o.back = iso(chk.seenAt);
      state.back_at = o.ended_at;
      system.resolve.push({ engine_key: o.alert,
        reason: o.stuck ? "The run ended." : `Heartbeats resumed at ${clock(chk.seenAt, now, offset)}.` });
    }
    const g = o.told ? gate("engine_back") : "drop";
    if (g === "send") {
      const last = time(o.seen) ?? time(o.start), back = time(o.back) ?? time(o.ended_at);
      out.push({ kind: "engine_back", severity: "good", urgency: "normal", url: "/#/", dedupe_key: `engine_back:${o.start}`,
        ...(o.stuck
          ? { title: "The stuck run has ended",
            body: `The run that started at ${clock(time(o.start), now, offset)} is over; the engine is free again.` }
          : { title: "Your PC is back", body: `Heartbeats resumed at ${clock(back, now, offset)} after ` +
            `${span(back - last)} of silence (from ${clock(last, now, offset)}). The engine catches up on its own.` }) });
      o = null;
    } else if (g === "drop" || now - time(o.ended_at) > HOLD_MAX) {
      o = null;
    }
  }
  if (o) state.outage = o;
  else delete state.outage;
}

function dailyRunRule(ctx) {
  const { snapshot, now, state, cfg, offset, gate, out } = ctx;
  if (offset === null || !isObj(snapshot.engine_last_seen)) return;
  const today = localDate(now, offset);
  if (state.missing_date === today) return;
  const due = localAt(now, offset, cfg.runTime);
  if (now < due + MISSING_GRACE) return;
  // While the PC is silent the silent message says it all; once it is back, give it time to start the day's run.
  if (isObj(state.outage) && !state.outage.ended_at && cfg.enabled && cfg.kinds.has("engine_silent")) return;
  if (state.back_at && now - time(state.back_at) < BACK_GRACE) return;
  // The engine starts the run when its own clock reaches the time and the server stamps started_at: a PC clock a few
  // seconds fast put the run before `due` and raised a false 'no run has started' (BE-4).
  const runs = (snapshot.runs || []).filter((r) => DAILY_TRIGGERS.has(r.trigger) && (time(r.started_at) ?? 0) >= due - RUN_SLACK);
  if (runs.some((r) => r.status === "ok")) { state.missing_date = today; return; }
  if (runs.some((r) => r.status === "running")) return;
  const g = gate("daily_run_missing");
  if (g === "hold") return;
  state.missing_date = today;
  if (g === "drop") return;
  const failed = runs.filter((r) => r.status === "failed").length;
  out.push({ kind: "daily_run_missing", severity: "warn", urgency: "normal", url: "/#/runs",
    dedupe_key: `daily_run_missing:${today}`, title: "Today's daily run has not finished",
    body: `It was due at ${clock(due, now, offset)}` + (failed
      ? `; ${plural(failed, "attempt")} failed since. The engine retries every 30 minutes, up to 3 times a day.`
      : "; no run has started since. The PC was probably off or asleep at that time; it runs as soon as it is back.") });
}

const TRIGGER_TEXT = { schedule: "Today's daily run", dashboard: "The run you started", manual: "A manual run" };

function runFailedRule(ctx) {
  const { snapshot, now, state, offset, gate, out } = ctx;
  const runs = snapshot.runs || [];
  const maxId = runs.reduce((m, r) => Math.max(m, Number(r.id) || 0), 0);
  if (!Number.isInteger(state.run_base)) {       // first look: what failed before the watchdog existed is old news
    state.run_base = maxId;
    state.failed_ids = [];
    return;
  }
  const seen = new Set(Array.isArray(state.failed_ids) ? state.failed_ids : []);
  const failed = runs.filter((r) => r.status === "failed" && r.trigger !== "fresh" && r.id > state.run_base && !seen.has(r.id))
    .sort((a, b) => a.id - b.id);
  if (!failed.length) return;
  const g = gate("run_failed");
  if (g === "hold") return;
  state.failed_ids = [...seen, ...failed.map((r) => r.id)].slice(-30);
  if (g === "drop") return;
  const last = failed[failed.length - 1];
  const why = (r) => String(r.error || "no error text").replace(/\s+/g, " ").slice(0, 220);
  out.push({ kind: "run_failed", severity: "warn", urgency: "normal", url: "/#/runs",
    dedupe_key: `run_failed:${last.id}`,
    title: failed.length === 1 ? `${TRIGGER_TEXT[last.trigger] || "A run"} failed` : `${failed.length} runs failed`,
    body: failed.slice(-3).map((r) => `${failed.length > 1 ? `${clock(time(r.started_at), now, offset)}: ` : `Started ${clock(time(r.started_at), now, offset)}. `}${why(r)}`)
      .join("\n") });
}

function highAlertsRule(ctx) {
  const { snapshot, state, gate, out } = ctx;
  const maxId = Number(snapshot.max_alert_id) || 0;
  if (!Number.isInteger(state.alert_id)) { state.alert_id = maxId; return; }
  const fresh = (snapshot.high_alerts || []).filter((a) => a.id > state.alert_id);
  if (!fresh.length) { state.alert_id = Math.max(state.alert_id, maxId); return; }
  const g = gate("high_alerts");
  if (g === "hold") return;
  state.alert_id = Math.max(maxId, ...fresh.map((a) => a.id));
  if (g === "drop") return;
  const total = Math.max(Number(snapshot.high_alerts_total) || 0, fresh.length);
  const sites = [...new Set(fresh.map((a) => a.site).filter(Boolean))];
  const shown = fresh.slice(0, 3).map((a) => `${a.site ? `${a.site}: ` : ""}${String(a.message || a.kind).replace(/\s+/g, " ").slice(0, 160)}`);
  if (total > shown.length) shown.push(`and ${total - shown.length} more`);
  out.push({ kind: "high_alerts", severity: "high", urgency: "high", url: "/#/alerts",
    dedupe_key: `high_alerts:${state.alert_id}`,
    title: total === 1 ? `Urgent alert${sites[0] ? ` on ${sites[0]}` : ""}`
      : `${total} urgent alerts${sites.length ? ` on ${plural(sites.length, "site")}` : ""}`,
    body: shown.join("\n") });
}

function digestText(d) {
  const lines = [];
  const a = d.activity;
  if (a) {
    const changed = ["links", "cleanups", "prunes"].map((k) => [k, (a[k] && a[k].applied) || 0]);
    const runs = a.runs || { ok: 0, failed: 0 };
    const parts = [`${plural(runs.ok + runs.failed, "run")} (${runs.failed ? `${runs.failed} failed` : "all ok"})`,
      `${changed.map(([k, n]) => `${n} ${n === 1 ? k.slice(0, -1) : k}`).join(", ")} applied`];
    if (Number.isFinite(a.submitted)) parts.push(`${plural(a.submitted, "page")} submitted`);
    if (Number.isFinite(a.indexed_delta)) parts.push(`${a.indexed_delta >= 0 ? "+" : ""}${a.indexed_delta} indexed`);
    lines.push(`Last 24 h: ${parts.join("; ")}.`);
  }
  const w = [], p = d.pending || {};
  const prunes = Array.isArray(p.prunes) ? p.prunes : [];
  const pruneTotal = prunes.reduce((n, r) => n + r.n, 0);
  if (pruneTotal) {
    const top = prunes.slice(0, 3).map((r) => `${r.site} ${r.n}`).join(", ");
    w.push(`${plural(pruneTotal, "prune")} to approve (${top}${prunes.length > 3 ? `, +${plural(prunes.length - 3, "more site", "more sites")}` : ""})`);
  }
  if (p.owner_only_cleanups) w.push(`${plural(p.owner_only_cleanups, "cleanup")} only you can approve`);
  if (p.strict_waiting) w.push(`${plural(p.strict_waiting, "change")} on ${STRICT_SITES.join(", ")} waiting for your click`);
  if (p.requests) w.push(`${plural(p.requests, "page")} to request in Search Console`);
  if (p.fixes_open) w.push(`${plural(p.fixes_open, "open fix", "open fixes")}`);
  lines.push(w.length ? `Waiting for you: ${w.join("; ")}.` : "Nothing waits for you.");
  return { count: w.length, body: lines.join("\n") };
}

function digestRule(ctx) {
  const { snapshot, now, state, cfg, offset, gate, out } = ctx;
  if (!snapshot.digest) return;                    // not due (runWatchdog reads its numbers only when it is)
  const slot = digestSlot(now, offset === null ? 0 : offset, cfg.digestTime);
  if (state.digest_slot === slot.key || now - slot.at >= HOLD_MAX) return;
  const g = gate("digest");
  if (g === "hold") return;
  state.digest_slot = slot.key;
  if (g === "drop") return;
  const { count, body } = digestText(snapshot.digest);
  out.push({ kind: "digest", severity: "info", urgency: "normal", url: "/#/", dedupe_key: `digest:${slot.key}`,
    title: count ? `Daily summary: ${plural(count, "thing")} wait${count === 1 ? "s" : ""} for you` : "Daily summary: all quiet",
    body });
}

// snapshot: {engine_last_seen, engine_health, runs (newest first: id, started_at, finished_at, status, trigger, error),
//   high_alerts (new unacknowledged, unresolved high alerts: id, at, site, kind, message), high_alerts_total,
//   max_alert_id, digest: null | {activity: /api/activity totals | null, pending: {prunes: [{site, n}],
//   owner_only_cleanups, strict_waiting, requests, fixes_open}}}
// settings: {notify_enabled, notify_kinds, notify_quiet_hours, notify_digest_time, daily_run_time}
// -> {notifications: [{kind, severity, urgency, title, body, url, dedupe_key}], state,
//     system: {open: {engine_key, message} | null, resolve: [{engine_key, reason}]}}
export function decide(snapshot, now, notifyState, settings) {
  const snap = isObj(snapshot) ? snapshot : {};
  const state = isObj(notifyState) ? { ...notifyState } : {};
  const cfg = config(settings);
  const offset = utcOffset(snap.engine_health, state);
  if (offset !== null) state.utc_offset_min = offset;
  const quiet = inQuietHours(now, offset === null ? 0 : offset, cfg.quiet);
  // send, hold (quiet hours: try again on the next run) or drop (switched off: never)
  const gate = (kind, ignoreQuiet = false) =>
    !cfg.enabled || !cfg.kinds.has(kind) ? "drop" : quiet && !ignoreQuiet ? "hold" : "send";
  const ctx = { snapshot: snap, now, state, cfg, offset, gate, out: [], system: { open: null, resolve: [] } };
  engineRules(ctx);
  dailyRunRule(ctx);
  runFailedRule(ctx);
  highAlertsRule(ctx);
  digestRule(ctx);
  return { notifications: ctx.out, state, system: ctx.system };
}

// ---- The cron ----------------------------------------------------------------------------------------------------

const SETTINGS = ["engine_last_seen", "engine_health", "notify_state", "notify_enabled", "notify_kinds",
  "notify_quiet_hours", "notify_digest_time", "daily_run_time"];
const ALERT_FILTER = "severity = 'high' AND acked = 0 AND resolved_at IS NULL AND kind <> 'engine_offline'";
const KEEP_NOTIFICATIONS_DAYS = 30;

function parse(text) {
  try { return text ? JSON.parse(text) : null; } catch { return null; }
}

// Runs left 'running' for 3 hours (the PC holds one run at a time and stops any run within 2 hours), looked for among
// the last two days' runs only (an older one was closed by an earlier cron run).
const sweepRuns = (env, now) => env.DB.prepare(
  `UPDATE runs SET status = 'failed', finished_at = ?, error = COALESCE(error, ?)
   WHERE status = 'running' AND started_at < ? AND started_at >= ?`
).bind(iso(now), "The engine stopped before finishing (no report for 3 hours).", iso(now - STUCK_RUN), iso(now - 48 * HOUR));

const autoAck = (env, now) => env.DB.prepare(
  "UPDATE alerts SET acked = 1 WHERE acked = 0 AND severity IN ('good', 'info') AND at < ?").bind(iso(now - 7 * 24 * HOUR));

// What waits for the owner, for the digest (read once a day).
async function digestData(env, now) {
  const strict = JSON.stringify(STRICT_SITES);
  const [prunes, owner, strictRows, fixes] = await env.DB.batch([
    env.DB.prepare("SELECT site, COUNT(*) AS n FROM prune_proposals WHERE status = 'proposed' GROUP BY site ORDER BY n DESC, site"),
    env.DB.prepare("SELECT COUNT(*) AS n FROM cleanup_proposals WHERE status = 'proposed' AND owner_only = 1"),
    env.DB.prepare(`SELECT (SELECT COUNT(*) FROM link_proposals WHERE status = 'proposed' AND site IN (SELECT value FROM json_each(?)))
      + (SELECT COUNT(*) FROM cleanup_proposals WHERE status = 'proposed' AND site IN (SELECT value FROM json_each(?))) AS n`).bind(strict, strict),
    env.DB.prepare("SELECT COUNT(*) AS n FROM fixes WHERE status = 'open'"),
  ]);
  const pending = { prunes: prunes.results.map((r) => ({ site: r.site, n: Number(r.n) })), owner_only_cleanups: owner.results[0].n,
    strict_waiting: strictRows.results[0].n, requests: null, fixes_open: fixes.results[0].n };
  try {
    pending.requests = await openRequests(env, now);
  } catch (e) {
    console.error(`digest: request list unavailable: ${e && e.message}`);
  }
  let activity = null;
  try {
    const res = await activityGet({ request: new Request("https://watchdog.invalid/api/activity?days=1"), env });
    if (res.ok) activity = (await res.json()).totals || null;
  } catch (e) {
    console.error(`digest: activity unavailable: ${e && e.message}`);
  }
  return { activity, pending };
}

// The Request-indexing list as the Requests page shows it: the summary's list minus pages ignored or requested in the
// last 14 days.
async function openRequests(env, now) {
  const summary = await readJson(await openData(env, "summary"));
  const urls = summary && Array.isArray(summary.requests) ? summary.requests.map((r) => r && r.url).filter(Boolean) : [];
  if (!urls.length) return 0;
  const { results } = await env.DB.prepare(
    "SELECT url FROM url_state WHERE url IN (SELECT value FROM json_each(?)) AND (ignored = 1 OR requested_at >= ?)"
  ).bind(JSON.stringify(urls), iso(now - 14 * 24 * HOUR)).all();
  const done = new Set(results.map((r) => r.url));
  return urls.filter((u) => !done.has(u)).length;
}

async function step(report, what, fn) {
  try {
    return await fn();
  } catch (e) {
    report.errors.push(`${what}: ${(e && e.message) || e}`);
    console.error(`watchdog: ${what} failed:`, e);
    return undefined;
  }
}

// One cron run. -> {notifications: [{kind, dedupe_key, channels}], fixes_closed: [ids], errors: [text]}
export async function runWatchdog(env, now = Date.now(), { fetcher } = {}) {
  const report = { notifications: [], fixes_closed: [], errors: [] };
  const [, , , rows] = await env.DB.batch([
    sweepRuns(env, now),
    autoAck(env, now),
    sweepStuckCommands(env),
    env.DB.prepare("SELECT key, value FROM settings WHERE key IN (SELECT value FROM json_each(?))").bind(JSON.stringify(SETTINGS)),
  ]);
  const s = {};
  for (const r of rows.results) s[r.key] = parse(r.value);
  const prev = isObj(s.notify_state) ? s.notify_state : {};
  const settings = {};
  for (const k of ["notify_enabled", "notify_kinds", "notify_quiet_hours", "notify_digest_time", "daily_run_time"]) settings[k] = s[k];

  const reads = [
    env.DB.prepare("SELECT id, started_at, finished_at, status, trigger, error FROM runs WHERE started_at >= ? ORDER BY id DESC LIMIT 50")
      .bind(iso(now - 26 * HOUR)),
    env.DB.prepare("SELECT MAX(id) AS n FROM alerts"),
  ];
  if (Number.isInteger(prev.alert_id)) {
    reads.push(env.DB.prepare(`SELECT id, at, site, kind, message FROM alerts WHERE id > ? AND ${ALERT_FILTER} ORDER BY id LIMIT 20`)
      .bind(prev.alert_id));
    reads.push(env.DB.prepare(`SELECT COUNT(*) AS n FROM alerts WHERE id > ? AND ${ALERT_FILTER}`).bind(prev.alert_id));
  }
  const [runs, maxAlert, highs, highCount] = await env.DB.batch(reads);
  const offset = utcOffset(s.engine_health, prev);
  const digest = digestDue(prev, now, settings, offset) ? await step(report, "digest numbers", () => digestData(env, now)) : null;
  const snapshot = {
    engine_last_seen: s.engine_last_seen, engine_health: s.engine_health, runs: runs.results,
    high_alerts: highs ? highs.results : [], high_alerts_total: highCount ? highCount.results[0].n : 0,
    max_alert_id: maxAlert.results[0].n || 0, digest: digest || null,
  };
  const { notifications, state, system } = decide(snapshot, now, prev, settings);

  await step(report, "engine_offline alert", async () => {
    const stmts = [];
    if (system.open) {
      stmts.push(env.DB.prepare(`INSERT OR IGNORE INTO alerts (engine_key, at, site, url, kind, severity, message)
        VALUES (?, ?, NULL, NULL, 'engine_offline', 'high', ?)`).bind(system.open.engine_key, iso(now), system.open.message));
    }
    for (const r of system.resolve) {
      stmts.push(env.DB.prepare("UPDATE alerts SET resolved_at = ?, resolved_reason = ? WHERE engine_key = ? AND resolved_at IS NULL")
        .bind(iso(now), r.reason, r.engine_key));
    }
    if (stmts.length) await env.DB.batch(stmts);
  });
  for (const n of notifications) {
    await step(report, `send ${n.kind}`, async () => {
      const sent = await sendNotification(env, n, { now, ...(fetcher ? { fetcher } : {}) });
      if (sent) report.notifications.push({ kind: n.kind, dedupe_key: n.dedupe_key, channels: sent.channels });
    });
  }
  await step(report, "fix checks", async () => {
    const r = await runFixChecks(env, now, isObj(prev.fix_seen) ? prev.fix_seen : {});
    if (Object.keys(r.seen).length) state.fix_seen = r.seen;
    else delete state.fix_seen;
    report.fixes_closed = r.closed.map((c) => c.id);
  });
  const today = localDate(now, offset === null ? 0 : offset);
  if (state.pruned_on !== today) {
    await step(report, "old notifications", async () => {
      await env.DB.prepare("DELETE FROM notifications WHERE at < ?").bind(iso(now - KEEP_NOTIFICATIONS_DAYS * 24 * HOUR)).run();
      state.pruned_on = today;
    });
  }
  if (JSON.stringify(state) !== JSON.stringify(prev)) {
    // settings.notify_state is outside /api/state's version (migration 0007), so this write costs the pages nothing.
    await env.DB.prepare(`INSERT INTO settings (key, value, updated_at) VALUES ('notify_state', ?, ?)
      ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at`).bind(JSON.stringify(state), iso(now)).run();
  }
  return report;
}
