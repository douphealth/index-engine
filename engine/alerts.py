# -*- coding: utf-8 -*-
"""Alerts: things that changed and that the owner should know about. Recorded locally, pushed to the dashboard.

Severity: high (indexing at risk now), warn (look soon), good (a win), info.
The same URL + kind is recorded at most once a week, so a lasting problem does not flood the list. A worse severity
inside that week is news (a warning that became urgent), and so is a problem that came back after it had cleared.

What is at stake decides the severity, not the kind of event: a single page is urgent only when it earns real search
traffic (page_stakes). In Nov 2026, 27 of the 37 urgent alerts were single pages with no Google clicks at all.

Changes that are routine one page at a time are grouped: one alert per site and kind collects every such page until it
is pushed to the dashboard, so a cleanup of 80 pages is one line, not 80. On 21-27 Nov 2026 such pages made 166 of the
171 warnings. Grouped: pages that stopped being indexable or left Google's index with little traffic at stake, pages
merged into another page by a redirect, pages Google newly indexed, and pages whose main content shrank.

Alerts close by themselves (resolve_cleared) when the condition behind them has cleared: a page that is indexable or
indexed again, a site that answers normally again, a crawl day without errors. Each kind says when it is over; a kind
that does not stays open until the owner acknowledges it.
"""
import inspect
import json
import re
from collections import Counter
from urllib.parse import urlsplit

from . import store
from .util import log, now_iso, parse_ts

SEVERITY_RANK = {"info": 0, "good": 0, "warn": 1, "high": 2}
GROUP_KEEP = 200            # pages remembered per grouped alert; the count goes on beyond it
STAKES_CLICKS = 10          # Google clicks in 90 days plus Bing clicks that make a single page worth an urgent alert
SHRANK_BACK = 0.7           # a shrunken page is fine again once its main content is back to this share of what it was
CLEAN_MIN = 10              # pages a site must have answered since a failure alert before it counts as up again ...
CLEAN_SHARE = 0.02          # ... with at most this share of them failing (no answer, 404, 410, 429 or 5xx)
SITEMAP_SETTLE_DAYS = 14    # a sitemap that shrank and then stayed put this long, keeping no live page out, is settled


def _plural(n, word):
    return f"{n:,} {word}{'' if n == 1 else 's'}"


def path_of(url):
    p = urlsplit(url or "")
    return (p.path or "/") + (f"?{p.query}" if p.query else "")


# ---------------------------------------------------------------- what is at stake

def clicks(db, url):
    """(Google clicks in 90 days, Bing clicks) the engines report for this page."""
    r = db.execute("SELECT COALESCE(gsc_clicks,0), COALESCE(bing_clicks,0) FROM perf WHERE url=?", (url,)).fetchone()
    return (r[0], r[1]) if r else (0, 0)


def page_stakes(db, url):
    """'high' when the page earns real search traffic (Google clicks in 90 days plus Bing clicks >= STAKES_CLICKS),
    else 'low'. Only a high-stakes page gets an urgent alert of its own."""
    g, b = clicks(db, url)
    return "high" if g + b >= STAKES_CLICKS else "low"


def click_note(db, url):
    g, b = clicks(db, url)
    return f"It earned {_plural(g, 'Google click')} in 90 days and {_plural(b, 'Bing click')}."


def _audit_row(db, url):
    return db.execute("SELECT status, hops, noindex, canonical_state, robots_google, words, checked_at FROM audits WHERE url=?",
                      (url,)).fetchone()


def _indexable(a):
    from .audit import _indexable as ok
    return a is not None and ok(a["status"], a["hops"], a["noindex"], a["canonical_state"], a["robots_google"])


def blocked_now(db, url):
    """True when the page's latest fetch shows a block of its own (noindex, a redirect, a 4xx, a canonical elsewhere or
    robots.txt). A failed fetch, a 429 or a 5xx says nothing about the page and does not count."""
    a = _audit_row(db, url)
    if a is None or a["status"] is None or a["status"] == 429 or a["status"] >= 500:
        return False
    return not _indexable(a)


