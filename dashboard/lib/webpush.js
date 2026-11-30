// Delivery of the watchdog's notifications: Web Push to the phones that asked for it, and an optional ntfy topic.
//
// Web Push carries no payload (so nothing needs encrypting): the push only wakes the phone's service worker, which
// fetches the text from /api/notifications. Each push is authorised by a VAPID token (a JWT signed with ES256 through
// WebCrypto). Worker secrets (`npm run vapid` prints a fresh pair and the commands that store it):
//   VAPID_PRIVATE_KEY  PKCS8, base64url (a raw 32-byte key, as other VAPID tools print it, works too)
//   VAPID_PUBLIC_KEY   the uncompressed P-256 point, base64url (what the browser subscribes with)
//   VAPID_SUBJECT      mailto:<owner address> (falls back to DASHBOARD_URL)
// Optional: NTFY_URL (https://ntfy.sh/<long random topic>, or a self-hosted server) and NTFY_TOKEN (an access token).
// These are dashboard secrets: no engine credential is involved, and no credential leaves the PC.

const enc = new TextEncoder();
const MAX_FAILS = 10;               // a subscription that failed this many times in a row is dropped
const JWT_HOURS = 12;               // push services accept at most 24 h
const PUSH_TTL_S = 3600;            // a phone that is off for longer than an hour misses that push (the digest repeats it)

// The global fetch, called as a plain function (Workers refuse it when called as a method of another object).
const send = (url, init) => fetch(url, init);

function b64(bytes) {
  let s = "";
  for (const b of bytes) s += String.fromCharCode(b);
  return btoa(s);
}

export const b64urlEncode = (bytes) => b64(bytes).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");

export function b64urlDecode(text) {
  const s = String(text || "").trim().replace(/-/g, "+").replace(/_/g, "/").replace(/=+$/, "");
  const bin = atob(s + "=".repeat((4 - (s.length % 4)) % 4));
  return Uint8Array.from(bin, (c) => c.charCodeAt(0));
}

// Push is possible when both halves of the VAPID pair are set.
export const vapidConfigured = (env) => Boolean(env && env.VAPID_PRIVATE_KEY && env.VAPID_PUBLIC_KEY);

const subject = (env) => env.VAPID_SUBJECT || env.DASHBOARD_URL || "mailto:owner@index-engine.invalid";

async function signingKey(env) {
  const d = b64urlDecode(env.VAPID_PRIVATE_KEY);
  const alg = { name: "ECDSA", namedCurve: "P-256" };
  if (d.length !== 32) return crypto.subtle.importKey("pkcs8", d, alg, false, ["sign"]);
  // A bare private scalar: WebCrypto needs the public point with it.
  const pub = b64urlDecode(env.VAPID_PUBLIC_KEY);
  if (pub.length !== 65 || pub[0] !== 4) throw new Error("VAPID_PUBLIC_KEY is not an uncompressed P-256 public key");
  const jwk = { kty: "EC", crv: "P-256", d: b64urlEncode(d), x: b64urlEncode(pub.slice(1, 33)), y: b64urlEncode(pub.slice(33)) };
  return crypto.subtle.importKey("jwk", jwk, alg, false, ["sign"]);
}

// The VAPID JWT for one push service (audience: the endpoint's origin). WebCrypto's ECDSA signature is already the
// raw r||s form that JWS ES256 uses.
export async function vapidJwt(env, audience, nowMs = Date.now(), key = null) {
  const part = (o) => b64urlEncode(enc.encode(JSON.stringify(o)));
  const input = `${part({ typ: "JWT", alg: "ES256" })}.${part({ aud: audience, exp: Math.floor(nowMs / 1000) + JWT_HOURS * 3600, sub: subject(env) })}`;
  const sig = await crypto.subtle.sign({ name: "ECDSA", hash: "SHA-256" }, key || (await signingKey(env)), enc.encode(input));
  return `${input}.${b64urlEncode(new Uint8Array(sig))}`;
}

