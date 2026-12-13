// Crawl results the engine uploaded to KV: /api/data/summary, /api/data/site/<site>, /api/data/log (the last daily
// run's log), /api/data/log/<run id> (that run's own log), /api/data/health (204 until the first connection check),
// and one part of a site's table: /api/data/site/<site>?part=prune|opportunities|crawl|revival|diagnosis|aeo.
// Values uploaded gzipped are passed through as-is with Content-Encoding: gzip (the browser decompresses).
//
// Each value carries an ETag made from the time the engine uploaded it. The browser keeps its copy (private: never a
// shared cache) but must ask before every use (no-cache); when nothing was uploaded since, the answer is an empty 304
// and the page is drawn from the copy it already has, instead of downloading a site's whole URL table again.
//
// Site tables and parts are read through the generation manifest (lib/manifest.js) when the engine committed one:
// ?at=<table_at> pins the read to that version of the site while it is the current or the previous one.
import { etagMatches, handle, json, SITE_RE } from "../../../lib/http.js";
import { baseOf, groupFor, readManifest } from "../../../lib/manifest.js";

const PARTS = new Set(["prune", "opportunities", "crawl", "revival", "diagnosis", "aeo"]);

// The KV key for a path (["site", "example.com"]) and an optional part; null for anything else. part applies to
// site tables only.
export function keyFor(parts, part = null) {
  if (parts.length === 1 && (parts[0] === "summary" || parts[0] === "log" || parts[0] === "health")) return parts[0];
  if (parts.length === 2 && parts[0] === "log" && /^\d{1,10}$/.test(parts[1])) return `log:${parts[1]}`;
  if (parts.length === 2 && parts[0] === "site" && SITE_RE.test(parts[1])) {
    if (!part) return `site:${parts[1]}`;
    return PARTS.has(part) ? `site:${parts[1]}:${part}` : null;
  }
  return null;
}

// "2026-11-26T09:15:02.123Z" -> "\"20261126091502123\""; null when the value was stored before uploads were dated.
export function etagFor(metadata) {
  const digits = String((metadata && metadata.updated_at) || "").replace(/\D/g, "");
  return digits.length >= 14 ? `"${digits}${metadata.gzip ? "g" : ""}"` : null;
}

export const onRequestGet = handle(async ({ params, env, request }) => {
  const query = request ? new URL(request.url).searchParams : new URLSearchParams();
  const part = query.get("part");
  const key = keyFor([].concat(params.path || []), part);
  if (!key) return json({ error: "not found" }, 404);
  let got = null, served = null;
  if (key.startsWith("site:")) {
    // Generation-consistent reads: a site in the manifest is served only from one of its committed groups, never from
    // the plain (pre-generation) key, which may hold a much older upload. X-Table-At names the version served, so a
    // page can tell when it got another version than the one it asked for (?at=) and must not cache it as that one.
    const manifest = await readManifest(env);
    const hit = groupFor(manifest, key, query.get("at"));
    if (hit) {
      const ref = hit.group.keys && hit.group.keys[key];
      if (!ref) return json({ error: "no data yet" }, 404);              // this version of the site has no such part
      got = await env.DATA.getWithMetadata(ref, { type: "stream" });
      served = hit.group;
      if (got.value === null) {
        // Not readable here yet (KV propagation) or collected: the other committed group, whole, else a retryable
        // error. Never a mix of versions.
        const base = baseOf(key);
        const other = hit.which === "current" ? manifest.prev[base] : manifest.sites[base];
        const alt = other && other.keys && other.keys[key];
        got = alt ? await env.DATA.getWithMetadata(alt, { type: "stream" }) : got;
        served = other;
        if (got.value === null) {
          return new Response(JSON.stringify({ error: "this version of the site is not readable yet; retry shortly" }),
            { status: 503, headers: { "Content-Type": "application/json; charset=utf-8", "Retry-After": "30", "Cache-Control": "no-store" } });
        }
      }
    }
  }
  let { value, metadata } = got || await env.DATA.getWithMetadata(key, { type: "stream" });
  if (value === null) {
    // No connection check uploaded yet is a normal state, not an error.
    if (key === "health") return new Response(null, { status: 204, headers: { "Cache-Control": "no-store" } });
    return json({ error: "no data yet" }, 404);
  }
  const etag = etagFor(metadata);
  const headers = {
    "Content-Type": key.startsWith("log") ? "text/plain; charset=utf-8" : "application/json; charset=utf-8",
    "Cache-Control": etag ? "private, no-cache" : "private, no-store",
  };
  if (etag) headers.ETag = etag;
  if (served) {
    headers["X-Table-At"] = String(served.at || "");
    headers["X-Generation"] = String(served.generation || "");
  }
  if (etagMatches(request && request.headers.get("If-None-Match"), etag)) {
    if (value.cancel) await value.cancel();
    return new Response(null, { status: 304, headers: { "Cache-Control": headers["Cache-Control"], ETag: etag } });
  }
  if (metadata && metadata.gzip) {
    headers["Content-Encoding"] = "gzip";
    return new Response(value, { headers, encodeBody: "manual" });
  }
  return new Response(value, { headers });
});
