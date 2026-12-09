"use strict";
// A D1 stand-in on node:sqlite (Node 22.13+ / 24) for the Functions tests: the real schema (every migration, in order)
// and the parts of the D1 API the Functions use: prepare().bind().run() / all() / first(), and batch() as one
// transaction. Also a small KV stand-in and request helpers.
const fs = require("node:fs"), path = require("node:path");
const { DatabaseSync } = require("node:sqlite");

const MIGRATIONS = path.join(__dirname, "..", "migrations");

// D1 binds true/false as 1/0 and refuses undefined; node:sqlite refuses booleans.
function bindable(v) {
  if (v === undefined) throw new TypeError("D1_TYPE_ERROR: Type 'undefined' not supported for value 'undefined'");
  return typeof v === "boolean" ? (v ? 1 : 0) : v;
}

const READS = /^\s*(SELECT|WITH|PRAGMA|VALUES)\b/i;

function d1(sql) {
  const totalStmt = sql.prepare("SELECT total_changes() AS n");
  const total = () => Number(totalStmt.get().n);
  function statement(query) {
    let params = [];
    const prepared = () => sql.prepare(query);
    const s = {
      bind(...args) { params = args.map(bindable); return s; },
      async all() { return s.exec(); },
      async first(col) {
        const row = prepared().get(...params) || null;
        return row && col !== undefined ? row[col] : row;
      },
      async run() { return s.exec(); },
      // Like D1, meta.changes counts every row written, including by triggers (migration 0007's state version):
      // count with RETURNING when the exact number of rows matters.
      exec() {
        const st = prepared();
        const before = total();
        if (READS.test(query) || /\bRETURNING\b/i.test(query)) {
          const results = st.all(...params);
          return { success: true, results, meta: { changes: total() - before } };
        }
        const r = st.run(...params);
        return { success: true, results: [], meta: { changes: total() - before, last_row_id: Number(r.lastInsertRowid) } };
      },
    };
    return s;
  }
  return {
    prepare: statement,
    async batch(list) {
      sql.exec("BEGIN");
      try {
        const out = list.map((s) => s.exec());
        sql.exec("COMMIT");
        return out;
      } catch (e) {
        sql.exec("ROLLBACK");
        throw e;
      }
    },
  };
}

// A database with every migration applied. Returns { sql, DB } (sql: the raw DatabaseSync for seeding and checks).
function database() {
  const sql = new DatabaseSync(":memory:");
  for (const f of fs.readdirSync(MIGRATIONS).filter((f) => f.endsWith(".sql")).sort()) {
    sql.exec(fs.readFileSync(path.join(MIGRATIONS, f), "utf8"));
  }
  return { sql, DB: d1(sql) };
}

// KV: put(key, body, options) and getWithMetadata(key, {type: "stream"}); entries[key] = {body, metadata, options}.
function kv(entries = {}) {
  return {
    entries,
    async put(key, body, options = {}) {
      const text = typeof body === "string" ? body : await new Response(body).text();
      entries[key] = { body: text, metadata: options.metadata || null, options };
    },
    async get(key, type) {
      const e = entries[key];
      if (!e) return null;
      return type === "json" ? JSON.parse(e.body) : e.body;
    },
    async delete(key) { delete entries[key]; },
    async list({ prefix = "", limit = 1000 } = {}) {
      return { keys: Object.keys(entries).filter((k) => k.startsWith(prefix)).sort().slice(0, limit).map((name) => ({ name })) };
    },
    async getWithMetadata(key) {
      const e = entries[key];
      if (!e) return { value: null, metadata: null };
      const value = new ReadableStream({ start(c) { c.enqueue(new TextEncoder().encode(e.body)); c.close(); } });
      return { value, metadata: e.metadata };
    },
  };
}

const iso = (msAgo = 0) => new Date(Date.now() - msAgo).toISOString();
const MIN = 60 * 1000, HOUR = 60 * MIN, DAY = 24 * HOUR;

function setting(db, key, value, updatedAt = iso()) {
  db.sql.prepare("INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at")
    .run(key, JSON.stringify(value), updatedAt);
}

function post(url, body, headers = {}) {
  return new Request(url, { method: "POST", body: typeof body === "string" ? body : JSON.stringify(body),
    headers: { "Content-Type": "application/json", ...headers } });
}

// Call a Function module's handler: call(mod, "onRequestPost", env, request, params) -> {status, headers, body}.
async function call(handler, env, request, params = {}) {
  const res = await handler({ env, request, params });
  const ct = res.headers.get("Content-Type") || "";
  const text = res.status === 204 || res.status === 304 ? "" : await res.text();
  return { status: res.status, headers: res.headers, body: ct.includes("json") && text ? JSON.parse(text) : text, res };
}

module.exports = { database, d1, kv, setting, post, call, iso, MIN, HOUR, DAY };
