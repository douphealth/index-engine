# -*- coding: utf-8 -*-
"""Search equity at risk: pages that earned Google search traffic in the last ~16 months and are now out of search.

The rest of the engine reads Google's page data over 90 days (perf) and 28-day windows (page_trend). A site that lost its
rankings months ago has almost nothing left in those windows, so a page that once ranked and was later noindexed,
deleted or redirected to the home page looks like any other page with no traffic. On 9 Dec 2026 seven gearuptofit.com
pages with 246 to 762 impressions over 16 months at positions 3.6 to 8.2 were noindexed by an old pruning list, and no
90-day number showed it. This module keeps the long view.

pull(): once a week per property, one Search Analytics call for the ~16 months Search Console keeps (page_equity).
check(): every page above EQUITY_MIN_IMPR impressions or EQUITY_MIN_CLICKS clicks is judged from the latest audit, or,
  for a page the audit does not read (deleted, unlisted), from a live read without following redirects (equity_probe):
    noindex          served with noindex (and not by this engine's own owner-approved prune queue)
    gone             404 or 410
    redirect_home    redirects to the home page: Google treats that as a soft 404, so the equity is lost
    canonical_other  declares another page canonical
  A page the owner ignored on the dashboard, or the prune queue noindexed or redirected, is left out.
source(): for a noindexed page on a site with Yoast's public head API, which layer serves the noindex. When Yoast's own
  output says `index` but the page says `noindex`, the tag comes from outside Yoast (the theme's functions.php, a
  plugin, a Code Snippet or an mu-plugin filtering wp_robots): that is where the fix goes, and editing the post's Yoast
  setting would change nothing. On gearuptofit.com that took hours to find by hand (twentyten-child functions.php,
  gutf_prune_noindex_ids()).
raise_alerts(): one grouped `equity_at_risk` alert per site, urgent when a page had EQUITY_HIGH_CLICKS clicks or
  EQUITY_HIGH_IMPR impressions. It clears by itself once every listed page is back in search or deliberately handled.
write_csv(): out/equity_at_risk.csv, the full list with evidence.

Read-only towards Google and the sites. It proposes nothing automatic: bringing a page back is an index-policy decision
for the owner (master prompt section 5), so the alert names the page, its evidence and where the block is served.
"""
import csv
import datetime as dt
import json
from urllib.parse import quote, urlsplit

from . import alerts, config, store
from .util import bare_host, days_since, fetched, log, norm, now_iso, parse_ts

WINDOW_DAYS = 480               # Search Console keeps 16 months; the API answers with what it has
LAG_DAYS = 2

SOURCE_WORDS = {"outside_yoast": "served outside Yoast (theme, plugin, Code Snippet or mu-plugin)",
                "yoast": "Yoast outputs it (post setting, type default or a Yoast robots filter)"}


# ---------------------------------------------------------------- pull: immutable, versioned, coverage-aware

METHOD = "equity-v2"            # how a snapshot was computed; a change of method is a new version, never a rewrite
REJECT_SHARE = 0.2              # a snapshot holding under this share of the current one's impressions or pages ...
REJECT_MIN_ROWS = 10            # ... when the current one has at least this many pages, is taken as incomplete


REJECT_RETRY_HOURS = 24         # a rejected (incomplete-looking) answer is asked again after 1, 2, 4 ... days ...
FAIL_RETRY_HOURS = 6            # ... a failed call after 6, 12, 24 ... hours; both capped at EQUITY_REFRESH_DAYS
STALE_DAYS = 21                 # a current snapshot older than this (3 missed weeks) cannot back a destructive decision


def due(db, site, force=False, now=None):
    """equity_at is the last snapshot that became current (a success); equity_attempt_at the last call, whatever its
    outcome. After a failure or a rejection the next call waits for equity_retry_at (bounded backoff), not a week."""
    if force:
        return True
    meta = store.get_meta(db, site)
    retry = parse_ts(meta.get("equity_retry_at"))
    if retry is not None:
        return (now or dt.datetime.now(dt.timezone.utc)) >= retry
    age = days_since(meta.get("equity_at"))
    return age is None or age >= config.EQUITY_REFRESH_DAYS


def _retry_at(base_hours, n, now=None):
    hours = min(base_hours * 2 ** max(0, n - 1), config.EQUITY_REFRESH_DAYS * 24)
    return ((now or dt.datetime.now(dt.timezone.utc)) + dt.timedelta(hours=hours)).isoformat(timespec="seconds")


