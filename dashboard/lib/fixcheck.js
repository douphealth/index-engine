// Fixes that close themselves. A fix may carry a check (fixes.check_json, migration 0008):
//   {site, expect: {conflicts: 0}}        a field of that site's row in the summary the engine uploads
//   {url, expect: {in_sitemap: 0}}        a column of that page's row in the site's URL table (site:<domain>)
// The watchdog cron evaluates the open ones against the engine's latest upload. After 2 passes in a row the fix is
// marked done with the evidence; a fail resets the count; missing or week-old data counts as neither. It only reads
// the engine's data in KV: nothing on any site changes. A fix the owner reopened after it was verified is left alone.

const DAY_MS = 24 * 3600 * 1000;
export const PASSES_TO_CLOSE = 2;
const MAX_DATA_AGE_MS = 7 * DAY_MS;

// Plain-English names for the fields checks use.
const FIELD = { conflicts: "sitemap conflicts", in_sitemap: "in the sitemap", noindex: "noindex", http_status: "HTTP status" };

const same = (value, want) => (typeof want === "number" ? Number(value) === want : value === want);

function describe(subject, field, value, want, pass, missing) {
  if (field === "in_sitemap" && want === 0) {
    if (pass) return missing ? `${subject} is no longer among the site's URLs` : `${subject} is no longer in the sitemap`;
    return `${subject} is still in the sitemap`;
  }
  if (field === "conflicts" && want === 0) {
    return pass ? `${subject} has no sitemap conflicts left` : `${subject} still has ${value} sitemap conflict${Number(value) === 1 ? "" : "s"}`;
  }
  const name = FIELD[field] || field;
  return pass ? `${subject}: ${name} is ${value}` : `${subject}: ${name} is ${value}, expected ${want}`;
}

function rowOf(table, url) {
  const cols = table.cols, i = cols.indexOf("url");
  if (i < 0) return null;
  const alt = url.endsWith("/") ? url.slice(0, -1) : `${url}/`;
  const row = table.rows.find((r) => Array.isArray(r) && (r[i] === url || r[i] === alt));
  return row ? Object.fromEntries(cols.map((c, j) => [c, row[j]])) : null;
}

// Evaluate one check against the summary and the site's URL table. -> {pass: true|false|null, evidence}
// pass null: not enough data to tell (no table, site or field). A URL missing from the table counts as in_sitemap 0.
export function evaluate(check, summary, siteTable) {
  if (!check || typeof check !== "object" || !check.expect || typeof check.expect !== "object") {
    return { pass: null, evidence: "the fix has no check" };
  }
  const expect = Object.entries(check.expect);
  if (!expect.length) return { pass: null, evidence: "the check expects nothing" };
  let subject, values, missing = false;
  if (typeof check.url === "string" && check.url) {
    if (!siteTable || !Array.isArray(siteTable.cols) || !Array.isArray(siteTable.rows)) {
      return { pass: null, evidence: "the site's URL table is not available" };
    }
    subject = check.url;
    const row = rowOf(siteTable, check.url);
    missing = !row;
    values = row || { in_sitemap: 0 };
  } else if (typeof check.site === "string" && check.site) {
    const row = summary && Array.isArray(summary.sites) ? summary.sites.find((s) => s && s.site === check.site) : null;
    if (!row) return { pass: null, evidence: `${check.site} is not in the engine's summary` };
    subject = check.site;
    values = row;
  } else {
    return { pass: null, evidence: "the check names no site or URL" };
  }
  const notes = [];
  for (const [field, want] of expect) {
    const value = values[field];
    if (value === undefined || value === null || value === "") {
      return { pass: null, evidence: `${subject}: no ${FIELD[field] || field} value in the engine's data` };
    }
    const ok = same(value, want);
    if (!ok) return { pass: false, evidence: describe(subject, field, value, want, false, missing) };
    notes.push(describe(subject, field, value, want, true, missing));
  }
  return { pass: true, evidence: notes.join("; ") };
}

// The KV key that holds a check's data.
export function dataKey(check, fixSite) {
  if (!check || !check.url) return "summary";
  let host = fixSite || "";
  try { host = new URL(check.url).hostname.replace(/^www\./, ""); } catch { /* keep the fix's site */ }
  return `site:${check.site || host}`;
}

