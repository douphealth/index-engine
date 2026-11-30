// Acknowledge one alert ({id}), a group ({ids: [...]}, at most 500) or all open ones ({all: true}).
// changed is counted with RETURNING: D1's meta.changes also counts the state-version trigger's write.
import { handle, HttpError, json, readJson } from "../../lib/http.js";

const MAX_IDS = 500;
const isId = (x) => Number.isSafeInteger(x) && x > 0;

export const onRequestPost = handle(async ({ request, env }) => {
  const body = await readJson(request);
  if (!body || typeof body !== "object" || Array.isArray(body)) throw new HttpError(400, "expected an object");
  const { id, ids, all } = body;
  let stmt;
  if (all === true) {
    stmt = env.DB.prepare("UPDATE alerts SET acked = 1 WHERE acked = 0 RETURNING id");
  } else if (ids !== undefined) {
    const list = Array.isArray(ids) ? ids.map(Number) : null;
    if (!list || list.length > MAX_IDS || !list.every(isId)) throw new HttpError(400, "ids must be at most 500 alert ids");
    stmt = env.DB.prepare("UPDATE alerts SET acked = 1 WHERE acked = 0 AND id IN (SELECT value FROM json_each(?)) RETURNING id")
      .bind(JSON.stringify(list));
  } else {
    stmt = env.DB.prepare("UPDATE alerts SET acked = 1 WHERE id = ? RETURNING id").bind(Number(id));
  }
  const { results } = await stmt.all();
  return json({ ok: true, changed: results.length });
});
