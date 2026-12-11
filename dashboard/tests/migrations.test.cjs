"use strict";
// Migrations that change existing rows, run against rows written before them (the live D1 holds months of data).
const test = require("node:test"), assert = require("node:assert/strict");
const fs = require("node:fs"), path = require("node:path");
const { DatabaseSync } = require("node:sqlite");

const DIR = path.join(__dirname, "..", "migrations");
const files = () => fs.readdirSync(DIR).filter((f) => f.endsWith(".sql")).sort();

function upTo(name) {
  const sql = new DatabaseSync(":memory:");
  for (const f of files()) {
    if (f >= name) break;
    sql.exec(fs.readFileSync(path.join(DIR, f), "utf8"));
  }
  return sql;
}

test("0009 marks the cleanups proposed before owner_only existed, by the same words as the engine", () => {
  // SIG-7 / BE-3: after 0007 every existing proposal read owner_only = 0 until the next full run re-uploaded them.
  const sql = upTo("0009");
  const t = new Date().toISOString();
  const add = (id, status, sections) => sql.prepare(`INSERT INTO cleanup_proposals (id, site, url, title, sections, words, status, created_at, updated_at)
    VALUES (?, 'mysticaldigits.com', ?, 't', ?, 100, ?, ?, ?)`).run(id, `https://mysticaldigits.com/${id}/`, sections, status, t, t);
  add("sources", "proposed", JSON.stringify([{ heading: "Sources and Further Reading", kind: "boilerplate", words: 600 }, { heading: "Notes #1", words: 80 }]));
  add("safety", "approved", JSON.stringify(["Safety warning", "Notes"]));
  add("plain", "proposed", JSON.stringify([{ heading: "Notes #1", kind: "numbered", words: 88 }, { heading: "Final thoughts", words: 40 }]));
  add("broken", "proposed", "not json");
  sql.exec(fs.readFileSync(path.join(DIR, "0009_owner_only_backfill.sql"), "utf8"));
  const got = Object.fromEntries(sql.prepare("SELECT id, owner_only FROM cleanup_proposals").all().map((r) => [r.id, r.owner_only]));
  assert.deepEqual(got, { sources: 1, safety: 1, plain: 0, broken: 0 });
});

test("0009 uses exactly the owner-only words of engine/cleanup.py and public/guide.js", () => {
  const mig = fs.readFileSync(path.join(DIR, "0009_owner_only_backfill.sql"), "utf8");
  const likes = [...mig.matchAll(/LIKE '%([^%']+)%'/g)].map((m) => m[1]).sort();
  const guide = fs.readFileSync(path.join(__dirname, "..", "public", "guide.js"), "utf8").match(/const OWNER_ONLY = \/([^/]+)\/i;/)[1].split("|").sort();
  const py = fs.readFileSync(path.join(__dirname, "..", "..", "engine", "cleanup.py"), "utf8")
    .match(/OWNER_ONLY = re\.compile\(r"([^"]+)"\s*\n\s*r"([^"]+)"/).slice(1).join("").split("|").filter(Boolean).sort();
  assert.deepEqual(likes, guide);
  assert.deepEqual(likes, py);
});

test("0010 applies after 0009: action_state with its checks, and every write moves the state version", () => {
  const sql = upTo("0011");
  const n = () => Number(sql.prepare("SELECT n FROM state_version WHERE id = 1").get().n);
  const t = new Date().toISOString();
  const v0 = n();
  sql.prepare("INSERT INTO action_state (key, site, status, until, updated_at) VALUES ('opps:a.com', 'a.com', 'snoozed', ?, ?)").run(t, t);
  assert.equal(n(), v0 + 1, "insert");
  sql.prepare("UPDATE action_state SET status = 'dismissed', until = NULL WHERE key = 'opps:a.com'").run();
  assert.equal(n(), v0 + 2, "update");
  sql.prepare("DELETE FROM action_state WHERE key = 'opps:a.com'").run();
  assert.equal(n(), v0 + 3, "delete");
  assert.throws(() => sql.prepare("INSERT INTO action_state (key, status, updated_at) VALUES ('x', 'hidden', ?)").run(t), /CHECK/);
  assert.throws(() => sql.prepare("INSERT INTO action_state (key, status) VALUES ('x', 'dismissed')").run(), /NOT NULL/);
  assert.deepEqual(files().filter((f) => f >= "0010" && f < "0011"), ["0010_action_state.sql"], "exactly one 0010 migration");
  sql.exec(require("node:fs").readFileSync(path.join(DIR, "0010_action_state.sql"), "utf8"));       // applying it twice is harmless
});