def _record_outcome(db, site, status, now_s=None):
    """Keep the attempt apart from the success. status: 'current' | 'rejected' | 'failed'."""
    meta = store.get_meta(db, site)
    now_s = now_s or now_iso()
    if status == "current":
        store.set_meta(db, site, equity_at=now_s, equity_attempt_at=now_s, equity_last_outcome="current",
                       equity_retry_at=None, equity_reject_n=0, equity_fail_n=0)
        return
    key, base = ("equity_reject_n", REJECT_RETRY_HOURS) if status == "rejected" else ("equity_fail_n", FAIL_RETRY_HOURS)
    n = int(meta.get(key) or 0) + 1
    store.set_meta(db, site, equity_attempt_at=now_s, equity_last_outcome=status, equity_retry_at=_retry_at(base, n),
                   **{key: n})


def coverage_start(db, site, start):
    """First day Search Console has data for the site inside the window (traffic_daily, Google), or None if unknown.
    A property verified in June shows 6 months, not 16: the alert says which."""
    r = db.execute("SELECT MIN(day) FROM traffic_daily WHERE site=? AND src='google' AND day>=?",
                   (site, start.isoformat())).fetchone()
    return r[0] if r and r[0] else None


def _current(db, site):
    return db.execute("SELECT * FROM equity_snapshots WHERE site=? AND status='current' ORDER BY id DESC LIMIT 1",
                      (site,)).fetchone()


def store_snapshot(db, site, agg, start, end, now=None):
    """Keep one snapshot (insert-only rows). It becomes current unless it looks incomplete next to the current one.
    Returns (snapshot id, status)."""
    now = now or now_iso()
    rows, impr = len(agg), sum(i for _c, i, _w in agg.values())
    clicks = sum(c for c, _i, _w in agg.values())
    cur = _current(db, site)
    status, reason = "current", None
    if cur is not None and (cur["rows"] or 0) >= REJECT_MIN_ROWS and (
            rows < REJECT_SHARE * cur["rows"] or impr < REJECT_SHARE * (cur["impr"] or 0)):
        status = "rejected"
        reason = (f"{rows} pages and {impr} impressions against {cur['rows']} and {cur['impr']} a week before: "
                  "the 16-month windows overlap by 15 months, so this answer is taken as incomplete")
    sid = db.execute("INSERT INTO equity_snapshots(site, start, end, coverage_start, rows, impr, clicks, method, status, "
                     "reason, at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                     (site, start.isoformat(), end.isoformat(), coverage_start(db, site, start), rows, impr, clicks,
                      METHOD, status, reason, now)).lastrowid
    db.executemany("INSERT INTO equity_rows(snapshot_id, url, clicks, impr, pos) VALUES(?,?,?,?,?)",
                   [(sid, u, c, i, round(w / i, 1) if i else None) for u, (c, i, w) in agg.items()])
    if status == "current":
        if cur is not None:
            db.execute("UPDATE equity_snapshots SET status='superseded' WHERE site=? AND status='current' AND id!=?",
                       (site, sid))
        # page_equity is the current snapshot, materialized for the joins the rest of the engine makes.
        db.execute("DELETE FROM page_equity WHERE site=?", (site,))
        db.execute("INSERT INTO page_equity(url, site, clicks, impr, pos, start, end, at) "
                   "SELECT url, ?, clicks, impr, pos, ?, ?, ? FROM equity_rows WHERE snapshot_id=?",
                   (site, start.isoformat(), end.isoformat(), now, sid))
    return sid, status


def pull(db, client, props, force=False, today=None):
    """Google's per-page clicks, impressions and position over ~16 months, at most weekly per property."""
    from . import traffic
    end = (today or dt.date.today()) - dt.timedelta(days=LAG_DAYS)
    start = end - dt.timedelta(days=WINDOW_DAYS - 1)
    todo = [(s, p) for s, p in props.items() if due(db, s, force)]
    if not todo:
        return 0
    n = 0
    for (site, _prop), rows, err in fetched(todo, lambda it: client.search_pages(it[1], start, end)):
        if err:
            _record_outcome(db, site, "failed")
            log(f"[equity] {site}: 16-month page report failed: {str(err)[:160]} (asked again after "
                f"{store.get_meta(db, site).get('equity_retry_at')})")
            continue
        alias, _seen = traffic.aliaser(db, site)
        agg = {}
        for r in rows:
            url = alias(norm(r["keys"][0]))
            if not url or bare_host(urlsplit(url).netloc) != bare_host(site):
                continue
            c, i, w = agg.get(url, (0, 0, 0.0))
            imp = int(r.get("impressions", 0))
            agg[url] = (c + int(r.get("clicks", 0)), i + imp, w + float(r.get("position") or 0) * imp)
        _sid, status = store_snapshot(db, site, agg, start, end)
        _record_outcome(db, site, status)
        n += 1
        log(f"[equity] {site}: {len(agg)} pages with Google impressions since {start.isoformat()}"
            + ("" if status == "current" else " - REJECTED as incomplete; the previous history stays current, asked "
               f"again after {store.get_meta(db, site).get('equity_retry_at')}"))
    db.commit()
    return n


