// The runner lease (lib/runner.js): POST {action: acquire | renew | release, runner_id, kind, fence, ttl_s}.
// acquire -> {ok, lease: {runner_id, kind, fence, expires_at, ...}, primary} or 409 {ok: false, holder, why}.
import { handle, HttpError, json, readJson } from "../../../lib/http.js";
import { acquire, current, event, KINDS, release, renew, RUNNER_ID_RE } from "../../../lib/runner.js";

export const onRequestPost = handle(async ({ request, env }) => {
  const b = await readJson(request, 4096);
  if (!b || typeof b !== "object" || Array.isArray(b)) throw new HttpError(400, "expected an object");
  if (typeof b.runner_id !== "string" || !RUNNER_ID_RE.test(b.runner_id)) throw new HttpError(400, "invalid runner_id");
  if (b.ttl_s !== undefined && !(Number.isInteger(b.ttl_s) && b.ttl_s > 0)) throw new HttpError(400, "invalid ttl_s");
  if (b.action === "acquire") {
    if (!KINDS.includes(b.kind)) throw new HttpError(400, "invalid kind");
    const before = await current(env);
    const r = await acquire(env, { runner_id: b.runner_id, kind: b.kind, ttl_s: b.ttl_s });
    if (!r.ok) return json({ ok: false, holder: r.holder ? { runner_id: r.holder.runner_id, kind: r.holder.kind,
      expires_at: r.holder.expires_at, renewed_at: r.holder.renewed_at } : null, why: r.why }, 409);
    if (!before || before.runner_id !== r.lease.runner_id) {
      await event(env, before ? "took_over" : "acquired", { ...r.lease,
        detail: before ? `from ${before.runner_id} (${before.kind}), last renewed ${before.renewed_at}` : null });
    }
    // The holder just before this one, as read before the grant: the engine checks that the state it starts from is
    // that runner's last word (engine/statebackup.py continuity). A grant that raced another makes the fences not
    // follow on (previous.fence + 1 != lease.fence), which the engine treats as uncertain: it fails closed.
    const previous = before && !(before.runner_id === r.lease.runner_id && before.fence === r.lease.fence)
      ? { runner_id: before.runner_id, kind: before.kind, fence: before.fence, renewed_at: before.renewed_at,
          expires_at: before.expires_at } : null;
    return json({ ok: true, lease: r.lease, primary: r.primary, previous });
  }
  if (!Number.isSafeInteger(b.fence) || b.fence <= 0) throw new HttpError(400, "invalid fence");
  if (b.action === "renew") {
    const r = await renew(env, { runner_id: b.runner_id, fence: b.fence, ttl_s: b.ttl_s });
    return r.ok ? json({ ok: true, lease: r.lease }) : json({ ok: false, why: r.why }, 409);
  }
  if (b.action === "release") return json(await release(env, { runner_id: b.runner_id, fence: b.fence }));
  throw new HttpError(400, "unknown action");
});
