"use strict";
// The auth wall: sessions, the password epoch, CSRF checks on writes, the engine token, the login rate limit and the
// files a phone needs to install the app.
const test = require("node:test"), assert = require("node:assert/strict");
const { database, call, post } = require("./d1-shim.cjs");

const ENV = { DASHBOARD_PASSWORD: "correct horse", SESSION_SECRET: "s".repeat(32), ENGINE_TOKEN: "t".repeat(40) };
const ORIGIN = "https://dash.example.test";

async function through(request, env = ENV) {
  const { onRequest } = await import("../functions/_middleware.js");
  let reached = false;
  const res = await onRequest({ request, env, next: async () => { reached = true; return new Response("ok", { status: 200 }); } });
  return { res, reached };
}
async function cookieFor(env = ENV) {
  const { makeSessionCookie } = await import("../lib/auth.js");
  return (await makeSessionCookie(env)).split(";")[0];
}
const get = (path, headers = {}) => new Request(ORIGIN + path, { headers });

test("no cookie: 401 for the API, a redirect to the login page that returns here for pages", async () => {
  assert.equal((await through(get("/api/state"))).res.status, 401);
  const page = (await through(get("/workspace"))).res;
  assert.equal(page.status, 302);
  assert.equal(page.headers.get("Location"), `${ORIGIN}/login?next=%2Fworkspace`);
  const deep = (await through(get("/site/example.com?bucket=BROKEN"))).res;
  assert.equal(new URL(deep.headers.get("Location")).searchParams.get("next"), "/site/example.com?bucket=BROKEN");
  assert.equal((await through(get("/"))).res.headers.get("Location"), `${ORIGIN}/login`, "the home page needs no next");
  assert.equal(page.headers.get("X-Frame-Options"), "DENY", "security headers on the redirect too");
});

test("a valid session passes; a forged, expired or malformed cookie does not", async () => {
  const ok = await cookieFor();
  assert.equal((await through(get("/api/state", { Cookie: ok }))).reached, true);
  const [name, value] = ok.split("=");
  const [exp, sig] = value.split(".");
  const forged = `${name}=${exp}.${sig.slice(0, -2)}xx`;
  const longer = `${name}=${Number(exp) + 86400}.${sig}`;
  const expired = `${name}=${Math.floor(Date.now() / 1000) - 10}.${sig}`;
  for (const c of [forged, longer, expired, `${name}=nonsense`, `${name}=.`, "other=1"]) {
    const { res, reached } = await through(get("/api/state", { Cookie: c }));
    assert.equal(res.status, 401, c);
    assert.equal(reached, false);
  }
});

test("an expired cookie with a valid signature is refused", async () => {
  const { makeSessionCookie } = await import("../lib/auth.js");
  const realNow = Date.now;
  try {
    Date.now = () => realNow() - 31 * 86400 * 1000;       // signed 31 days ago: past its 30 days
    const old = (await makeSessionCookie(ENV)).split(";")[0];
    Date.now = realNow;
    assert.equal((await through(get("/api/state", { Cookie: old }))).res.status, 401);
  } finally { Date.now = realNow; }
});

test("changing the password signs every device out", async () => {
  const withA = await cookieFor({ ...ENV, DASHBOARD_PASSWORD: "password A" });
  assert.equal((await through(get("/api/state", { Cookie: withA }), { ...ENV, DASHBOARD_PASSWORD: "password A" })).reached, true);
  assert.equal((await through(get("/api/state", { Cookie: withA }), { ...ENV, DASHBOARD_PASSWORD: "password B" })).res.status, 401);
});

test("the session cookie is Lax, HttpOnly and Secure; sign-out clears it the same way", async () => {
  const { makeSessionCookie, clearSessionCookie } = await import("../lib/auth.js");
  const c = await makeSessionCookie(ENV);
  for (const part of ["HttpOnly", "Secure", "SameSite=Lax", "Path=/"]) assert.ok(c.includes(part), part);
  assert.ok(clearSessionCookie().includes("SameSite=Lax") && clearSessionCookie().includes("Max-Age=0"));
});

test("writes must be same-origin JSON", async () => {
  const cookie = await cookieFor();
  const write = (headers) => new Request(`${ORIGIN}/api/settings`, { method: "POST", body: "{}", headers: { Cookie: cookie, ...headers } });
  assert.equal((await through(write({ "Content-Type": "text/plain" }))).res.status, 403);
  assert.equal((await through(write({ "Content-Type": "application/x-www-form-urlencoded", Origin: ORIGIN }))).res.status, 403);
  assert.equal((await through(write({ "Content-Type": "application/json", Origin: "https://evil.example" }))).res.status, 403);
  assert.equal((await through(write({ "Content-Type": "application/json", Origin: ORIGIN }))).reached, true);
});

test("the engine API needs the bearer token, and a session is not enough", async () => {
  const cookie = await cookieFor();
  assert.equal((await through(get("/api/engine/state", { Cookie: cookie }))).res.status, 401);
  assert.equal((await through(get("/api/engine/state", { Authorization: "Bearer wrong" }))).res.status, 401);
  assert.equal((await through(get("/api/engine/state", { Authorization: `Bearer ${ENV.ENGINE_TOKEN}` }))).reached, true);
  assert.equal((await through(get("/api/engine/state", { Authorization: `Bearer ${ENV.ENGINE_TOKEN}` }), { ...ENV, ENGINE_TOKEN: "" })).res.status, 401);
});

test("the login page and what a phone needs to install the app are open; everything else is not", async () => {
  for (const p of ["/login", "/login.js", "/manifest.webmanifest", "/sw.js", "/icon-192.png", "/icon-512.png", "/apple-touch-icon.png", "/theme.js"]) {
    assert.equal((await through(get(p))).reached, true, p);
  }
  for (const p of ["/app.js", "/index.html", "/api/status", "/api/activity", "/api/uptime", "/workspace.js"]) {
    assert.equal((await through(get(p))).reached, false, p);
  }
});

test("the 9th failed sign-in within 15 minutes gets 429, even with the right password", async () => {
  const db = database(); try {
    const { onRequestPost } = await import("../functions/api/auth/login.js");
    const env = { ...ENV, DB: db.DB };
    const login = (password, ip = "203.0.113.9") => call(onRequestPost, env,
      post(`${ORIGIN}/api/auth/login`, { password }, { "CF-Connecting-IP": ip }));
    for (let i = 0; i < 8; i++) assert.equal((await login("wrong")).status, 401);
    assert.equal((await login("wrong")).status, 429);
    assert.equal((await login(ENV.DASHBOARD_PASSWORD)).status, 429);
    const other = await login(ENV.DASHBOARD_PASSWORD, "198.51.100.7");
    assert.equal(other.status, 200, "another address is not affected");
    assert.match(other.headers.get("Set-Cookie"), /SameSite=Lax/);
  } finally { db.sql.close(); }
});
