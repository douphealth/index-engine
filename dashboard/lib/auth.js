// Owner session (password -> signed cookie) and engine bearer token.
// Secrets (Worker secrets): DASHBOARD_PASSWORD, SESSION_SECRET, ENGINE_TOKEN.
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
