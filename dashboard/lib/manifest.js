// Atomic generations of the site tables (Index Engine 3.0).
//
// A site's table and its parts are separate KV values, written one by one. Before generations a reader could get the
// table of one run and a part of another, and a run whose upload broke half-way left a site mixed. Now the engine
// uploads every value of a run with X-Generation: <ms timestamp>, which ingest stores under its own versioned key
// v:<generation>:<key>; nothing a reader sees changes yet. When all of a site's values arrived, the engine commits the
// site: one KV write of `manifest` switches the site to its new set of versioned keys at once. A site whose upload
// broke is not committed and keeps its previous set. The previous set of each site stays readable (manifest.prev), so
// a page that loaded the summary just before a commit still reads one consistent version (?at=<table_at>).
//
// An upload without X-Generation (an older engine, e.g. after a rollback) writes the plain key as before and takes the
// site out of the manifest, so the newest upload always wins.
export const MANIFEST = "manifest";
export const GEN_RE = /^\d{10,16}$/;
const GC_AGE_MS = 48 * 3600 * 1000;      // an unreferenced versioned key is deleted once it is this old

export const baseOf = (key) => key.split(":").slice(0, 2).join(":");      // "site:a.com:prune" -> "site:a.com"
export const versioned = (generation, key) => `v:${generation}:${key}`;

export function parseVersioned(ref) {
  const m = /^v:(\d{10,16}):(.+)$/.exec(String(ref || ""));
  return m ? { generation: Number(m[1]), key: m[2] } : null;
}

export async function readManifest(env) {
  const m = env.DATA.get ? await env.DATA.get(MANIFEST, "json") : null;
  return m && typeof m === "object" ? { generation: m.generation || 0, sites: m.sites || {}, prev: m.prev || {} } : null;
}

// The versioned key a reader gets for `key`: the site's group whose table_at is `at` (current or previous), else the
// current group. undefined when the manifest does not cover the site (plain key); null when the group has no such part.
export function resolve(manifest, key, at) {
  if (!manifest) return undefined;
  const base = baseOf(key);
  const cur = manifest.sites[base], prev = manifest.prev[base];
  const group = (at && prev && prev.at === at && !(cur && cur.at === at)) ? prev : cur;
  if (!group) return undefined;
  return group.keys && group.keys[key] ? group.keys[key] : null;
}

// The group a reader should get for `key` and `at`, with which one it is: {group, which: "current"|"previous"}, or
// null when the manifest does not cover the site.
export function groupFor(manifest, key, at) {
  if (!manifest) return null;
  const base = baseOf(key);
  const cur = manifest.sites[base], prev = manifest.prev[base];
  if (at && prev && prev.at === at && !(cur && cur.at === at)) return { group: prev, which: "previous" };
  return cur ? { group: cur, which: "current" } : null;
}

// Commit groups {base: {at, keys: {key: ref}}} of one generation. Returns {manifest, stale: [bases]}. A group older
// than the site's committed generation is never applied (a runner that comes back late, e.g. the PC after a hosted
// runner committed newer data, must not roll the site back); an equal generation is an idempotent re-commit.
export function mergedChecked(manifest, generation, groups) {
  const cur = manifest || { generation: 0, sites: {}, prev: {} };
  const sites = { ...cur.sites }, prev = { ...cur.prev };
  const stale = [];
  for (const [base, group] of Object.entries(groups)) {
    const have = cur.sites[base];
    if (have && Number(have.generation) > generation) { stale.push(base); continue; }
    if (have && Number(have.generation) === generation) { sites[base] = { ...have, at: group.at || have.at, keys: group.keys }; continue; }
    if (have) prev[base] = have;
    sites[base] = { at: group.at || null, generation, keys: group.keys };
  }
  return { manifest: { generation: Math.max(Number(cur.generation) || 0, generation), at: new Date().toISOString(), sites, prev }, stale };
}

export function merged(manifest, generation, groups) {
  return mergedChecked(manifest, generation, groups).manifest;
}

export function referenced(manifest) {
  const out = new Set();
  for (const groups of [manifest.sites, manifest.prev]) {
    for (const g of Object.values(groups || {})) for (const ref of Object.values(g.keys || {})) out.add(ref);
  }
  return out;
}

// Versioned keys that no group references and that are older than GC_AGE_MS (an upload in progress, or a value the
// engine may still reuse unchanged, is never that old). At most one KV list page per commit.
export async function collect(env, manifest, now = Date.now()) {
  if (!env.DATA.list || !env.DATA.delete) return 0;
  const keep = referenced(manifest);
  const page = await env.DATA.list({ prefix: "v:", limit: 1000 });
  let n = 0;
  for (const { name } of page.keys || []) {
    const v = parseVersioned(name);
    if (!v || keep.has(name) || now - v.generation < GC_AGE_MS) continue;
    await env.DATA.delete(name);
    n += 1;
  }
  return n;
}

// A plain (unversioned) upload of a site key takes that site out of the manifest: the newest upload wins.
export async function dropSite(env, key) {
  const manifest = await readManifest(env);
  const base = baseOf(key);
  if (!manifest || !(manifest.sites[base] || manifest.prev[base])) return false;
  delete manifest.sites[base];
  delete manifest.prev[base];
  await env.DATA.put(MANIFEST, JSON.stringify(manifest));
  return true;
}
