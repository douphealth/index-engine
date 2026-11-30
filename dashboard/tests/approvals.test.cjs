"use strict";
// The approval state machine for links, cleanups and prunes, owner side and engine side, including a failed undo
// ('undo_failed': the change is still live, so the only way on is to retry the undo).
const test = require("node:test"), assert = require("node:assert/strict");
const { database, call, post, iso } = require("./d1-shim.cjs");

const QUEUES = [
  { name: "prune", table: "prune_proposals",
    insert: (db, id, status) => db.sql.prepare(`INSERT INTO prune_proposals (id, site, url, action, status, created_at, updated_at, applied_at)
      VALUES (?, 'example.com', 'https://example.com/p/', 'noindex', ?, ?, ?, ?)`).run(id, status, iso(), iso(), status === "applied" ? iso() : null) },
  { name: "link", table: "link_proposals",
    insert: (db, id, status) => db.sql.prepare(`INSERT INTO link_proposals (id, site, source, target, anchor, status, created_at, updated_at, applied_at)
      VALUES (?, 'example.com', 'https://example.com/a/', 'https://example.com/b/', 'words', ?, ?, ?, ?)`).run(id, status, iso(), iso(), status === "applied" ? iso() : null) },
  { name: "cleanup", table: "cleanup_proposals",
    insert: (db, id, status) => db.sql.prepare(`INSERT INTO cleanup_proposals (id, site, url, sections, words, status, created_at, updated_at, applied_at)
      VALUES (?, 'example.com', 'https://example.com/c/', '[]', 50, ?, ?, ?, ?)`).run(id, status, iso(), iso(), status === "applied" ? iso() : null) },
];
const ID = "0123456789abcdef";

async function owner(db, q, body) {
  const { onRequestPost } = await import(`../functions/api/${q.name}.js`);
  return call(onRequestPost, db, post(`https://example.test/api/${q.name}`, body));
}
async function engine(db, q, body) {
  const { onRequestPost } = await import(`../functions/api/engine/${q.name}.js`);
  return call(onRequestPost, db, post(`https://example.test/api/engine/${q.name}`, body));
}
const row = (db, q) => db.sql.prepare(`SELECT * FROM ${q.table} WHERE id = ?`).get(ID);

for (const q of QUEUES) {
  test(`${q.name}: a failed undo can only be retried, never approved, rejected or reopened`, async () => {
    const db = database(); try {
      q.insert(db, ID, "applied");
      const appliedAt = row(db, q).applied_at;
      const r = await engine(db, q, { id: ID, status: "undo_failed", result: "undo failed: HTTPError: 500" });
      assert.equal(r.body.ok, true);
      assert.equal(row(db, q).status, "undo_failed");
      assert.equal(row(db, q).applied_at, appliedAt, "the change is still live: applied_at stays");
      for (const action of ["reject", "approve", "reopen", "cancel"]) {
        const x = await owner(db, q, { ids: [ID], action });
        assert.equal(x.body.changed, 0, action);
      }
      const undo = await owner(db, q, { ids: [ID], action: "undo" });
      assert.equal(undo.body.changed, 1);
      assert.equal(undo.body.status, "undo");
      assert.equal(row(db, q).status, "undo");
    } finally { db.sql.close(); }
  });

  test(`${q.name}: a row the owner kept (rejected) is never approved straight away; Reopen brings it back`, async () => {
    // UI-2: a stale 'Approve all' or a prune sheet left open posted ids the owner had kept on another device.
    const db = database(); try {
      q.insert(db, ID, "rejected");
      assert.equal((await owner(db, q, { ids: [ID], action: "approve" })).body.changed, 0);
      assert.equal(row(db, q).status, "rejected");
      assert.equal((await owner(db, q, { ids: [ID], action: "reopen" })).body.changed, 1);
      assert.equal((await owner(db, q, { ids: [ID], action: "approve" })).body.changed, 1);
    } finally { db.sql.close(); }
  });

  test(`${q.name}: the normal path still works and unknown statuses or actions are refused`, async () => {
    const db = database(); try {
      q.insert(db, ID, "proposed");
      assert.equal((await owner(db, q, { id: ID, action: "approve" })).body.changed, 1);
      assert.equal((await engine(db, q, { id: ID, status: "applied", result: "ok", applied_at: iso() })).body.ok, true);
      assert.equal((await owner(db, q, { id: ID, action: "undo" })).body.changed, 1);
      assert.equal((await engine(db, q, { id: ID, status: "undone", result: "removed" })).body.ok, true);
      assert.equal((await owner(db, q, { id: ID, action: "reopen" })).body.changed, 1);
      assert.equal(row(db, q).status, "proposed");
      assert.equal((await engine(db, q, { id: ID, status: "deleted" })).status, 400);
      for (const action of ["explode", "constructor", "__proto__", undefined]) {
        assert.equal((await owner(db, q, { id: ID, action })).status, 400, String(action));
      }
    } finally { db.sql.close(); }
  });
}

for (const q of QUEUES.filter((x) => x.name !== "prune")) {
  test(`${q.name}: an applied change records whether Autonomous mode made it`, async () => {
    const db = database(); try {
      q.insert(db, ID, "proposed");
      await engine(db, q, { id: ID, status: "applied", result: "ok", applied_at: iso() });
      assert.equal(row(db, q).auto, 1, "applied straight from 'proposed': autonomous");
      await engine(db, q, { id: ID, status: "applied", result: "re-reported", applied_at: iso() });
      assert.equal(row(db, q).auto, 1, "a repeated report keeps it");
      await engine(db, q, { id: ID, status: "undo_failed", result: "x" });
      assert.equal(row(db, q).auto, 1);
      db.sql.prepare(`UPDATE ${q.table} SET status = 'approved', auto = NULL WHERE id = ?`).run(ID);
      await engine(db, q, { id: ID, status: "applied", result: "ok", applied_at: iso() });
      assert.equal(row(db, q).auto, 0, "applied after the owner's approval");
    } finally { db.sql.close(); }
  });
}
