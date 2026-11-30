// A phone turns notifications off: POST /api/push/unsubscribe {endpoint} -> {ok, removed}
import { handle, HttpError, json, readJson } from "../../../lib/http.js";

export const onRequestPost = handle(async ({ request, env }) => {
  const b = await readJson(request, 4 * 1024);
  if (!b || typeof b.endpoint !== "string" || !b.endpoint || b.endpoint.length > 1000) throw new HttpError(400, "invalid endpoint");
  // RETURNING counts the rows removed exactly.
  const { results } = await env.DB.prepare("DELETE FROM push_subscriptions WHERE endpoint = ? RETURNING endpoint")
    .bind(b.endpoint).all();
  return json({ ok: true, removed: results.length });
});
