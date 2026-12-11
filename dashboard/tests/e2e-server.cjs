"use strict";
// A local stand-in for the production Worker, for end-to-end tests of the engine against the real Functions code
// (tests/e2e_hosted_runner.py): the same middleware (token, fence), the same handlers, D1 on node:sqlite and an
// in-memory KV (d1-shim.cjs). Test-only: listens on 127.0.0.1, prints its port, and offers POST /__sql to seed rows and
// move the clock of a lease (the production Worker has no such route).
//   node tests/e2e-server.cjs   -> prints {"port": N, "token": "..."} on its first line
const http = require("node:http");
const path = require("node:path");
const { database, kv } = require("./d1-shim.cjs");

const TOKEN = "e2e-" + "t".repeat(40);
const db = database();
const env = { DB: db.DB, DATA: kv(), ENGINE_TOKEN: TOKEN, DASHBOARD_PASSWORD: "e2e", SESSION_SECRET: "s".repeat(32) };
const FN = path.join(__dirname, "..", "functions");

function route(p) {
  if (p.startsWith("/api/engine/ingest/")) return { file: "api/engine/ingest/[key].js", params: { key: decodeURIComponent(p.slice(19)) } };
  const m = p.match(/^\/api\/([a-z/]+)$/);
  return m ? { file: `api/${m[1]}.js`, params: {} } : null;
}

const server = http.createServer(async (req, res) => {
  const chunks = [];
  for await (const c of req) chunks.push(c);
  const body = Buffer.concat(chunks);
  const url = new URL(req.url, "http://127.0.0.1");
  try {
    if (url.pathname === "/__sql" && req.method === "POST") {
      const { sql, args = [] } = JSON.parse(body.toString() || "{}");
      const st = db.sql.prepare(sql);
      const out = /^\s*SELECT/i.test(sql) ? st.all(...args) : st.run(...args);
      res.writeHead(200, { "Content-Type": "application/json" });
      return res.end(JSON.stringify(out, (k, v) => (typeof v === "bigint" ? Number(v) : v)));
    }
    if (url.pathname === "/__sweep" && req.method === "POST") {      // the watchdog's sweep, on demand
      const { sweepStuckCommands } = await import(path.join(__dirname, "..", "lib", "http.js"));
      await sweepStuckCommands(env).run();
      res.writeHead(200, { "Content-Type": "application/json" });
      return res.end("{}");
    }
    const r = route(url.pathname);
    if (!r) { res.writeHead(404); return res.end("{}"); }
    const mod = await import(path.join(FN, r.file));
    const method = req.method[0] + req.method.slice(1).toLowerCase();
    const handler = mod[`onRequest${method}`];
    const request = new Request(url.toString(), { method: req.method, headers: req.headers,
      body: ["GET", "HEAD"].includes(req.method) ? undefined : body });
    const { onRequest } = await import(path.join(FN, "_middleware.js"));
    const response = await onRequest({ request, env, params: r.params,
      next: async () => (handler ? handler({ request, env, params: r.params }) : new Response("{}", { status: 405 })) });
    const out = Buffer.from(await response.arrayBuffer());
    res.writeHead(response.status, Object.fromEntries(response.headers));
    res.end(out);
  } catch (e) {
    res.writeHead(500, { "Content-Type": "application/json" });
    res.end(JSON.stringify({ error: String(e && e.stack || e) }));
  }
});
server.listen(0, "127.0.0.1", () => {
  process.stdout.write(JSON.stringify({ port: server.address().port, token: TOKEN }) + "\n");
});
