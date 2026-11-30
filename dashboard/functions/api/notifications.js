// What the service worker shows after a push (the push itself carries no text):
// GET /api/notifications?since=<iso> -> {items: [{id, at, kind, severity, title, body, url}]}
// The notifications after `since` (default: the last hour), at most the newest 20, oldest first. url is a path in this
// dashboard (/#/runs, /#/alerts...).
import { ago, handle, HOUR_MS, json } from "../../lib/http.js";

const MAX_ITEMS = 20;

export const onRequestGet = handle(async ({ request, env }) => {
  const q = new URL(request.url).searchParams.get("since") || "";
  const t = q.length <= 40 ? Date.parse(q) : NaN;
  const since = Number.isFinite(t) ? new Date(t).toISOString() : ago(HOUR_MS);
  const { results } = await env.DB.prepare(
    "SELECT id, at, kind, severity, title, body, url FROM notifications WHERE at > ? ORDER BY at DESC, id DESC LIMIT ?"
  ).bind(since, MAX_ITEMS).all();
  return json({ items: results.reverse() });
});
