# -*- coding: utf-8 -*-
"""Bing Webmaster API: page traffic (to protect pages that earn Bing clicks), URL submission and crawl status.

Bing sends most of this portfolio's search clicks, so it gets first-class treatment: every
indexable URL is pushed once, then again only when it changes or Bing still has not crawled it.
"""
import datetime as dt
import hashlib
import re
import time

from . import config, store, util
from .util import days_since, err_text, fetched, log, norm, now_iso, parse_ts, retrying, retrying_write

BASE = "https://ssl.bing.com/webmaster/api.svc/json/"
# GetUrlInfo is never tried again: its limit is per account, and a ThrottleUser answer must end the check at once.
NO_RETRY = {"GetUrlInfo"}
B90_DAYS = 90               # page_trend.b_90: a page's Bing clicks over this many days ending at the series end


class BingClient:
    def __init__(self, key, http=None):
        self.key, self._http = key, http

    @property
    def http(self):
        """The given session (tests), else this thread's pooled util.http() session: the client is shared by up to 4
        worker threads (util.fetched), and plain requests.get opened a new TCP+TLS connection to Bing on every call."""
        return self._http or util.http()

    def _get(self, method, **params):
        """A read. A dropped connection, a timeout or a 5xx is tried again (util.retrying); a 4xx never is."""
        params["apikey"] = self.key

        def call():
            return self.http.get(BASE + method, params=params, headers={"User-Agent": config.UA}, timeout=90)

        r = call() if method in NO_RETRY else retrying(call, what=f"[bing] {method}")
        if r.status_code != 200:
            raise RuntimeError(f"{method} HTTP {r.status_code}: {r.text[:160]}")
        return r.json().get("d")

    def _send(self, method, body, timeout=90):
        """A write: tried again only when the request never reached Bing, so nothing is sent twice."""
        return retrying_write(lambda: self.http.post(BASE + method, params={"apikey": self.key}, json=body,
                                                     headers={"User-Agent": config.UA}, timeout=timeout),
                              what=f"[bing] {method}")

    def user_sites(self):
        return self._get("GetUserSites") or []

    def quota(self, site_url):
        d = self._get("GetUrlSubmissionQuota", siteUrl=site_url) or {}
        def num(v):
            try:
                return None if v is None else int(v)
            except (TypeError, ValueError):
                return None
        return num(d.get("DailyQuota")), num(d.get("MonthlyQuota"))

    def submit(self, site_url, urls):
        r = self._send("SubmitUrlBatch", {"siteUrl": site_url, "urlList": urls}, timeout=120)
        return r.status_code, r.text[:200]

    def _post(self, method, body):
        r = self._send(method, body)
        if r.status_code != 200:
            raise RuntimeError(f"{method} HTTP {r.status_code}: {r.text[:160]}")
        return r.json().get("d")

    def add_site(self, site_url):
        """AddSite: adds the site to this key's Bing account (no error when it is already there)."""
        return self._post("AddSite", {"siteUrl": site_url})

    def verify_site(self, site_url):
        """VerifySite: True once Bing finds the account's verification (here: its DNS CNAME)."""
        return bool(self._post("VerifySite", {"siteUrl": site_url}))

    def feeds(self, site_url):
        """Sitemaps and feeds registered for the site (GetFeeds)."""
        return self._get("GetFeeds", siteUrl=site_url) or []

    def submit_feed(self, site_url, feed_url):
        """Register a sitemap or feed, or ask Bing to re-read one already registered (SubmitFeed)."""
        r = self._send("SubmitFeed", {"siteUrl": site_url, "feedUrl": feed_url}, timeout=60)
        return r.status_code, r.text[:200]

    def page_stats(self, site_url):
        return self._get("GetPageStats", siteUrl=site_url) or []

    def url_info(self, site_url, url):
        return self._get("GetUrlInfo", siteUrl=site_url, url=url) or {}

    def page_query_stats(self, site_url, page):
        """The searches one page was shown for: daily rows of Query, Clicks, Impressions and average position."""
        return self._get("GetPageQueryStats", siteUrl=site_url, page=page) or []

    def rank_traffic(self, site_url):
        """Daily clicks and impressions for the whole site (about 16 months)."""
        return self._get("GetRankAndTrafficStats", siteUrl=site_url) or []

    def link_counts(self, site_url, page=0):
        """Pages of the site that other sites link to, with the number of links (GetLinkCounts; paged)."""
        return self._get("GetLinkCounts", siteUrl=site_url, page=page) or {}

    def crawl_stats(self, site_url):
        """Bing's daily crawl report: pages in its index, pages crawled, errors, robots blocks, 4xx/5xx."""
        return self._get("GetCrawlStats", siteUrl=site_url) or []


