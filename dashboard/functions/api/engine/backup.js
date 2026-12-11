// Encrypted state snapshots of the engine's database (engine/statebackup.py), so a runner on another machine can take
// over with the latest state and a lost PC loses at most one snapshot interval. The runner encrypts before upload
// (AES-256-GCM, key never sent): what is stored here is unreadable without it.
//
// POST {action: "begin", id, taken_at, bytes, parts, sha256}  -> {ok, generation}   (needs the runner fence)
// PUT  ?id=&part=N   body: base64 text of the part (<= 18 MiB)  -> {ok}
// POST {action: "complete", id}  -> {ok}: every part is present; older snapshots beyond KEEP are deleted
// GET                            -> {latest: {...} | null, recent: [...]}
// GET  ?id=&part=N               -> the part's base64 text
import { handle, HttpError, json, now, readJson } from "../../../lib/http.js";

export const KEEP = 7;
const MAX_PART = 18 * 1024 * 1024;
const ID_RE = /^[A-Za-z0-9_-]{8,64}$/;
const SHA_RE = /^[a-f0-9]{64}$/;
const partKey = (id, n) => `backup:${id}:${n}`;

export const onRequestGet = handle(async ({ request, env }) => {
  const url = new URL(request.url);
  const id = url.searchParams.get("id");
  if (id !== null) {
    const part = Number(url.searchParams.get("part"));
    if (!ID_RE.test(id) || !Number.isInteger(part) || part < 0 || part > 999) throw new HttpError(400, "invalid id or part");
    const body = await env.DATA.get(partKey(id, part));
    if (body === null) throw new HttpError(404, "no such part");
    return new Response(body, { headers: { "Content-Type": "text/plain; charset=us-ascii", "Cache-Control": "no-store" } });
  }
  const { results } = await env.DB.prepare(
    "SELECT id, generation, runner_id, fence, created_at, taken_at, bytes, parts, sha256 FROM state_backups WHERE status = 'complete' ORDER BY generation DESC LIMIT ?"
  ).bind(KEEP).all();
  return json({ latest: results[0] || null, recent: results });
});

export const onRequestPut = handle(async ({ request, env }) => {
  const url = new URL(request.url);
  const id = url.searchParams.get("id") || "";
  const part = Number(url.searchParams.get("part"));
  if (!ID_RE.test(id) || !Number.isInteger(part) || part < 0) throw new HttpError(400, "invalid id or part");
  const row = await env.DB.prepare("SELECT parts, status FROM state_backups WHERE id = ?").bind(id).first();
  if (!row || row.status !== "uploading") throw new HttpError(409, "begin the snapshot first");
  if (part >= row.parts) throw new HttpError(400, "part out of range");
  if (Number(request.headers.get("Content-Length") || 0) > MAX_PART) throw new HttpError(413, "part too large");
  const text = await request.text();
  if (text.length > MAX_PART || !/^[A-Za-z0-9+/=]*$/.test(text)) throw new HttpError(400, "part must be base64");
  await env.DATA.put(partKey(id, part), text);
  return json({ ok: true });
});

export const onRequestPost = handle(async ({ request, env }) => {
  const b = await readJson(request, 4096);
  if (!b || typeof b !== "object" || Array.isArray(b)) throw new HttpError(400, "expected an object");
  if (typeof b.id !== "string" || !ID_RE.test(b.id)) throw new HttpError(400, "invalid id");
  if (b.action === "begin") {
    if (!Number.isSafeInteger(b.bytes) || b.bytes <= 0 || !Number.isInteger(b.parts) || b.parts < 1 || b.parts > 64)
      throw new HttpError(400, "invalid bytes or parts");
    if (typeof b.sha256 !== "string" || !SHA_RE.test(b.sha256)) throw new HttpError(400, "invalid sha256");
    if (typeof b.taken_at !== "string" || !Number.isFinite(Date.parse(b.taken_at))) throw new HttpError(400, "invalid taken_at");
    const runner = String(request.headers.get("X-Runner-Id") || request.headers.get("X-Engine-Host") || "unknown").slice(0, 80);
    const fence = Number(request.headers.get("X-Runner-Fence")) || null;
    const { results } = await env.DB.prepare(
      `INSERT INTO state_backups (id, generation, runner_id, fence, created_at, taken_at, bytes, parts, sha256, status)
       SELECT ?, COALESCE(MAX(generation), 0) + 1, ?, ?, ?, ?, ?, ?, ?, 'uploading' FROM state_backups WHERE 1
       ON CONFLICT(id) DO NOTHING RETURNING generation`
    ).bind(b.id, runner, fence, now(), b.taken_at, b.bytes, b.parts, b.sha256).all();
    if (!results[0]) throw new HttpError(409, "snapshot id already used");
    return json({ ok: true, generation: results[0].generation });
  }
  if (b.action === "complete") {
    const row = await env.DB.prepare("SELECT parts, status FROM state_backups WHERE id = ?").bind(b.id).first();
    if (!row) throw new HttpError(404, "no such snapshot");
    if (row.status === "complete") return json({ ok: true });
    const { keys } = await env.DATA.list({ prefix: `backup:${b.id}:` });
    const have = new Set(keys.map((k) => k.name));
    const missing = [];
    for (let i = 0; i < row.parts; i++) if (!have.has(partKey(b.id, i))) missing.push(i);
    if (missing.length) throw new HttpError(409, `parts missing: ${missing.join(", ")}`);
    await env.DB.prepare("UPDATE state_backups SET status = 'complete' WHERE id = ?").bind(b.id).run();
    // Retention: the newest KEEP complete snapshots stay, and uploads abandoned for a day go.
    const { results: old } = await env.DB.prepare(
      `SELECT id, parts FROM state_backups WHERE (status = 'complete' AND id NOT IN
         (SELECT id FROM state_backups WHERE status = 'complete' ORDER BY generation DESC LIMIT ?))
         OR (status = 'uploading' AND created_at < ?)`
    ).bind(KEEP, new Date(Date.now() - 24 * 3600 * 1000).toISOString()).all();
    for (const o of old) {
      for (let i = 0; i < o.parts; i++) await env.DATA.delete(partKey(o.id, i));
      await env.DB.prepare("DELETE FROM state_backups WHERE id = ?").bind(o.id).run();
    }
    return json({ ok: true, removed: old.length });
  }
  throw new HttpError(400, "unknown action");
});