# ---------------------------------------------------------------- recording

def has_resolution(db):
    """Does this database have the columns that let an alert close by itself (store.py migration)?"""
    return "resolved_at" in {r[1] for r in db.execute("PRAGMA table_info(alerts)")}


def open_only(db):
    """SQL that leaves out alerts that have already cleared, when the database knows about clearing."""
    return " AND resolved_at IS NULL" if has_resolution(db) else ""


def _insert(db, site, url, kind, severity, message):
    # A traffic drop that cleared within the week is not news when it reads 'declining' again: the same drop hovering
    # around the limit would otherwise be raised and cleared every few days (SIG-3). Only a worse one is raised.
    hovering = kind.startswith("traffic_drop_")
    dup = db.execute("SELECT id, severity, pushed" + (", resolved_at" if hovering and has_resolution(db) else ", NULL AS resolved_at")
                     + " FROM alerts WHERE site=? AND COALESCE(url,'')=COALESCE(?, '') AND kind=? "
                     f"AND julianday('now') - julianday(at) < 7{'' if hovering else open_only(db)} ORDER BY id DESC LIMIT 1",
                     (site, url, kind)).fetchone()
    if dup:
        if SEVERITY_RANK.get(severity, 0) <= SEVERITY_RANK.get(dup["severity"], 0):
            return False
        if not dup["pushed"] and not dup["resolved_at"]:     # not sent yet: the waiting alert becomes the worse one
            db.execute("UPDATE alerts SET severity=?, message=? WHERE id=?", (severity, message, dup["id"]))
            return True
    db.execute("INSERT INTO alerts(at, site, url, kind, severity, message) VALUES(?,?,?,?,?,?)",
               (now_iso(), site, url, kind, severity, message))
    return True


def _after_colon(message):
    tail = (message or "").split(": ", 1)[-1].strip()
    return tail[:-1] if tail.endswith(".") else tail


def _dropped(db, site, url, severity, message, detail):
    if blocked_now(db, url):
        return False                                # the page's own block alert already says why Google let it go
    if page_stakes(db, url) == "high":
        return _insert(db, site, url, "dropped_from_google", "high", f"{message} {click_note(db, url)}")
    return add_to_group(db, site, "pages_dropped", "warn", url, detail or _after_colon(message), DROPPED_GROUP)


def _newly_indexed(db, site, url, severity, message, detail):
    return add_to_group(db, site, "newly_indexed", "good", url, detail or "indexed", NEWLY_INDEXED_GROUP)


WORDS = re.compile(r"from ([\d,]+) to ([\d,]+) words")


def _shrank(db, site, url, severity, message, detail):
    m = WORDS.search(message or "")
    was, now = (int(m.group(1).replace(",", "")), int(m.group(2).replace(",", ""))) if m else (None, None)
    return add_to_group(db, site, "content_shrank", "warn", url, detail or (f"{was:,} to {now:,} words" if m else "shorter"),
                        SHRANK_GROUP, extra={"was": was} if was else None)


# Single-page events that are routed by policy (google.py raises them one page at a time).
POLICY = {"dropped_from_google": _dropped, "newly_indexed": _newly_indexed, "content_shrank": _shrank}


def add(db, site, url, kind, severity, message, detail=None):
    """Record an alert. Single-page drops from Google, newly indexed pages and shrunken pages go into per-site groups
    (POLICY); everything else is recorded as it comes, at most once a week per site, URL and kind."""
    if url and site and kind in POLICY:
        return POLICY[kind](db, site, url, severity, message, detail)
    return _insert(db, site, url, kind, severity, message)


