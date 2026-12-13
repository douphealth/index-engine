// The engine commits the sites whose every value of one upload generation arrived: one write of the KV `manifest`
// switches each such site to its new versioned keys at once (lib/manifest.js). Body:
// {generation: "<ms>", sites: {"site:<domain>": {at: "<table generated_at>", keys: {"site:<domain>[:part]": "v:<gen>:<key>"}}}}
import { handle, json } from "../../../lib/http.js";
import { baseOf, collect, GEN_RE, MANIFEST, mergedChecked, parseVersioned, readManifest } from "../../../lib/manifest.js";
import { validKey } from "./ingest/[key].js";

const BASE_RE = /^site:[a-z0-9.-]{3,80}$/;

export function invalid(body) {
  const generation = String((body && body.generation) || "");
  if (!GEN_RE.test(generation)) return "invalid generation";
  const sites = body.sites;
  if (!sites || typeof sites !== "object" || Array.isArray(sites)) return "invalid sites";
  for (const [base, group] of Object.entries(sites)) {
    if (!BASE_RE.test(base) || !group || typeof group.keys !== "object" || !group.keys[base]) return `invalid group ${base}`;
    for (const [key, ref] of Object.entries(group.keys)) {
      const v = parseVersioned(ref);
      if (!validKey(key) || baseOf(key) !== base || !v || v.key !== key || v.generation > Number(generation)) {
        return `invalid key ${key}`;
      }
    }
  }
  return null;
}

export const onRequestPost = handle(async ({ request, env }) => {
  let body;
  try { body = await request.json(); } catch { return json({ error: "invalid json" }, 400); }
  const why = invalid(body);
  if (why) return json({ error: why }, 400);
  const { manifest, stale } = mergedChecked(await readManifest(env), Number(body.generation), body.sites);
  const committed = Object.keys(body.sites).length - stale.length;
  if (!committed) return json({ ok: false, error: "stale generation: every site already has newer data", stale }, 409);
  await env.DATA.put(MANIFEST, JSON.stringify(manifest));
  const collected = await collect(env, manifest);
  return json({ ok: true, committed, stale, generation: manifest.generation, collected });
});
