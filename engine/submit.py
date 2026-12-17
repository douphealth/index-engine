# -*- coding: utf-8 -*-
"""Stage 4 - push URLs through the channels that accept them.

Rules that keep this from being spam:
  * only URLs that are indexable right now (200, no redirect, no noindex, robots allow) with a known canonical: to
    itself, or none declared ('missing'); a canonical the audit could not read (NULL) is unknown and waits;
  * ... on fresh evidence: an audit within SUBMIT_EVIDENCE_DAYS of the version the sitemap lists now. A lastmod that is
    missing, unparseable or in the future says nothing about the version, so then the audit must be within
    SUBMIT_NO_LASTMOD_DAYS (audit.due_rows re-reads the valuable ones that soon, a bounded number per run);
  * each URL once per channel, then again only if its lastmod moved (never to a date in the future), its text changed
    though its lastmod did not (the audit sketch resembles the one sent less than SUBMIT_CHANGED_RESEMBLANCE), or
    (unchanged) after RESUBMIT_UNCHANGED_DAYS when Bing still reports it uncrawled;
  * an accepted submission (HTTP 2xx, table submissions) is only that: crawl and index outcomes are read separately
    (bing_info, gsc, engine/transitions.py), never inferred from it. Google has no submission channel here: URL
    Inspection is observation, and the Indexing API is not used for articles;
  * IndexNow first (one call reaches Bing and the other IndexNow engines), the Bing API when a site
    has no IndexNow key or IndexNow refuses the batch, both with --both.
  * last, at the send itself (unsendable): never a URL this engine noindexed or redirected (a live prune rule), nor one
    whose latest read, or a newer Google inspection, says not 200, redirected or noindex. The audit can predate the
    rule: on 16 Dec 2026, 31 pages the engine itself had noindexed went to IndexNow on an older read.

The Bing API gives each site a daily and a monthly allowance (100 a day for a new site). When it runs out
the rest waits, and the log says how many wait and for how long; IndexNow has no such allowance.
"""
import datetime as dt
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

from . import config, indexnow
from .triage import value_score
from .util import days_since, log, now_iso, parse_ts

# A site gate runs without a console window when the engine itself has none (pythonw); 0 elsewhere, as POSIX requires.
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0


_INDEXABLE = """
        SELECT u.url, u.kind, u.lastmod, COALESCE(p.gsc_clicks,0) AS gsc_clicks, COALESCE(p.gsc_impr,0) AS gsc_impr,
               COALESCE(p.bing_clicks,0) AS bing_clicks, COALESCE(p.bing_impr,0) AS bing_impr, a.words,
               b.last_crawled AS bing_crawled, a.checked_at, a.lastmod_at_check, a.sketch, a.canonical_state,
               COALESCE(e.clicks,0) AS eq_clicks, COALESCE(e.impr,0) AS eq_impr, e.start AS eq_start, e.end AS eq_end
        FROM urls u JOIN audits a ON a.url=u.url LEFT JOIN perf p ON p.url=u.url LEFT JOIN bing_info b ON b.url=u.url
        LEFT JOIN page_equity e ON e.url=u.url
        LEFT JOIN owner_state o ON o.url=u.url
        WHERE u.site=? AND (u.in_sitemap=1 OR u.in_wp=1) AND a.status=200 AND a.hops=0 AND a.noindex=0
              AND COALESCE(o.ignored, 0)=0
              AND a.robots_bing=1 AND a.canonical_state IN ('self', 'missing')"""


def lastmod_state(lastmod, now=None):
    """'ok', 'missing', 'invalid' (not a date) or 'future' (more than SUBMIT_LASTMOD_SKEW_HOURS ahead)."""
    if not lastmod or not str(lastmod).strip():
        return "missing"
    lm = parse_ts(lastmod)
    if lm is None:
        return "invalid"
    now = now or dt.datetime.now(dt.timezone.utc)
    if lm > now + dt.timedelta(hours=config.SUBMIT_LASTMOD_SKEW_HOURS):
        return "future"
    return "ok"