# ---------------------------------------------------------------- evidence and states

TRANSIENT = frozenset({0, 408, 425, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524})
DEFINITE_GONE = frozenset({404, 410})
LOST = ("noindex", "gone", "redirect_home", "redirect_offsite", "redirect_broken", "canonical_other")
STATE_WORDS = {"noindex": "noindex", "gone": "removed (404/410)", "redirect_home": "redirects to the home page",
               "redirect_offsite": "redirects to another site", "redirect_broken": "redirects to a page that is not in search",
               "canonical_other": "canonical points elsewhere"}
EVIDENCE_COLS = "status, hops, final_url, noindex, noindex_src, canonical, canonical_state, error"


def _home(site, url):
    p = urlsplit(url or "")
    return bare_host(p.netloc) == bare_host(site) and (p.path or "/") in ("/", "") and not p.query


def _handled(db, url):
    """The owner ignored the page, or the prune queue (owner-approved) noindexed or redirected it."""
    for sql in ("SELECT 1 FROM owner_state WHERE url=? AND ignored=1",
                "SELECT 1 FROM prune_ops WHERE url=? AND status='applied'"):
        try:
            if db.execute(sql, (url,)).fetchone():
                return True
        except Exception:                               # an older database without the table
            pass
    return False


def evidence(db, url):
    """The freshest answer for the page: its audit or its live read, whichever is newer. dict with 'at' and 'src'."""
    got = []
    a = db.execute(f"SELECT {EVIDENCE_COLS}, checked_at AS at FROM audits WHERE url=?", (url,)).fetchone()
    if a is not None:
        got.append(dict(a, src="audit"))
    p = db.execute(f"SELECT {EVIDENCE_COLS}, at FROM equity_probe WHERE url=?", (url,)).fetchone()
    if p is not None:
        got.append(dict(p, src="probe"))
    got = [g for g in got if parse_ts(g["at"])]
    return max(got, key=lambda g: parse_ts(g["at"])) if got else None


def definitive(ev):
    """True when the answer says something about the page itself, not about a passing fault or a firewall."""
    if ev is None or ev["status"] in (None, *TRANSIENT):
        return False
    if ev["error"] and ev["status"] != 200:
        return False
    if ev["error"] in ("bot challenge", "asked to come back later"):
        return False
    return ev["status"] == 200 or ev["status"] in DEFINITE_GONE or 300 <= ev["status"] < 400


def classify(db, site, ev):
    """(state, detail): state None when the page is in search, 'unverified' when the answer proves nothing."""
    if not definitive(ev):
        return "unverified", "no conclusive answer yet"
    status, hops, final = ev["status"], ev["hops"] or 0, ev["final_url"]
    if status in DEFINITE_GONE:
        return "gone", f"HTTP {status}" + (" after a redirect" if hops else "")
    if hops or 300 <= status < 400:
        if final and bare_host(urlsplit(final).netloc) != bare_host(site):
            return "redirect_offsite", f"redirects to {final}"
        if _home(site, final):
            return "redirect_home", "redirects to the home page"
        target = evidence(db, final) if final else None
        if target is not None and definitive(target):
            t_state, _ = classify_target(target)
            if t_state:
                return "redirect_broken", f"redirects to {final}, which is {t_state}"
        return None, None                                # a merge into a live page: its equity follows the 301
    if ev["noindex"]:
        return "noindex", f"noindex ({ev['noindex_src'] or 'meta'})"
    if ev["canonical_state"] == "other":
        return "canonical_other", f"canonical to {ev['canonical']}"
    return None, None


