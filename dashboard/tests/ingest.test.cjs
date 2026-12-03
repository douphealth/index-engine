"use strict";
// Re-uploading proposals replaces only the open ("proposed") rows of the sites named, in one statement per site, so a
// row the owner approved meanwhile is never deleted. Cleanups record the owner-only flag.
const test = require("node:test"), assert = require("node:assert/strict");
const { database, call, post, iso } = require("./d1-shim.cjs");

const A = "a".repeat(16), B = "b".repeat(16), C = "c".repeat(16), D = "d".repeat(16);

async function upload(db, kind, proposals, sites) {
  const { onRequestPost } = await import(`../functions/api/engine/${kind}.js`);
  return call(onRequestPost, db, post(`https://example.test/api/engine/${kind}`, { proposals, sites }));
}
const ids = (db, table) => db.sql.prepare(`SELECT id FROM ${table} ORDER BY id`).all().map((r) => r.id);

function prune(db, id, site, status) {
  db.sql.prepare(`INSERT INTO prune_proposals (id, site, url, action, status, created_at, updated_at)
                  VALUES (?, ?, ?, 'noindex', ?, ?, ?)`).run(id, site, `https://${site}/${id}/`, status, iso(), iso());
}

test("prunes: an empty upload deletes the site's open rows and keeps the approved one", async () => {
  const db = database(); try {
    prune(db, A, "example.com", "proposed");
    prune(db, B, "example.com", "approved");
    prune(db, C, "other.com", "proposed");          // a site not in this upload
    const r = await upload(db, "prunes", [], ["example.com"]);
    assert.equal(r.status, 200);
    assert.deepEqual(ids(db, "prune_proposals"), [B, C]);
  } finally { db.sql.close(); }
});

test("prunes: proposals still made are kept and refreshed, the rest of that site's open rows go", async () => {
  const db = database(); try {
    prune(db, A, "example.com", "proposed");
    prune(db, B, "example.com", "proposed");
    prune(db, D, "example.com", "applied");
    const p = { id: A, site: "example.com", url: "https://example.com/a/", action: "redirect", target: "https://example.com/hub/",
      why: "thin", evidence: { bucket: "CRAWLED_NOT_INDEXED", google_impr_90d: 0 } };
    await upload(db, "prunes", [p], ["example.com"]);
    assert.deepEqual(ids(db, "prune_proposals"), [A, D]);
    const row = db.sql.prepare("SELECT action, target FROM prune_proposals WHERE id = ?").get(A);
    assert.deepEqual({ ...row }, { action: "redirect", target: "https://example.com/hub/" });
  } finally { db.sql.close(); }
});

test("links: the per-site delete keeps decided rows and proposals listed under the site", async () => {
  const db = database(); try {
    const ins = (id, status) => db.sql.prepare(`INSERT INTO link_proposals (id, site, source, target, anchor, status, created_at, updated_at)
      VALUES (?, 'example.com', 'https://example.com/s/', 'https://example.com/t/', 'w', ?, ?, ?)`).run(id, status, iso(), iso());
    ins(A, "proposed"); ins(B, "approved"); ins(C, "proposed");
    await upload(db, "links", [{ id: C, site: "example.com", source: "https://example.com/s/", target: "https://example.com/t2/", anchor: "w", gain: 2 }],
      ["example.com"]);
    assert.deepEqual(ids(db, "link_proposals"), [B, C]);
  } finally { db.sql.close(); }
});

test("cleanups: owner_only is taken from the engine, or worked out from the headings when an older engine leaves it out", async () => {
  const db = database(); try {
    const p = (id, heading, owner_only) => ({ id, site: "example.com", url: `https://example.com/${id}/`, title: "t",
      sections: [{ heading, kind: "numbered", words: 120, excerpt: "..." }], ...(owner_only === undefined ? {} : { owner_only }) });
    await upload(db, "cleanups", [
      p(A, "Step 3: Key takeaways", true),            // the engine says so
      p(B, "Sources and further reading"),            // older engine: the heading matches OWNER_ONLY
      p(C, "Step 4: Next steps"),                     // older engine: an ordinary heading
      p(D, "Medical disclaimer", false),              // the engine's own answer wins
    ], ["example.com"]);
    const flag = (id) => db.sql.prepare("SELECT owner_only FROM cleanup_proposals WHERE id = ?").get(id).owner_only;
    assert.deepEqual([flag(A), flag(B), flag(C), flag(D)], [1, 1, 0, 0]);
    await upload(db, "cleanups", [p(C, "Step 4: Next steps", true)], ["example.com"]);
    assert.equal(flag(C), 1, "a re-upload updates the flag of an open row");
  } finally { db.sql.close(); }
});

test("cleanups: an approved row survives a re-upload that no longer lists it", async () => {
  const db = database(); try {
    db.sql.prepare(`INSERT INTO cleanup_proposals (id, site, url, sections, words, status, created_at, updated_at)
                    VALUES (?, 'example.com', 'https://example.com/x/', '[]', 10, 'approved', ?, ?)`).run(A, iso(), iso());
    db.sql.prepare(`INSERT INTO cleanup_proposals (id, site, url, sections, words, status, created_at, updated_at)
                    VALUES (?, 'example.com', 'https://example.com/y/', '[]', 10, 'proposed', ?, ?)`).run(B, iso(), iso());
    await upload(db, "cleanups", [], ["example.com"]);
    assert.deepEqual(ids(db, "cleanup_proposals"), [A]);
  } finally { db.sql.close(); }
});

test("site parts: the engine may upload the diagnosis and aeo parts; any other part name is refused", async () => {
  const { validKey } = await import("../functions/api/engine/ingest/[key].js");
  for (const key of ["site:a.com:diagnosis", "site:a.com:aeo", "site:a.com:prune", "site:a.com"]) assert.equal(validKey(key), true, key);
  for (const key of ["site:a.com:aeo2", "site:a.com:other", "site:a.com:diagnosis:x", "site:a.com:_diagnosis"]) assert.equal(validKey(key), false, key);
});
