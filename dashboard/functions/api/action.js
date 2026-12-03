// Dismiss, snooze or restore one recommendation that is not a queue row (the Actions page): {key, site, action:
// dismiss | snooze | restore, days: 1..90, default 7}. Owner session only: the middleware (functions/_middleware.js)
// checks the session and that the call is same-origin JSON, as for every other owner write. Queue rows are decided
// through /api/link, /api/cleanup and /api/prune, and one page through /api/url; this never touches those.
// Answers {ok, action_state} with the rows /api/state returns, so the page redraws without waiting for its next poll.
import { handle, HttpError, json, now, readJson, SITE_RE } from "../../lib/http.js";

const KEY_RE = /^[a-z_]{2,24}(:[A-Za-z0-9._~:/?#=&%-]{1,300})?$/;
const DAY_MS = 24 * 3600 * 1000;

export const onRequestPost = handle(async ({ request, env }) => {
  const body = (await readJson(request)) || {};
  const { key, action } = body;
  const site = body.site === undefined || body.site === null ? null : body.site;
  const days = body.days === undefined || body.days === null ? 7 : body.days;
  if (typeof key !== "string" || !KEY_RE.test(key)) throw new HttpError(400, "invalid key");
  if (site !== null && (typeof site !== "string" || !SITE_RE.test(site))) throw new HttpError(400, "invalid site");
  if (!Number.isInteger(days) || days < 1 || days > 90) throw new HttpError(400, "days must be a whole number from 1 to 90");
  const t = now();
  let write;
  if (action === "dismiss" || action === "snooze") {
    write = env.DB.prepare(`INSERT INTO action_state (key, site, status, until, updated_at) VALUES (?, ?, ?, ?, ?)
      ON CONFLICT(key) DO UPDATE SET site = excluded.site, status = excluded.status, until = excluded.until, updated_at = excluded.updated_at`)
      .bind(key, site, action === "snooze" ? "snoozed" : "dismissed", action === "snooze" ? new Date(Date.now() + days * DAY_MS).toISOString() : null, t);
  } else if (action === "restore") {
    write = env.DB.prepare("DELETE FROM action_state WHERE key = ?").bind(key);
  } else {
    throw new HttpError(400, "unknown action");
  }
  // The same rows as /api/state: the newest first, so past 2000 a fresh dismissal is never the one left out.
  const [, active] = await env.DB.batch([write,
    env.DB.prepare("SELECT key, site, status, until, updated_at FROM action_state WHERE status = 'dismissed' OR until > ? ORDER BY updated_at DESC LIMIT 2000").bind(t)]);
  return json({ ok: true, action_state: active.results });
});
