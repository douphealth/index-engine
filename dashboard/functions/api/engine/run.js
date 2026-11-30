// Run history: the engine opens a run when it starts and closes it with a summary (or an error of up to 4,000
// characters). A run left "running" for 3 hours is closed as failed whenever another run starts or finishes: the PC
// holds one run at a time and stops any run within 2 hours, so it is dead.
import { ago, handle, HOUR_MS, HttpError, json, now, readJson } from "../../../lib/http.js";

const DEAD_AFTER_HOURS = 3;

const sweepDeadRuns = (env) => env.DB.prepare(
  "UPDATE runs SET status = 'failed', finished_at = ?, error = COALESCE(error, ?) WHERE status = 'running' AND started_at < ?"
).bind(now(), `The engine stopped before finishing (no report for ${DEAD_AFTER_HOURS} hours).`, ago(DEAD_AFTER_HOURS * HOUR_MS));

export const onRequestPost = handle(async ({ request, env }) => {
  const b = await readJson(request, 256 * 1024);
  if (!b || typeof b !== "object" || Array.isArray(b)) throw new HttpError(400, "expected an object");
  if (b.event === "start") {
    const [, r] = await env.DB.batch([
      sweepDeadRuns(env),
      env.DB.prepare("INSERT INTO runs (started_at, status, trigger, options) VALUES (?, 'running', ?, ?)")
        .bind(now(), String(b.trigger || "manual").slice(0, 40), JSON.stringify(b.options || {})),
    ]);
    return json({ ok: true, id: r.meta.last_row_id });
  }
  if (b.event === "finish") {
    if (!["ok", "failed"].includes(b.status)) throw new HttpError(400, "invalid status");
    await env.DB.batch([
      env.DB.prepare("UPDATE runs SET finished_at = ?, status = ?, summary = ?, error = ? WHERE id = ?")
        .bind(now(), b.status, b.summary ? JSON.stringify(b.summary) : null, b.error ? String(b.error).slice(0, 4000) : null, Number(b.id)),
      sweepDeadRuns(env),
    ]);
    return json({ ok: true });
  }
  throw new HttpError(400, "unknown event");
});