def add_to_group(db, site, kind, severity, url, detail, render, extra=None):
    """Add one page to the site's open grouped alert of this kind, or open one. render(items, n) -> message.
    A page already reported in a group of this kind in the last 7 days is not counted again. Returns True when added.
    extra: more fields kept with the page (what clearing the alert later compares with)."""
    quoted = json.dumps(url)
    still = open_only(db)
    seen = db.execute("SELECT 1 FROM alerts WHERE site=? AND kind=? AND url IS NULL AND instr(COALESCE(data,''), ?) > 0 "
                      f"AND julianday('now') - julianday(at) < 7{still}", (site, kind, quoted)).fetchone()
    if seen:
        return False
    row = db.execute("SELECT id, severity, data FROM alerts WHERE site=? AND kind=? AND url IS NULL AND pushed=0"
                     f"{still} ORDER BY id DESC LIMIT 1", (site, kind)).fetchone()
    data = json.loads(row["data"]) if row and row["data"] else {"items": [], "n": 0}
    data["n"] += 1
    if len(data["items"]) < GROUP_KEEP:
        data["items"].append({"url": url, "detail": detail, **(extra or {})})
    if row:
        sev = row["severity"] if SEVERITY_RANK.get(row["severity"], 0) >= SEVERITY_RANK.get(severity, 0) else severity
        db.execute("UPDATE alerts SET severity=?, message=?, data=? WHERE id=?",
                   (sev, render(data["items"], data["n"])[:1000], json.dumps(data), row["id"]))
    else:
        db.execute("INSERT INTO alerts(at, site, url, kind, severity, message, data) VALUES(?,?,NULL,?,?,?,?)",
                   (now_iso(), site, kind, severity, render(data["items"], data["n"])[:1000], json.dumps(data)))
    return True


def group_size(db, site, kind):
    """How many pages the site's open (not yet pushed) grouped alert of this kind holds."""
    row = db.execute("SELECT data FROM alerts WHERE site=? AND kind=? AND url IS NULL AND pushed=0"
                     f"{open_only(db)} ORDER BY id DESC LIMIT 1", (site, kind)).fetchone()
    return json.loads(row["data"])["n"] if row and row["data"] else 0


def group_message(lead, tail, reasons=True, details=False):
    """A renderer for add_to_group: '<n> pages <lead> (<reasons>): /a/, /b/, /c/ and 9 more. <tail>'.
    reasons counts the pages' details; details shows each listed page's detail next to it instead."""
    def render(items, n):
        whys = Counter(i["detail"] for i in items)
        why = (" (" + ", ".join(f"{c} {w}" for w, c in whys.most_common(3)) + (", other reasons" if len(whys) > 3 else "") + ")"
               if reasons and not details else "")
        shown = ", ".join(path_of(i["url"]) + (f" ({i['detail']})" if details and i.get("detail") else "") for i in items[:3])
        more = f" and {n - 3} more" if n > 3 else ""
        return f"{n} page{'s' if n != 1 else ''} {lead}{why}: {shown}{more}." + (f" {tail}" if tail else "")
    return render


DROPPED_GROUP = group_message(
    "with little search traffic left Google's index",
    f"Each earned under {STAKES_CLICKS} clicks on Google and Bing together. Google often takes such pages back once they are "
    "improved or linked from pages it indexes; the Site page lists them.")
NEWLY_INDEXED_GROUP = group_message("entered Google's index", "", reasons=False)
SHRANK_GROUP = group_message("lost most of their main content", "Check for a broken template or a bad save.", details=True)


# ---------------------------------------------------------------- clearing by themselves

def _after(a, b):
    ta, tb = parse_ts(a), parse_ts(b)
    return bool(ta and tb and ta > tb)


def _meta(db, cache, site):
    key = ("meta", site)
    if key not in cache:
        cache[key] = store.get_meta(db, site)
    return cache[key]


def _listed(db, url):
    return db.execute("SELECT 1 FROM urls WHERE url=? AND (in_sitemap=1 OR in_wp=1)", (url,)).fetchone() is not None