// Push to every subscription; drop the ones the push service reports gone (404/410) or that keep failing.
// -> {sent, failed, removed}
export async function pushAll(env, urgency, { now = Date.now(), fetcher = send } = {}) {
  const out = { sent: 0, failed: 0, removed: 0 };
  if (!vapidConfigured(env)) return out;
  const { results: subs } = await env.DB.prepare("SELECT endpoint FROM push_subscriptions").all();
  if (!subs.length) return out;
  const key = await signingKey(env);
  const jwts = new Map();
  const tokenFor = async (aud) => {
    if (!jwts.has(aud)) jwts.set(aud, await vapidJwt(env, aud, now, key));
    return jwts.get(aud);
  };
  const t = new Date(now).toISOString();
  const updates = [];
  await Promise.all(subs.map(async ({ endpoint }) => {
    let status = 0;
    try {
      const res = await fetcher(endpoint, {
        method: "POST",
        body: "",
        headers: { Authorization: `vapid t=${await tokenFor(new URL(endpoint).origin)}, k=${env.VAPID_PUBLIC_KEY}`,
          TTL: String(PUSH_TTL_S), Urgency: urgency === "high" ? "high" : "normal" },
      });
      status = res.status;
    } catch (e) {
      console.error(`push to ${originOf(endpoint)} failed: ${e && e.message}`);
    }
    if (status >= 200 && status < 300) {
      out.sent += 1;
      updates.push(env.DB.prepare("UPDATE push_subscriptions SET last_ok_at = ?, fail_count = 0 WHERE endpoint = ?").bind(t, endpoint));
    } else if (status === 404 || status === 410) {
      out.removed += 1;
      updates.push(env.DB.prepare("DELETE FROM push_subscriptions WHERE endpoint = ?").bind(endpoint));
    } else {
      out.failed += 1;
      updates.push(env.DB.prepare("UPDATE push_subscriptions SET fail_count = fail_count + 1 WHERE endpoint = ?").bind(endpoint));
    }
  }));
  if (out.failed) updates.push(env.DB.prepare("DELETE FROM push_subscriptions WHERE fail_count >= ?").bind(MAX_FAILS));
  if (updates.length) await env.DB.batch(updates);
  return out;
}

const originOf = (u) => { try { return new URL(u).origin; } catch { return "?"; } };

const PRIORITY = { high: 4, warn: 3, info: 3, good: 2 };
const TAGS = { high: "rotating_light", warn: "warning", info: "bell", good: "white_check_mark" };

// HTTP headers are Latin-1: anything else goes as an RFC 2047 encoded word, which ntfy decodes.
function headerText(s) {
  const text = String(s || "").replace(/[\r\n]+/g, " ").slice(0, 200);
  return /^[\x20-\x7e]*$/.test(text) ? text : `=?UTF-8?B?${b64(enc.encode(text))}?=`;
}

// POST the text to the ntfy topic. -> true (accepted), false (refused or unreachable), null (no topic set up)
export async function ntfy(env, n, { origin = env.DASHBOARD_URL, fetcher = send } = {}) {
  if (!env.NTFY_URL) return null;
  const headers = {
    Title: headerText(n.title),
    Priority: String(n.priority || PRIORITY[n.severity] || 3),
    Tags: TAGS[n.severity] || "bell",
  };
  if (origin && n.url) headers.Click = new URL(n.url, origin).toString();
  if (env.NTFY_TOKEN) headers.Authorization = `Bearer ${env.NTFY_TOKEN}`;
  try {
    const res = await fetcher(env.NTFY_URL, { method: "POST", body: n.body || n.title, headers });
    if (!res.ok) console.error(`ntfy refused the notification: HTTP ${res.status}`);
    return res.ok;
  } catch (e) {
    console.error(`ntfy unreachable: ${e && e.message}`);
    return false;
  }
}

// Record a notification and send it once: the row goes in first (the service worker reads it after the push), and a
// dedupe_key that is already there means it was sent before, so nothing happens.
// n: {kind, severity, urgency, title, body, url, dedupe_key, priority?}
// -> null (already sent) | {id, channels, push: {sent, failed, removed}, ntfy: true|false|null}
export async function sendNotification(env, n, { now = Date.now(), origin = env.DASHBOARD_URL, fetcher = send } = {}) {
  const at = new Date(now).toISOString();
  const { results } = await env.DB.prepare(
    `INSERT OR IGNORE INTO notifications (at, kind, severity, title, body, url, dedupe_key) VALUES (?, ?, ?, ?, ?, ?, ?)
     RETURNING id`
  ).bind(at, n.kind, n.severity, String(n.title).slice(0, 200), n.body ? String(n.body).slice(0, 2000) : null,
    n.url || null, n.dedupe_key || null).all();
  if (!results.length) return null;
  const id = results[0].id;
  let push = { sent: 0, failed: 0, removed: 0 };
  try {
    push = await pushAll(env, n.urgency, { now, fetcher });
  } catch (e) {
    console.error(`push delivery failed: ${e && e.message}`);
  }
  const viaNtfy = await ntfy(env, n, { origin, fetcher });
  const channels = [push.sent ? `push:${push.sent}` : "", viaNtfy ? "ntfy" : ""].filter(Boolean).join(",");
  await env.DB.prepare("UPDATE notifications SET sent_at = ?, channels = ? WHERE id = ?").bind(at, channels, id).run();
  return { id, channels, push, ntfy: viaNtfy };
}
