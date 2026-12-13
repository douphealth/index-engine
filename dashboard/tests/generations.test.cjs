"use strict";
// Index Engine 3.0 item 8: a site's table and parts switch together (atomic generation manifest), a broken upload
// leaves the previous version whole, a page holding an older summary still reads one version, and an older engine's
// plain upload wins.
const test = require("node:test"), assert = require("node:assert/strict");
const { kv, call } = require("./d1-shim.cjs");

const GEN1 = "1765000000000", GEN2 = "1765000600000";
const ingest = () => import("../functions/api/engine/ingest/[key].js");
const commit = () => import("../functions/api/engine/commit.js");
const data = () => import("../functions/api/data/[[path]].js");

async function put(env, key, body, generation) {
  const { onRequestPut } = await ingest();
  const headers = generation ? { "X-Generation": generation } : {};
  return call(onRequestPut, env, new Request(`https://example.test/api/engine/ingest/${key}`, { method: "PUT", body, headers }), { key });
}
async function commitSites(env, generation, sites) {
  const { onRequestPost } = await commit();
  return call(onRequestPost, env, new Request("https://example.test/api/engine/commit",
    { method: "POST", body: JSON.stringify({ generation, sites }), headers: { "Content-Type": "application/json" } }));
}
async function read(env, part, at) {
  const { onRequestGet } = await data();
  const q = new URLSearchParams();
  if (part) q.set("part", part);
  if (at) q.set("at", at);
  const res = await onRequestGet({ env, params: { path: ["site", "a.com"] }, request: new Request(`https://example.test/api/data/site/a.com?${q}`) });
  return res.status === 200 ? res.json() : res.status;
}
async function upload(env, gen, at, { breakPart = false } = {}) {
  const t = await put(env, "site:a.com", JSON.stringify({ generated_at: at }), gen);
  const keys = { "site:a.com": t.body.ref };
  const p = breakPart ? null : await put(env, "site:a.com:prune", JSON.stringify({ generated_at: at, part: "prune" }), gen);
  if (p) keys["site:a.com:prune"] = p.body.ref;
  return { keys, complete: !breakPart };
}

test("nothing uploaded with a generation is visible before the commit; after it the table and part switch together", async () => {
  const env = { DATA: kv() };
  await put(env, "site:a.com", JSON.stringify({ generated_at: "old" }));
  await put(env, "site:a.com:prune", JSON.stringify({ generated_at: "old", part: "prune" }));
  const g = await upload(env, GEN1, "new");
  assert.equal((await read(env)).generated_at, "old");                 // uploaded, not committed
  assert.equal((await read(env, "prune")).generated_at, "old");
  const r = await commitSites(env, GEN1, { "site:a.com": { at: "new", keys: g.keys } });
  assert.equal(r.status, 200);
  assert.equal((await read(env)).generated_at, "new");
  assert.equal((await read(env, "prune")).generated_at, "new");
});

test("a broken upload is not committed: readers keep the previous version whole", async () => {
  const env = { DATA: kv() };
  const g1 = await upload(env, GEN1, "v1");
  await commitSites(env, GEN1, { "site:a.com": { at: "v1", keys: g1.keys } });
  await upload(env, GEN2, "v2", { breakPart: true });                  // the engine commits only complete sites
  assert.equal((await read(env)).generated_at, "v1");
  assert.equal((await read(env, "prune")).generated_at, "v1");
});

test("a page that loaded the summary before a commit still reads the version it was told about", async () => {
  const env = { DATA: kv() };
  const g1 = await upload(env, GEN1, "v1");
  await commitSites(env, GEN1, { "site:a.com": { at: "v1", keys: g1.keys } });
  const g2 = await upload(env, GEN2, "v2");
  await commitSites(env, GEN2, { "site:a.com": { at: "v2", keys: g2.keys } });
  assert.equal((await read(env, "prune", "v1")).generated_at, "v1");
  assert.equal((await read(env, "prune", "v2")).generated_at, "v2");
  assert.equal((await read(env, "prune")).generated_at, "v2");
});

test("an upload from an engine without generations wins over the committed set", async () => {
  const env = { DATA: kv() };
  const g1 = await upload(env, GEN1, "v1");
  await commitSites(env, GEN1, { "site:a.com": { at: "v1", keys: g1.keys } });
  await put(env, "site:a.com", JSON.stringify({ generated_at: "plain" }));
  assert.equal((await read(env)).generated_at, "plain");
});

