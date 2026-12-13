# -*- coding: utf-8 -*-
"""Google: Search Console only. Pages with impressions, URL Inspection (quota-aware), sitemaps.

There is no API that makes Google index an article. The Indexing API is limited to JobPosting and
livestream (BroadcastEvent) pages, and Google says abuse can revoke access
(developers.google.com/search/apis/indexing-api/v3/quickstart, updated 16 Oct 2026), so this
module never calls it. What it does instead:
  * learn which URLs are already indexed for free (any Search impression in the last 14 days),
  * spend the 2,000/day URL Inspection quota per property only on URLs whose state is unknown or stale,
  * submit a sitemap only when it is unregistered or has gained URLs since the last submission.
"""
import datetime as dt
import random
import threading
import time
from collections import Counter, defaultdict, deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from urllib.parse import quote

from . import alerts, config, portfolio_coord, runner, store
from .util import (connect_phase, days_since, err_text, fetched, is_transient, log, norm, now_iso, pacific_day, parse_ts,
                   retrying, retrying_write)

API = "https://www.googleapis.com/webmasters/v3"
INSPECT_API = "https://searchconsole.googleapis.com/v1/urlInspection/index:inspect"


class QuotaExceeded(Exception):
    pass


class GSCClient:
    def __init__(self, sa):
        self.sa = sa
        self._tls = threading.local()
        self._creds, self._creds_lock = None, threading.Lock()

    def _credentials(self):
        """One set of credentials for every thread. Each worker thread used to build its own and fetch its own access
        token (dozens of token requests at the start of an inspection); now one token is fetched and shared, and it is
        renewed by one thread at a time."""
        with self._creds_lock:
            if self._creds is None:
                from google.oauth2 import service_account
                creds = service_account.Credentials.from_service_account_info(
                    self.sa, scopes=["https://www.googleapis.com/auth/webmasters"])
                refresh, lock, last = creds.refresh, threading.Lock(), [0.0]

                def refresh_once(request):
                    with lock:
                        if creds.valid and time.time() - last[0] < 30:
                            return                     # another thread renewed it while this one waited
                        refresh(request)
                        last[0] = time.time()

                creds.refresh = refresh_once
                self._creds = creds
            return self._creds

    def _s(self):
        s = getattr(self._tls, "s", None)
        if s is None:
            from google.auth.transport.requests import AuthorizedSession
            s = self._tls.s = AuthorizedSession(self._credentials())
        return s

    def _read(self, method, url, what, **kw):
        """A read call, tried again on a dropped connection, a timeout or a 5xx (util.retrying). Network failures are
        recognised anywhere in the exception's chain (is_transient): the first call of a new client fetches its access
        token, and google-auth wraps a requests error from that fetch in its own TransportError (net-7)."""
        return retrying(lambda: self._s().request(method, url, **kw), retry_on=is_transient, what=f"[google] {what}")

    def list_sites(self):
        r = self._read("GET", API + "/sites", "sites.list", timeout=60)
        r.raise_for_status()
        return r.json().get("siteEntry", [])

    def search_pages(self, prop, start, end, final=False):
        """Clicks, impressions and position per page. final=True reads finalized data only (what measurement needs:
        'all' also returns the last days' fresh, still-changing numbers)."""
        url = f"{API}/sites/{quote(prop, safe='')}/searchAnalytics/query"
        rows, start_row = [], 0
        while True:
            body = {"startDate": str(start), "endDate": str(end), "dimensions": ["page"],
                    "dataState": "final" if final else "all",
                    "rowLimit": 25000, "startRow": start_row}
            r = self._read("POST", url, "searchAnalytics", json=body, timeout=180)
            if r.status_code != 200:
                raise RuntimeError(f"searchAnalytics HTTP {r.status_code}: {r.text[:160]}")
            got = r.json().get("rows", [])
            rows.extend(got)
            if len(got) < 25000:
                return rows
            start_row += len(got)

    def search_queries(self, prop, start, end):
        """Clicks, impressions and average position per (query, page), final data only."""
        url = f"{API}/sites/{quote(prop, safe='')}/searchAnalytics/query"
        rows, start_row = [], 0
        while True:
            body = {"startDate": str(start), "endDate": str(end), "dimensions": ["query", "page"], "dataState": "final",
                    "rowLimit": 25000, "startRow": start_row}
            r = self._read("POST", url, "searchAnalytics(query)", json=body, timeout=180)
            if r.status_code != 200:
                raise RuntimeError(f"searchAnalytics(query) HTTP {r.status_code}: {r.text[:160]}")
            got = r.json().get("rows", [])
            rows.extend(got)
            if len(got) < 25000:
                return rows
            start_row += len(got)

    def search_page_queries(self, prop, page, start, end):
        """{query: (clicks, impressions, position)} for one page in a date range (all data, final and fresh)."""
        r = self._read("POST", f"{API}/sites/{quote(prop, safe='')}/searchAnalytics/query", "searchAnalytics(page queries)",
                       json={"startDate": str(start), "endDate": str(end), "dimensions": ["query"], "rowLimit": 5000,
                             "dimensionFilterGroups": [{"filters": [{"dimension": "page", "operator": "equals",
                                                                     "expression": page}]}]}, timeout=180)
        if r.status_code != 200:
            raise RuntimeError(f"searchAnalytics(page queries) HTTP {r.status_code}: {r.text[:160]}")
        return {row["keys"][0].lower(): (int(row.get("clicks", 0)), int(row.get("impressions", 0)), float(row.get("position") or 0))
                for row in r.json().get("rows", [])}

    def search_dates(self, prop, start, end):
        """Daily clicks and impressions for the whole property, final data only."""
        r = self._read("POST", f"{API}/sites/{quote(prop, safe='')}/searchAnalytics/query", "searchAnalytics(date)",
                       json={"startDate": str(start), "endDate": str(end), "dimensions": ["date"], "dataState": "final",
                             "rowLimit": 25000}, timeout=180)
        if r.status_code != 200:
            raise RuntimeError(f"searchAnalytics(date) HTTP {r.status_code}: {r.text[:160]}")
        return r.json().get("rows", [])

    def inspect(self, prop, url):
        r = self._s().post(INSPECT_API, json={"inspectionUrl": url, "siteUrl": prop, "languageCode": "en-US"}, timeout=90)
        if r.status_code == 429 or (r.status_code == 403 and "quota" in r.text.lower()):
            raise QuotaExceeded(r.text[:160])
        if r.status_code != 200:
            return {"error": f"HTTP {r.status_code}: {r.text[:160]}", "http": r.status_code}
        result = r.json().get("inspectionResult", {})
        res = result.get("indexStatusResult", {})
        link = result.get("inspectionResultLink")
        return {"link": link if isinstance(link, str) and link.startswith("https://search.google.com/") else None,
                "verdict": res.get("verdict"), "coverage": res.get("coverageState"),
                "indexing_state": res.get("indexingState"), "fetch_state": res.get("pageFetchState"),
                "robots_state": res.get("robotsTxtState"), "last_crawl": res.get("lastCrawlTime"),
                "google_canonical": res.get("googleCanonical"), "user_canonical": res.get("userCanonical")}

    def list_sitemaps(self, prop):
        r = self._read("GET", f"{API}/sites/{quote(prop, safe='')}/sitemaps", "sitemaps.list", timeout=60)
        r.raise_for_status()
        return r.json().get("sitemap", [])

    def submit_sitemap(self, prop, feed):
        r = retrying_write(lambda: self._s().put(f"{API}/sites/{quote(prop, safe='')}/sitemaps/{quote(feed, safe='')}",
                                                 timeout=60), what="[google] sitemaps.submit")
        return r.status_code