// Open a value the engine uploaded: {at (upload time), gzip, stream} with its body unread (cancel it, or read it with
// readJson).
export async function openData(env, key) {
  const { value, metadata } = await env.DATA.getWithMetadata(key, { type: "stream" });
  return { at: (metadata && metadata.updated_at) || null, gzip: Boolean(metadata && metadata.gzip), stream: value };
}

// Read an opened value (gunzipped when it was uploaded gzipped) as JSON.
export async function readJson(opened) {
  if (!opened || !opened.stream) return null;
  const body = opened.gzip ? opened.stream.pipeThrough(new DecompressionStream("gzip")) : opened.stream;
  return JSON.parse(await new Response(body).text());
}

const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
// "30 Nov 2026"
export const dateText = (ms) => { const d = new Date(ms); return `${d.getUTCDate()} ${MONTHS[d.getUTCMonth()]} ${d.getUTCFullYear()}`; };
// "30 Nov 2026 15:38 UTC"
const stampText = (iso) => {
  const t = Date.parse(iso || "");
  return Number.isFinite(t) ? `${dateText(t)} ${new Date(t).toISOString().slice(11, 16)} UTC` : "an unknown time";
};

function parseCheck(text) {
  try {
    const c = JSON.parse(text || "null");
    return c && typeof c === "object" && c.expect && typeof c.expect === "object" ? c : null;
  } catch {
    return null;
  }
}

// Evaluate every open fix that has a check. seen: {kv key: upload time} from the last cron run. A fix is looked at
// again when its data was uploaded since, or while it is one pass short of closing; otherwise its key is only opened
// for the upload time (no download, no parsing). -> {seen, closed: [{id, note}], checked: n}
export async function runFixChecks(env, now = Date.now(), seen = {}) {
  const { results } = await env.DB.prepare(
    "SELECT id, site, check_json, check_passes FROM fixes WHERE status = 'open' AND check_json IS NOT NULL AND verified_at IS NULL"
  ).all();
  const fixes = results.map((f) => ({ ...f, check: parseCheck(f.check_json), passes: Number(f.check_passes) || 0 }))
    .filter((f) => f.check);
  const out = { seen: {}, closed: [], checked: 0 };
  if (!fixes.length) return out;
  for (const f of fixes) f.key = dataKey(f.check, f.site);
  const data = {};
  for (const key of new Set(fixes.map((f) => f.key))) {
    const opened = await openData(env, key);
    out.seen[key] = opened.at;
    const due = fixes.some((f) => f.key === key && (f.passes > 0 || seen[key] !== opened.at));
    if (!due || !opened.stream || !opened.at || now - Date.parse(opened.at) > MAX_DATA_AGE_MS) {
      if (opened.stream && opened.stream.cancel) await opened.stream.cancel();
      continue;
    }
    try {
      data[key] = { at: opened.at, value: await readJson(opened) };
    } catch (e) {
      console.error(`fix checks: could not read ${key}: ${e && e.message}`);
    }
  }
  const t = new Date(now).toISOString();
  const writes = [], closing = [];
  for (const f of fixes) {
    const d = data[f.key];
    if (!d) continue;
    out.checked += 1;
    const r = f.key === "summary" ? evaluate(f.check, d.value, null) : evaluate(f.check, null, d.value);
    if (r.pass === true) {
      const passes = f.passes + 1;
      if (passes >= PASSES_TO_CLOSE) {
        const note = `Verified automatically ${dateText(now)}: ${r.evidence} (engine data of ${stampText(d.at)}).`;
        closing.push({ at: writes.length, id: f.id, note });
        // RETURNING tells whether it closed (the owner may have closed or reopened it meanwhile).
        writes.push(env.DB.prepare(
          `UPDATE fixes SET status = 'done', verified_at = ?, verified_note = ?, check_passes = ?, updated_at = ?
           WHERE id = ? AND status = 'open' AND verified_at IS NULL RETURNING id`).bind(t, note, passes, t, f.id));
      } else {
        writes.push(env.DB.prepare("UPDATE fixes SET check_passes = ? WHERE id = ? AND status = 'open'").bind(passes, f.id));
      }
    } else if (r.pass === false && f.passes > 0) {
      writes.push(env.DB.prepare("UPDATE fixes SET check_passes = 0 WHERE id = ? AND status = 'open'").bind(f.id));
    }
  }
  if (!writes.length) return out;
  const res = await env.DB.batch(writes);
  for (const c of closing) if ((res[c.at].results || []).length) out.closed.push({ id: c.id, note: c.note });
  return out;
}
