// The engine on the owner's PC pulls settings, URL decisions, queued commands and link/cleanup/prune work; doubles as
// its heartbeat (busy: null; a locked tick posts /api/engine/heartbeat instead). That engine_last_seen upsert is its
// only write: a pending command older than PENDING_EXPIRY_HOURS is not handed out, and stuck or expired commands are
// closed by the watchdog cron (lib/notify.js runWatchdog, every 15 minutes).
import { ago, engineIdentity, handle, HOUR_MS, json, now, PENDING_EXPIRY_HOURS } from "../../../lib/http.js";

// Sites with their own documented no-autopilot rules (gearuptofit AGENTS.md), counted apart in the digest. For writes,
// every site is strict until the owner names it in strict_opt_out (P0 pacing, 16 Dec 2026).
export const STRICT_SITES = ["gearuptofit.com"];

// Per-site windows for the autonomous work list: the most a site can get in one day (engine/cleanup.py MAX_PER_DAY,
// engine/links.py's 10-a-day ceiling), so one big site never crowds the others out.
const CLEANUPS_PER_SITE = 30;
const LINKS_PER_SITE = 10;

const list = (v) => (Array.isArray(v) ? v.filter((x) => typeof x === "string") : []);

export const onRequestGet = handle(async ({ request, env }) => {
  const { host, version, capabilities } = engineIdentity(request);
  const [settings, urls, commands, links, cleanups, prunes] = await env.DB.batch([
    env.DB.prepare("SELECT key, value, updated_at FROM settings WHERE key NOT IN ('engine_health', 'notify_state')"),
    env.DB.prepare("SELECT url, site, ignored, requested_at FROM url_state WHERE ignored = 1 OR requested_at IS NOT NULL"),
    env.DB.prepare("SELECT * FROM commands WHERE status = 'pending' AND created_at >= ? ORDER BY id")
      .bind(ago(PENDING_EXPIRY_HOURS * HOUR_MS)),
    env.DB.prepare("SELECT id, site, source, target, anchor, status FROM link_proposals WHERE status IN ('approved', 'undo') ORDER BY updated_at"),
    // Approved cleanups and undo requests; Autonomous mode adds proposed ones below.
    env.DB.prepare("SELECT id, site, url, sections, status FROM cleanup_proposals WHERE status IN ('approved', 'undo') ORDER BY updated_at"),
    // Prunes (noindex / 301): only ever after the owner's approval, never in Autonomous mode.
    env.DB.prepare("SELECT id, site, url, action, target, status FROM prune_proposals WHERE status IN ('approved', 'undo') ORDER BY updated_at"),
    env.DB.prepare("INSERT INTO settings (key, value, updated_at) VALUES ('engine_last_seen', ?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at")
      .bind(JSON.stringify({ at: now(), host, version, capabilities, busy: null }), now()),
  ]);
  const s = {};
  for (const r of settings.results) s[r.key] = JSON.parse(r.value);
  // When the owner last saved run_hidden (since 1 Dec 2026): after the engine switched the task back to a console window,
  // turning the setting off and on retries the hidden mode even when both saves land between two ticks, which then
  // only ever see 'on' (engine/power.py sync_task_action). Absent while the owner never saved it.
  const hiddenRow = settings.results.find((r) => r.key === "run_hidden");
  if (hiddenRow && hiddenRow.updated_at) s.run_hidden_at = hiddenRow.updated_at;
  // Link autopilot is OFF unless the owner switched it on (P0 pacing, 16 Dec 2026). The effective value goes back in
  // the settings, so an engine that reads the setting directly follows the same rule.
  // Autonomous mode (one switch in Settings) implies the link autopilot and adds the cleanup queue's proposals.
  // Every site is strict (no work without the owner's click) until the owner opts it out by name (strict_opt_out).
  s.autonomous = s.autonomous === true;
  s.link_autopilot = s.autonomous || s.link_autopilot === true;
  s.strict_opt_out = list(s.strict_opt_out);
  // No console window unless the owner switched it off (since 30 Nov 2026): a closed or clicked console window stopped
  // runs. The engine tests pythonw.exe first and switches back by itself when hidden runs stop (engine/power.py).
  s.run_hidden = s.run_hidden !== false;
  // Paused sites (and sites whose changes are paused) get no autonomous work at all; strict sites (all but the
  // opted-out ones) get none either.
  const skip = JSON.stringify([...list(s.sites_disabled), ...list(s.writes_paused_sites)]);
  const optedOut = JSON.stringify(s.strict_opt_out);
  // ... and none of their approved work either: the dashboard is the gate for every engine version, since an engine
  // from before writes_paused_sites (it runs for up to an hour after a deploy) filters only sites_disabled. Undo
  // requests still go: taking a change back only lowers the risk.
  const paused = new Set([...list(s.sites_disabled), ...list(s.writes_paused_sites)]);
  const allowed = (r) => r.status === "undo" || !paused.has(r.site);
  let work = links.results.filter(allowed);
  if (s.link_autopilot) {
    const auto = await env.DB.prepare(
      `SELECT id, site, source, target, anchor, status FROM (
         SELECT id, site, source, target, anchor, status, ROW_NUMBER() OVER (PARTITION BY site ORDER BY gain DESC, score DESC) AS rn
         FROM link_proposals WHERE status = 'proposed' AND site NOT IN (SELECT value FROM json_each(?))
           AND site IN (SELECT value FROM json_each(?)))
       WHERE rn <= ? ORDER BY site, rn`
    ).bind(skip, optedOut, LINKS_PER_SITE).all();
    work = work.concat(auto.results);
  }
  let cleanupWork = cleanups.results.filter(allowed);
  if (s.autonomous) {
    // Owner-only cleanups (sources, disclaimers, safety notes...) are never applied without the owner's click.
    const auto = await env.DB.prepare(
      `SELECT id, site, url, sections, status FROM (
         SELECT id, site, url, sections, status, ROW_NUMBER() OVER (PARTITION BY site ORDER BY words DESC) AS rn
         FROM cleanup_proposals WHERE status = 'proposed' AND owner_only = 0 AND site NOT IN (SELECT value FROM json_each(?))
           AND site IN (SELECT value FROM json_each(?)))
       WHERE rn <= ? ORDER BY site, rn`
    ).bind(skip, optedOut, CLEANUPS_PER_SITE).all();
    cleanupWork = cleanupWork.concat(auto.results);
  }
  return json({
    settings: s,
    url_state: urls.results,
    commands: commands.results.filter(c => c.kind === "run" || (c.kind === "doctor" && capabilities.includes("doctor"))).map((c) => ({ ...c, options: JSON.parse(c.options || "{}") })),
    links: work,
    cleanups: cleanupWork,
    prunes: prunes.results.filter(allowed),
  });
});
