// The engine reports progress on a queued command: running -> done | failed.
// Claiming ("running") records the PC's host name. A claim the engine retries after a lost response (same PC, within
// 2 minutes) is answered ok again, so the command is not skipped and left 'running' until the sweep.
import { ago, engineIdentity, handle, HttpError, json, now, readJson } from "../../../lib/http.js";

const RECLAIM_MS = 2 * 60 * 1000;

export const onRequestPost = handle(async ({ request, env }) => {
  const { id, status, result } = await readJson(request);
  if (!["running", "done", "failed"].includes(status)) throw new HttpError(400, "invalid status");
  const t = now();
  if (status === "running") {
    const { host } = engineIdentity(request);
    const [claim, mine] = await env.DB.batch([
      env.DB.prepare("UPDATE commands SET status = 'running', picked_at = ?, picked_by = ? WHERE id = ? AND status = 'pending'")
        .bind(t, host || null, Number(id)),
      env.DB.prepare("SELECT 1 AS ok FROM commands WHERE id = ? AND status = 'running' AND picked_by = ? AND picked_at > ?")
        .bind(Number(id), host, ago(RECLAIM_MS)),
    ]);
    return json({ ok: Boolean(claim.meta.changes) || (Boolean(host) && mine.results.length > 0) });
  }
  const r = await env.DB.prepare("UPDATE commands SET status = ?, finished_at = ?, result = ? WHERE id = ? AND status IN ('pending', 'running')")
    .bind(status, t, String(result || "").slice(0, 4000), Number(id)).run();
  return json({ ok: Boolean(r.meta.changes) });
});
