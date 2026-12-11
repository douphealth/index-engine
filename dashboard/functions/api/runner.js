// Owner view of where the engine runs (lib/runner.js): the runner lease, the policy, the last changes of holder and
// refused requests, the latest encrypted state snapshot and today's shared quota. Read-only.
import { handle, json } from "../../lib/http.js";
import { current, policy } from "../../lib/runner.js";

export const onRequestGet = handle(async ({ env }) => {
  const [lease, p] = await Promise.all([current(env), policy(env)]);
  const [events, backups, quota] = await env.DB.batch([
    env.DB.prepare("SELECT at, event, runner_id, kind, fence, detail FROM runner_events ORDER BY id DESC LIMIT 20"),
    env.DB.prepare("SELECT id, generation, runner_id, taken_at, bytes, parts FROM state_backups WHERE status = 'complete' ORDER BY generation DESC LIMIT 3"),
    env.DB.prepare("SELECT op, property, day, used, reserved, external FROM quota_ledger WHERE day >= ? ORDER BY day DESC, property")
      .bind(new Date(Date.now() - 2 * 86400 * 1000).toISOString().slice(0, 10)),
  ]);
  const live = Boolean(lease && Date.parse(lease.expires_at) > Date.now());
  return json({ policy: p, lease: lease ? { ...lease, live } : null, events: events.results,
    backups: backups.results, quota: quota.results });
});