def state_of(coverage, verdict=None):
    c = (coverage or "").lower()
    if not c and not verdict:
        return None
    if "unknown to google" in c:
        return "unknown"
    if "discovered" in c:
        return "discovered"
    if "crawled" in c and "not indexed" in c:
        return "crawled"
    if verdict == "PASS" or ("indexed" in c and "not indexed" not in c):
        return "indexed"
    return "other"


def stored_properties(db, sites):
    """{site: property} from earlier runs, for when Search Console's site list cannot be read. A site that had a property
    is remembered as known (gsc_known), so a failed lookup can never make it look new to onboarding."""
    out = {}
    for site in sites:
        meta = store.get_meta(db, site)
        if meta.get("gsc_property"):
            out[site] = meta["gsc_property"]
            if not meta.get("gsc_known"):
                store.set_meta(db, site, gsc_known=meta["gsc_property"])
    return out


def resolve_properties(db, client, sites):
    """{site: Search Console property} the service account can use. When sites.list fails (after util.retrying), the
    properties stored by earlier runs are used and meta __engine__.google_lookup says so: onboarding then leaves Google
    alone, because 'the lookup failed' is not 'this site has no access'."""
    try:
        entries = client.list_sites()
    except Exception as e:
        log(f"[google] sites.list failed ({err_text(e)}); using the properties stored by earlier runs")
        store.set_meta(db, "__engine__", google_lookup={"ok": False, "at": now_iso()})
        return stored_properties(db, sites)
    # entries: how many properties the account listed, which onboarding reads to tell an empty listing (a failed
    # lookup in disguise) from a listing that simply lacks the sites asked about.
    store.set_meta(db, "__engine__", google_lookup={"ok": True, "at": now_iso(), "entries": len(entries)})
    perms = {e.get("siteUrl"): e.get("permissionLevel") for e in entries}
    out = {}
    for site in sites:
        dom = site.split("://")[-1].rstrip("/")
        for cand in (f"sc-domain:{dom}", f"https://{dom}/", f"https://www.{dom}/", f"http://{dom}/", f"http://www.{dom}/"):
            if cand in perms and perms[cand] != "siteUnverifiedUser":
                out[site] = cand
                store.set_meta(db, site, gsc_property=cand, gsc_permission=perms[cand], gsc_known=cand, gsc_lost_at=None)
                break
        else:
            _no_access(db, site)
    return out


