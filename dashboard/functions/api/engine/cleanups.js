// The engine replaces the open ("proposed") cleanup proposals of the sites it analysed.
// Approved, applied, rejected and undone ones are never touched here. Each row records whether it touches an
// owner-only section (owner_only), which keeps it out of Autonomous mode's work list.
import { handle, HttpError, json, now, readJson, SITE_RE } from "../../../lib/http.js";

const s = (v, n) => (v === null || v === undefined ? null : String(v).slice(0, n));
const KINDS = new Set(["numbered", "leftover", "boilerplate"]);

// Headings only the owner should remove (sources, disclaimers, safety notes...): such a cleanup is never applied in
// Autonomous mode. A copy of engine/cleanup.py OWNER_ONLY: keep the two in sync. The engine sends its own owner_only
// flag; this is used only when an older engine leaves it out.
const OWNER_ONLY = /source|reference|resource|further reading|citation|disclos|disclaim|safe|warning|caution|medical|legal|affiliate|checklist|responsib|grounded|prove/i;
export const touchesOwnerOnly = (sections) => sections.some((x) => OWNER_ONLY.test(String(x.heading || "")));

function cleanSections(list) {
  if (!Array.isArray(list)) return null;
  const out = list.slice(0, 40).filter((x) => x && KINDS.has(x.kind) && x.heading).map((x) => ({
    heading: s(x.heading, 200), kind: x.kind, words: Math.max(0, Math.round(Number(x.words) || 0)), excerpt: s(x.excerpt, 200) || "",
  }));
  return out.length ? out : null;
}

export const onRequestPost = handle(async ({ request, env }) => {
  const { proposals, sites } = await readJson(request, 4 * 1024 * 1024);
  if (!Array.isArray(proposals) || proposals.length > 1000) throw new HttpError(400, "proposals must be an array of at most 1000");
  if (!Array.isArray(sites) || !sites.every((x) => SITE_RE.test(x))) throw new HttpError(400, "invalid sites");
  const t = now();
  // One statement per site, with the status check in the DELETE itself: a row the owner approved a moment ago is kept.
  const stmts = sites.map((site) => env.DB.prepare(
    "DELETE FROM cleanup_proposals WHERE site = ? AND status = 'proposed' AND id NOT IN (SELECT value FROM json_each(?))"
  ).bind(site, JSON.stringify(proposals.filter((p) => p && p.site === site).map((p) => String(p.id)))));
  for (const p of proposals) {
    if (!/^[0-9a-f]{16}$/.test(String(p.id)) || !SITE_RE.test(String(p.site)) || !sites.includes(p.site)) continue;
    if (!/^https?:\/\//i.test(String(p.url))) continue;
    const secs = cleanSections(p.sections);
    if (!secs) continue;
    const ownerOnly = p.owner_only === undefined ? touchesOwnerOnly(secs) : p.owner_only === true;
    stmts.push(env.DB.prepare(
      `INSERT INTO cleanup_proposals (id, site, url, title, sections, words, owner_only, status, created_at, updated_at)
       VALUES (?, ?, ?, ?, ?, ?, ?, 'proposed', ?, ?)
       ON CONFLICT(id) DO UPDATE SET title = excluded.title, sections = excluded.sections, words = excluded.words,
         owner_only = excluded.owner_only, updated_at = excluded.updated_at
       WHERE cleanup_proposals.status = 'proposed'`
    ).bind(p.id, p.site, s(p.url, 600), s(p.title, 300), JSON.stringify(secs), secs.reduce((a, x) => a + x.words, 0),
      ownerOnly ? 1 : 0, t, t));
  }
  for (let i = 0; i < stmts.length; i += 50) await env.DB.batch(stmts.slice(i, i + 50));
  return json({ ok: true, proposals: proposals.length });
});