def classify_target(ev):
    if ev["status"] in DEFINITE_GONE:
        return "removed", None
    if ev["status"] == 200 and ev["noindex"]:
        return "noindex", None
    if ev["status"] == 200 and ev["canonical_state"] == "other":
        return "canonicalised elsewhere", None
    return None, None


def judge(site, a=None, probe=None, db=None):
    """Compatibility wrapper: (state, detail) from one answer; None when in search or unverified."""
    ev = None
    for row in (a, probe):
        if row is not None:
            ev = {k: (row[k] if k in row.keys() else None) for k in
                  ("status", "hops", "final_url", "noindex", "noindex_src", "canonical", "canonical_state", "error")}
            break
    state, detail = classify(db, site, ev) if db is not None else _classify_alone(site, ev)
    return (None, None) if state == "unverified" else (state, detail)


def _classify_alone(site, ev):
    class _NoDb:
        def execute(self, *a, **k):
            class _R:
                def fetchone(self):
                    return None
            return _R()
    return classify(_NoDb(), site, ev)


def candidates(db, site):
    return db.execute("SELECT url, clicks, impr, pos FROM page_equity WHERE site=? AND (impr>=? OR clicks>=?) "
                      "ORDER BY clicks DESC, impr DESC", (site, config.EQUITY_MIN_IMPR, config.EQUITY_MIN_CLICKS)).fetchall()


def _since(db, site):
    cur = _current(db, site)
    return (cur["coverage_start"] or cur["start"]) if cur is not None else None


def check(db, site):
    """[{url, clicks, impr, pos, state, detail, source, since, evidence_at}] for equity pages out of search now."""
    out, since = [], _since(db, site)
    for r in candidates(db, site):
        url = r["url"]
        if _handled(db, url):
            continue
        ev = evidence(db, url)
        state, detail = classify(db, site, ev)
        if state is None or state == "unverified":
            continue
        src = db.execute("SELECT verdict FROM noindex_src WHERE url=?", (url,)).fetchone() if state == "noindex" else None
        out.append({"url": url, "clicks": r["clicks"], "impr": r["impr"], "pos": r["pos"], "state": state,
                    "detail": detail, "source": src["verdict"] if src else None, "since": since,
                    "evidence_at": ev["at"]})
    return out


# ---------------------------------------------------------------- live reads: parallel, resumable, host backoff

BACKOFF_BASE_H = 2
BACKOFF_MAX_H = 48
HOST_STOP_AFTER = 3             # transient failures in a row that stop a site's reads for the run


def _iso_in(hours):
    return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=hours)).isoformat(timespec="seconds")


def host_backed_off(db, site):
    until = parse_ts(store.get_meta(db, site).get("equity_backoff_until"))
    return bool(until and until > dt.datetime.now(dt.timezone.utc))


def due_probes(db, site, limit=None):
    """[(url, site)] to read live now, best first: no answer, an answer older than EQUITY_EVIDENCE_DAYS or one that
    proved nothing, and not waiting in the queue. Keeps equity_queue in step (the queue survives between runs)."""
    limit = config.EQUITY_PROBE_PER_SITE if limit is None else limit
    now = dt.datetime.now(dt.timezone.utc)
    queue = {r["url"]: r for r in db.execute("SELECT url, next_at FROM equity_queue WHERE site=?", (site,))}
    out = []
    for r in candidates(db, site):
        url = r["url"]
        if _handled(db, url) or bare_host(urlsplit(url).netloc) != bare_host(site):
            continue
        ev = evidence(db, url)
        age = days_since(ev["at"]) if ev else None
        if ev is not None and definitive(ev) and age is not None and age < config.EQUITY_EVIDENCE_DAYS:
            continue
        q = queue.get(url)
        if q is None:
            db.execute("INSERT OR IGNORE INTO equity_queue(url, site, priority, next_at, attempts, at) VALUES(?,?,?,?,0,?)",
                       (url, site, (r["clicks"] or 0) * 100 + (r["impr"] or 0), now.isoformat(timespec="seconds"),
                        now_iso()))
        elif parse_ts(q["next_at"]) and parse_ts(q["next_at"]) > now:
            continue
        out.append((url, site))
        if len(out) >= limit:
            break
    return out