def _no_access(db, site):
    meta = store.get_meta(db, site)
    known = meta.get("gsc_known") or meta.get("gsc_property")
    if not known:
        store.set_meta(db, site, gsc_property=None)
        log(f"[google] {site}: the service account has no access to a Search Console property")
        return
    store.set_meta(db, site, gsc_property=None, gsc_known=known, gsc_lost_at=meta.get("gsc_lost_at") or now_iso())
    log(f"[google] {site}: the service account no longer has access to {known} in Search Console; onboarding leaves "
        "it alone (a site that had access is never set up again automatically)")


def read_page_trend(client, prop, end):
    """(rows of the latest 28 days of Google data, rows of the 28 before) per page. Network only."""
    from . import traffic
    (n0, n1), (p0, p1) = traffic.windows(end.isoformat())
    return (client.search_pages(prop, dt.date.fromisoformat(n0), dt.date.fromisoformat(n1)),
            client.search_pages(prop, dt.date.fromisoformat(p0), dt.date.fromisoformat(p1)))


def store_page_trend(db, client, site, prop, end, rows=None):
    """Per-page clicks/impressions in the latest 28 days of Google data vs the 28 before (best effort).
    `rows` is what read_page_trend returned, when the caller has already read it."""
    from . import traffic
    try:
        now_rows, prev_rows = rows if rows is not None else read_page_trend(client, prop, end)
    except Exception as e:
        log(f"[google] {site}: page trend pull failed: {str(e)[:120]}")
        return
    alias, seen = traffic.aliaser(db, site)
    v = defaultdict(lambda: [0, 0, 0, 0])
    for r in now_rows:
        k = alias(norm(r["keys"][0]))
        v[k][0] += int(r.get("clicks", 0)); v[k][2] += int(r.get("impressions", 0))
    for r in prev_rows:
        k = alias(norm(r["keys"][0]))
        v[k][1] += int(r.get("clicks", 0)); v[k][3] += int(r.get("impressions", 0))
    traffic.save_variants(db, site, seen)
    db.execute("UPDATE page_trend SET g_now=0, g_prev=0, gi_now=0, gi_prev=0 WHERE site=?", (site,))
    now = now_iso()
    for url, (cn, cp, inow, ip) in v.items():
        if url and (cn or cp or inow or ip):
            db.execute("""INSERT INTO page_trend(url, site, g_now, g_prev, gi_now, gi_prev, g_end, at) VALUES(?,?,?,?,?,?,?,?)
                          ON CONFLICT(url) DO UPDATE SET g_now=excluded.g_now, g_prev=excluded.g_prev, gi_now=excluded.gi_now,
                          gi_prev=excluded.gi_prev, g_end=excluded.g_end, at=excluded.at""",
                       (url, site, cn, cp, inow, ip, end.isoformat(), now))


def pull_performance(db, client, props):
    from . import traffic
    end = dt.date.today() - dt.timedelta(days=2)
    trend_end = {}
    for site in props:
        te = traffic.series_end(db, site, "google")
        trend_end[site] = dt.date.fromisoformat(te) if te else end

    def read(item):
        site, prop = item
        rows90 = client.search_pages(prop, end - dt.timedelta(days=config.PERF_DAYS - 1), end)
        recent = client.search_pages(prop, end - dt.timedelta(days=config.EVIDENCE_DAYS - 1), end)
        try:                                           # the trend is best effort: its failure keeps the two reports above
            trend = read_page_trend(client, prop, trend_end[site])
        except Exception as e:
            trend = e
        return rows90, recent, trend

    for (site, prop), got, err in fetched(props.items(), read):
        if err:
            log(f"[google] {site}: performance pull failed: {err}")
            continue
        rows90, recent, trend = got
        if isinstance(trend, Exception):
            log(f"[google] {site}: page trend pull failed: {str(trend)[:120]}")
        else:
            store_page_trend(db, client, site, prop, trend_end[site], rows=trend)
        agg = defaultdict(lambda: [0, 0, 0])
        alias, _seen = traffic.aliaser(db, site)
        for r in rows90:
            k = alias(norm(r["keys"][0]))
            agg[k][0] += int(r.get("clicks", 0))
            agg[k][1] += int(r.get("impressions", 0))
        for r in recent:
            agg[alias(norm(r["keys"][0]))][2] += int(r.get("impressions", 0))
        now = now_iso()
        db.execute("UPDATE perf SET gsc_clicks=0, gsc_impr=0, gsc_recent_impr=0 WHERE site=?", (site,))
        for url, (c, i, ri) in agg.items():
            if not url:
                continue
            db.execute("""INSERT INTO perf(url, site, gsc_clicks, gsc_impr, gsc_recent_impr, gsc_at) VALUES(?,?,?,?,?,?)
                          ON CONFLICT(url) DO UPDATE SET gsc_clicks=excluded.gsc_clicks, gsc_impr=excluded.gsc_impr,
                          gsc_recent_impr=excluded.gsc_recent_impr, gsc_at=excluded.gsc_at""", (url, site, c, i, ri, now))
        db.commit()
        log(f"[google] {site}: {len(agg)} pages with impressions in {config.PERF_DAYS}d, "
            f"{sum(1 for v in agg.values() if v[2])} in the last {config.EVIDENCE_DAYS}d (counted as indexed, not inspected)")