def working_client(keys):
    """First key Bing accepts (GetUserSites), as a client; None if none works.
    The key that worked last time is tried first (remembered by hash only, in out/)."""
    hint_file = config.OUT / "bing_key_hint.txt"
    try:
        hint = hint_file.read_text(encoding="utf-8").strip()
    except OSError:
        hint = ""
    digest = lambda k: hashlib.sha256(k.encode()).hexdigest()  # noqa: E731
    for key in sorted(keys, key=lambda k: digest(k) != hint):
        client = BingClient(key)
        try:
            client.user_sites()
            if digest(key) != hint:
                hint_file.parent.mkdir(parents=True, exist_ok=True)
                hint_file.write_text(digest(key), encoding="utf-8")
            return client
        except Exception as e:
            log(f"[bing] a key candidate was rejected: {str(e)[:80]}")
    return None


def bing_date(s):
    m = re.search(r"/Date\((-?\d+)", str(s or ""))
    if not m or int(m.group(1)) < 946_684_800_000:              # before 2000: Bing's year-1 "never" value
        return None
    return (dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc) + dt.timedelta(milliseconds=int(m.group(1)))).date().isoformat()


def stored_sites(db, sites):
    """{site: Bing site URL} from earlier runs, for when GetUserSites cannot be read; each one is remembered as known."""
    out = {}
    for site in sites:
        meta = store.get_meta(db, site)
        if meta.get("bing_site"):
            out[site] = meta["bing_site"]
            if not meta.get("bing_known"):
                store.set_meta(db, site, bing_known=meta["bing_site"])
    return out


def resolve_sites(db, client, sites):
    """{site: Bing site URL} in the key's account. When GetUserSites fails (after util.retrying), the sites stored by
    earlier runs are used and meta __engine__.bing_lookup says so, so onboarding leaves Bing alone."""
    try:
        entries = client.user_sites()
    except Exception as e:
        log(f"[bing] GetUserSites failed ({err_text(e)}); using the Bing sites stored by earlier runs")
        store.set_meta(db, "__engine__", bing_lookup={"ok": False, "at": now_iso()})
        return stored_sites(db, sites)
    store.set_meta(db, "__engine__", bing_lookup={"ok": True, "at": now_iso(), "entries": len(entries)})
    out = {}
    for site in sites:
        dom = site.split("://")[-1].rstrip("/")
        match = [e for e in entries if re.search(r"(^|//|\.)" + re.escape(dom) + r"(/|$)", e.get("Url", ""))]
        if match:
            out[site] = match[0]["Url"]
            store.set_meta(db, site, bing_site=match[0]["Url"], bing_verified=match[0].get("IsVerified"),
                           bing_known=match[0]["Url"], bing_lost_at=None)
        else:
            _not_in_account(db, site)
    return out


def _not_in_account(db, site):
    meta = store.get_meta(db, site)
    known = meta.get("bing_known") or meta.get("bing_site")
    if not known:
        store.set_meta(db, site, bing_site=None)
        log(f"[bing] {site}: not in the Bing Webmaster account")
        return
    store.set_meta(db, site, bing_site=None, bing_known=known, bing_lost_at=meta.get("bing_lost_at") or now_iso())
    log(f"[bing] {site}: no longer in the Bing Webmaster account ({known} was); onboarding leaves it alone "
        "(a site that was there is never set up again automatically)")


