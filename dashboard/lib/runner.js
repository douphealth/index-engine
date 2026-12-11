// The runner lease: one engine runner at a time, wherever it runs (the owner's PC or a hosted runner), with fencing.
// docs/hosted-runner.md has the contract; tests/runner-lease.test.cjs proves it.
//
// A runner takes the lease at the start of a tick, renews it while it works (every busy heartbeat) and releases it at
// the end. `fence` grows by one whenever the holder changes or a lapsed lease is taken again, never on a renewal: every
// write the runner sends carries X-Runner-Id and X-Runner-Fence, and a request whose fence is not the current holder's
// is from a runner that lost the lease (a PC that came back after a network outage, a hosted job that hung).
//
// Who may take it (settings, owner-controlled):
//   runner_hosted  'off' (default): only a 'pc' runner may hold the lease; a hosted runner is always refused.
//                  'standby': the PC is primary; a hosted runner takes the lease from the PC only when the PC has not
//                  renewed it for STANDBY_GRACE_S (three missed ticks), so it is the PC's monitored fallback. Once a
//                  hosted job holds it, the next hosted job follows as soon as it expires, until the PC is back.
//                  'primary': the hosted runner is primary; the PC becomes the standby with the same grace.
//   runner_fencing 'observe' (default): requests from a stale fence are recorded (runner_events) but accepted, so an
//                  engine from before this change keeps working; 'enforce': they are refused with 409.
// The primary takes a lease that has expired at once; a standby only after the grace. Nobody takes a live lease.
import { now } from "./http.js";

export const SCOPE = "engine";
export const KINDS = ["pc", "hosted"];
export const RUNNER_ID_RE = /^[A-Za-z0-9_.:-]{1,80}$/;
export const DEFAULT_TTL_S = 15 * 60;
export const MAX_TTL_S = 30 * 60;
export const STANDBY_GRACE_S = 30 * 60;
const KEEP_EVENTS = 500;

const iso = (ms) => new Date(ms).toISOString();

async function settingValue(env, key, fallback) {
  const row = await env.DB.prepare("SELECT value FROM settings WHERE key = ?").bind(key).first();
  if (!row) return fallback;
  try { return JSON.parse(row.value); } catch { return fallback; }
}

export async function policy(env) {
  const hosted = await settingValue(env, "runner_hosted", "off");
  const fencing = await settingValue(env, "runner_fencing", "observe");
  return {
    hosted: ["off", "standby", "primary"].includes(hosted) ? hosted : "off",
    fencing: fencing === "enforce" ? "enforce" : "observe",
  };
}

export function primaryKind(p) {
  return p.hosted === "primary" ? "hosted" : "pc";
}

export async function current(env, scope = SCOPE) {
  return env.DB.prepare("SELECT * FROM runner_lease WHERE scope = ?").bind(scope).first();
}

export async function event(env, ev, r = {}, scope = SCOPE) {
  await env.DB.batch([
    env.DB.prepare("INSERT INTO runner_events (at, scope, event, runner_id, kind, fence, detail) VALUES (?, ?, ?, ?, ?, ?, ?)")
      .bind(now(), scope, ev, r.runner_id || null, r.kind || null, Number.isSafeInteger(r.fence) ? r.fence : null,
        r.detail ? String(r.detail).slice(0, 400) : null),
    env.DB.prepare("DELETE FROM runner_events WHERE id <= (SELECT MAX(id) FROM runner_events) - ?").bind(KEEP_EVENTS),
  ]);
}

