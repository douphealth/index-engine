"use strict";
// /api/data/*: an unchanged upload is answered with an empty 304, so the browser reuses the copy it has. Also each
// run's own log, a site table's parts, the health report's 204 before the first check, and the dead-run sweep.
const test = require("node:test"), assert = require("node:assert/strict");
const { database, kv, post, call, iso, HOUR } = require("./d1-shim.cjs");

async function get(env, path, headers = {}, query = "") {
  const { onRequestGet } = await import("../functions/api/data/[[path]].js");
  return onRequestGet({ env, params: { path }, request: new Request(`https://example.test/api/data/x${query}`, { headers }) });
}
const env = (entries) => ({ DATA: kv(entries) });

test("a dated upload is served with an ETag the browser must revalidate", async () => {
  const e = env({ summary: { body: '{"sites":22}', metadata: { updated_at: "2026-11-26T09:15:02.123Z", gzip: false } } });
  const res = await get(e, ["summary"]);
  assert.equal(res.status, 200);
  assert.equal(res.headers.get("ETag"), '"20261126091502123"');
  assert.equal(res.headers.get("Cache-Control"), "private, no-cache");
  assert.deepEqual(await res.json(), { sites: 22 });
});

test("the same ETag gets an empty 304; a newer upload gets the data", async () => {
  const meta = { updated_at: "2026-11-26T09:15:02.123Z", gzip: false };
  const e = env({ "site:example.com": { body: '{"urls":[1,2,3]}', metadata: meta } });
  const first = await get(e, ["site", "example.com"]);
  const etag = first.headers.get("ETag");
  const again = await get(e, ["site", "example.com"], { "If-None-Match": etag });
  assert.equal(again.status, 304);
  assert.equal(await again.text(), "");
  assert.equal(again.headers.get("ETag"), etag);
  assert.equal((await get(e, ["site", "example.com"], { "If-None-Match": `W/${etag}, "other"` })).status, 304);
  meta.updated_at = "2026-11-26T09:25:10.000Z";                       // the engine uploaded again
  const fresh = await get(e, ["site", "example.com"], { "If-None-Match": etag });
  assert.equal(fresh.status, 200);
  assert.notEqual(fresh.headers.get("ETag"), etag);
  assert.deepEqual(await fresh.json(), { urls: [1, 2, 3] });
});

test("gzipped and plain uploads never share an ETag, and gzip is passed through", async () => {
  const at = "2026-11-26T09:15:02.123Z";
  const { etagFor } = await import("../functions/api/data/[[path]].js");
  assert.notEqual(etagFor({ updated_at: at, gzip: true }), etagFor({ updated_at: at, gzip: false }));
  const res = await get(env({ summary: { body: "gz-bytes", metadata: { updated_at: at, gzip: true } } }), ["summary"]);
  assert.equal(res.headers.get("Content-Encoding"), "gzip");
});

test("a value stored before uploads were dated is never cached; unknown keys are 404", async () => {
  const e = env({ log: { body: "old log", metadata: null } });
  const res = await get(e, ["log"], { "If-None-Match": '"anything"' });
  assert.equal(res.status, 200);
  assert.equal(res.headers.get("ETag"), null);
  assert.equal(res.headers.get("Cache-Control"), "private, no-store");
  assert.equal(await res.text(), "old log");
  assert.equal((await get(e, ["site", "not a domain"])).status, 404);
  assert.equal((await get(e, ["secrets"])).status, 404);
  assert.equal((await get(e, ["summary"])).status, 404, "a missing summary is still 404");
});

test("no connection check uploaded yet is an empty 204, not an error", async () => {
  const res = await get(env({}), ["health"]);
  assert.equal(res.status, 204);
  assert.equal(await res.text(), "");
});

test("each run's own log is served as text; anything but digits is 404", async () => {
  const meta = { updated_at: "2026-11-30T12:50:01.000Z", gzip: false };
  const e = env({ "log:123": { body: "run 123 log", metadata: meta }, log: { body: "daily log", metadata: meta } });
  const res = await get(e, ["log", "123"]);
  assert.equal(res.status, 200);
  assert.match(res.headers.get("Content-Type"), /^text\/plain/);
  assert.equal(await res.text(), "run 123 log");
  assert.equal(await (await get(e, ["log"])).text(), "daily log", "the plain log still works");
  for (const bad of [["log", "evil"], ["log", ""], ["log", "12345678901"], ["log", "1", "2"]]) {
    assert.equal((await get(e, bad)).status, 404, bad.join("/"));
  }
  assert.equal((await get(e, ["log", "999"])).status, 404, "a run without a log");
});

test("keyFor maps paths to KV keys", async () => {
  const { keyFor } = await import("../functions/api/data/[[path]].js");
  assert.equal(keyFor(["log", "123"]), "log:123");
  assert.equal(keyFor(["log", "x"]), null);
  assert.equal(keyFor(["site", "example.com"], "prune"), "site:example.com:prune");
  assert.equal(keyFor(["site", "example.com"], "rows"), null);
  assert.equal(keyFor(["site", "example.com"]), "site:example.com");
  assert.equal(keyFor(["site", "a.com"], "diagnosis"), "site:a.com:diagnosis");
  assert.equal(keyFor(["site", "a.com"], "aeo"), "site:a.com:aeo");
  assert.equal(keyFor(["site", "a.com"], "aeo2"), null);
});