def fresh_evidence(r, now=None):
    """True when the audit that calls this page indexable is recent and read the version the sitemap lists now."""
    checked = parse_ts(r["checked_at"])
    if not checked:
        return False
    now = now or dt.datetime.now(dt.timezone.utc)
    if checked > now + dt.timedelta(minutes=5) or now - checked > dt.timedelta(days=config.SUBMIT_EVIDENCE_DAYS):
        return False
    if lastmod_state(r["lastmod"], now) != "ok":     # the sitemap cannot say which version was read: only a very recent read
        return now - checked <= dt.timedelta(days=config.SUBMIT_NO_LASTMOD_DAYS)
    if r["lastmod_at_check"] is not None:
        return r["lastmod"] == r["lastmod_at_check"]
    lm = parse_ts(r["lastmod"])                 # an audit row from before lastmod_at_check was stored
    return not lm or lm <= checked


def _candidates(db, site, include_taxonomy):
    rows = db.execute(_INDEXABLE, (site,)).fetchall()
    return [r for r in rows if include_taxonomy or r["kind"] in config.SUBMIT_KINDS]


def indexable_rows(db, site, include_taxonomy=False, now=None):
    """Pages indexable on fresh evidence: an old or pre-change audit waits for the audit stage to read the page again."""
    return [r for r in _candidates(db, site, include_taxonomy) if fresh_evidence(r, now)]


def stale_evidence(db, site, include_taxonomy=False, now=None):
    """How many pages looked indexable when last read but wait for a fresh read before they are submitted."""
    return sum(1 for r in _candidates(db, site, include_taxonomy) if not fresh_evidence(r, now))


def _latest_successes(db, rows, channel):
    """Fetch the same winning submission as the per-URL query, in bounded batches."""
    urls = list(dict.fromkeys(r["url"] for r in rows))
    if not urls:
        return {}
    # Leave room for the channel parameter, including on connections with a lowered limit.
    limit = db.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER)
    if limit == 1:
        # quote() alone truncates TEXT at embedded NULs; encode it as a hex blob.
        channel_sql = db.execute("SELECT CASE typeof(?1) WHEN 'text' THEN "
                                 "'CAST(X''' || hex(?1) || ''' AS TEXT)' "
                                 "ELSE quote(?1) END", {"1": channel}).fetchone()[0]
        channel_params = ()
    else:
        channel_sql = "?"
        channel_params = (channel,)
    chunk_size = min(900, max(1, limit - len(channel_params)))
    latest = {}
    for start in range(0, len(urls), chunk_size):
        chunk = urls[start:start + chunk_size]
        placeholders = ",".join("(?)" for _ in chunk)
        query = f"""
            WITH requested(url) AS (VALUES {placeholders})
            SELECT requested.url AS requested_url, s.rowid AS submission_rowid,
                   s.submitted_at, s.lastmod, s.content_sig
            FROM requested LEFT JOIN submissions s ON s.rowid=(
                SELECT rowid FROM submissions
                WHERE url=requested.url AND channel={channel_sql} AND http_status BETWEEN 200 AND 299
                ORDER BY submitted_at DESC, rowid DESC LIMIT 1
            )"""
        for last in db.execute(query, (*chunk, *channel_params)):
            if last["submission_rowid"] is not None:
                latest[last["requested_url"]] = last
    return latest


def _sketch(text):
    try:
        v = json.loads(text) if text else None
    except ValueError:
        return None
    return v if isinstance(v, list) and v else None


def resemblance(a, b):
    """Estimated Jaccard resemblance of two bottom-k sketches (audit.sketch), or None when either is unknown."""
    a, b = _sketch(a), _sketch(b)
    if not a or not b:
        return None
    k = min(len(a), len(b))
    union = sorted(set(a) | set(b))[:k]
    both = set(a) & set(b)
    return sum(1 for h in union if h in both) / k


def engine_touched(db, site=None):
    """{url: latest applied_at} of the pages this engine saved itself (link sources, cleanups). A lastmod that moved
    because of the engine's own save is not news for search engines unless the content changed materially (P0
    re-date churn: save -> lastmod -> re-audit/re-inspect -> IndexNow/Bing resubmit -> sitemap resubmit)."""
    out = {}
    for q in ("SELECT source, applied_at FROM link_ops WHERE applied_at IS NOT NULL" + (" AND site=?" if site else ""),
              "SELECT url, applied_at FROM cleanup_ops WHERE applied_at IS NOT NULL" + (" AND site=?" if site else "")):
        try:
            for url, at in db.execute(q, (site,) if site else ()):
                if url and at and (url not in out or at > out[url]):
                    out[url] = at
        except Exception:                          # a database from before these tables
            continue
    return out


