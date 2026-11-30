import { handle, HttpError, json, now, readJson } from "../../lib/http.js";

export const onRequestPost = handle(async ({ request, env }) => {
  const { id, status } = await readJson(request);
  if (!["open", "done", "skipped"].includes(status)) throw new HttpError(400, "invalid status");
  // Reopening a fix the watchdog verified keeps verified_at, which keeps it out of the automatic check: the owner
  // disagreed with the evidence, so the watchdog must not close it again two cron runs later (lib/fixcheck.js, 0008).
  // A fix that was never verified gets its check re-armed from zero passes.
  const sql = status === "open"
    ? "UPDATE fixes SET status = ?, updated_at = ?, check_passes = 0 WHERE id = ?"
    : "UPDATE fixes SET status = ?, updated_at = ? WHERE id = ?";
  const r = await env.DB.prepare(sql).bind(status, now(), String(id)).run();
  if (!r.meta.changes) throw new HttpError(404, "no such fix");
  return json({ ok: true });
});