TRANSIENT_PREFIXES = ("SSLError", "ConnectionError", "ConnectTimeout", "ReadTimeout", "Timeout", "ChunkedEncodingError",
                      "RemoteDisconnected", "ProtocolError", "TransportError", "HTTP 429", "HTTP 5")


def error_is_transient(text):
    """True for a stored gsc.error that came from the network or Google's server, not from the URL itself."""
    return str(text or "").startswith(TRANSIENT_PREFIXES)


TRANSIENT_BACKOFF = 4           # each failed try in a row waits this many times longer: 30 min, 2 h, 8 h, then a day


def error_due(text, last_attempt_at, failures=None):
    """Whether a URL whose last inspection failed with `text` may be tried again now. A network or server failure is
    tried again after ERROR_RETRY_MINUTES, then after 4 and 16 times that as it keeps failing (`failures`: the tries
    that failed in a row), then once a day, as a URL Google refused is. A URL that always gets HTTP 500 cost 3 quota
    units every 30 minutes before (net-3)."""
    age = days_since(last_attempt_at)
    if not error_is_transient(text):
        wait_days = 1
    else:
        n = max(1, int(failures or 1))
        wait_days = min(1, config.ERROR_RETRY_MINUTES * TRANSIENT_BACKOFF ** (n - 1) / 1440)
    return age is None or age >= wait_days


def inspection_candidates(db, site, include_taxonomy=False):
    """URLs worth an inspection today, best first. A page whose diagnosis found Google's verdict outdated (triage.cause
    VERDICT_OUTDATED: verified Googlebot fetched it after the inspection, or it has impressions Google says it cannot
    have) is inspected again without the freshness wait: a read, never a submission."""
    from .triage import value_score
    rows = db.execute("""
        SELECT u.url, u.kind, u.lastmod, a.status, a.noindex, a.canonical_state, a.hops, a.robots_google,
               g.inspected_at, g.last_attempt_at, g.coverage, g.verdict, g.error AS gerr, g.error_count,
               COALESCE(p.gsc_recent_impr,0) AS recent, COALESCE(p.gsc_clicks,0) AS gsc_clicks,
               COALESCE(p.gsc_impr,0) AS gsc_impr, COALESCE(p.bing_clicks,0) AS bing_clicks,
               COALESCE(p.bing_impr,0) AS bing_impr, a.words, o.requested_at,
               (SELECT MAX(applied_at) FROM link_ops l WHERE l.target=u.url AND l.status='applied') AS linked_at,
               t.cause, COALESCE(e.clicks,0) AS eq_clicks, COALESCE(e.impr,0) AS eq_impr, e.start AS eq_start, e.end AS eq_end
        FROM urls u LEFT JOIN audits a ON a.url=u.url LEFT JOIN gsc g ON g.url=u.url LEFT JOIN perf p ON p.url=u.url
        LEFT JOIN owner_state o ON o.url=u.url LEFT JOIN triage t ON t.url=u.url LEFT JOIN page_equity e ON e.url=u.url
        WHERE u.site=? AND (u.in_sitemap=1 OR u.in_wp=1)""", (site,)).fetchall()
    out = []
    for r in rows:
        if r["kind"] == "taxonomy" and not include_taxonomy:
            continue
        # The diagnosis found Google's verdict older than its other evidence (engine/diagnose.py): read it again.
        outdated = r["cause"] == "VERDICT_OUTDATED"
        if r["recent"] > 0 and not outdated:
            continue                                   # Search impressions prove it is indexed
        if r["status"] is not None and (r["status"] != 200 or r["noindex"] or r["hops"] or not r["robots_google"]
                                        or r["canonical_state"] == "other"):
            continue                                   # a technical blocker: fix first, inspecting tells us nothing new
        st = state_of(r["coverage"], r["verdict"])
        # A failed call is tried again later, never over the last valid verdict: after 30 minutes when the network or
        # Google's server failed, after a day when Google refused the URL itself.
        if r["gerr"] and not error_due(r["gerr"], r["last_attempt_at"], r["error_count"]):
            continue
        age = days_since(r["inspected_at"])
        if st is not None and age is not None and age < config.REINSPECT_DAYS.get(st, 10):
            seen = parse_ts(r["inspected_at"])
            changed = parse_ts(r["lastmod"]) and parse_ts(r["lastmod"]) > seen
            # Measure an action's effect a few days after it: a manual request, or new internal links.
            acted = any(parse_ts(t) and parse_ts(t) > seen and (days_since(t) or 0) >= d
                        for t, d in ((r["requested_at"], 2), (r["linked_at"], 3)))
            acted = acted or (outdated and age >= 1)  # at most once a day while the contradiction stands
            if not (changed or acted):
                continue                               # fresh enough, and nothing happened since
        never = st is None
        out.append((0 if never else 1, -value_score(r), r["url"]))
    out.sort()
    from .recovery_queue import due_urls, interleave
    return interleave([u for _, _, u in out], due_urls(db, site))      # recovery checks get every third slot