def due(db, rows, channel, now=None):
    rows = list(rows)
    latest = _latest_successes(db, rows, channel)
    touched = engine_touched(db)
    now = now or dt.datetime.now(dt.timezone.utc)
    out = []
    for r in rows:
        # Within each tier, URLs Bing has never shown come first: on a tight quota they gain the most.
        shown = 1 if r["bing_impr"] else 0
        last = latest.get(r["url"])
        if last is None:
            out.append((0, shown, -value_score(r), r["url"], r["lastmod"]))
            continue
        lm_new, lm_old = parse_ts(r["lastmod"]), parse_ts(last["lastmod"])
        moved = lastmod_state(r["lastmod"], now) == "ok" and lm_new and (lm_old is None or lm_new > lm_old)
        same = resemblance(_get(r, "sketch"), _get(last, "content_sig"))
        material = same is not None and same < config.SUBMIT_CHANGED_RESEMBLANCE
        ours = touched.get(r["url"])
        if moved and not material and ours and ours > (last["submitted_at"] or ""):
            moved = False                          # the engine's own save moved the date: not a reason to resubmit
        if moved or material:
            out.append((1, shown, -value_score(r), r["url"], r["lastmod"]))
        elif not shown and not r["bing_crawled"] and (days_since(last["submitted_at"]) or 0) >= config.RESUBMIT_UNCHANGED_DAYS:
            out.append((2, shown, -value_score(r), r["url"], r["lastmod"]))
    out.sort()
    return [(u, lm) for _, _, _, u, lm in out]


BLOCKED_STATES = ("BLOCKED_BY_META_TAG", "BLOCKED_BY_HTTP_HEADER")


def unsendable(db, urls):
    """{url: why} for the URLs that must never go to IndexNow or Bing now, whatever made them due: a rule this engine
    set (prune_ops noindex or redirect, applied), a latest read that is not 200, redirected or noindex, no read at all,
    or a Google inspection newer than that read that saw a noindex. Read-only, fails closed (an error drops them all)."""
    urls = sorted(set(urls))
    out = {}
    try:
        for i in range(0, len(urls), 400):
            part = urls[i:i + 400]
            marks = ",".join("?" * len(part))
            for r in db.execute(f"SELECT url, action FROM prune_ops WHERE status='applied' AND url IN ({marks})", part):
                out.setdefault(r[0], f"this engine's own {r[1]} rule is live")
            seen = set()
            for r in db.execute(f"""SELECT a.url, a.status, a.hops, a.noindex, a.noindex_src, a.checked_at,
                                           g.indexing_state, g.inspected_at
                                    FROM audits a LEFT JOIN gsc g ON g.url=a.url WHERE a.url IN ({marks})""", part):
                seen.add(r[0])
                if r[1] != 200:
                    out.setdefault(r[0], f"its latest read answered HTTP {r[1]}")
                elif r[2]:
                    out.setdefault(r[0], "its latest read was redirected")
                elif r[3]:
                    out.setdefault(r[0], f"its latest read is noindex ({r[4] or 'meta or header'})")
                elif r[6] in BLOCKED_STATES and (r[7] or "") > (r[5] or ""):
                    out.setdefault(r[0], "Google's inspection, newer than the latest read, saw a noindex")
            for u in part:
                if u not in seen:
                    out.setdefault(u, "never read")
    except Exception as e:                          # fail closed: an unreadable table sends nothing
        log(f"[submit] submission filter failed ({type(e).__name__}): nothing is sent")
        return {u: "the submission filter could not read the database" for u in urls}
    return out


def _sendable(db, site, due_now):
    """due_now with every unsendable URL removed; logs how many were held and why (first reasons)."""
    drop = unsendable(db, {u for items in due_now.values() for u, _ in items})
    if drop:
        why = sorted({w for w in drop.values()})[:3]
        log(f"[submit] {site}: {len(drop)} due URLs held at submission (noindex, redirect or non-200): {'; '.join(why)}")
    return {ch: [(u, lm) for u, lm in items if u not in drop] for ch, items in due_now.items()}