def _read_site(work, fetch, rp):
    """One site's reads, one at a time (the site is asked one thing at a time). Stops at a 'come back later' or after
    HOST_STOP_AFTER transient failures in a row. -> {results: [rec], hold: seconds or None, stopped: bool}"""
    out, in_a_row = {"results": [], "hold": None, "stopped": False}, 0
    for url in work:
        rec = fetch(url, rp)
        out["results"].append(rec)
        if rec.get("hold"):
            out["hold"], out["stopped"] = rec["hold"], True
            break
        if definitive(rec):
            in_a_row = 0
        else:
            in_a_row += 1
            if in_a_row >= HOST_STOP_AFTER:
                out["stopped"] = True
                break
    return out


def probe_all(db, sites, fetch=None, limit=None):
    """Live reads of the equity pages that need one, several sites at once (util.fetched), stored on this thread."""
    from .audit import fetch_page, robots_parser
    fetch = fetch or (lambda url, rp: fetch_page(url, rp))
    rp = robots_parser("")
    work = {s: [u for u, _ in due_probes(db, s, limit)] for s in sites if not host_backed_off(db, s)}
    work = {s: urls for s, urls in work.items() if urls}
    db.commit()
    n = 0
    for site, got, err in fetched(list(work), lambda s: _read_site(work[s], fetch, rp)):
        if err:
            log(f"[equity] {site}: live reads failed: {type(err).__name__}: {str(err)[:120]}")
            continue
        for rec in got["results"]:
            n += 1
            _store_probe(db, site, rec)
        meta = store.get_meta(db, site)
        if got["stopped"]:
            k = int(meta.get("equity_backoff_n") or 0) + 1
            hours = max((got["hold"] or 0) / 3600, min(BACKOFF_MAX_H, BACKOFF_BASE_H * 2 ** (k - 1)))
            store.set_meta(db, site, equity_backoff_until=_iso_in(hours), equity_backoff_n=k)
            log(f"[equity] {site}: the site asked to wait or kept failing; live reads resume in {hours:.0f} h")
        elif meta.get("equity_backoff_n"):
            store.set_meta(db, site, equity_backoff_n=0)
    db.commit()
    return n


def _store_probe(db, site, rec):
    url = rec["url"]
    db.execute("INSERT OR REPLACE INTO equity_probe(url, site, status, location, noindex, at, final_url, hops, noindex_src, "
               "canonical, canonical_state, error) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
               (url, site, rec.get("status") or 0, rec.get("final_url"), int(rec.get("noindex") or 0),
                rec.get("checked_at") or now_iso(), rec.get("final_url"), rec.get("hops") or 0, rec.get("noindex_src"),
                rec.get("canonical"), rec.get("canonical_state"), rec.get("error")))
    if definitive(rec):
        db.execute("UPDATE equity_queue SET attempts=0, last_status=?, last_error=NULL, next_at=?, at=? WHERE url=?",
                   (rec.get("status"), _iso_in(24 * config.EQUITY_EVIDENCE_DAYS), now_iso(), url))
    else:
        q = db.execute("SELECT attempts FROM equity_queue WHERE url=?", (url,)).fetchone()
        k = (q["attempts"] if q else 0) + 1
        db.execute("UPDATE equity_queue SET attempts=?, last_status=?, last_error=?, next_at=?, at=? WHERE url=?",
                   (k, rec.get("status"), (rec.get("error") or "")[:200], _iso_in(min(BACKOFF_MAX_H, 2 ** (k - 1))),
                    now_iso(), url))


def probe(db, site, session=None, limit=None, fetch=None):
    """One site's live reads (compatibility); see probe_all."""
    return probe_all(db, [site], fetch=fetch, limit=limit)


def _yoast_verdict(base, url, session):
    r = session.get(f"{base}/wp-json/yoast/v1/get_head?url={quote(url, safe='')}", timeout=(8, 25),
                    headers={"User-Agent": config.UA, "Accept": "application/json"})
    if r.status_code != 200 or "json" not in (r.headers.get("Content-Type") or ""):
        return None, "no_yoast_api"
    try:
        robots = ((r.json() or {}).get("json") or {}).get("robots") or {}
    except ValueError:
        return None, "no_yoast_api"
    idx = str(robots.get("index") or "").lower()
    if idx == "noindex":
        return json.dumps(robots)[:500], "yoast"
    if idx == "index":
        return json.dumps(robots)[:500], "outside_yoast"
    return json.dumps(robots)[:500], "unknown"