def _page_indexable(db, url, item):
    if not _listed(db, url):
        return "no longer listed"
    return "indexable again" if _indexable(_audit_row(db, url)) else None


def _page_indexed(db, url, item, since=None):
    if not _listed(db, url):
        return "no longer listed"
    if since:
        # An inspection after the alert that still says not indexed is the newest evidence: impressions cannot outvote it.
        from .google import state_of
        g = db.execute("SELECT inspected_at, coverage, verdict FROM gsc WHERE url=?", (url,)).fetchone()
        if g and _after(g["inspected_at"], since) and state_of(g["coverage"], g["verdict"]) != "indexed":
            return None
    t = db.execute("SELECT bucket FROM triage WHERE url=?", (url,)).fetchone()
    return "back in Google's index" if t and t[0] == "INDEXED" else None


def _page_words(db, url, item):
    if not _listed(db, url):
        return "no longer listed"
    a, was = _audit_row(db, url), item.get("was")
    return "back to its full length" if was and a is not None and (a["words"] or 0) >= SHRANK_BACK * was else None


def _pages(r):
    """The pages an alert is about: [(url, item)], or None when a group holds more pages than it remembers."""
    if r["url"]:
        m = WORDS.search(r["message"] or "")
        return [(r["url"], {"was": int(m.group(1).replace(",", "")) if m else None})]
    data = json.loads(r["data"] or "{}")
    items = data.get("items") or []
    if not items or data.get("n", len(items)) > len(items):
        return None
    return [(i["url"], i) for i in items]


def _every_page(db, r, page_check):
    """A reason when page_check(db, url, item) passes for every page of the alert, else None."""
    pages = _pages(r)
    if not pages:
        return None
    got = []
    for url, item in pages:
        why = page_check(db, url, item)
        if not why:
            return None
        got.append(why)
    if len(got) == 1:
        return f"The page is {got[0]}."
    parts = ", ".join(f"{c} {w}" for w, c in Counter(got).most_common())
    return f"All {len(got)} pages are fine again ({parts})."


def _blocked_check(db, r, cache):
    return _every_page(db, r, _page_indexable)


def _dropped_check(db, r, cache):
    return _every_page(db, r, lambda db, url, item: _page_indexed(db, url, item, since=r["at"]))


def _shrank_check(db, r, cache):
    return _every_page(db, r, _page_words)


def _site_check(db, r, cache):
    """A batch of the site's pages fetched since the alert, nearly all of them answering. A 404 or 410 counts as failed,
    as it does for the audit's breaker: when tenderatlas.shop's database read cap is hit its real pages answer 404, so
    a batch of 404s is the outage itself, not the site answering again (SIG-2). site_failing, raised when the breaker
    stopped an audit, also waits for a later audit of the site that read to its end without stopping
    (meta last_clean_audit_at, set by audit.run)."""
    if r["kind"] == "site_failing" and not _after(_meta(db, cache, r["site"]).get("last_clean_audit_at"), r["at"]):
        return None
    n, bad = db.execute("""SELECT COUNT(*), COALESCE(SUM(CASE WHEN a.status IS NULL OR a.status IN (404, 410) OR a.status=429
                                                             OR a.status>=500 THEN 1 ELSE 0 END), 0)
                           FROM audits a JOIN urls u ON u.url=a.url WHERE u.site=? AND julianday(a.checked_at) > julianday(?)""",
                        (r["site"], r["at"])).fetchone()
    if n >= CLEAN_MIN and bad <= CLEAN_SHARE * n:
        return f"{n - bad:,} of {n:,} pages fetched since answered normally."
    return None


def _googlebot_check(db, r, cache):
    from . import crawl
    last = db.execute("SELECT MAX(day) FROM crawl_days WHERE site=?", (r["site"],)).fetchone()[0]
    m = re.search(r"on (\d{4}-\d{2}-\d{2}) \(UTC\)", r["message"] or "")
    day = m.group(1) if m else (r["at"] or "")[:10]
    if not last or last <= day:
        return None
    n, bad = crawl.day_errors(db, r["site"], last)
    if n and bad / n < crawl.ERROR_SHARE:
        return f"Googlebot got an error on {bad} of {n} fetches on {last} (UTC)."
    return None