// Take or renew the lease. One SQL statement decides, so two runners asking at the same instant cannot both win.
// -> {ok: true, lease} or {ok: false, holder, why}.
export async function acquire(env, { runner_id, kind, ttl_s = DEFAULT_TTL_S }, nowMs = Date.now(), scope = SCOPE) {
  const p = await policy(env);
  if (kind === "hosted" && p.hosted === "off") {
    await event(env, "refused", { runner_id, kind, detail: "runner_hosted is off" }, scope);
    return { ok: false, holder: await current(env, scope), why: "hosted runners are switched off (runner_hosted: off)" };
  }
  const ttl = Math.max(60, Math.min(MAX_TTL_S, Number(ttl_s) || DEFAULT_TTL_S));
  const t = iso(nowMs), exp = iso(nowMs + ttl * 1000);
  const primary = kind === primaryKind(p);
  // A primary may take a lease that expired. A standby may take one that expired from a runner of its own kind (one
  // hosted job after another), but from the primary only after nobody renewed it for the grace.
  const freeIf = primary ? "runner_lease.expires_at <= ?"
    : "runner_lease.expires_at <= ? AND (runner_lease.kind = excluded.kind OR runner_lease.renewed_at <= ?)";
  const freeArgs = primary ? [t] : [t, iso(nowMs - STANDBY_GRACE_S * 1000)];
  const { results } = await env.DB.prepare(
    `INSERT INTO runner_lease (scope, runner_id, kind, fence, acquired_at, renewed_at, expires_at)
       VALUES (?, ?, ?, 1, ?, ?, ?)
     ON CONFLICT(scope) DO UPDATE SET
       fence = CASE WHEN runner_lease.runner_id = excluded.runner_id AND runner_lease.expires_at > excluded.renewed_at
                    THEN runner_lease.fence ELSE runner_lease.fence + 1 END,
       acquired_at = CASE WHEN runner_lease.runner_id = excluded.runner_id AND runner_lease.expires_at > excluded.renewed_at
                          THEN runner_lease.acquired_at ELSE excluded.acquired_at END,
       runner_id = excluded.runner_id, kind = excluded.kind,
       renewed_at = excluded.renewed_at, expires_at = excluded.expires_at
     WHERE runner_lease.runner_id = excluded.runner_id OR (${freeIf})
     RETURNING scope, runner_id, kind, fence, acquired_at, renewed_at, expires_at`
  ).bind(scope, runner_id, kind, t, t, exp, ...freeArgs).all();
  const lease = results[0];
  if (!lease) {
    const holder = await current(env, scope);
    return { ok: false, holder, why: `held by ${holder ? holder.runner_id + " (" + holder.kind + ")" : "another runner"} until ${holder ? holder.expires_at : "soon"}` };
  }
  return { ok: true, lease, primary };
}

// Renew only while the lease is ours under the same fence and still live; a lapsed lease must be taken again (new fence).
export async function renew(env, { runner_id, fence, ttl_s = DEFAULT_TTL_S }, nowMs = Date.now(), scope = SCOPE) {
  const ttl = Math.max(60, Math.min(MAX_TTL_S, Number(ttl_s) || DEFAULT_TTL_S));
  const t = iso(nowMs);
  const { results } = await env.DB.prepare(
    `UPDATE runner_lease SET renewed_at = ?, expires_at = ? WHERE scope = ? AND runner_id = ? AND fence = ? AND expires_at > ?
     RETURNING scope, runner_id, kind, fence, acquired_at, renewed_at, expires_at`
  ).bind(t, iso(nowMs + ttl * 1000), scope, runner_id, Number(fence), t).all();
  if (results[0]) {
    // Commands this runner claimed stay claimed while it renews.
    await env.DB.prepare("UPDATE commands SET lease_until = ? WHERE status = 'running' AND picked_by = ? AND claim_fence = ?")
      .bind(iso(nowMs + ttl * 1000), runner_id, Number(fence)).run();
    return { ok: true, lease: results[0] };
  }
  return { ok: false, holder: await current(env, scope), why: "the lease is no longer ours" };
}

// Release: the lease ends now (renewed_at stays, so a standby still waits the grace after the primary's last tick).
export async function release(env, { runner_id, fence }, nowMs = Date.now(), scope = SCOPE) {
  const { results } = await env.DB.prepare(
    "UPDATE runner_lease SET expires_at = ? WHERE scope = ? AND runner_id = ? AND fence = ? AND expires_at > ? RETURNING fence"
  ).bind(iso(nowMs), scope, runner_id, Number(fence), iso(nowMs)).all();
  return { ok: results.length > 0 };
}

// The fence a request carries, checked against the live lease. -> {ok, why, observed}.
// With no lease row at all (no runner adopted leases yet) every request is accepted in 'observe' mode.
export async function checkFence(env, request, nowMs = Date.now(), scope = SCOPE) {
  const p = await policy(env);
  const runnerId = request.headers.get("X-Runner-Id");
  const fenceRaw = request.headers.get("X-Runner-Fence");
  const lease = await current(env, scope);
  const live = lease && lease.expires_at > iso(nowMs);
  if (!runnerId || !fenceRaw) {
    if (p.fencing === "enforce") return { ok: false, why: "no runner fence (X-Runner-Id, X-Runner-Fence): take the runner lease first" };
    return { ok: true, observed: false };
  }
  const fence = Number(fenceRaw);
  const valid = Boolean(live && lease.runner_id === runnerId && lease.fence === fence);
  if (valid) return { ok: true };
  const why = live ? `stale fence ${fence} from ${runnerId}: ${lease.runner_id} holds fence ${lease.fence}`
                   : `fence ${fence} from ${runnerId}: no live runner lease`;
  await event(env, p.fencing === "enforce" ? "fence_rejected" : "fence_observed", { runner_id: runnerId, fence, detail: why }, scope);
  return p.fencing === "enforce" ? { ok: false, why } : { ok: true, observed: true, why };
}

// Engine calls that never need a fence: proving liveness and taking the lease itself, and reads.
export function fenceExempt(path, method) {
  if (method === "GET" || method === "HEAD") return true;
  return path === "/api/engine/heartbeat" || path === "/api/engine/lease";
}