def sync_feeds(db, client, bsites, dry_run=False, only=None):
    """Register every sitemap root and the RSS feed with Bing and resubmit one when URLs were added or updated since its
    last submission (the same rules as Search Console, engine/sitemaps.py). only={site: set(feeds)} on a fresh tick."""
    from . import sitemaps
    from .util import bare_host, host_of
    for site, burl in bsites.items():
        if only is not None and site not in only:
            continue
        try:
            feeds = client.feeds(burl)
        except Exception as e:
            log(f"[bing] {site}: GetFeeds failed: {str(e)[:120]}")
            continue
        status = [{"path": f.get("Url"), "lastCrawled": bing_date(f.get("LastCrawled")), "status": f.get("Status"),
                   "urls": f.get("UrlCount")} for f in feeds if isinstance(f, dict) and f.get("Url")]
        store.set_meta(db, site, bing_sitemaps=status)
        registered = {s["path"] for s in status} | {s["path"].lower() for s in status}
        site_host = bare_host(host_of(burl))

        def submit_fn(feed, burl=burl):
            code, text = client.submit_feed(burl, feed)
            if code != 200:
                log(f"[bing] {site}: SubmitFeed HTTP {code} {text[:120]}")
            return code

        sitemaps.submit_all(db, "bing", site, registered, submit_fn, dry_run=dry_run,
                            only=None if only is None else only[site],
                            accepts=lambda feed, h=site_host: bare_host(host_of(feed)) == h)


def pull_performance(db, client, bsites):
    for (site, burl), rows, err in fetched(bsites.items(), lambda it: client.page_stats(it[1]), config.BING_WORKERS):
        if err:
            log(f"[bing] {site}: GetPageStats failed: {err}")
            continue
        agg, daily = {}, {}
        from . import traffic
        alias, seen = traffic.aliaser(db, site)
        for r in rows:
            k = alias(norm(r.get("Query") or ""))
            if k:
                c, i = agg.get(k, (0, 0))
                agg[k] = (c + int(r.get("Clicks") or 0), i + int(r.get("Impressions") or 0))
                day = bing_date(r.get("Date"))
                if day:
                    d = daily.setdefault(k, {})
                    cc, ii = d.get(day, (0, 0))
                    d[day] = (cc + int(r.get("Clicks") or 0), ii + int(r.get("Impressions") or 0))
        traffic.save_variants(db, site, seen)
        store_page_trend(db, site, daily)
        now = now_iso()
        db.execute("UPDATE perf SET bing_clicks=0, bing_impr=0 WHERE site=?", (site,))
        for url, (c, i) in agg.items():
            db.execute("""INSERT INTO perf(url, site, bing_clicks, bing_impr, bing_at) VALUES(?,?,?,?,?)
                          ON CONFLICT(url) DO UPDATE SET bing_clicks=excluded.bing_clicks, bing_impr=excluded.bing_impr,
                          bing_at=excluded.bing_at""", (url, site, c, i, now))
        db.commit()
        log(f"[bing] {site}: {len(agg)} pages with Bing impressions, {sum(1 for c, _ in agg.values() if c)} with clicks")


INBOUND_REFRESH_DAYS = 7
INBOUND_MAX_PAGES = 25


def pull_inbound_links(db, client, bsites, force=False):
    """Bing's inbound-link report per site, at most weekly. Replaces the site's rows only after a complete read."""
    for site, burl in bsites.items():
        last = db.execute("SELECT MAX(at) FROM inbound_links WHERE site=?", (site,)).fetchone()[0]
        if last and not force and (days_since(last) or 0) < INBOUND_REFRESH_DAYS:
            continue
        got, page, total = {}, 0, 1
        try:
            while page < min(total, INBOUND_MAX_PAGES):
                d = client.link_counts(burl, page)
                for it in d.get("Links") or []:
                    u = norm(it.get("Url") or "")
                    if u:
                        got[u] = got.get(u, 0) + int(it.get("Count") or 0)
                total = int(d.get("TotalPages") or 1)
                page += 1
        except Exception as e:
            log(f"[bing] {site}: GetLinkCounts failed: {str(e)[:120]}")
            continue
        now = now_iso()
        complete = total <= INBOUND_MAX_PAGES       # a report cut at INBOUND_MAX_PAGES says nothing about unlisted pages
        from . import store
        store.set_meta(db, site, inbound_complete=complete, inbound_at=now, inbound_pages=total)
        if not complete:
            log(f"[bing] {site}: inbound-link report has {total} pages, read {INBOUND_MAX_PAGES}: pages it does not list "
                "count as unknown, not as unlinked")
        db.execute("DELETE FROM inbound_links WHERE site=?", (site,))
        rows = [(u, site, n, now) for u, n in got.items()] or [(config.site_base(site) + "/#none", site, 0, now)]
        db.executemany("INSERT OR REPLACE INTO inbound_links(url, site, links, at) VALUES(?,?,?,?)", rows)
        db.executemany("INSERT OR REPLACE INTO inbound_links_hist(site, at, url, links) VALUES(?,?,?,?)",
                       [(site, now, u, n) for u, n in got.items()] or [(site, now, "", 0)])
        db.commit()
        log(f"[bing] {site}: inbound links read for {len(got)} pages")