def _traffic_check(db, r, cache):
    from . import traffic
    src = r["kind"].rsplit("_", 1)[-1]
    key = ("traffic", r["site"])
    if key not in cache:
        cache[key] = traffic.site_traffic(db, r["site"])
    t = cache[key].get(src) or {}
    c = t.get("clicks") or {}
    # Hysteresis (SIG-3): a drop is raised at z <= -Z_LIMIT and -MIN_CHANGE; it is over only when it clearly recovered
    # (growing, or within half of both limits), not on the first day the same ~30% fall reads z = -2.8 ('stable').
    pct, z = c.get("pct"), c.get("z")
    recovered = c.get("verdict") == "growing" or (
        c.get("verdict") == "stable" and pct is not None and z is not None
        and pct > -traffic.MIN_CHANGE * 100 / 2 and z > -traffic.Z_LIMIT / 2)
    if recovered:
        how = "growing again" if c.get("verdict") == "growing" else "back near their earlier level"
        return f"{src.title()} clicks are {how} ({t['clicks_prev']:,} to {t['clicks_now']:,} in the 28 days to {t['end']})."
    return None


def _sitemap_check(db, r, cache):
    from .discover import SWING
    from .audit import _indexable as ok
    meta = _meta(db, cache, r["site"])
    count = meta.get("sitemap_count")
    m = re.search(r"now list ([\d,]+) URLs, down from ([\d,]+)", r["message"] or "")
    if count is None or not m:
        return None
    after, before = (int(x.replace(",", "")) for x in m.groups())
    if count >= (1 - SWING) * before:
        return f"The sitemaps list {count:,} URLs again (down to {after:,} at the alert, {before:,} before)."
    at = parse_ts(r["at"])
    if not at or (parse_ts(now_iso()) - at).days < SITEMAP_SETTLE_DAYS or count < after:
        return None
    live = 0
    for a in db.execute("""SELECT a.status, a.hops, a.noindex, a.canonical_state, a.robots_google FROM urls u JOIN audits a ON a.url=u.url
                           WHERE u.site=? AND u.in_sitemap=0 AND u.sitemap IS NOT NULL AND julianday(a.checked_at) > julianday(?)""",
                        (r["site"], r["at"])):
        live += ok(a["status"], a["hops"], a["noindex"], a["canonical_state"], a["robots_google"])
    if live:
        return None
    return (f"{SITEMAP_SETTLE_DAYS} days on, the sitemaps still list {count:,} URLs and no page that left them answers as a "
            "live, indexable page: the change looks deliberate.")


def _breaker_check(db, r, cache):
    from . import cleanup
    return None if cleanup.breaker(db, r["site"]) else "The circuit breaker closed again: autonomous cleanups run again."


def _inspection_check(db, r, cache):
    li = _meta(db, cache, "__engine__").get("last_inspection") or {}
    attempted, left = li.get("attempted") or 0, li.get("left") or 0
    if attempted and left / attempted < 0.05 and _after(li.get("at"), r["at"]):
        return f"The last inspection round left {left} of {attempted} pages for later."
    return None


FULL_RUNS = {"schedule": "daily", "dashboard": "dashboard", "manual": "manual"}    # runs that do the whole job
REAP_WINDOW_MIN = 15        # the reaper closes a dead run's row, reports it to the dashboard, then raises the alert


