// The engine uploads its results: summary, log, health, site:<domain>, the parts of a site's table
// (site:<domain>:prune|opportunities|crawl|revival|diagnosis|aeo) and each run's own log (log:<run id>, kept 14 days).
// Streamed straight into KV (no parsing). Gzipped uploads (X-Content-Gzip: 1) are stored as-is and served with
// Content-Encoding: gzip.
//
// With X-Generation: <ms timestamp> a site key is stored under its versioned key v:<generation>:<key> and answered
// with {ref}; readers see it only once the engine commits the site (POST /api/engine/commit, lib/manifest.js).
import { handle, json } from "../../../../lib/http.js";
import { dropSite, GEN_RE, versioned } from "../../../../lib/manifest.js";

const MAX_BYTES = 20 * 1024 * 1024;
const RUN_LOG_TTL_S = 14 * 24 * 3600;
const SITE_KEY = /^site:[a-z0-9.-]{3,80}(:(prune|opportunities|crawl|revival|diagnosis|aeo))?$/;
export const RUN_LOG_KEY = /^log:\d{1,10}$/;

// This engine's portfolio-coord/1 claims per site (engine/portfolio_coord.py), served to the coord-publish workflow
// by GET /api/engine/coord, which commits them to data/coord/ for the sibling engines.
export const COORD_KEY = /^coord:[a-z0-9.-]{3,80}$/;

export function validKey(key) {
  return COORD_KEY.test(key) || key === "summary" || key === "log" || key === "health" || RUN_LOG_KEY.test(key) || SITE_KEY.test(key);
}

export const onRequestPut = handle(async ({ request, params, env }) => {
  const key = String(params.key || "");
  if (!validKey(key)) return json({ error: "invalid key" }, 400);
  if (Number(request.headers.get("Content-Length") || 0) > MAX_BYTES) return json({ error: "too large" }, 413);
  const gzip = request.headers.get("X-Content-Gzip") === "1";
  const options = { metadata: { updated_at: new Date().toISOString(), gzip } };
  if (RUN_LOG_KEY.test(key)) options.expirationTtl = RUN_LOG_TTL_S;
  const generation = request.headers.get("X-Generation");
  if (SITE_KEY.test(key) && generation && GEN_RE.test(generation)) {
    const ref = versioned(generation, key);
    await env.DATA.put(ref, request.body, options);
    return json({ ok: true, key, gzip, ref });
  }
  await env.DATA.put(key, request.body, options);
  if (SITE_KEY.test(key)) await dropSite(env, key);      // an unversioned upload of a site wins over its committed set
  return json({ ok: true, key, gzip });
});