def store_page_trend(db, site, daily):
    """Per-page clicks/impressions in the latest 28 days of Bing's data vs the 28 before. The window ends on the last day
    Bing reported for the SITE (traffic_daily), so every page is measured over the same days. b_90 is the page's clicks
    over the 90 days ending on that day."""
    from . import traffic
    end = traffic.series_end(db, site, "bing") or max((d for v in daily.values() for d in v), default=None)
    if not end:
        return
    (n0, n1), (p0, p1) = traffic.windows(end)
    d90 = (dt.date.fromisoformat(str(end)[:10]) - dt.timedelta(days=B90_DAYS - 1)).isoformat()
    db.execute("UPDATE page_trend SET b_now=0, b_prev=0, bi_now=0, bi_prev=0, b_90=0 WHERE site=?", (site,))
    now = now_iso()
    for url, days in daily.items():
        v = [0, 0, 0, 0]
        b90 = 0
        for day, (c, i) in days.items():
            if n0 <= day <= n1:
                v[0] += c; v[2] += i
            elif p0 <= day <= p1:
                v[1] += c; v[3] += i
            if d90 <= day <= n1:
                b90 += c
        if any(v):
            db.execute("""INSERT INTO page_trend(url, site, b_now, b_prev, bi_now, bi_prev, b_end, at, b_90) VALUES(?,?,?,?,?,?,?,?,?)
                          ON CONFLICT(url) DO UPDATE SET b_now=excluded.b_now, b_prev=excluded.b_prev, bi_now=excluded.bi_now,
                          bi_prev=excluded.bi_prev, b_end=excluded.b_end, at=excluded.at, b_90=excluded.b_90""",
                       (url, site, v[0], v[1], v[2], v[3], end, now, b90))
        elif b90:                                # clicks only before the last 56 days: no new row, but a known page keeps them
            db.execute("UPDATE page_trend SET b_90=? WHERE url=?", (b90, url))


PAUSE_S = 0.4               # between GetUrlInfo calls: Bing throttles the whole account when they come too fast
MAX_TOTAL = 300             # per run, across all sites
SITE_FAIL_LIMIT = 3         # consecutive non-throttle errors before a site's queue is dropped for this run
PAUSED_KEY = "bing_url_info_paused"     # meta __engine__: {"at", "until", "why"} after a ThrottleUser on a first lookup


def next_bing_day(now=None):
    """00:00 UTC after `now`: where the engine takes Bing's daily allowances to start again (submit._bing_sent_today
    counts the URL Submission allowance from the same moment)."""
    now = now or dt.datetime.now(dt.timezone.utc)
    return (now + dt.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)


def url_info_paused(db, now=None):
    """The stored pause ({"at", "until", "why"}) while it lasts, else None."""
    paused = store.get_meta(db, "__engine__").get(PAUSED_KEY) or {}
    until = parse_ts(paused.get("until"))
    return paused if until and until > (now or dt.datetime.now(dt.timezone.utc)) else None


def pause_note(paused):
    """'until 02:00 (00:00 UTC)': when the paused crawl checks resume, in the PC's local time and in UTC."""
    until = parse_ts((paused or {}).get("until"))
    return f"until {until.astimezone():%H:%M} ({until:%H:%M} UTC)" if until else "until Bing's day ends"