def full_run_sql(db):
    """SQL for a local_runs row that did the whole job on every enabled site: local_runs.full=1 (indexengine.full_scope).
    A row from before 1 Dec 2026 has no such mark and counts only when it was a daily run, which always does the whole
    job: a one-site, measuring-only manual run had closed the alert of a daily run that died (review of 30 Nov 2026)."""
    has = "full" in {r[1] for r in db.execute("PRAGMA table_info(local_runs)")}
    return "(full=1 OR (full IS NULL AND trigger='schedule'))" if has else "trigger='schedule'"


def later_full_run_ok(db, since):
    """(started_at, trigger) of the first daily, dashboard or manual run on every site and with every stage that
    STARTED after `since` and finished ok, or None. A fresh tick, a re-upload or a scoped run does not count."""
    return db.execute(f"SELECT started_at, trigger FROM local_runs WHERE status='ok' AND trigger IN "
                      f"({','.join('?' * len(FULL_RUNS))}) AND {full_run_sql(db)} AND julianday(started_at) > julianday(?) "
                      "ORDER BY started_at LIMIT 1", (*FULL_RUNS, since)).fetchone()


def _killed_run_start(db, r):
    """When the run behind an engine_run_killed alert started: the reaper closed its local_runs row moments before it
    raised the alert. The latest start among the rows it closed then; None when there is none (an older alert)."""
    row = db.execute("SELECT MAX(started_at) FROM local_runs WHERE status IN ('killed', 'interrupted', 'failed') "
                     "AND finished_at IS NOT NULL AND julianday(finished_at) BETWEEN julianday(?) - ? AND julianday(?) + ?",
                     (r["at"], REAP_WINDOW_MIN / 1440, r["at"], 1 / 1440)).fetchone()
    return row[0] if row else None


def _killed_check(db, r, cache):
    """Over once a full run that started after the dead run's own start finished ok. Since 30 Nov 2026 that includes
    a run that finished before the alert was raised: alert 394 was raised at 20:20 UTC for the daily run of 08:30 that
    died, although the retry started at 12:30 had finished ok at 12:50."""
    died = _killed_run_start(db, r)
    later = later_full_run_ok(db, died or r["at"])
    if not later:
        return None
    started = later[0][:16].replace("T", " ")
    after = f", after the run of {died[:16].replace('T', ' ')} UTC that stopped," if died else ""
    return f"The {FULL_RUNS.get(later[1], later[1])} run started {started} UTC{after} finished normally."


def _wp_login_check(db, r, cache):
    wp = _meta(db, cache, r["site"]).get("wp_login") or {}
    return "WordPress login works again." if wp.get("ok") is True and _after(wp.get("at"), r["at"]) else None


def _auth_check(key, name):
    def check(db, r, cache):
        auth = _meta(db, cache, "__engine__").get(key) or {}
        return f"{name} accepts the engine's credentials again." if auth.get("ok") is True and _after(auth.get("at"), r["at"]) else None
    return check


def _fresh_check(db, r, cache):
    return "The site answers the fresh check again." if _meta(db, cache, r["site"]).get("fresh_failures") == 0 else None


def _upload_check(db, r, cache):
    ok_at = _meta(db, cache, "__engine__").get("last_upload_ok_at")
    return "A later upload reached the dashboard in full." if _after(ok_at, r["at"]) else None


def _equity_check(db, r, cache):
    from . import equity
    return _every_page(db, r, lambda db_, url, item: equity.page_back(db_, url, item, since=r["at"]))


def _churn_check(db, r, cache):
    from . import churn
    return churn.cleared(db, r["site"])


def _rankings_check(db, r, cache):
    """rankings_collapsed came from the DataForSEO module, which is gone (forbidden): an open one is closed."""
    return True


