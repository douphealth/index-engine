"use strict";
// READ_TOKEN: a read-only bearer for Mission Control's control room. GET/HEAD on a short allowlist only; never a
// write, never /api/engine/*, never /api/status, and never accepted when it equals the engine token.
const test = require("node:test"), assert = require("node:assert/strict");

const READ = "r".repeat(40);
const ENV = { DASHBOARD_PASSWORD: "correct horse", SESSION_SECRET: "s".repeat(32), ENGINE_TOKEN: "t".repeat(40), READ_TOKEN: READ };
const ORIGIN = "https://dash.example.test";

async function through(request, env = ENV) {
  const { onRequest } = await import("../functions/_middleware.js");
  let reached = false;
  const res = await onRequest({ request, env, next: async () => { reached = true; return new Response("ok", { status: 200 }); } });
  return { res, reached };
}
const req = (path, { method = "GET", token = READ, body } = {}) => new Request(ORIGIN + path, {
  method,
  headers: { Authorization: `Bearer ${token}`, ...(body ? { "Content-Type": "application/json", Origin: ORIGIN } : {}) },
  body,
});

test("the read token opens the allowlisted owner GETs", async () => {
  for (const path of ["/api/data/summary", "/api/data/site/gearuptofit.com", "/api/state", "/api/activity", "/api/runner"]) {
    const { res, reached } = await through(req(path));
    assert.equal(reached, true, path);
    assert.equal(res.status, 200, path);
    assert.equal(res.headers.get("X-Frame-Options"), "DENY", "security headers still applied");
  }
  assert.equal((await through(req("/api/state", { method: "HEAD" }))).reached, true);
});

test("the read token never writes and never reaches the engine, status or other routes", async () => {
  const refused = [
    req("/api/state", { method: "POST", body: "{}" }),
    req("/api/data/summary", { method: "PUT", body: "{}" }),
    req("/api/command", { method: "POST", body: "{}" }),
    req("/api/settings"),
    req("/api/status"),                       // GET that caches counts
    req("/api/engine/state"),                 // GET that writes the heartbeat
    req("/api/engine/coord"),
    req("/api/data/"),                        // the bare prefix is not a data key
    req("/api/stateX"),
    req("/api/data/../engine/state"),         // URL normalisation keeps this out of /api/data/
    req("/workspace"),
  ];
  for (const r of refused) {
    const { res, reached } = await through(r);
    assert.equal(reached, false, `${r.method} ${new URL(r.url).pathname}`);
    assert.ok([302, 401, 403].includes(res.status), `${r.method} ${new URL(r.url).pathname} -> ${res.status}`);
  }
});

test("a wrong, short, missing or engine-equal token is refused", async () => {
  assert.equal((await through(req("/api/state", { token: READ.slice(0, -1) + "x" }))).reached, false);
  assert.equal((await through(req("/api/state"), { ...ENV, READ_TOKEN: "" })).reached, false);
  assert.equal((await through(req("/api/state", { token: "short" }), { ...ENV, READ_TOKEN: "short" })).reached, false);
  const same = { ...ENV, READ_TOKEN: ENV.ENGINE_TOKEN };
  assert.equal((await through(req("/api/state", { token: ENV.ENGINE_TOKEN }), same)).reached, false);
});

test("the engine token does not open owner routes, and the read token does not open engine routes", async () => {
  assert.equal((await through(req("/api/state", { token: ENV.ENGINE_TOKEN }))).reached, false);
  assert.equal((await through(req("/api/engine/heartbeat", { method: "POST", body: "{}" }))).res.status, 401);
});

test("a browser session still works on the same routes (no Authorization header)", async () => {
  const { makeSessionCookie } = await import("../lib/auth.js");
  const cookie = (await makeSessionCookie(ENV)).split(";")[0];
  const { reached } = await through(new Request(ORIGIN + "/api/state", { headers: { Cookie: cookie } }));
  assert.equal(reached, true);
});