def check_url_info(db, client, bsites, max_per_site=200, max_total=MAX_TOTAL):
    """Ask Bing whether it has crawled URLs we submitted at least 2 days ago and that it has never shown in
    results (a page with Bing impressions is plainly indexed, so checking it wastes a call). Oldest checks first.

    Bing's GetUrlInfo limit is per ACCOUNT (ThrottleUser / ThrottleHost), so the sites take turns, one URL each, and
    the first throttle ends the whole check: the rest waits for the next run instead of burning calls that all fail.
    A URL is only marked "checked" after Bing answered for it.

    A ThrottleUser answer to the FIRST lookup of a check means the account's daily allowance is used, not that the
    calls came too fast: since 30 Nov 2026 it is remembered (meta __engine__ bing_url_info_paused) and no crawl check
    is asked, by idle ticks or runs, until the next 00:00 UTC (on 30 Nov every idle tick from 20:51 UTC was refused at
    once; the account's lookups had stopped at about 450-470 a day on 28-30 Nov). A throttle after some lookups
    answered ends only this check, as before."""
    paused = url_info_paused(db)
    if paused:
        log(f"[bing] crawl checks paused {pause_note(paused)}: the account's daily lookups are used up")
        return 0
    queues = {}
    for site, burl in bsites.items():
        found = db.execute("""SELECT u.url, b.checked_at, MIN(s.submitted_at) AS first_sub FROM urls u
                              JOIN submissions s ON s.url=u.url AND s.http_status BETWEEN 200 AND 299
                              LEFT JOIN bing_info b ON b.url=u.url LEFT JOIN perf p ON p.url=u.url
                              WHERE u.site=? AND b.last_crawled IS NULL AND COALESCE(p.bing_impr, 0) = 0
                              GROUP BY u.url""", (site,)).fetchall()
        due = [r for r in found if (days_since(r["first_sub"]) or 0) >= 2
               and (r["checked_at"] is None or (days_since(r["checked_at"]) or 0) >= 3)]
        due.sort(key=lambda r: (r["checked_at"] is not None, r["checked_at"] or ""))
        if due:
            queues[site] = (burl, [r["url"] for r in due[:max_per_site]])
    checked, crawled, fails, total, throttled, daily_used = {}, {}, {}, 0, None, False
    while queues and total < max_total and not throttled:
        for site in list(queues):
            burl, urls = queues[site]
            if not urls:
                del queues[site]
                continue
            url = urls.pop(0)
            try:
                info = client.url_info(burl, url)
            except Exception as e:
                if "throttle" in str(e).lower():
                    throttled = str(e)[-70:]
                    daily_used = total == 0 and "throttleuser" in str(e).lower()
                    break
                fails[site] = fails.get(site, 0) + 1
                log(f"[bing] {site}: GetUrlInfo failed for {url}: {str(e)[:100]}")
                if fails[site] >= SITE_FAIL_LIMIT:
                    log(f"[bing] {site}: GetUrlInfo keeps failing - skipping this site for now")
                    del queues[site]
                continue
            fails[site] = 0
            last = bing_date(info.get("LastCrawledDate"))
            checked[site] = checked.get(site, 0) + 1
            crawled[site] = crawled.get(site, 0) + bool(last)
            db.execute("INSERT OR REPLACE INTO bing_info VALUES(?,?,?,?,?)",
                       (url, now_iso(), bing_date(info.get("DiscoveryDate")), last, info.get("HttpStatus")))
            total += 1
            if total >= max_total:
                break
            if PAUSE_S:
                time.sleep(PAUSE_S)
    db.commit()
    for site, n in checked.items():
        left = len(queues.get(site, (None, []))[1])
        log(f"[bing] {site}: checked {n} URLs with GetUrlInfo, {crawled[site]} crawled by Bing" + (f", {left} left for the next run" if left else ""))
    if throttled:
        log(f"[bing] GetUrlInfo throttled after {total} checks ({throttled.strip()}): the rest waits for the next run")
        if daily_used:
            now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
            paused = {"at": now.isoformat(), "until": next_bing_day(now).isoformat(), "why": "ThrottleUser"}
            store.set_meta(db, "__engine__", **{PAUSED_KEY: paused})
            db.commit()
            log(f"[bing] ThrottleUser on the first lookup: the account's daily lookups look used up, so crawl checks are "
                f"paused {pause_note(paused)}")
    return total
