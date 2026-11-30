// The engine reports what happened to one link: applied | failed | undone | undo_failed.
// undo_failed: the undo did not happen, so the link is still live; the owner can only retry the undo.
// "applied" on a row that is still "proposed" was done by the autopilot / Autonomous mode (auto = 1); on an approved
// row, after the owner's click (auto = 0).
import { handle, HttpError, json, now, readJson } from "../../../lib/http.js";

export const onRequestPost = handle(async ({ request, env }) => {
  const { id, status, result, applied_at } = await readJson(request);
  if (!["applied", "failed", "undone", "undo_failed"].includes(status)) throw new HttpError(400, "invalid status");
  const r = await env.DB.prepare(
    `UPDATE link_proposals SET status = ?, result = ?, applied_at = COALESCE(?, applied_at), updated_at = ?,
       auto = CASE WHEN ? <> 'applied' THEN auto WHEN status = 'proposed' THEN 1 WHEN status = 'approved' THEN 0 ELSE auto END
     WHERE id = ?`
  ).bind(status, String(result || "").slice(0, 1000), applied_at || null, now(), status, String(id)).run();
  return json({ ok: Boolean(r.meta.changes) });
});