test("the diagnosis and aeo parts are served with an ETag and revalidate to an empty 304", async () => {
  const meta = { updated_at: "2026-12-03T08:00:00.000Z", gzip: true };
  const e = env({ "site:a.com:aeo": { body: "gz-aeo", metadata: meta }, "site:a.com:diagnosis": { body: "gz-diag", metadata: meta } });
  for (const part of ["aeo", "diagnosis"]) {
    const res = await get(e, ["site", "a.com"], {}, `?part=${part}`);
    assert.equal(res.status, 200, part);
    assert.equal(res.headers.get("Content-Encoding"), "gzip");
    const etag = res.headers.get("ETag");
    assert.equal(etag, '"20261203080000000g"');
    const again = await get(e, ["site", "a.com"], { "If-None-Match": etag }, `?part=${part}`);
    assert.equal(again.status, 304, part);
    assert.equal(await again.text(), "");
  }
});

test("one part of a site's table is served from its own key; an unknown part is 404", async () => {
  const meta = { updated_at: "2026-11-30T12:50:01.000Z", gzip: false };
  const e = env({
    "site:example.com": { body: '{"rows":[1]}', metadata: meta },
    "site:example.com:prune": { body: '{"prune":[2]}', metadata: meta },
  });
  assert.deepEqual(await (await get(e, ["site", "example.com"], {}, "?part=prune")).json(), { prune: [2] });
  assert.equal((await get(e, ["site", "example.com"], {}, "?part=opportunities")).status, 404, "not uploaded yet: the page falls back to the full table");
  assert.equal((await get(e, ["site", "example.com"], {}, "?part=secrets")).status, 404);
  assert.deepEqual(await (await get(e, ["site", "example.com"])).json(), { rows: [1] });
});

test("the engine may upload run logs (kept 14 days) and site parts; other keys are refused", async () => {
  const { onRequestPut } = await import("../functions/api/engine/ingest/[key].js");
  const e = env({});
  const put = (key, body = "x") => call(onRequestPut, e, new Request(`https://example.test/api/engine/ingest/${key}`, { method: "PUT", body }), { key });
  assert.equal((await put("log:123", "run log")).status, 200);
  assert.equal(e.DATA.entries["log:123"].options.expirationTtl, 1209600);
  assert.equal(e.DATA.entries["log:123"].body, "run log");
  assert.equal((await put("log")).status, 200);
  assert.equal(e.DATA.entries.log.options.expirationTtl, undefined, "the daily log does not expire");
  for (const key of ["site:example.com", "site:example.com:prune", "site:example.com:opportunities", "site:example.com:crawl",
    "site:example.com:revival", "site:example.com:diagnosis", "site:example.com:aeo", "summary", "health"]) assert.equal((await put(key)).status, 200, key);
  for (const key of ["log:evil", "log:", "log:12345678901", "site:example.com:rows", "site:Bad Site", "secrets", "site:example.com:prune:x"])
    assert.equal((await put(key)).status, 400, key);
});

test("a run start closes a run left running for 4 hours; a recent one stays", async () => {
  const db = database(); try {
    db.sql.prepare("INSERT INTO runs (started_at, status, trigger) VALUES (?, 'running', 'schedule')").run(iso(4 * HOUR));
    db.sql.prepare("INSERT INTO runs (started_at, status, trigger) VALUES (?, 'running', 'fresh')").run(iso(HOUR));
    const { onRequestPost } = await import("../functions/api/engine/run.js");
    const r = await call(onRequestPost, db, post("https://example.test/api/engine/run", { event: "start", trigger: "schedule", options: {} }));
    assert.equal(r.status, 200);
    const rows = db.sql.prepare("SELECT id, status, finished_at, error FROM runs ORDER BY id").all();
    assert.equal(rows[0].status, "failed");
    assert.ok(rows[0].finished_at);
    assert.match(rows[0].error, /stopped before finishing/);
    assert.equal(rows[1].status, "running");
    assert.equal(rows[2].id, r.body.id);
    assert.equal(rows[2].status, "running");
  } finally { db.sql.close(); }
});

test("a run's error keeps up to 4,000 characters", async () => {
  const db = database(); try {
    const { onRequestPost } = await import("../functions/api/engine/run.js");
    const id = (await call(onRequestPost, db, post("https://example.test/api/engine/run", { event: "start", trigger: "manual" }))).body.id;
    await call(onRequestPost, db, post("https://example.test/api/engine/run", { event: "finish", id, status: "failed", error: "e".repeat(5000) }));
    assert.equal(db.sql.prepare("SELECT error FROM runs WHERE id = ?").get(id).error.length, 4000);
  } finally { db.sql.close(); }
});
