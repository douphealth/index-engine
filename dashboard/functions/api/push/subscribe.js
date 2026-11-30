// A phone turns notifications on: POST /api/push/subscribe {endpoint, keys: {p256dh, auth}, label} -> {ok, subscriptions}
// (the PushSubscription's JSON plus a name for the device). Subscribing again updates the row. At most 20 devices are
// kept; the oldest go first.
import { handle, HttpError, json, now, readJson } from "../../../lib/http.js";
import { b64urlDecode } from "../../../lib/webpush.js";

const MAX_SUBSCRIPTIONS = 20;
const B64URL = /^[A-Za-z0-9_-]+={0,2}$/;

function keyBytes(v, name, length) {
  if (typeof v !== "string" || v.length > 200 || !B64URL.test(v)) throw new HttpError(400, `invalid keys.${name}`);
  let bytes;
  try { bytes = b64urlDecode(v); } catch { throw new HttpError(400, `invalid keys.${name}`); }
  if (bytes.length !== length) throw new HttpError(400, `invalid keys.${name}`);
  return v;
}

function endpointOf(v) {
  if (typeof v !== "string" || v.length > 1000) throw new HttpError(400, "invalid endpoint");
  let url;
  try { url = new URL(v); } catch { throw new HttpError(400, "invalid endpoint"); }
  if (url.protocol !== "https:" || url.username || url.password) throw new HttpError(400, "the endpoint must be an https URL");
  return v;                       // stored exactly as the browser gave it: unsubscribe sends the same string
}

export const onRequestPost = handle(async ({ request, env }) => {
  const b = await readJson(request, 8 * 1024);
  if (!b || typeof b !== "object" || Array.isArray(b)) throw new HttpError(400, "expected an object");
  const endpoint = endpointOf(b.endpoint);
  const keys = b.keys && typeof b.keys === "object" ? b.keys : {};
  const p256dh = keyBytes(keys.p256dh, "p256dh", 65), auth = keyBytes(keys.auth, "auth", 16);
  if (b.label !== undefined && b.label !== null && typeof b.label !== "string") throw new HttpError(400, "invalid label");
  const label = (b.label || "").trim().slice(0, 80) || null;
  const [, , count] = await env.DB.batch([
    env.DB.prepare(`INSERT INTO push_subscriptions (endpoint, p256dh, auth, label, created_at, fail_count) VALUES (?, ?, ?, ?, ?, 0)
      ON CONFLICT(endpoint) DO UPDATE SET p256dh = excluded.p256dh, auth = excluded.auth, label = excluded.label, fail_count = 0`)
      .bind(endpoint, p256dh, auth, label, now()),
    env.DB.prepare(`DELETE FROM push_subscriptions WHERE endpoint NOT IN
      (SELECT endpoint FROM push_subscriptions ORDER BY created_at DESC LIMIT ?)`).bind(MAX_SUBSCRIPTIONS),
    env.DB.prepare("SELECT COUNT(*) AS n FROM push_subscriptions"),
  ]);
  return json({ ok: true, subscriptions: count.results[0].n });
});
