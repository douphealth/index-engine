// This engine's portfolio-coord/1 claims (engine/portfolio_coord.py), uploaded by the runner as coord:<domain> and read
// by the coord-publish workflow, which commits them to data/coord/<domain>.json in the public repository where the
// sibling engines read them (douphealth/aeo-optimization aeo/coord.py). GET -> {domains: [...]};
// GET ?domain=<domain> -> the document (application/json), 404 when there is none.
import { handle, HttpError, json } from "../../../lib/http.js";

const DOMAIN_RE = /^[a-z0-9.-]{3,80}$/;

export const onRequestGet = handle(async ({ request, env }) => {
  const domain = new URL(request.url).searchParams.get("domain");
  if (domain === null) {
    const { keys } = await env.DATA.list({ prefix: "coord:" });
    return json({ domains: keys.map((k) => k.name.slice(6)).filter((d) => DOMAIN_RE.test(d)) });
  }
  if (!DOMAIN_RE.test(domain)) throw new HttpError(400, "invalid domain");
  const body = await env.DATA.get(`coord:${domain}`);
  if (body === null) throw new HttpError(404, "no claims for this domain");
  let doc;
  try { doc = JSON.parse(body); } catch { throw new HttpError(500, "stored claims are not JSON"); }
  if (!doc || doc.schema !== "portfolio-coord/1" || doc.domain !== domain) throw new HttpError(500, "stored claims are not portfolio-coord/1");
  return new Response(body, { headers: { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store" } });
});