def inspect_due(db, client, props, max_per_site=None, include_taxonomy=False, only_urls=None, max_workers=None):
    """Inspect what is due per property (or exactly `only_urls`, e.g. pages published minutes ago), within quota.
    max_workers caps the calls in flight across all properties. Returns what happened (see _Inspection.finish)."""
    blocked = runner.writes_blocked()
    if blocked:                  # a standby runner: decide before reading candidates and sibling claims for nothing
        log(f"[google] no inspections: {blocked}")
        return {"at": now_iso(), "attempted": 0, "answered": 0, "transient_errors": 0, "retried_ok": 0, "left": 0}
    day = pacific_day()
    queues, budget = {}, {}
    portfolio_coord.load_seen(db)                 # which siblings are expected to publish for which domains
    if only_urls is None:
        try:
            portfolio_coord.prefetch(props)       # every site's sibling claims in parallel, not 3 reads per site in turn
        except Exception as e:
            log(f"[coord] sibling claims not prefetched ({type(e).__name__}); read per site instead")
    for site, prop in props.items():
        used, exhausted = store.quota_used(db, day, prop)
        left = 0 if exhausted else config.INSPECT_DAILY_LIMIT - config.INSPECT_SAFETY_MARGIN - used
        if max_per_site is not None:
            left = min(left, max_per_site)
        if only_urls is not None:
            mine = {r["url"] for r in db.execute("SELECT url FROM urls WHERE site=?", (site,))}
            cands = [u for u in only_urls if u in mine]
            if not cands:
                continue
        else:
            cands = inspection_candidates(db, site, include_taxonomy)
        if only_urls is None:
            # Sibling engines on the same property (portfolio-coord/1): skip what they inspected within 7 days while
            # this engine's own reading is under 14 days old, and leave room for what they spent today.
            cands, sib_used = portfolio_coord.filter_inspections(db, site, cands)
        else:
            # Pages published minutes ago: never skipped for a sibling, but the siblings' spend still counts.
            sib_used = portfolio_coord.sibling_spend(site)
        left -= sib_used
        budget[site] = max(0, left)
        queues[site] = cands[:budget[site]]
        log(f"[google] {site}: {len(cands)} URLs need an inspection; quota left today {left}; inspecting {len(queues[site])}")
    # The quota is shared by every runner of this engine (the PC and a hosted runner keep separate databases): reserve
    # it in the dashboard's ledger first and settle what was used. Without the ledger the local count stands alone.
    grants = {}
    for site in list(queues):
        want = len(queues[site])
        if not want:
            continue
        g = runner.reserve("inspect", props[site], day, want, config.INSPECT_DAILY_LIMIT - config.INSPECT_SAFETY_MARGIN)
        if g is not None:
            if g.get("id") is None:          # the ledger is required and was not reached: nothing spent (fail closed)
                log(f"[google] {site}: no inspections now: {g.get('why')}")
                queues[site], budget[site] = [], 0
                continue
            grants[site] = (g, store.quota_used(db, day, props[site])[0])
            if g["granted"] < want:
                log(f"[google] {site}: the shared quota ledger grants {g['granted']} of {want} inspections today")
            queues[site] = queues[site][:g["granted"]]
            budget[site] = min(budget[site], g["granted"])
    total = sum(len(q) for q in queues.values())
    try:
        if not total:
            return {"at": now_iso(), "attempted": 0, "answered": 0, "transient_errors": 0, "retried_ok": 0, "left": 0}
        workers = max(1, min(total, config.INSPECT_WORKERS_PER_PROPERTY * len(queues), config.INSPECT_WORKERS_MAX,
                             max_workers or total))
        return _Inspection(db, client, {s: props[s] for s in queues}, queues, budget, day, workers).run()
    finally:
        for site, (g, before) in grants.items():
            runner.settle(g["id"], max(0, store.quota_used(db, day, props[site])[0] - before))