def site_gate(site, items):
    """Run the site's own pre-submission gate when it has one; keep only its PASS lines. Fails closed."""
    gate = config.SITE_GATES.get(site)
    if not gate or not items:
        return items
    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False, encoding="utf-8") as fh:
        fh.write("\n".join(u for u, _ in items) + "\n")
        listfile = fh.name
    try:
        result = subprocess.run([sys.executable, str(gate), "gate", "--file", listfile], cwd=str(Path(gate).parent.parent),
                                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=3600,
                                creationflags=NO_WINDOW)
        out = result.stdout or ""
        if result.returncode != 0:
            # site_guard.py exits 1 when any URL is held (BLOCK/WAIT) and ends with "SAFE TO SUBMIT: n of m".
            # Anything else (a crash, another exit code, a cut-off verdict) submits nothing.
            total = re.search(r"(?m)^SAFE TO SUBMIT: (\d+) of (\d+)", out)
            n_pass = len(re.findall(r"(?m)^PASS\s+\S+", out))
            if result.returncode != 1 or not total or int(total.group(2)) != len(items) or int(total.group(1)) != n_pass:
                log(f"[submit] {site}: site gate exited {result.returncode} without a complete verdict - submitting nothing")
                return []
    except Exception as e:
        log(f"[submit] {site}: site gate failed to run ({type(e).__name__}) - submitting nothing")
        return []
    finally:
        os.unlink(listfile)
    verdict = {m.group(2): m.group(1) for m in re.finditer(r"(?m)^(PASS|BLOCK|WAIT)\s+(\S+)", out)}
    passed = [(u, lm) for u, lm in items if verdict.get(u) == "PASS"]
    held = len(items) - len(passed)
    log(f"[submit] {site}: site gate {Path(gate).name}: {len(passed)} PASS, {held} held back (BLOCK/WAIT/no verdict)")
    return passed


def _get(row, k):
    try:
        return row[k]
    except (IndexError, KeyError):
        return None


def _record(db, items, channel, code, sigs=None):
    now = now_iso()
    sigs = sigs or {}
    db.executemany("INSERT INTO submissions(url, channel, submitted_at, lastmod, http_status, content_sig) "
                   "VALUES(?,?,?,?,?,?)", [(u, channel, now, lm, code, sigs.get(u)) for u, lm in items])
    db.commit()


def _bing_sent_today(db, site):
    """URLs Bing's API accepted for this site since 00:00 UTC, when its daily allowance starts again."""
    return db.execute("""SELECT COUNT(*) FROM submissions s JOIN urls u ON u.url=s.url
                         WHERE u.site=? AND s.channel='bing' AND s.http_status=200 AND s.submitted_at>=?""",
                      (site, now_iso()[:10])).fetchone()[0]