# When each kind is over. A kind not listed here (engine_task_reverted, good news, unknown kinds) never closes by itself.
RESOLVE = {
    "became_blocked": _blocked_check, "pages_blocked": _blocked_check, "pages_redirected": _blocked_check,
    "dropped_from_google": _dropped_check, "pages_dropped": _dropped_check,
    "site_unavailable": _site_check, "site_failing": _site_check, "fetch_errors": _site_check,
    "googlebot_errors": _googlebot_check,
    "content_shrank": _shrank_check, "sitemap_shrank": _sitemap_check,
    "autonomous_paused": _breaker_check, "inspection_errors": _inspection_check, "engine_run_killed": _killed_check,
    "access_wordpress": _wp_login_check, "autonomous_blocked_no_login": _wp_login_check,
    "access_google": _auth_check("google_auth", "Google"), "access_bing": _auth_check("bing_auth", "Bing"),
    "fresh_site_unreachable": _fresh_check, "upload_incomplete": _upload_check,
    "equity_at_risk": _equity_check, "content_churn": _churn_check, "rankings_collapsed": _rankings_check,
}


def _resolver(kind):
    if kind in RESOLVE:
        return RESOLVE[kind]
    return _traffic_check if kind.startswith("traffic_drop_") else None


def resolve_cleared(db):
    """Close every open alert whose condition has cleared (RESOLVE says when, per kind). Returns how many closed.
    Run at the end of each analysis; a database without the resolution columns is left alone."""
    if not has_resolution(db):
        return 0
    cache, done, failed = {}, [], 0
    for r in db.execute("SELECT id, at, site, url, kind, message, data FROM alerts WHERE resolved_at IS NULL ORDER BY id").fetchall():
        check = _resolver(r["kind"] or "")
        if check is None:
            continue
        try:
            why = check(db, r, cache)
        except Exception:                               # one odd alert (or a table this install lacks) must not stop the rest
            failed += 1
            continue
        if why:
            done.append((now_iso(), why[:300], r["id"], r["kind"]))
    if done:
        db.executemany("UPDATE alerts SET resolved_at=?, resolved_reason=?, resolved_pushed=0 WHERE id=?", [d[:3] for d in done])
        db.commit()
        kinds = Counter(d[3] for d in done)
        log(f"[alerts] {len(done)} cleared by themselves: " + ", ".join(f"{n} {k}" for k, n in kinds.most_common()))
    if failed:
        log(f"[alerts] {failed} alerts could not be checked for clearing; they stay open")
    return len(done) + regroup_legacy(db)


REGROUPED = ("Regrouped under the new alert policy: a page with under {n} clicks is listed in its site's group "
             "instead of an urgent alert of its own.")


def regroup_legacy(db):
    """Once per database (meta __engine__ alerts_regrouped_at): the open urgent single-page alerts raised before the
    page-stakes policy (became_blocked, dropped_from_google) are rated again as new events would be. A page that earns
    real traffic keeps its urgent alert; the others are closed with a 'regrouped' reason and their page joins the
    site's warn group (pages_blocked, pages_redirected or pages_dropped), so Today is no longer red with pages the new
    policy demotes (SIG-5). Returns how many closed."""
    if not has_resolution(db) or store.get_meta(db, "__engine__").get("alerts_regrouped_at"):
        return 0
    from .audit import BLOCKED_GROUP, REDIRECTED_GROUP, _consolidated, _why_blocked
    rows = db.execute("SELECT id, site, url, kind, message FROM alerts WHERE resolved_at IS NULL AND severity='high' "
                      "AND url IS NOT NULL AND kind IN ('became_blocked', 'dropped_from_google') ORDER BY id").fetchall()
    closed = []
    for r in rows:
        url, site = r["url"], r["site"]
        if page_stakes(db, url) == "high":
            continue
        if r["kind"] == "became_blocked":
            a = db.execute("SELECT url, status, final_url, hops, noindex, noindex_src, canonical, canonical_state, "
                           "robots_google FROM audits WHERE url=?", (url,)).fetchone()
            if a is None or _indexable(a):
                continue                                # indexable again: its own resolver closes it with that reason
            rec = dict(a)
            if _consolidated(rec):
                add_to_group(db, site, "pages_redirected", "warn", url, f"to {path_of(rec['final_url'])}", REDIRECTED_GROUP)
            else:
                why = _why_blocked(rec)
                why = why if not why.startswith(("redirecting to", "canonical pointing to")) else why.split(" to ")[0]
                add_to_group(db, site, "pages_blocked", "warn", url, why, BLOCKED_GROUP)
        elif not blocked_now(db, url):                  # blocked: the page's block alert already says why
            add_to_group(db, site, "pages_dropped", "warn", url, _after_colon(r["message"]), DROPPED_GROUP)
        closed.append((now_iso(), REGROUPED.format(n=STAKES_CLICKS), r["id"]))
    if closed:
        db.executemany("UPDATE alerts SET resolved_at=?, resolved_reason=?, resolved_pushed=0 WHERE id=?", closed)
        log(f"[alerts] {len(closed)} urgent single-page alerts from before the page-stakes policy regrouped as warnings")
    store.set_meta(db, "__engine__", alerts_regrouped_at=now_iso())     # commits
    return len(closed)