TRANSIENT_HTTP = frozenset({500, 502, 503, 504})
MAX_ATTEMPTS = 3                 # per URL in one batch; what still fails is tried again by retry_transient
RAMP_AFTER = 10                  # answers in a row that earn a property one more call in flight
BREAKER_ERRORS, BREAKER_WINDOW_S = 8, 10            # this many network errors within this many seconds ...
BREAKER_PAUSE_S, BREAKER_PAUSE_MAX_S = 20, 120      # ... pause new calls this long, doubling each time up to the max
MIN_GAP_S = 0.11                 # between two calls to one property: under 9 a second, below the 600-a-minute cap
_clock, _sleep, _uniform = time.monotonic, time.sleep, random.uniform     # tests replace these


class Pace:
    """How many calls one property may have in flight: start low, one more per RAMP_AFTER answers in a row, halve on a
    network error (additive increase, multiplicative decrease, as audit.Pace does for the sites)."""

    def __init__(self, start, top):
        self.top = max(1, top)
        self.limit, self.streak = max(1, min(start, self.top)), 0

    def ok(self):
        self.streak += 1
        if self.streak >= RAMP_AFTER:
            self.limit, self.streak = min(self.top, self.limit + 1), 0

    def fail(self):
        self.limit, self.streak = max(1, self.limit // 2), 0


class Breaker:
    """A burst of network errors across all properties pauses new calls: 20 s, then 40, 80 and at most 120."""

    def __init__(self):
        self.hits, self.until, self.pause, self.times = deque(), 0.0, BREAKER_PAUSE_S, 0

    def hit(self, now):
        self.hits.append(now)
        while self.hits and now - self.hits[0] > BREAKER_WINDOW_S:
            self.hits.popleft()
        if len(self.hits) < BREAKER_ERRORS or now < self.until:
            return
        self.until, self.times = now + self.pause, self.times + 1
        if self.times == 1:
            log(f"[google] {len(self.hits)} network errors within {BREAKER_WINDOW_S} s: new inspections pause for "
                f"{self.pause} s (longer if it happens again)")
        self.pause = min(BREAKER_PAUSE_MAX_S, self.pause * 2)
        self.hits.clear()


def _pop_due(q, now):
    for i, entry in enumerate(q):
        if entry[2] <= now:
            del q[i]
            return entry
    return None


class _Inspection:
    """One inspect_due batch. Queue entries are (url, attempt, not_before). A URL that fails on the network goes back
    to its property's queue with a growing delay, up to MAX_ATTEMPTS; its error is stored only when it is given up.
    Worker threads only call Google; this (calling) thread does all the database writes."""

    def __init__(self, db, client, props, queues, budget, day, workers):
        self.db, self.client, self.props, self.budget, self.day, self.workers = db, client, props, budget, day, workers
        self.queues = {s: deque((u, 0, 0.0) for u in urls) for s, urls in queues.items()}
        self.total = sum(len(q) for q in self.queues.values())
        self.pace = {s: Pace(config.INSPECT_WORKERS_START, config.INSPECT_WORKERS_PER_PROPERTY) for s in queues}
        self.active, self.spent, self.inflight, self.stopped = Counter(), Counter(), {}, set()
        self.breaker, self.stats, self.causes, self.left_causes = Breaker(), Counter(), Counter(), Counter()
        self.retried, self.last_err, self.counts = set(), {}, defaultdict(Counter)
        self.done_n, self.t0 = 0, time.time()
        self.gap = {p: [threading.Lock(), 0.0] for p in props.values()}

    def _call(self, prop, url):
        gap = self.gap[prop]
        with gap[0]:
            wait_s = gap[1] - time.time()
            gap[1] = max(time.time(), gap[1]) + MIN_GAP_S
        if wait_s > 0:
            time.sleep(wait_s)
        return self.client.inspect(prop, url)

    def run(self):
        with ThreadPoolExecutor(max_workers=self.workers) as ex:
            while True:
                now = _clock()
                self._submit_due(ex, now)
                wake = self._next_wake(now)
                if self.inflight:
                    timeout = None if wake is None else max(0.01, wake - now)
                    finished, _ = wait(self.inflight, timeout=timeout, return_when=FIRST_COMPLETED)
                    for f in finished:
                        self._handle(f)
                elif wake is not None:
                    _sleep(max(0.0, wake - now))       # nothing in flight: wait for the earliest retry
                else:
                    break
        for site in self.queues:
            self._flush(site)
        return self.finish()

    def _submit_due(self, ex, now):
        if now < self.breaker.until:
            return
        for site, q in self.queues.items():
            if site in self.stopped:
                self._flush(site)
                continue
            while q and len(self.inflight) < self.workers and self.active[site] < self.pace[site].limit:
                if self.spent[site] + self.active[site] >= self.budget[site]:
                    if not self.active[site]:
                        self._flush(site)              # today's quota for this property is spent
                    break
                entry = _pop_due(q, now)
                if entry is None:
                    break
                url, attempt, _ = entry
                self.stats["attempted"] += attempt == 0
                self.inflight[ex.submit(self._call, self.props[site], url)] = (site, url, attempt)
                self.active[site] += 1

    def _next_wake(self, now):
        """When a queued retry becomes due or the pause ends; None when only a finished call can change anything."""
        pending = [nb for s, q in self.queues.items() if s not in self.stopped for _, _, nb in q]
        if not pending:
            return None
        later = [nb for nb in pending if nb > now] + ([self.breaker.until] if self.breaker.until > now else [])
        return min(later) if later else None

    def _handle(self, f):
        site, url, attempt = self.inflight.pop(f)
        self.active[site] -= 1
        prop = self.props[site]
        try:
            res, sent = f.result(), True
            cause = f"HTTP {res['http']}" if res.get("http") in TRANSIENT_HTTP else None
        except QuotaExceeded:
            store.quota_add(self.db, self.day, prop, 0, exhausted=True)
            if site not in self.stopped:
                log(f"[google] {site}: inspection quota exhausted for today")
            self.stopped.add(site)
            self.stats["attempted"] -= attempt == 0
            self.queues[site].appendleft((url, attempt, 0.0))
            return
        except Exception as e:
            res, sent = {"error": err_text(e)}, not connect_phase(e)
            cause = type(e).__name__ if is_transient(e) else None
        if sent:                                       # a call that never reached Google costs no quota
            store.quota_add(self.db, self.day, prop, 1)
            self.spent[site] += 1
        if cause:
            self._network_error(site, url, attempt, cause, res["error"])
            return
        self.pace[site].ok()
        if res.get("http") in (401, 403):
            log(f"[google] {site}: {res['error']} - stopping this property")
            self.stopped.add(site)
        self._store(site, url, res)

    def _network_error(self, site, url, attempt, cause, text):
        now = _clock()
        self.stats["transient_errors"] += 1
        self.causes[cause] += 1
        self.pace[site].fail()
        self.breaker.hit(now)
        self.retried.add(url)
        self.last_err[url] = (cause, text)
        if attempt + 1 < MAX_ATTEMPTS and site not in self.stopped:
            delay = min(60, 2 * 2 ** attempt) * _uniform(0.5, 1.5)
            self.queues[site].append((url, attempt + 1, now + delay))
        else:
            self._give_up(site, url)

    def _give_up(self, site, url):
        cause, text = self.last_err[url]
        self.stats["left"] += 1
        self.left_causes[cause] += 1
        self._store(site, url, {"error": text})

    def _flush(self, site):
        """Drop what is still queued for a property that cannot go on; a URL that already failed keeps its error."""
        q = self.queues[site]
        while q:
            url, attempt, _ = q.popleft()
            if attempt:
                self._give_up(site, url)

    def _store(self, site, url, res):
        db, prop, now = self.db, self.props[site], now_iso()
        prev = db.execute("SELECT coverage, verdict FROM gsc WHERE url=?", (url,)).fetchone()
        if prev and not res.get("error"):
            was, is_ = state_of(prev["coverage"], prev["verdict"]), state_of(res.get("coverage"), res.get("verdict"))
            if was == "indexed" and is_ in ("crawled", "discovered", "unknown"):
                alerts.add(db, site, url, "dropped_from_google", "high",
                           f"Google no longer indexes this page: {res.get('coverage')}.")
            elif was in ("crawled", "discovered", "unknown") and is_ == "indexed":
                alerts.add(db, site, url, "newly_indexed", "good", f"Google indexed this page (was: {prev['coverage']}).")
        if res.get("error"):
            # Preserve the last successful inspection and its crawl/indexation evidence.
            db.execute("""INSERT INTO gsc(url, property, error, last_attempt_at, error_count)
                          VALUES(?,?,?,?,1)
                          ON CONFLICT(url) DO UPDATE SET error=excluded.error,
                            last_attempt_at=excluded.last_attempt_at, error_count=COALESCE(gsc.error_count, 0) + 1""",
                       (url, prop, res["error"], now))
        else:
            db.execute("""INSERT OR REPLACE INTO gsc(url, property, inspected_at, verdict, coverage, indexing_state,
                          fetch_state, robots_state, last_crawl, google_canonical, user_canonical, error, last_attempt_at,
                          result_link)
                          VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                       (url, prop, now, res.get("verdict"), res.get("coverage"), res.get("indexing_state"),
                        res.get("fetch_state"), res.get("robots_state"), res.get("last_crawl"),
                        res.get("google_canonical"), res.get("user_canonical"), None, now, res.get("link")))
            # A failed call is not a verdict: only answers go into the history, so they cannot hide real transitions.
            db.execute("INSERT INTO gsc_history(url, inspected_at, coverage) VALUES(?,?,?)", (url, now, res.get("coverage")))
            self.stats["answered"] += 1
            self.stats["retried_ok"] += url in self.retried
        self.counts[site][res.get("coverage") or "error"] += 1
        self.done_n += 1
        if self.done_n % 100 == 0 or self.done_n == self.total:
            db.commit()
            log(f"  inspected {self.done_n}/{self.total} ({self.done_n / max(1e-6, time.time() - self.t0):.1f}/s)")

    def finish(self):
        """Log what happened, keep it in meta __engine__.last_inspection and warn when many calls failed."""
        db, st = self.db, self.stats
        for site, c in self.counts.items():
            log(f"[google] {site}: " + ", ".join(f"{v}x {k}" for k, v in sorted(c.items(), key=lambda kv: -kv[1])))
        out = {"at": now_iso(), "attempted": st["attempted"], "answered": st["answered"],
               "transient_errors": st["transient_errors"], "retried_ok": st["retried_ok"], "left": st["left"]}
        if out["transient_errors"]:
            kinds = ", ".join(f"{k} {v}" for k, v in self.causes.most_common())
            log(f"[google] {out['transient_errors']} network errors ({kinds}): {out['retried_ok']} answered on retry, "
                f"{out['left']} left for the next tick")
        if out["attempted"]:
            store.set_meta(db, "__engine__", last_inspection=out)
        if out["attempted"] >= 50 and out["left"] >= 0.1 * out["attempted"]:
            top = self.left_causes.most_common(1)[0][0]
            alerts.add(db, "", None, "inspection_errors", "warn",
                       f"{out['left']} of {out['attempted']} Google inspections failed ({top}); they are retried within "
                       f"{config.ERROR_RETRY_MINUTES} minutes.")
        db.commit()
        return out


def _transient_rows(db, sites):
    marks = ",".join("?" * len(sites))
    rows = db.execute(f"""
        SELECT g.url, g.error, g.last_attempt_at, g.error_count, g.inspected_at, u.site, u.kind, u.lastmod, a.words,
               COALESCE(p.gsc_clicks,0) AS gsc_clicks, COALESCE(p.gsc_impr,0) AS gsc_impr,
               COALESCE(p.bing_clicks,0) AS bing_clicks, COALESCE(p.bing_impr,0) AS bing_impr
        FROM gsc g JOIN urls u ON u.url=g.url LEFT JOIN audits a ON a.url=g.url LEFT JOIN perf p ON p.url=g.url
        WHERE g.error IS NOT NULL AND u.site IN ({marks}) AND (u.in_sitemap=1 OR u.in_wp=1)""", list(sites)).fetchall()
    return [r for r in rows if error_is_transient(r["error"])]


def retry_transient(db, client, sites, max_total=40, workers=4):
    """Between daily runs: inspect again the URLs whose last inspection failed on the network or Google's server, at
    least ERROR_RETRY_MINUTES ago, on sites with a stored property. Never-inspected pages first, then by value; at most
    max_total URLs and `workers` calls in flight, within today's quota. Returns {attempted, answered, still_failing}."""
    from .triage import value_score
    props = {s: store.get_meta(db, s).get("gsc_property") for s in sites}
    props = {s: p for s, p in props.items() if p}
    rows = [r for r in _transient_rows(db, list(props))
            if error_due(r["error"], r["last_attempt_at"], r["error_count"])] if props else []
    rows.sort(key=lambda r: (r["inspected_at"] is not None, -value_score(r), r["url"]))
    urls = [r["url"] for r in rows[:max_total]]
    if not urls:
        return {"attempted": 0, "answered": 0, "still_failing": 0}
    log(f"[google] trying {len(urls)} inspections again that failed on the network")
    picked = {r["site"] for r in rows[:max_total]}
    got = inspect_due(db, client, {s: p for s, p in props.items() if s in picked}, only_urls=urls, max_workers=workers)
    return {"attempted": got["attempted"], "answered": got["answered"],
            "still_failing": got["attempted"] - got["answered"]}


def pending_retries(db):
    """How many URLs wait for another inspection after a network or server error."""
    return sum(1 for (e,) in db.execute("SELECT error FROM gsc WHERE error IS NOT NULL") if error_is_transient(e))


def sync_sitemaps(db, client, props, dry_run=False, only=None):
    """Register every sitemap root and the RSS feed in Search Console; resubmit one when URLs were added or updated
    since its last submission (engine/sitemaps.py decides). only={site: set(feeds)} on a fresh tick: just those
    feeds, which already list the new post."""
    from . import sitemaps
    for site, prop in props.items():
        if only is not None and site not in only:
            continue
        try:
            registered = client.list_sitemaps(prop)
        except Exception as e:
            log(f"[google] {site}: sitemaps.list failed: {e}")
            continue
        status = []
        for sm in registered:
            status.append({"path": sm.get("path"), "errors": int(sm.get("errors") or 0), "warnings": int(sm.get("warnings") or 0),
                           "lastDownloaded": sm.get("lastDownloaded"), "isPending": sm.get("isPending")})
        store.set_meta(db, site, gsc_sitemaps=status)
        sitemaps.submit_all(db, "google", site, {s["path"] for s in status},
                            lambda feed, prop=prop: client.submit_sitemap(prop, feed),
                            dry_run=dry_run, only=None if only is None else only[site])