def bing_wait_note(left, sent_today, daily, monthly):
    """One sentence on the URLs the Bing API could not take: how many wait, why, and for how long."""
    if daily is None:
        return f"{left} URLs wait: Bing's allowance could not be read"
    if monthly == 0 and daily > 0:
        why = "this month's Bing allowance is used"
    else:
        why = (f"today's Bing allowance is used ({sent_today} sent today)" if sent_today
               else "Bing gives this site no URL allowance today")
    note = f"{why}; {left} URLs wait"
    if monthly == 0 and daily > 0:
        note += " for next month's allowance"
    elif monthly and left > monthly:
        note += f", more than the {monthly} left in this month's allowance"
    elif sent_today:
        days = -(-left // sent_today)
        note += f", about {days} more day{'s' if days != 1 else ''} at this rate"
    return note + ". An IndexNow key file removes the limit (README: IndexNow setup)"


def _fenced(site):
    """True (and says why) when this process may no longer send: the runner lease went to another runner mid-run. The
    run's start is gated by changes_allowed; this is the same fence at each send, as WPClient.update has it, so a PC
    and a hosted runner that overlap never both submit the same URLs."""
    from . import runner
    blocked = runner.writes_blocked()
    if blocked:
        log(f"[submit] {site}: stopped before sending: {blocked}")
    return bool(blocked)


def run(db, sites, bing_client=None, bing_sites=None, indexnow_client=None, dry_run=False, both=False,
        include_taxonomy=False, max_per_site=None):
    bing_sites = bing_sites or {}
    indexnow_client = indexnow_client or indexnow.IndexNowClient()
    cap = max(0, max_per_site) if max_per_site is not None else 10**9
    summary = {}
    for site in sites:
        if not dry_run and _fenced(site):
            break
        cands = _candidates(db, site, include_taxonomy)
        rows = [r for r in cands if fresh_evidence(r)]
        sigs = {r["url"]: r["sketch"] for r in rows}
        held = len(cands) - len(rows)
        if held:
            log(f"[submit] {site}: {held} pages wait for a fresh audit before they are submitted")
        sent = {}
        key = indexnow.detect_key(db, site)
        can_bing = bool(bing_client and site in bing_sites)
        use_bing = can_bing and (both or not key)
        due_now = {ch: due(db, rows, ch) for ch in (["indexnow"] if key else []) + (["bing"] if use_bing else [])}
        passed = None
        if site in config.SITE_GATES and any(due_now.values()):
            union = list({u: lm for items in due_now.values() for u, lm in items}.items())
            passed = {u for u, _ in site_gate(site, union)}
            due_now = {ch: [(u, lm) for u, lm in items if u in passed] for ch, items in due_now.items()}
        due_now = _sendable(db, site, due_now)
        if key:
            host, k, loc = key
            items = due_now["indexnow"][: min(cap, config.INDEXNOW_MAX_PER_POST)]
            if items and dry_run:
                log(f"[submit] {site}: would send {len(items)} URLs to IndexNow")
            elif items and _fenced(site):
                break
            elif items:
                code, text = indexnow_client.submit(host, k, loc, [u for u, _ in items])
                _record(db, items, "indexnow", code, sigs)
                ok = code in (200, 202)
                log(f"[submit] {site}: IndexNow {len(items)} URLs -> HTTP {code}{'' if ok else ' ' + text}")
                if code == 403:
                    log(f"  IndexNow rejected the key for {host}; check the key file is still served")
                sent["indexnow"] = len(items) if ok else 0
                if not ok and can_bing and not use_bing:
                    # IndexNow refused the batch: the Bing API still reaches Bing today, within its allowance.
                    use_bing = True
                    due_now["bing"] = _sendable(db, site, {"bing": [(u, lm) for u, lm in due(db, rows, "bing")
                                                                     if passed is None or u in passed]})["bing"]
                    log(f"[submit] {site}: falling back to the Bing URL Submission API for this run")
                left = len(due_now["indexnow"]) - len(items)
                if ok and left > 0 and cap >= config.INDEXNOW_MAX_PER_POST:
                    log(f"[submit] {site}: {left} more URLs go out on the next runs ({config.INDEXNOW_MAX_PER_POST} per IndexNow call)")
            else:
                log(f"[submit] {site}: IndexNow - nothing new or changed to send")
        elif not use_bing:
            log(f"[submit] {site}: no IndexNow key file and no Bing API access - skipped (see README: IndexNow setup)")
        if use_bing:
            burl = bing_sites[site]
            waiting = due_now["bing"]
            daily = monthly = None
            if waiting:                                    # nothing to send: no reason to ask Bing anything
                try:
                    daily, monthly = bing_client.quota(burl)
                except Exception as e:
                    log(f"[submit] {site}: Bing quota check failed: {e}")
            # Both quota fields are remaining allowances; neither may be exceeded.
            if daily is None:
                allowance = 0
            elif monthly is None:
                allowance = max(0, daily)
                if waiting:
                    log(f"[submit] {site}: Bing did not report a monthly allowance; the daily one ({daily}) applies")
            else:
                allowance = min(max(0, daily), max(0, monthly))
            items = waiting[: min(allowance, cap)]
            n_ok = 0
            if not waiting:
                log(f"[submit] {site}: Bing API - nothing new or changed to send")
            elif items and dry_run:
                log(f"[submit] {site}: would send {len(items)} URLs to the Bing URL Submission API (quota today {daily})")
            elif items:
                for i in range(0, len(items), config.BING_BATCH):
                    chunk = items[i:i + config.BING_BATCH]
                    if _fenced(site):
                        break
                    code, text = bing_client.submit(burl, [u for u, _ in chunk])
                    _record(db, chunk, "bing", code, sigs)
                    if code != 200:
                        log(f"[submit] {site}: Bing SubmitUrlBatch HTTP {code} {text} - stopping")
                        break
                    n_ok += len(chunk)
                log(f"[submit] {site}: Bing API accepted {n_ok} URLs (daily quota {daily}, monthly "
                    f"{monthly if monthly is not None else 'not reported'})")
                sent["bing"] = n_ok
            # Say what is left behind and why, unless the owner's own per-site limit is what held it back.
            if waiting and not dry_run and allowance < min(len(waiting), cap):
                daily_left = max(0, daily - n_ok) if daily is not None else None
                monthly_left = max(0, monthly - n_ok) if monthly is not None else None
                log(f"[submit] {site}: {bing_wait_note(len(waiting) - n_ok, _bing_sent_today(db, site), daily_left, monthly_left)}")
        summary[site] = sent
    return summary
