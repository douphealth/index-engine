"use strict";
const test = require("node:test"), assert = require("node:assert/strict");
const { call } = require("./d1-shim.cjs");

test("coordination domain discovery includes all KV list pages", async () => {
  const { onRequestGet } = await import("../functions/api/engine/coord.js");
  const calls = [];
  const env = { DATA: { async list(opts) {
    calls.push(opts);
    return opts.cursor
      ? { keys: [{ name: "coord:b.com" }, { name: "coord:a.com" }], list_complete: true }
      : { keys: [{ name: "coord:a.com" }], list_complete: false, cursor: "next" };
  } } };
  const r = await call(onRequestGet, env, new Request("https://example.test/api/engine/coord"));
  assert.equal(r.status, 200);
  assert.deepEqual(r.body.domains, ["a.com", "b.com"]);
  assert.equal(calls[1].cursor, "next");
});

test("incomplete coordination list without a cursor fails instead of publishing partial inventory", async () => {
  const { onRequestGet } = await import("../functions/api/engine/coord.js");
  const env = { DATA: { async list() { return { keys: [], list_complete: false }; } } };
  const r = await call(onRequestGet, env, new Request("https://example.test/api/engine/coord"));
  assert.equal(r.status, 503);
});