def source(db, site, items, session=None, limit=None):
    """Which layer serves each noindex (Yoast's head API, read-only), at most weekly per page."""
    import requests
    s = session or requests
    limit = config.EQUITY_SOURCE_PER_SITE if limit is None else limit
    base = config.site_base(site)
    n = 0
    for it in items:
        if it["state"] != "noindex" or n >= limit:
            continue
        row = db.execute("SELECT at FROM noindex_src WHERE url=?", (it["url"],)).fetchone()
        if row and (days_since(row["at"]) or 0) < 7:
            continue
        try:
            yoast, verdict = _yoast_verdict(base, it["url"], s)
        except Exception:
            continue
        n += 1
        db.execute("INSERT OR REPLACE INTO noindex_src(url, site, yoast, verdict, at) VALUES(?,?,?,?,?)",
                   (it["url"], site, yoast, verdict, now_iso()))
        it["source"] = verdict
        if verdict == "no_yoast_api":
            break                                       # the site has no Yoast head API: no use asking for the rest
    db.commit()
    return n


def run(db, sites, session=None, fetch=None):
    """Live reads, then the check and the noindex sources, for every site with equity data. -> {site: [items]}"""
    have = [s for s in sites if db.execute("SELECT 1 FROM page_equity WHERE site=? LIMIT 1", (s,)).fetchone()]
    try:
        probe_all(db, have, fetch=fetch)
    except Exception as e:
        log(f"[equity] live reads failed: {type(e).__name__}: {str(e)[:160]}")
    out = {}
    for site in have:
        try:
            items = check(db, site)
            if items:
                source(db, site, items, session)
            out[site] = items
        except Exception as e:
            log(f"[equity] {site}: check failed: {type(e).__name__}: {str(e)[:160]}")
    return out


# ---------------------------------------------------------------- alerts and report

MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _month(day):
    try:
        d = dt.date.fromisoformat(str(day)[:10])
    except ValueError:
        return None
    return f"{MONTHS[d.month - 1]} {d.year}"


def _detail(it):
    d = STATE_WORDS[it["state"]] if it["state"] != "noindex" else it["detail"]
    if it.get("source") in SOURCE_WORDS:
        d += ", " + SOURCE_WORDS[it["source"]]
    ev = f"{it['impr']:,} impressions" + (f", {it['clicks']:,} clicks" if it["clicks"] else "")
    if it.get("pos"):
        ev += f", avg position {it['pos']}"
    since = _month(it.get("since")) if it.get("since") else None
    return f"{d}; {ev} " + (f"since {since}" if since else "in 16 months")


GROUP = alerts.group_message(
    "that earned Google search traffic in the last 16 months are now out of search",
    "Bring back the ones whose search intent no other live page serves: remove the noindex where it is served, restore "
    "a removed page or 301 it to the closest match (never the home page). A deliberate removal can be ignored on the "
    "dashboard.", details=True)


def _high(it):
    return (it["clicks"] or 0) >= config.EQUITY_HIGH_CLICKS or (it["impr"] or 0) >= config.EQUITY_HIGH_IMPR


def raise_alerts(db, found):
    n = 0
    for site, items in found.items():
        for it in items:
            n += alerts.add_to_group(db, site, "equity_at_risk", "high" if _high(it) else "warn", it["url"],
                                     _detail(it), GROUP, extra={"state": it["state"]})
    db.commit()
    return n


def page_back(db, url, item, since=None):
    """Clearing check (alerts.RESOLVE): a conclusive answer newer than the alert says the page is in search again, or
    the owner decided about it. A 5xx, a timeout, a firewall or an answer from before the alert never clears it."""
    if _handled(db, url):
        return "handled by the owner"
    site = db.execute("SELECT site FROM page_equity WHERE url=?", (url,)).fetchone()
    if site is None:
        return "no longer among the pages with search history"
    ev = evidence(db, url)
    if ev is None or not definitive(ev):
        return None
    t, t0 = parse_ts(ev["at"]), parse_ts(since) if since else None
    if t0 is not None and (t is None or t <= t0):
        return None
    state, _ = classify(db, site["site"], ev)
    return "back in search" if state is None else None


def write_csv(found, path=None):
    path = path or (config.OUT / "equity_at_risk.csv")
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["site", "url", "state", "detail", "noindex_source", "clicks", "impressions", "avg_position",
                    "data_since", "evidence_at"])
        for site, items in sorted(found.items()):
            for it in items:
                w.writerow([site, it["url"], it["state"], it["detail"], it.get("source") or "", it["clicks"], it["impr"],
                            it["pos"] if it["pos"] is not None else "", it.get("since") or "", it.get("evidence_at") or ""])
    return path