# ---------------------------------------------------------------- to the dashboard

def _resolution(r):
    return {"engine_id": r["id"], "at": r["at"], "resolved_at": r["resolved_at"], "reason": r["resolved_reason"]}


def _send(dash, items, resolved):
    """dash.alerts with the resolutions when the dashboard client takes them. True only when the dashboard confirmed
    them: its answer carries a numeric 'resolved'. A dashboard from before resolutions (the engine can update itself
    before the dashboard deploy lands) answers {ok, received} and ignores them; they stay unsent and go again (SIG-6)."""
    if not resolved:
        dash.alerts(items)
        return True
    try:
        takes = "resolved" in inspect.signature(dash.alerts).parameters
    except (TypeError, ValueError):
        takes = False
    if takes:
        answer = dash.alerts(items, resolved=resolved)
        got = answer.get("resolved") if isinstance(answer, dict) else None
        if isinstance(got, int) and not isinstance(got, bool):
            return True
        log(f"[alerts] the dashboard does not take resolutions yet; {len(resolved)} are sent again with the next push")
        return False
    if items:
        dash.alerts(items)
    return False


def push(dash, db):
    """Send new alerts and the alerts that cleared since the last push. Returns how many alerts and resolutions went."""
    rows = db.execute("SELECT * FROM alerts WHERE pushed=0 ORDER BY id LIMIT 500").fetchall()
    has = has_resolution(db)
    gone = db.execute("SELECT * FROM alerts WHERE pushed=1 AND resolved_at IS NOT NULL AND COALESCE(resolved_pushed,0)=0 "
                      "ORDER BY id LIMIT 500").fetchall() if has else []
    if not rows and not gone:
        return 0
    items = [{"engine_id": r["id"], "at": r["at"], "site": r["site"], "url": r["url"], "kind": r["kind"],
              "severity": r["severity"], "message": r["message"]} for r in rows]
    sent_gone = _send(dash, items, [_resolution(r) for r in gone])
    db.executemany("UPDATE alerts SET pushed=1 WHERE id=?", [(r["id"],) for r in rows])
    if gone and sent_gone:
        db.executemany("UPDATE alerts SET resolved_pushed=1 WHERE id=?", [(r["id"],) for r in gone])
    db.commit()
    # Alerts that cleared before they were ever sent: the dashboard has to know an alert before it can close it, so
    # their resolutions follow in a second call.
    late = [r for r in rows if has and r["resolved_at"]]
    sent_late = bool(late) and _send(dash, [], [_resolution(r) for r in late])
    if sent_late:
        db.executemany("UPDATE alerts SET resolved_pushed=1 WHERE id=?", [(r["id"],) for r in late])
        db.commit()
    cleared = (len(gone) if gone and sent_gone else 0) + (len(late) if sent_late else 0)
    log(f"[alerts] pushed {len(rows)} to the dashboard" + (f", {cleared} cleared" if cleared else ""))
    return len(rows) + cleared
