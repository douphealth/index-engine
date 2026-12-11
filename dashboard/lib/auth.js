// Owner session (password -> signed cookie) and engine bearer token.
// Secrets (Worker secrets): DASHBOARD_PASSWORD, SESSION_SECRET, ENGINE_TOKEN, and optionally READ_TOKEN.
//
// The cookie is SameSite=Lax, so a link tapped in another app (mail, chat, a notification) arrives signed in. Writes
// stay protected from other sites by the middleware: they must be JSON and same-origin.
// Each session is signed together with a fingerprint of the password, so changing DASHBOARD_PASSWORD (or
// SESSION_SECRET) signs every device out.

const enc = new TextEncoder();
export const COOKIE = "ie_session";
const SESSION_DAYS = 30;

const b64url = (buf) => btoa(String.fromCharCode(...new Uint8Array(buf))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");

async function hmac(secret, message) {
  const key = await crypto.subtle.importKey("raw", enc.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  return b64url(await crypto.subtle.sign("HMAC", key, enc.encode(message)));
}

// The first 16 hex characters of SHA-256(DASHBOARD_PASSWORD).
export async function sessionEpoch(env) {
  const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", enc.encode(String(env.DASHBOARD_PASSWORD || ""))));
  return [...digest.slice(0, 8)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

const signSession = async (env, exp) => hmac(env.SESSION_SECRET, `session:${exp}:${await sessionEpoch(env)}`);

// Constant-time equality: compare HMACs of both values under a per-call random key.
export async function safeEqual(a, b) {
  if (typeof a !== "string" || typeof b !== "string") return false;
  const k = crypto.randomUUID();
  const [x, y] = await Promise.all([hmac(k, a), hmac(k, b)]);
  let diff = x.length ^ y.length;
  for (let i = 0; i < Math.min(x.length, y.length); i++) diff |= x.charCodeAt(i) ^ y.charCodeAt(i);
  return diff === 0;
}

export async function makeSessionCookie(env) {
  const exp = Math.floor(Date.now() / 1000) + SESSION_DAYS * 86400;
  const value = `${exp}.${await signSession(env, exp)}`;
  return `${COOKIE}=${value}; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=${SESSION_DAYS * 86400}`;
}

export const clearSessionCookie = () => `${COOKIE}=; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=0`;

export async function sessionValid(request, env) {
  if (!env.SESSION_SECRET) return false;
  const cookie = request.headers.get("Cookie") || "";
  const m = cookie.match(new RegExp(`(?:^|;\\s*)${COOKIE}=([^;]+)`));
  if (!m) return false;
  const [exp, sig] = m[1].split(".");
  if (!exp || !sig || !/^\d{1,12}$/.test(exp) || Number(exp) < Date.now() / 1000) return false;
  return safeEqual(sig, await signSession(env, exp));
}

export async function engineAuthorized(request, env) {
  const h = request.headers.get("Authorization") || "";
  return Boolean(env.ENGINE_TOKEN) && h.startsWith("Bearer ") && safeEqual(h.slice(7), env.ENGINE_TOKEN);
}

// Read-only machine access (READ_TOKEN), for the portfolio control room in Mission Control. It is a separate bearer,
// never the engine token, and is accepted only for GET/HEAD on READ_ROUTES: owner reads that never write (see the
// note at the top of functions/api/state.js). It cannot reach /api/engine/*, /api/status (which caches counts) or any
// write. Unset or shorter than 24 characters, it is off.
export const READ_ROUTES = Object.freeze({ exact: ["/api/state", "/api/activity", "/api/runner"], prefix: ["/api/data/"] });

export function readRouteAllowed(path, method) {
  if (method !== "GET" && method !== "HEAD") return false;
  return READ_ROUTES.exact.includes(path) || READ_ROUTES.prefix.some((p) => path.startsWith(p) && path.length > p.length);
}

export async function readerAuthorized(request, env) {
  const token = String(env.READ_TOKEN || "");
  const h = request.headers.get("Authorization") || "";
  if (token.length < 24 || !h.startsWith("Bearer ")) return false;
  if (env.ENGINE_TOKEN && token === env.ENGINE_TOKEN) return false;      // the read token must not double as the engine's
  return safeEqual(h.slice(7), token);
}
