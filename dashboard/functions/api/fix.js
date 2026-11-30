import { handle, HttpError, json, now, readJson } from "../../lib/http.js";

export const onRequestPost = handle(async ({ request, env }) => {
  const { id, status } = await readJson(request);
  if (!["open", "done", "skipped"].includes(status)) throw new HttpError(400, "invalid status");
  // Reopening a fix re-arms its automatic check (the watchdog never re-closes a fix it already verified).
  const sql = status === "open"
    ? "UPDATE fixes SET status = ?, updated_at = ?, verified_at = NULL, verified_note = NULL, check_passes = 0 WHERE id = ?"
    : "UPDATE fixes SET status = ?, updated_at = ? WHERE id = ?";
  const r = await env.DB.prepare(sql).bind(status, now(), String(id)).run();
  if (!r.meta.changes) throw new HttpError(404, "no such fix");
  return json({ ok: true });
});
