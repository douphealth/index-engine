// Every request passes through here (public/_routes.json includes "/*").
// Owner pages and /api/* need a session; /api/engine/* needs the engine token; a few owner GETs also accept the
// read-only READ_TOKEN (lib/auth.js READ_ROUTES); only the login page, its assets and what a phone needs to install the
// app (manifest, service worker, icons) are open.
import { engineAuthorized, readerAuthorized, readRouteAllowed, sessionValid } from "../lib/auth.js";
import { json, withSecurityHeaders } from "../lib/http.js";
import { checkFence, fenceExempt } from "../lib/runner.js";

// Pages serves /login.html at /login (it strips .html), so both spellings are open.
const OPEN = new Set(["/login", "/login.html", "/login.js", "/app.css", "/favicon.svg", "/api/auth/login",
  "/manifest.webmanifest", "/sw.js", "/icon-192.png", "/icon-512.png", "/apple-touch-icon.png", "/theme.js"]);

// Where to go after signing in: this page (path and query; the browser keeps the #fragment by itself).
function loginUrl(url) {
  const login = new URL("/login", url);
  const back = url.pathname + url.search;
  if (back !== "/" && back.startsWith("/") && !back.startsWith("//")) login.searchParams.set("next", back);
  return login.toString();
}

export async function onRequest(ctx) {
  const { request, env } = ctx;
  const url = new URL(request.url);
  const path = url.pathname;

  if (path.startsWith("/api/engine/")) {
    if (!(await engineAuthorized(request, env))) return withSecurityHeaders(json({ error: "unauthorized" }, 401));
    // Every engine write carries the runner lease's fence (lib/runner.js): a runner that lost the lease is refused
    // ('enforce') or recorded ('observe', the default, so engines from before the lease keep working).
    if (!fenceExempt(path, request.method)) {
      const f = await checkFence(env, request);
      if (!f.ok) return withSecurityHeaders(json({ error: "fenced", why: f.why }, 409));
    }
    return withSecurityHeaders(await ctx.next());
  }
  if (OPEN.has(path)) return withSecurityHeaders(await ctx.next());
  // Read-only bearer: GET/HEAD on the allowlist only. Anything else falls through to the session check below.
  if (readRouteAllowed(path, request.method) && (await readerAuthorized(request, env))) {
    return withSecurityHeaders(await ctx.next());
  }

  if (!(await sessionValid(request, env))) {
    if (path.startsWith("/api/")) return withSecurityHeaders(json({ error: "unauthorized" }, 401));
    return withSecurityHeaders(Response.redirect(loginUrl(url), 302));
  }
  // State-changing owner calls must be same-origin JSON: a form or a page on another site cannot send that, so this
  // blocks cross-site requests even though the session cookie is SameSite=Lax.
  if (request.method !== "GET" && request.method !== "HEAD") {
    const ct = request.headers.get("Content-Type") || "";
    const origin = request.headers.get("Origin");
    if (!ct.startsWith("application/json") || (origin && origin !== url.origin)) {
      return withSecurityHeaders(json({ error: "forbidden" }, 403));
    }
  }
  return withSecurityHeaders(await ctx.next());
}