test("a commit naming keys of another site or a malformed ref is refused", async () => {
  const env = { DATA: kv() };
  const g1 = await upload(env, GEN1, "v1");
  assert.equal((await commitSites(env, GEN1, { "site:b.com": { at: "v1", keys: g1.keys } })).status, 400);
  assert.equal((await commitSites(env, GEN1, { "site:a.com": { at: "v1", keys: { "site:a.com": "site:a.com" } } })).status, 400);
  assert.equal((await commitSites(env, "x", { "site:a.com": { at: "v1", keys: g1.keys } })).status, 400);
});

test("old versioned values no version references are collected; the current and previous sets are kept", async () => {
  const env = { DATA: kv() };
  const old = "1700000000000";
  const g0 = await upload(env, old, "v0");
  await commitSites(env, old, { "site:a.com": { at: "v0", keys: g0.keys } });
  const stray = await put(env, "site:a.com:crawl", "{}", old);         // uploaded, never committed
  const g1 = await upload(env, GEN1, "v1");
  await commitSites(env, GEN1, { "site:a.com": { at: "v1", keys: g1.keys } });
  const g2 = await upload(env, GEN2, "v2");
  const r = await commitSites(env, GEN2, { "site:a.com": { at: "v2", keys: g2.keys } });
  assert.equal(r.body.collected, 2);                                    // v0's table and part; the stray went one commit earlier
  assert.equal(env.DATA.entries[stray.body.ref], undefined);
  for (const ref of Object.values(g0.keys)) assert.equal(env.DATA.entries[ref], undefined);
  for (const ref of [...Object.values(g1.keys), ...Object.values(g2.keys)]) assert.ok(env.DATA.entries[ref], ref);
});

// 2026-12-13: stale generations, missing committed values and the version actually served.
async function readRes(env, part, at) {
  const { onRequestGet } = await data();
  const q = new URLSearchParams();
  if (part) q.set("part", part);
  if (at) q.set("at", at);
  return onRequestGet({ env, params: { path: ["site", "a.com"] }, request: new Request(`https://example.test/api/data/site/a.com?${q}`) });
}

test("a late commit of an older generation never rolls a site back; the same generation again is idempotent", async () => {
  const env = { DATA: kv() };
  const g2 = await upload(env, GEN2, "v2");
  assert.equal((await commitSites(env, GEN2, { "site:a.com": { at: "v2", keys: g2.keys } })).status, 200);
  const g1 = await upload(env, GEN1, "v1");                             // the PC comes back with an older run
  const r = await commitSites(env, GEN1, { "site:a.com": { at: "v1", keys: g1.keys } });
  assert.equal(r.status, 409);
  assert.deepEqual(r.body.stale, ["site:a.com"]);
  assert.equal((await read(env)).generated_at, "v2");
  const again = await commitSites(env, GEN2, { "site:a.com": { at: "v2", keys: g2.keys } });
  assert.equal(again.status, 200);
  const m = await env.DATA.get("manifest", "json");
  assert.equal(m.prev["site:a.com"], undefined);                        // a re-commit does not push v2 into prev
});

test("a committed value that is not readable is served from the other committed version, never the plain key", async () => {
  const env = { DATA: kv() };
  await put(env, "site:a.com", JSON.stringify({ generated_at: "ancient" }));   // a pre-generation plain upload
  const g1 = await upload(env, GEN1, "v1");
  await commitSites(env, GEN1, { "site:a.com": { at: "v1", keys: g1.keys } });
  const g2 = await upload(env, GEN2, "v2");
  await commitSites(env, GEN2, { "site:a.com": { at: "v2", keys: g2.keys } });
  delete env.DATA.entries[g2.keys["site:a.com"]];                       // not propagated yet
  const res = await readRes(env);
  assert.equal(res.status, 200);
  assert.equal(res.headers.get("X-Table-At"), "v1");
  assert.equal((await res.json()).generated_at, "v1");
  delete env.DATA.entries[g1.keys["site:a.com"]];
  const gone = await readRes(env);
  assert.equal(gone.status, 503);                                       // retry, rather than "ancient"
  assert.equal(gone.headers.get("Retry-After"), "30");
});

test("every site read names the version it served", async () => {
  const env = { DATA: kv() };
  const g1 = await upload(env, GEN1, "v1");
  await commitSites(env, GEN1, { "site:a.com": { at: "v1", keys: g1.keys } });
  const g2 = await upload(env, GEN2, "v2");
  await commitSites(env, GEN2, { "site:a.com": { at: "v2", keys: g2.keys } });
  assert.equal((await readRes(env, "prune", "v1")).headers.get("X-Table-At"), "v1");
  assert.equal((await readRes(env, "prune", "v9")).headers.get("X-Table-At"), "v2");   // unknown version: current, labelled
  assert.equal((await readRes(env, null, null)).headers.get("X-Generation"), GEN2);
});
