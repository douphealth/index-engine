// The engine reports progress on a queued command: running -> done | failed.
// Claiming ("running") records the runner (X-Runner-Id, else the PC's host name), its lease fence and a claim lease
// (lease_until, extended while the runner renews its runner lease). A claim the engine retries after a lost response
// (same runner, within 2 minutes) is answered ok again, so the command is not skipped and left 'running' until the
// sweep. A claim whose lease lapsed goes back to pending for another runner, at most MAX_ATTEMPTS times in all
// (lib/http.js sweepStuckCommands). Only the claimant (same runner and fence) can close a claimed command.
import { ago, engineIdentity, handle, HttpError, json, now, readJson } from "../../../lib/http.js";

const RECLAIM_MS = 2 * 60 * 1000;
export const CLAIM_LEASE_MS = 15 * 60 * 1000;

export const onRequestPost = handle(async ({ request, env }) => {
  const { id, status, result } = await readJson(request);
  if (!["running", "done", "failed"].includes(status)) throw new HttpError(400, "invalid status");
  const t = now();
  const runner = (request.headers.get("X-Runner-Id") || engineIdentity(request).host || "").slice(0, 80);
  const fence = Number(request.headers.get("X-Runner-Fence")) || null;
  if (status === "running") {
    // Counted with RETURNING: meta.changes also counts the state-version trigger (migration 0007).
    const [claim, mine] = await env.DB.batch([
      env.DB.prepare(`UPDATE commands SET status = 'running', picked_at = ?, picked_by = ?, claim_fence = ?, lease_until = ?,
                        attempts = attempts + 1 WHERE id = ? AND status = 'pending' RETURNING id`)
        .bind(t, runner || null, fence, new Date(Date.now() + CLAIM_LEASE_MS).toISOString(), Number(id)),
      env.DB.prepare("SELECT 1 AS ok FROM commands WHERE id = ? AND status = 'running' AND picked_by = ? AND picked_at > ? AND claim_fence IS ?")
        .bind(Number(id), runner, ago(RECLAIM_MS), fence),
    ]);
    return json({ ok: claim.results.length > 0 || (Boolean(runner) && mine.results.length > 0) });
  }
  // Closing: a pending command (cancelled before a claim) or one this runner claimed under this fence. An engine from
  // before the lease sends no fence and closes what its host claimed without one.
  const { results } = await env.DB.prepare(
    `UPDATE commands SET status = ?, finished_at = ?, result = ? WHERE id = ? AND (status = 'pending'
       OR (status = 'running' AND (picked_by IS NULL OR picked_by = ?) AND claim_fence IS ?)) RETURNING id`
  ).bind(status, t, String(result || "").slice(0, 4000), Number(id), runner, fence).all();
  return json({ ok: results.length > 0 });
});
