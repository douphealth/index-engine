# -*- coding: utf-8 -*-
"""Offline end-to-end test: a fake WordPress-like site on localhost plus fake Google, Bing and
IndexNow clients. Exercises every stage and checks each decision. No network beyond 127.0.0.1."""
import base64
import datetime as dt
import json
import os
import random
import shutil
import tempfile
import threading
import time
import zlib
from collections import Counter, defaultdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import numpy as np

from . import (audit, bing, brain, config, dashboard, discover, fresh, google, links, model, pacing, queries, recovery, report, sitemaps, store,
               submit, traffic, triage, util, wp)

KEY = "abcdef1234567890abcdef1234567890"
VOCAB = [f"w{i}x" for i in range(600)]
LASTMOD = "2026-10-20T10:00:00+00:00"
PAGES = {   # path: (title, words, extra)
    "/good-indexed/": ("Ceramic Planter Drainage Guide", 900, {}),
    "/good-crawled/": ("Calathea Ceramic Planter Drainage", 700, {}),
    "/good-discovered/": ("Ceramic Planter Drainage Mistakes", 800, {"heavy": True}),
    "/good-unknown/": ("Monstera Aerial Roots Explained", 750, {}),
    "/noindex/": ("Thank You", 400, {"noindex": True}),
    "/canon-other/": ("Drainage Guide Print Version", 900, {"canonical": "/good-indexed/"}),
    "/private/secret/": ("Private Notes", 500, {}),
    "/thin/": ("Pothos Quick Note", 60, {}),
    "/dup-a/": ("Snake Plant Watering Schedule", 600, {"dup": True}),
    "/dup-b/": ("How Often To Water Snake Plants", 600, {"dup": True}),
    "/orphan/": ("Fiddle Leaf Fig Leaf Drop", 650, {}),
    "/not-in-sitemap/": ("Peace Lily Brown Tips", 700, {}),
    "/about/": ("About Us", 500, {"hub": True}),
    "/brand-new/": ("Watering Brand New Succulents", 500, {}),
}
UNLISTED = ("/about/", "/not-in-sitemap/", "/brand-new/")   # not in the post sitemap
RAW = {}            # path -> stored post content (fake WordPress); rendered instead of generated text
FLIP = set()        # paths that currently serve noindex (regression test)
FRESH = []          # (path, modified_gmt) returned by modified_after queries
WP_USER, WP_PW = "tester", "abcd efgh ijkl mnop qrst uvwx"
POST_IDS = {p: 100 + i for i, p in enumerate(PAGES)}
EDGE = {}           # path -> html an edge cache (Cloudflare) keeps serving on the plain URL
FAIL_PAGE = []      # page numbers of the modified_after feed that answer HTTP 500 (partial-failure test)
HUB_PINGS = []      # WebSub publish notices the fake hub received: the hub.url values


def body_text(path, n, dup=False):
    rnd = random.Random("dup" if dup else path)
    return " ".join(rnd.choice(VOCAB) for _ in range(n))


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="text/html; charset=utf-8", headers=None):
        data = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        base = f"http://{self.headers['Host']}"
        u = urlsplit(self.path)
        p = u.path
        if p == "/robots.txt":
            return self._send(200, f"User-agent: *\nDisallow: /private/\nSitemap: {base}/sitemap_index.xml\n"
                                   f"# IndexNow key file: {base}/{KEY}.txt\n", "text/plain")
        if p == f"/{KEY}.txt":
            return self._send(200, KEY, "text/plain")
        if p == "/sitemap_index.xml":
            items = "".join(f"<sitemap><loc>{base}/{n}</loc></sitemap>" for n in ("post-sitemap.xml", "page-sitemap.xml", "category-sitemap.xml"))
            return self._send(200, f'<?xml version="1.0"?><sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{items}</sitemapindex>', "application/xml")
        if p in ("/post-sitemap.xml", "/page-sitemap.xml", "/category-sitemap.xml"):
            if p == "/post-sitemap.xml":
                paths = [x for x in PAGES if x not in UNLISTED] + ["/redirect-me/", "/gone/"]
            elif p == "/page-sitemap.xml":
                paths = ["/about/"]
            else:
                paths = ["/category/plants/"]
            items = "".join(f"<url><loc>{base}{x}</loc><lastmod>{LASTMOD}</lastmod>"
                            f"<image:image><image:loc>{base}/img{i}.jpg</image:loc></image:image></url>" for i, x in enumerate(paths))
            return self._send(200, '<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" '
                                   f'xmlns:image="http://www.google.com/schemas/sitemap-image/1.1">{items}</urlset>', "application/xml")
        if p == "/feed/":
            items = "".join(f"<item><title>{PAGES[x][0]}</title><link>{base}{x}</link></item>" for x in ("/good-indexed/", "/dup-a/"))
            return self._send(200, '<?xml version="1.0"?><rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom"><channel>'
                                   f'<title>Test Plants</title><atom:link rel="hub" href="{base}/hub"/>{items}</channel></rss>',
                              "application/rss+xml")
        if p == "/wp-json/aeo/v1/ping":                # the AEO helper: link saves keep the modified date
            return self._send(200, json.dumps({"version": 4, "features": ["keep_modified"]}), "application/json")
        if p.startswith("/wp-json/wp/v2/"):
            return self.wp_get(base, p, parse_qs(u.query))
        if p == "/redirect-me/":
            self.send_response(301)
            self.send_header("Location", f"{base}/good-indexed/")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if p == "/category/plants/":
            return self._send(200, self.page(base, p, "Plants", 300, {}))
        if p not in PAGES:
            return self._send(404, "<html><head><title>Not found</title></head><body>404</body></html>")
        if p in EDGE and not u.query:
            return self._send(200, EDGE[p], headers={"cf-cache-status": "HIT", "Age": "600"})
        title, n, extra = PAGES[p]
        return self._send(200, self.page(base, p, title, n, extra), headers={"cf-cache-status": "MISS"})

    # ---- fake WordPress REST API: login, slug lookup, raw content, save, modified_after
    def _authed(self):
        tok = base64.b64encode(f"{WP_USER}:{WP_PW}".encode()).decode()
        return self.headers.get("Authorization") == f"Basic {tok}"

    def wp_get(self, base, p, q):
        js = lambda data, code=200: self._send(code, json.dumps(data), "application/json", {"X-WP-TotalPages": "1"})  # noqa: E731
        if p == "/wp-json/wp/v2/users/me":
            return js({"id": 1}) if self._authed() else js({"code": "rest_not_logged_in"}, 401)
        if p == "/wp-json/wp/v2/pages":
            return js([])
        if p == "/wp-json/wp/v2/posts":
            if "slug" in q:
                path = f"/{q['slug'][0]}/"
                return js([{"id": POST_IDS[path], "link": f"{base}{path}", "status": "publish"}] if path in POST_IDS else [])
            if q.get("_fields") == ["id,link,modified_gmt"] and "context" not in q:   # the weekly listing, no content
                return js([{"id": POST_IDS[x], "link": f"{base}{x}", "modified_gmt": "2026-10-20T10:00:00"}
                           for x in PAGES if x in POST_IDS])
            if q.get("context") == ["edit"]:                 # bulk content for the link finder
                if not self._authed():
                    return js({"code": "rest_forbidden_context"}, 401)
                after = (q.get("modified_after") or [""])[0]
                paths = [x for x, m in FRESH if m > after] if after else list(PAGES)
                inc = {int(i) for i in (q.get("include") or [""])[0].split(",") if i}   # posts asked for by id
                return js([{"id": POST_IDS[x], "link": f"{base}{x}", "modified_gmt": "2026-10-20T10:00:00",
                            "content": {"raw": RAW.get(x) or f"<p>{body_text(x, PAGES[x][1], PAGES[x][2].get('dup'))}</p>"}}
                           for x in paths if x in POST_IDS and (not inc or POST_IDS[x] in inc)])
            if "modified_after" in q:
                if int((q.get("page") or ["1"])[0]) in FAIL_PAGE:
                    return self._send(500, "{}", "application/json")
                start = (int((q.get("page") or ["1"])[0]) - 1) * int((q.get("per_page") or ["100"])[0])
                stop = start + int((q.get("per_page") or ["100"])[0])
                return js([{"link": f"{base}{x}", "modified_gmt": m, "date_gmt": m} for x, m in FRESH[start:stop]])
            return js([{"link": f"{base}{x}", "modified_gmt": "2026-10-20T10:00:00", "date_gmt": "2026-06-01T10:00:00"}
                       for x in ("/good-indexed/", "/not-in-sitemap/")])
        pid = int(p.rsplit("/", 1)[-1]) if p.rsplit("/", 1)[-1].isdigit() else None
        path = next((k for k, v in POST_IDS.items() if v == pid), None)
        if path and self._authed():
            return js({"id": pid, "link": f"{base}{path}", "modified_gmt": "2026-10-20T10:00:00", "content": {"raw": RAW.get(path, "")}})
        return js({"code": "rest_forbidden"}, 401)

    def do_POST(self):
        p = urlsplit(self.path).path
        if p == "/hub":
            form = parse_qs(self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode())
            if form.get("hub.mode") == ["publish"]:
                HUB_PINGS.extend(form.get("hub.url") or [])
                return self._send(204, "")
            return self._send(400, "")
        pid = int(p.rsplit("/", 1)[-1]) if p.rsplit("/", 1)[-1].isdigit() else None
        path = next((k for k, v in POST_IDS.items() if v == pid), None)
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        if not (path and self._authed()):
            return self._send(401, "{}", "application/json")
        RAW[path] = body.get("content", RAW.get(path, ""))
        return self._send(200, json.dumps({"id": pid}), "application/json")

    def page(self, base, path, title, n, extra):
        head = f"<title>{title} | Test Plants</title>"
        head += f'<link rel="canonical" href="{base}{extra.get("canonical", path)}">'
        if extra.get("noindex") or path in FLIP:
            head += '<meta name="robots" content="noindex, follow">'
        nav = f'<nav><a href="{base}/about/">About</a> <a href="{base}/good-unknown/">Monstera</a></nav>'
        links = ""
        if extra.get("hub"):
            links = " ".join(f'<a href="{base}{x}">{t}</a>' for x, (t, _, _) in PAGES.items()
                             if x not in ("/orphan/", "/good-unknown/", "/about/", "/brand-new/"))
        text = body_text(path, n, extra.get("dup"))
        if path == "/good-crawled/":
            text += " In my practice my clients often ask how often to water."
        inner = RAW[path] if path in RAW else f"<p>{text}</p><p>{links}</p>"
        if extra.get("heavy"):                       # a whole image pasted into the page as base64
            inner += '<img src="data:image/jpeg;base64,' + "QUJD" * 6250 + '" alt="pasted">'
        return (f"<!doctype html><html><head>{head}</head><body><header>{nav}</header><main><article>"
                f"<h1>{title}</h1><div class='entry-content'>{inner}</div></article></main>"
                f"<aside>sidebar words here</aside><footer>footer</footer></body></html>")


class FakeGSC:
    COVERAGE = {"/good-crawled/": "Crawled - currently not indexed", "/good-discovered/": "Discovered - currently not indexed",
                "/good-unknown/": "URL is unknown to Google", "/dup-a/": "Duplicate, Google chose different canonical than user",
                "/dup-b/": "Crawled - currently not indexed", "/about/": "Submitted and indexed",
                "/orphan/": "Discovered - currently not indexed", "/not-in-sitemap/": "URL is unknown to Google",
                "/thin/": "Crawled - currently not indexed"}

    def __init__(self, base):
        self.base, self.inspected, self.submitted = base, [], []

    def list_sites(self):
        return [{"siteUrl": f"sc-domain:{urlsplit(self.base).netloc}", "permissionLevel": "siteOwner"}]

    def search_pages(self, prop, start, end, final=False):
        # the earlier 28-day window had 9 clicks on this page, the latest 3: a loss to find
        earlier = (end - start).days == 27 and (dt.date.today() - end).days > 20
        return [{"keys": [self.base + "/good-indexed/"], "clicks": 9 if earlier else 3, "impressions": 120}]

    def search_dates(self, prop, start, end):
        return [{"keys": [(end - dt.timedelta(days=k)).isoformat()], "clicks": 2, "impressions": 40} for k in range(70)]

    def search_queries(self, prop, start, end):
        # one page near the top of page one, two pages sharing a search, and a branded search that must be ignored
        b = self.base
        return [{"keys": ["ceramic planter drainage", b + "/good-indexed/"], "clicks": 2, "impressions": 400, "position": 7.2},
                {"keys": ["calathea drainage", b + "/good-indexed/"], "clicks": 1, "impressions": 70, "position": 9.0},
                {"keys": ["calathea drainage", b + "/good-crawled/"], "clicks": 0, "impressions": 60, "position": 11.0},
                {"keys": ["test plants planter", b + "/good-indexed/"], "clicks": 0, "impressions": 500, "position": 6.0},
                {"keys": ["drainage holes", b + "/noindex/"], "clicks": 0, "impressions": 300, "position": 6.0},
                {"keys": ["ceramic planter", b + "/good-indexed/"], "clicks": 40, "impressions": 200, "position": 1.4}]

    def inspect(self, prop, url):
        self.inspected.append(urlsplit(url).path)
        cov = self.COVERAGE.get(urlsplit(url).path, "URL is unknown to Google")
        return {"verdict": "PASS" if "and indexed" in cov else "NEUTRAL", "coverage": cov,
                "last_crawl": "2026-10-01T00:00:00Z" if "Crawled" in cov else None,
                "link": f"https://search.google.com/search-console/inspect?resource_id={prop}&id=opaque{len(self.inspected)}"}

    def list_sitemaps(self, prop):
        return [{"path": f} for f in dict.fromkeys(self.submitted)]

    def submit_sitemap(self, prop, feed):
        self.submitted.append(feed)
        return 200


class FakeBing:
    def __init__(self, base):
        self.base, self.sent, self.feeds_sent = base, [], []

    def user_sites(self):
        return [{"Url": self.base + "/", "IsVerified": True}]

    def quota(self, site_url):
        return 100, 1000

    def submit(self, site_url, urls):
        self.sent += urls
        return 200, "{}"

    def feeds(self, site_url):
        return [{"Url": f, "LastCrawled": "/Date(-62135596800000)/", "Status": "Pending"} for f in dict.fromkeys(self.feeds_sent)]

    def submit_feed(self, site_url, feed_url):
        self.feeds_sent.append(feed_url)
        return 200, '{"d":null}'

    @staticmethod
    def _day(ago):
        d = dt.date.today() - dt.timedelta(days=ago)
        return f"/Date({int(dt.datetime(d.year, d.month, d.day, tzinfo=dt.timezone.utc).timestamp() * 1000)})/"

    def page_stats(self, site_url):
        # 7 clicks in total: 5 in the earlier 28-day window, 2 in the latest
        return [{"Query": self.base + "/dup-b/", "Clicks": 5, "Impressions": 60, "Date": self._day(40)},
                {"Query": self.base + "/dup-b/", "Clicks": 2, "Impressions": 40, "Date": self._day(10)}]

    def rank_traffic(self, site_url):
        return [{"Date": self._day(ago), "Clicks": 20 if ago > 31 else 10, "Impressions": 2000 if ago > 31 else 1000} for ago in range(70, 2, -1)]

    def crawl_stats(self, site_url):
        return [{"Date": self._day(ago), "CrawledPages": 50, "InIndex": 5000, "CrawlErrors": 0, "Code4xx": 0, "Code5xx": 0,
                 "BlockedByRobotsTxt": 0, "ConnectionTimeout": 0, "DnsFailures": 0, "InLinks": 3} for ago in range(40, 2, -1)]

    def page_query_stats(self, site_url, page):
        # daily rows: inside the 28-day window (4-13 days ago) and one older row that must not count
        rows = [{"Query": "how often to water snake plants", "Clicks": int(ago == 5), "Impressions": 30,
                 "AvgImpressionPosition": 8.0, "Date": self._day(ago)} for ago in range(4, 14)]
        return rows + [{"Query": "snake plant", "Clicks": 9, "Impressions": 900, "AvgImpressionPosition": 6.0, "Date": self._day(60)}]

    def url_info(self, site_url, url):
        return {"LastCrawledDate": "/Date(1760000000000)/" if url.endswith("/about/") else "/Date(-62135596800000)/",
                "DiscoveryDate": "/Date(1750000000000)/", "HttpStatus": 200}


class ThrottlingBing(FakeBing):
    """GetUrlInfo answers `ok` times, then throttles the whole account like Bing does."""

    def __init__(self, base, ok, fail_hosts=()):
        super().__init__(base)
        self.ok, self.n, self.fail_hosts = ok, 0, fail_hosts

    def url_info(self, site_url, url):
        self.n += 1
        if any(h in url for h in self.fail_hosts):
            raise RuntimeError("GetUrlInfo HTTP 500: server error")
        if self.n > self.ok:
            raise RuntimeError('GetUrlInfo HTTP 400: {"ErrorCode":4,"Message":"ERROR!!! ThrottleUser"}')
        return {"LastCrawledDate": "/Date(-62135596800000)/", "DiscoveryDate": "/Date(1750000000000)/", "HttpStatus": 200}


class FakeIndexNow:
    def __init__(self):
        self.calls = []

    def submit(self, host, key, loc, urls):
        self.calls.append((host, key, loc, list(urls)))
        return 200, ""


def reaudited(db):
    """What the audit stage does when a sitemap lastmod moves: it reads the page again (here: the stored verdict stands)."""
    db.execute("UPDATE audits SET checked_at=?, lastmod_at_check=(SELECT lastmod FROM urls WHERE urls.url=audits.url)",
               (util.now_iso(),))


def main():
    """The selftest acts only on its own fake sites: it opens a local runner context (engine/runner.py fails closed
    without one while coordination is enforced, as it is here)."""
    from . import runner
    with runner.local_context("selftest: private fixtures only"):
        return _main()


def _main():
    util.utf8_stdout()
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    RAW["/good-indexed/"] = (f"<p>{body_text('/good-indexed/', 900)}</p><h2>Ceramic Planter Drainage Mistakes</h2>"
                             "<p>Many beginners make ceramic planter drainage mistakes when potting.</p>"
                             f'<p><a href="{base}/good-crawled/">calathea</a></p>')
    tmp = Path(tempfile.mkdtemp(prefix="index-engine-selftest-"))
    config.OUT, config.DB_PATH, config.LOG_DIR = tmp, tmp / "t.db", tmp / "logs"
    config.INDEXNOW_KEYS_FILE = tmp / "none.json"
    config.CF_TOKEN_FILE = tmp / "no-token.txt"
    config.INTERVENTIONS_DIR = tmp / "interventions"    # real leases, enforced, in a private folder (never the shared one)
    config.INTERVENTIONS_DIR.mkdir()
    os.environ["INDEX_ENGINE_COORDINATION"] = "enforce"
    config.HOLDOUT_PCT = 0                       # the control group is tested in tests/; here every page is offered
    from . import crawl
    crawl.TOKEN_FILES = [tmp / "no-analytics-token.txt"]   # never reads the real Cloudflare analytics
    util.open_log("selftest")
    fails, checks = [], []

    def check(cond, msg):
        print(("  ok   " if cond else "  FAIL ") + msg)
        checks.append(msg)
        if not cond:
            fails.append(msg)

    db = store.connect()
    sites = [base]
    discover.run(db, sites)
    urls = {urlsplit(r["url"]).path: dict(r) for r in db.execute("SELECT * FROM urls")}
    check(not any(p.endswith(".jpg") for p in urls), "image:loc entries are not counted as pages")
    check(urls["/not-in-sitemap/"]["in_wp"] == 1 and urls["/not-in-sitemap/"]["in_sitemap"] == 0, "published post missing from sitemaps is found via WP REST")
    check(urls["/category/plants/"]["kind"] == "taxonomy" and urls["/about/"]["kind"] == "page", "sitemap kinds detected")
    feed = store.get_meta(db, base).get("feed") or {}
    check(feed.get("ok") and feed.get("url") == f"{base}/feed/" and feed.get("hubs") == [f"{base}/hub"],
          "the WordPress RSS feed and its WebSub hub are detected")
    check((store.get_meta(db, base).get("lastmod_health") or {}).get("checked", 0) > 0, "sitemap lastmod quality is measured")

    audit.run(db, sites)
    a = {urlsplit(r["url"]).path: dict(r) for r in db.execute("SELECT * FROM audits")}
    check(a["/redirect-me/"]["hops"] == 1, "redirect detected")
    check(a["/gone/"]["status"] == 404, "404 detected")
    check(a["/noindex/"]["noindex"] == 1, "meta noindex detected")
    check(a["/canon-other/"]["canonical_state"] == "other", "canonical to another URL detected")
    check(a["/private/secret/"]["robots_google"] == 0, "robots.txt disallow detected")
    check(a["/good-indexed/"]["words"] >= 900 and a["/good-indexed/"]["words"] < 960, "main-content words exclude nav/aside/footer")
    check(a["/good-indexed/"]["h1"] == "Ceramic Planter Drainage Guide", "h1 extracted")

    gsc, bng, inow = FakeGSC(base), FakeBing(base), FakeIndexNow()
    props = google.resolve_properties(db, gsc, sites)
    check(bool(props), "Search Console property resolved")
    bsites = bing.resolve_sites(db, bng, sites)
    traffic.pull(db, gsc, props, bng, bsites)
    google.pull_performance(db, gsc, props)
    bing.pull_performance(db, bng, bsites)
    queries.pull_google(db, gsc, props)
    n_bq = queries.pull_bing(db, bng, bsites)
    pq = {(r[0], urlsplit(r[1]).path, r[2]): (r[3], r[4], r[5]) for r in db.execute("SELECT src, url, query, clicks, impr, pos FROM page_queries")}
    check(pq.get(("google", "/good-indexed/", "ceramic planter drainage")) == (2, 400, 7.2) and n_bq >= 1
          and pq.get(("bing", "/dup-b/", "how often to water snake plants")) == (1, 300, 8.0)
          and ("bing", "/dup-b/", "snake plant") not in pq,
          "query reports are stored per page: Google in one call, Bing per page and only inside the 28-day window")
    check(queries.pull_bing(db, bng, bsites) == 0, "a page's Bing queries are not re-read within the week")
    google.inspect_due(db, gsc, props)
    glinks = report.result_links(db)
    check(glinks.get(base + "/good-unknown/", "").startswith("https://search.google.com/search-console/inspect?")
          and "id=opaque" in glinks[base + "/good-unknown/"],
          "each inspection keeps Search Console's own report link for that URL")
    check(report.inspect_link(props[base], base + "/never-inspected/").startswith("https://search.google.com/search-console?resource_id=")
          and "&id=" not in report.inspect_link(props[base], base + "/never-inspected/"),
          "a page not yet inspected links to its Search Console property, never to a URL-in-id link that answers 404")
    check("/good-indexed/" not in gsc.inspected, "URL with recent impressions is not inspected (quota saved)")
    check(not {"/gone/", "/redirect-me/", "/noindex/", "/canon-other/", "/private/secret/", "/category/plants/"} & set(gsc.inspected),
          "technically blocked URLs and taxonomy archives are not inspected")
    n_inspected = len(gsc.inspected)
    google.inspect_due(db, gsc, props)
    check(len(gsc.inspected) == n_inspected, "fresh inspections are not repeated")
    used, _ = store.quota_used(db, util.pacific_day(), props[base])
    check(used == n_inspected, "inspection quota is tracked")

    # A failed inspection must not destroy previously verified Google evidence.
    old = db.execute("SELECT coverage, verdict FROM gsc WHERE url = ?", (base + "/good-crawled/",)).fetchone()
    original_inspect = gsc.inspect
    gsc.inspect = lambda prop, url: {"error": "HTTP 503: temporary outage", "http": 503}
    db.execute("UPDATE gsc SET inspected_at='2026-01-01T00:00:00+00:00' WHERE url=?", (base + "/good-crawled/",))
    google.inspect_due(db, gsc, props, only_urls=[base + "/good-crawled/"])
    after = db.execute("SELECT coverage, verdict, error FROM gsc WHERE url=?", (base + "/good-crawled/",)).fetchone()
    check(after["coverage"] == old["coverage"] and after["verdict"] == old["verdict"] and bool(after["error"]),
          "transient GSC errors preserve the last known indexing verdict")
    check(db.execute("SELECT COUNT(*) FROM gsc_history WHERE coverage LIKE '%503%'").fetchone()[0] == 0,
          "a failed inspection leaves no history row that could hide a real transition")
    gsc.inspect = original_inspect
    db.execute("UPDATE gsc SET error=NULL, inspected_at='2026-10-25T00:00:00+00:00' WHERE url=?",
               (base + "/good-crawled/",))


    submit.run(db, sites, bing_client=bng, bing_sites=bsites, indexnow_client=inow, max_per_site=0)
    check(not inow.calls, "zero submission limit sends nothing")
    submit.run(db, sites, bing_client=bng, bing_sites=bsites, indexnow_client=inow)
    sent = {urlsplit(u).path for c in inow.calls for u in c[3]}
    check(sent and not ({"/gone/", "/redirect-me/", "/noindex/", "/canon-other/", "/private/secret/", "/category/plants/"} & sent),
          "only indexable URLs are submitted")
    check("/good-indexed/" in sent and "/not-in-sitemap/" in sent, "indexable URLs (including one missing from the sitemap) are submitted")
    check(not bng.sent, "Bing API not used when IndexNow works (no duplicate pings)")
    n_calls = len(inow.calls)
    submit.run(db, sites, bing_client=bng, bing_sites=bsites, indexnow_client=inow)
    check(len(inow.calls) == n_calls, "unchanged URLs are not resubmitted")
    db.execute("UPDATE urls SET lastmod='2026-10-25T00:00:00+00:00' WHERE url LIKE '%/good-crawled/'")
    submit.run(db, sites, bing_client=bng, bing_sites=bsites, indexnow_client=inow)
    check(len(inow.calls) == n_calls, "a changed URL waits for a fresh audit of the new version before it is submitted")
    reaudited(db)
    submit.run(db, sites, bing_client=bng, bing_sites=bsites, indexnow_client=inow)
    check(len(inow.calls) == n_calls + 1 and [urlsplit(u).path for u in inow.calls[-1][3]] == ["/good-crawled/"],
          "a changed URL is resubmitted alone")
    submit.run(db, sites, bing_client=bng, bing_sites=bsites, indexnow_client=inow, both=True)
    check(len(bng.sent) > 0, "--both also uses the Bing API")

    # A site with its own pre-submission gate: only PASS lines go out; a gate that crashes sends nothing.
    gate_dir = tmp / "site" / "site_guard"
    gate_dir.mkdir(parents=True)
    (gate_dir / "gate_ok.py").write_text(
        "import sys\nf = sys.argv[sys.argv.index('--file') + 1]\n"
        "for u in open(f, encoding='utf-8').read().split():\n"
        "    print(('BLOCK ' + u + '  <- noindex') if '/thin/' in u else ('PASS  ' + u))\n", encoding="utf-8")
    (gate_dir / "gate_crash.py").write_text("raise SystemExit('baseline missing')\n", encoding="utf-8")
    db.execute("UPDATE urls SET lastmod='2026-10-26T00:00:00+00:00' WHERE url LIKE '%/thin/' OR url LIKE '%/good-unknown/'")
    reaudited(db)
    n_calls = len(inow.calls)
    config.SITE_GATES[base] = gate_dir / "gate_crash.py"
    submit.run(db, sites, bing_client=bng, bing_sites=bsites, indexnow_client=inow)
    check(len(inow.calls) == n_calls, "a site gate that fails to give verdicts blocks every submission")
    config.SITE_GATES[base] = gate_dir / "gate_ok.py"
    submit.run(db, sites, bing_client=bng, bing_sites=bsites, indexnow_client=inow)
    check(len(inow.calls) == n_calls + 1 and [urlsplit(u).path for u in inow.calls[-1][3]] == ["/good-unknown/"],
          "only URLs the site gate passes are submitted")
    del config.SITE_GATES[base]
    google.sync_sitemaps(db, gsc, props)
    check(gsc.submitted == [f"{base}/sitemap_index.xml", f"{base}/feed/"],
          "the unregistered sitemap and the RSS feed are submitted to Search Console once")
    google.sync_sitemaps(db, gsc, props)
    check(len(gsc.submitted) == 2, "sitemap is not resubmitted without new URLs")
    bing.sync_feeds(db, bng, bsites)
    check(bng.feeds_sent == [f"{base}/sitemap_index.xml", f"{base}/feed/"], "the sitemap and the RSS feed are registered with Bing")
    bing.sync_feeds(db, bng, bsites)
    check(len(bng.feeds_sent) == 2, "Bing gets no resubmission without new URLs")
    kept = db.execute("SELECT url, first_seen, lastmod FROM urls").fetchall()
    db.execute("UPDATE sitemap_submits SET submitted_at='2026-01-01T00:00:00+00:00'")
    db.execute("UPDATE urls SET first_seen='2025-12-01T00:00:00+00:00', lastmod='2025-12-01T00:00:00+00:00'")
    google.sync_sitemaps(db, gsc, props)
    bing.sync_feeds(db, bng, bsites)
    check(len(gsc.submitted) == 2 and len(bng.feeds_sent) == 2, "an old submission alone does not trigger a resubmission")
    db.execute("UPDATE urls SET lastmod=? WHERE url LIKE '%/good-unknown/'", (util.now_iso(),))
    google.sync_sitemaps(db, gsc, props)
    bing.sync_feeds(db, bng, bsites)
    check(len(gsc.submitted) == 4 and len(bng.feeds_sent) == 4,
          "an updated post (same URL count) gets the sitemap and feed resubmitted to Google and Bing")
    google.sync_sitemaps(db, gsc, props)
    check(len(gsc.submitted) == 4, "resubmissions are rate limited")
    sitemaps.ping_hubs(db, sites)
    check(HUB_PINGS == [f"{base}/feed/"], "the feed's WebSub hub is told the feed changed")
    sitemaps.ping_hubs(db, sites)
    check(len(HUB_PINGS) == 1, "the hub is not pinged again without new or updated URLs")
    db.executemany("UPDATE urls SET first_seen=?, lastmod=? WHERE url=?", [(r["first_seen"], r["lastmod"], r["url"]) for r in kept])
    db.commit()
    bing.check_url_info(db, bng, bsites)
    check(db.execute("SELECT COUNT(*) FROM bing_info").fetchone()[0] == 0, "no Bing crawl checks on the day of submission")
    db.execute("UPDATE submissions SET submitted_at='2026-10-01T00:00:00+00:00'")
    bing.check_url_info(db, bng, bsites)
    check(db.execute("SELECT COUNT(*) FROM bing_info WHERE last_crawled IS NOT NULL").fetchone()[0] == 1, "Bing crawl status recorded")
    check(db.execute("SELECT COUNT(*) FROM bing_info WHERE url LIKE '%/dup-b/'").fetchone()[0] == 0,
          "pages Bing already shows are not crawl-checked")

    res = triage.run(db, sites)
    t = {urlsplit(r["url"]).path: dict(r) for r in db.execute("SELECT * FROM triage")}
    expect = {"/good-indexed/": "INDEXED", "/about/": "INDEXED", "/good-crawled/": "CRAWLED_NOT_INDEXED",
              "/good-discovered/": "DISCOVERED_NOT_INDEXED", "/good-unknown/": "UNKNOWN_TO_GOOGLE", "/noindex/": "NOINDEX",
              "/redirect-me/": "REDIRECTS", "/gone/": "BROKEN", "/canon-other/": "CANONICAL_ELSEWHERE",
              "/private/secret/": "ROBOTS_BLOCKED", "/dup-a/": "GOOGLE_PICKED_OTHER"}
    for path, bucket in expect.items():
        check(t[path]["bucket"] == bucket, f"{path} -> {bucket} (got {t[path]['bucket']})")
    check("THIN" in t["/thin/"]["flags"], "thin page flagged")
    check("NEAR_DUPLICATE" in t["/dup-a/"]["flags"] and "NEAR_DUPLICATE" in t["/dup-b/"]["flags"], "near-duplicates found")
    check("BING_EARNER" in t["/dup-b/"]["flags"] and "KEEP LIVE" in t["/dup-b/"]["action"], "Bing earner protected from removal")
    check("ORPHAN" in t["/orphan/"]["flags"], "orphan page flagged")
    check("NO_BODY_LINKS" in t["/good-unknown/"]["flags"], "menu-only page flagged")
    check("NOT_IN_SITEMAP" in t["/not-in-sitemap/"]["flags"], "missing-from-sitemap flagged")
    r = res[base]
    manual = {urlsplit(m["url"]).path for m in r["manual"]}
    check("/good-crawled/" in manual, "crawled-not-indexed page that changed since the crawl is queued for a manual request")
    check("/thin/" not in manual and "/dup-b/" not in manual, "thin and near-duplicate pages are not queued")
    plan = {(urlsplit(p["source"]).path, urlsplit(p["target"]).path) for p in r["plan"]}
    check(("/good-indexed/", "/good-discovered/") in plan, "link plan: indexed related page suggested as source")
    check(("/good-indexed/", "/good-crawled/") not in plan, "link plan skips links that already exist")
    # Owner decisions pulled from the dashboard
    from . import publish
    dashboard.apply_state(db, {"settings": {}, "url_state": [
        {"url": base + "/good-unknown/", "site": base, "ignored": 1, "requested_at": None},
        {"url": base + "/good-crawled/", "site": base, "ignored": 0, "requested_at": util.now_iso()}]})
    res2 = triage.run(db, sites)
    manual2 = {urlsplit(m["url"]).path for m in res2[base]["manual"]}
    check("/good-unknown/" not in manual2 and "/good-crawled/" not in manual2,
          "ignored and already-requested URLs leave the request-indexing list")
    t2 = {urlsplit(r["url"]).path: dict(r) for r in db.execute("SELECT * FROM triage")}
    check("IGNORED" in t2["/good-unknown/"]["flags"] and t2["/good-unknown/"]["bucket"] == "UNKNOWN_TO_GOOGLE",
          "an ignored URL keeps its true state but is flagged IGNORED")
    db.execute("UPDATE urls SET lastmod='2026-10-28T00:00:00+00:00' WHERE url LIKE '%/good-unknown/' OR url LIKE '%/about/'")
    reaudited(db)
    n_calls = len(inow.calls)
    submit.run(db, sites, bing_client=bng, bing_sites=bsites, indexnow_client=inow)
    sent2 = [urlsplit(u).path for u in inow.calls[-1][3]] if len(inow.calls) > n_calls else []
    check("/about/" in sent2 and "/good-unknown/" not in sent2, "an ignored URL is never submitted, even when it changes")
    summary, tables, run_sum = publish.build(db, res2, util.now_iso(), {base: {"indexnow": 1}})
    check(summary["sites"][0]["site"] == base and tables[base]["cols"][0] == "url" and len(tables[base]["rows"]) == len(t2)
          and run_sum["totals"]["submitted"] == 1 and run_sum["totals"]["known"] > 0, "dashboard payload built")
    res = res2

    # ---- intelligence: trust scan, odds model, best actions, impact
    t3 = {urlsplit(r["url"]).path: dict(r) for r in db.execute("SELECT * FROM triage")}
    check("TRUST_RISK" in t3["/good-crawled/"]["flags"], "invented first-hand claims are flagged (trust scan)")
    aw = db.execute("SELECT bytes, inline_b64 FROM audits WHERE url=?", (base + "/good-discovered/",)).fetchone()
    check(aw and aw["bytes"] > 25000 and aw["inline_b64"] >= 25000, "the audit records page weight and pasted base64 image data")
    check("HEAVY_PAGE" in t3["/good-discovered/"]["flags"] and "HEAVY_PAGE" not in t3["/good-indexed/"]["flags"],
          "a page carrying pasted base64 images is flagged HEAVY_PAGE, a normal page is not")
    check(any("HEAVY_PAGE" in str(m) for m in res[base]["diagnosis"]), "the site diagnosis mentions the heavy page")
    rng = np.random.default_rng(7)
    X = rng.normal(size=(400, len(model.NAMES)))
    y = ((X[:, 1] + 0.5 * X[:, 0] + rng.normal(scale=0.6, size=400)) > 0).astype(float)
    check(model.auc(y, model.predict(model.fit(X, y), X)) > 0.85, "odds model learns a real signal (synthetic AUC > 0.85)")
    check(model.auc([1, 1, 0, 0], [0.9, 0.8, 0.2, 0.1]) == 1.0 and model.auc([1, 0], [0.5, 0.5]) == 0.5,
          "AUC is computed correctly (ties count half)")
    res3, intel = brain.analyze(db, sites)
    op = res3[base]["opportunities"]
    kinds = Counter(x["kind"] for x in op["items"])
    found = {(x["kind"], x["query"]) for x in op["items"]}
    check(("close_to_top", "ceramic planter drainage") in found and ("split", "calathea drainage") in found,
          "search opportunities: a page close to the top and two pages sharing one search are found")
    check(not any(x["query"] == "test plants planter" for x in op["items"]) and not any("/noindex/" in (x.get("url") or "") for x in op["items"]),
          "branded searches and blocked pages are left out of the opportunities")
    curve = op["curves"]["google"]
    check(all(curve[i] >= curve[i + 1] for i in range(len(curve) - 1)) and all("first-hand" not in x["advice"] for x in op["items"]),
          "the click-through curve never rises with position, and the advice never asks for first-hand claims")
    check(intel["model"]["quality"] == "insufficient" and intel["actions"],
          "with too few Google verdicts the model says so and falls back to fixed estimates")
    check(db.execute("SELECT COUNT(*) FROM triage WHERE odds IS NOT NULL").fetchone()[0] > 0
          and any(a["action"] == "add_links" and a["url"].endswith("/good-discovered/") for a in intel["actions"]),
          "scored pages get odds; best actions include links for a stuck page")
    check({"gained", "lost", "requests", "links", "bing"} <= set(intel["impact"]), "impact report built")
    summ3, tabs3, _ = publish.build(db, res3, util.now_iso(), {}, (), intel)
    ver3 = summ3.get("verification") or {}
    check(ver3.get("cols") == ["kind", "id", "site", "url", "applied_at", "status", "live", "inspected_at", "google"]
          and isinstance(ver3.get("rows"), list) and all(len(r) == 9 for r in ver3["rows"])
          and summ3.get("decisions_schema") == 1 and isinstance(summ3.get("decisions"), list),
          "the payload carries the verification table (9 columns) and the decision list")
    s3 = summ3["sites"][0]
    rec3, prune3 = s3["recovery"], {urlsplit(x["url"]).path: x for x in tabs3[base]["prune"]}
    check(rec3 and rec3["state"] in recovery.VIS_STATES and set(rec3["totals"]) == set(recovery.DECISIONS)
          and prune3 and all(x["decision"] in recovery.DECISIONS and x["why"] for x in prune3.values())
          and "/noindex/" not in prune3 and prune3.get("/", {}).get("decision", "keep") == "keep",
          "recovery: visibility verdict and one evidenced decision per indexable page reach the dashboard (blocked pages left out)")
    tr3, rev3 = s3["traffic"], tabs3[base]["revival"]
    check(tr3["bing"]["clicks"]["verdict"] == "declining" and tr3["bing"]["clicks_prev"] == 550 and tr3["bing"]["clicks_now"] == 280
          and tr3["google"]["clicks_now"] == 56 and len(tabs3[base]["traffic_series"]) == 120 and bool(summ3["portfolio_series"]),
          "daily traffic from both engines reaches the dashboard with a statistically clear drop called")
    check([f["kind"] for f in s3["bing_health"]["findings"]] == ["index_bloat"] and s3["bing_health"]["in_index"] == 5000
          and s3["data_health"]["indexable"] > 0,
          "Bing's index size and crawl report reach the dashboard, and a 300x index is flagged as bloat")
    lost = {urlsplit(x["url"]).path: x for x in rev3["losers"]}
    check(lost["/good-indexed/"]["delta"] == -6 and lost["/dup-b/"]["delta"] == -3 and rev3["lost_by_kind"]["live"]["clicks_lost"] == 9
          and lost["/good-indexed/"]["google_prev"] == 9,
          "per-page before/after windows find the pages that lost clicks and say which engine they lost them on")
    pot = s3["potential"].get("add_links") or {}
    check(pot.get("n", 0) >= 1 and 0 < pot.get("pages", 0) <= pot["n"] and isinstance(pot["pages"], float)
          and s3["flags"].get("ORPHAN", 0) >= 1 and "IGNORED" not in s3["flags"],
          "the summary carries what each kind of work could gain (all pages, not just the top) and flag counts for the priorities")

    # ---- link autopilot against the fake WordPress
    tricky = ('<h2>Ceramic planter drainage mistakes</h2>[caption]ceramic planter drainage mistakes[/caption]'
              '<p>Avoid <a href="/x/">ceramic planter drainage mistakes</a> and common ceramic planter drainage mistakes when potting.</p>')
    hit = links.find(tricky, "ceramic planter drainage mistakes", base + "/good-discovered/")
    check(bool(hit) and tricky[hit[0] - 7:hit[0]] == "common ", "anchor search skips headings, shortcodes and existing links")
    wpc = wp.WPClient(base, base=base, creds=[("nobody", "wrong pass"), (WP_USER, WP_PW)])
    check(wpc.ok, "WordPress login with an application password")
    props_ = links.propose(db, res3, intel["link_gain"], {base: wpc})
    prop = next((p for p in props_ if p["target"].endswith("/good-discovered/")), None)
    check(bool(prop) and prop["source"].endswith("/good-indexed/") and prop["anchor"].lower() == "ceramic planter drainage mistakes",
          "a link proposal uses a phrase already in the source page's text")
    check([t for t, _, _ in links.tokens("Women&#8217;s Running Shoes")] == ["women", "running", "shoe"]
          and links.stem("berries") == "berry" and links.stem("glass") == "glass",
          "anchor matching ignores plurals, possessives and HTML entities")
    keys = {("ceramic", "planter", "drainage", "mistake"): 1, ("drainage", "mistake"): 1}
    found = links.candidates("<p>Water pooled because of poor drainage. Mistakes like this one happen to everyone.</p>"
                             "<p>Watch for drainage <em>mistakes</em> that many new owners make.</p>"
                             "<p>Spider Plant Drainage Mistakes</p>"
                             "<p>Many beginners avoid Ceramic Planter Drainage Mistakes when potting.</p>", keys)
    check(found.get(("ceramic", "planter", "drainage", "mistake")) == (219, 252) and found.get(("drainage", "mistake")) == (235, 252),
          "anchors are found as plurals inside sentences, never across sentences or tags, never as a bare label")
    check(links.refresh_corpus(db, base, wpc) == 0 and len(links.corpus(db, base)) == len(PAGES),
          "post content is kept locally and re-read only when it changes")
    by_target = defaultdict(int)
    for p in props_:
        by_target[p["target"]] += 1
    check(max(by_target.values(), default=0) <= links.MAX_PER_TARGET
          and all(p["source"] != p["target"] and not p["anchor"].lower().startswith("calathea") for p in props_),
          "at most 3 new links per page, never a self-link, and only phrases that name the target alone")
    reports = []

    def rep(lid, st, result, at):
        reports.append((lid, st, result))

    lk = dict(prop or {}, status="approved")
    links.apply(db, [lk], {"links_per_site_per_day": 1}, {base: wpc}, rep)
    new_raw = RAW["/good-indexed/"]
    check(bool(reports) and reports[-1][1] == "applied" and new_raw.count(f'href="{lk.get("target")}"') == 1
          and "<h2>Ceramic Planter Drainage Mistakes</h2>" in new_raw and "visible to visitors" in reports[-1][2],
          "an approved link is applied once, inside the paragraph (heading untouched), and seen on the live page")
    n_rep = len(reports)
    other = dict(lk, id="0123456789abcdef", target=base + "/orphan/", anchor="beginners")
    links.apply(db, [other], {"links_per_site_per_day": 1}, {base: wpc}, rep)
    check(len(reports) == n_rep, "the daily per-site link cap is respected")
    links.apply(db, [dict(other, status="proposed")], {"links_per_site_per_day": 5, "link_autopilot": True}, {base: wpc}, rep)
    check(len(reports) == n_rep, "autopilot never applies an unapproved link on a strict site (every site by default)")
    links.apply(db, [dict(lk, status="undo")], {}, {base: wpc}, rep)
    check(reports[-1][1] == "undone" and f'href="{lk.get("target")}"' not in RAW["/good-indexed/"],
          "undo removes exactly the added link")

    # ---- an edge cache hides the change: purge with the app token only, say so honestly, re-check until visible
    class FakeCF:
        def __init__(self):
            self.calls = []

        def _resp(self, data):
            return type("R", (), {"json": lambda _self: data})()

        def get(self, url, headers=None, params=None, timeout=None):
            self.calls.append(("GET", url, headers))
            return self._resp({"result": [{"id": "zone1"}]})

        def post(self, url, headers=None, json=None, timeout=None):
            self.calls.append(("POST", url, json))
            return self._resp({"success": False, "errors": [{"code": 10000, "message": "Authentication error"}]})

    EDGE["/good-indexed/"] = util.get(base + "/good-indexed/").text
    (tmp / "cf-token.txt").write_text("Index Engine token: selftest-cf-token-123", encoding="utf-8")
    config.CF_TOKEN_FILE = tmp / "cf-token.txt"
    real_requests, links.requests = links.requests, FakeCF()
    real_gate, pacing.gate = pacing.gate, (lambda *a, **k: (True, ""))   # the re-apply below is not a new touch to pace
    try:
        links.apply(db, [lk], {"links_per_site_per_day": 5}, {base: wpc}, rep)
        msg = reports[-1][2]
        purges = [c for c in links.requests.calls if c[0] == "POST"]
        check(reports[-1][1] == "applied" and "older cached copy" in msg and "see it by about" in msg
              and "not permitted" in msg,
              "a link hidden by the edge cache is reported as such, with when visitors will see it")
        check(purges and purges[0][1].endswith("/zones/zone1/purge_cache") and purges[0][2] == {"files": [lk["source"]]}
              and links.requests.calls[0][2] == {"Authorization": "Bearer selftest-cf-token-123"}
              and store.get_meta(db, base).get("cf_zone") == "zone1" and "selftest-cf-token-123" in util.SECRETS,
              "the cache purge uses only the app token, purges just that page, caches the zone and scrubs the token")
        n_rep = len(reports)
        links.recheck(db, rep)
        check(len(reports) == n_rep and len([c for c in links.requests.calls if c[0] == "POST"]) == len(purges),
              "re-check while still cached: no repeated report and no repeated purge request during the cool-down")
        del EDGE["/good-indexed/"]
        links.recheck(db, rep)
        check(len(reports) == n_rep + 1 and "visible to visitors" in reports[-1][2]
              and "visible to visitors" in db.execute("SELECT result FROM link_ops WHERE id=?", (lk["id"],)).fetchone()[0],
              "once the cache refreshes, the re-check reports the link as visible to visitors")
        store.set_meta(db, base, cf_purge_denied=None)               # the owner fixed the token: the cool-down is over
        links.apply(db, [dict(lk, status="undo")], {}, {base: wpc}, rep)
        check(reports[-1][1] == "undone" and "cache purge: not permitted" in reports[-1][2]
              and len([c for c in links.requests.calls if c[0] == "POST"]) == len(purges) + 1, "undo also purges the page")
    finally:
        links.requests = real_requests
        pacing.gate = real_gate
        config.CF_TOKEN_FILE = tmp / "no-token.txt"

    # ---- fresh-content autopilot
    store.set_meta(db, base, fresh_watermark="2026-10-01T00:00:00+00:00")
    FRESH.append(("/brand-new/", "2026-10-23T12:00:00"))
    ch = fresh.changed(db, sites)
    check(base in ch and [urlsplit(u).path for u, *_ in ch[base]] == ["/brand-new/"],
          "the fresh check finds a post published since the last look")
    fresh.ingest(db, ch)
    n_calls = len(inow.calls)
    submit.run(db, sites, bing_client=bng, bing_sites=bsites, indexnow_client=inow)
    check(len(inow.calls) == n_calls + 1 and base + "/brand-new/" in inow.calls[-1][3], "a brand-new post is submitted on the same tick")
    check(bool(fresh.changed(db, sites)), "a change remains pending until explicitly acknowledged")
    fresh.acknowledge(db, ch)
    check(not fresh.changed(db, sites), "after processing, the watermark prevents duplicate work")

    # more than 100 changed posts are all found (the feed is paged), and a page that fails loses nothing
    FRESH.clear()
    store.set_meta(db, base, fresh_watermark="2026-10-01T00:00:00+00:00")
    FRESH.extend((f"/bulk-{i}/", f"2026-10-24T{i // 60:02d}:{i % 60:02d}:00") for i in range(250))
    big = fresh.changed(db, sites)
    check(len(big.get(base, [])) == 250 and store.get_meta(db, base)["fresh_watermark"].startswith("2026-10-01"),
          "250 changed posts across three feed pages are all found and the watermark has not moved yet")
    FAIL_PAGE.append(2)
    partial = fresh.changed(db, sites)
    check(base not in partial and store.get_meta(db, base)["fresh_watermark"].startswith("2026-10-01"),
          "when one page of the feed fails, nothing from that site is acknowledged and the whole scan is retried")
    FAIL_PAGE.clear()
    fresh.acknowledge(db, fresh.changed(db, sites))
    check(store.get_meta(db, base)["fresh_watermark"].startswith("2026-10-24T04:09"),
          "after a clean pass the watermark moves to the newest change")
    FRESH.clear()

    # ---- regression alerts and Google transitions
    FLIP.add("/good-unknown/")
    audit.run(db, sites, force=True)
    kinds = [(r["kind"], r["url"]) for r in db.execute("SELECT kind, url FROM alerts")]
    grouped = [r for r in db.execute("SELECT kind, url, message, data FROM alerts WHERE kind='pages_blocked'")]
    check(any(k == "became_blocked" and u.endswith("/good-unknown/") for k, u in kinds)
          or (len(grouped) == 1 and grouped[0]["url"] is None and "/good-unknown/" in grouped[0]["data"]
              and "/good-unknown/" in grouped[0]["message"]),
          "a page that turns noindex raises an alert (grouped per site when it earned nothing)")
    FLIP.clear()
    audit.run(db, sites, force=True)
    check(any(r["kind"] in ("unblocked", "pages_unblocked") for r in db.execute("SELECT kind FROM alerts")),
          "its recovery raises a good-news alert")
    FakeGSC.COVERAGE["/good-discovered/"] = "Submitted and indexed"
    db.execute("UPDATE gsc SET inspected_at='2026-09-01T00:00:00+00:00' WHERE url LIKE '%/good-discovered/'")
    google.inspect_due(db, gsc, props)
    FakeGSC.COVERAGE["/good-discovered/"] = "Discovered - currently not indexed"
    check(db.execute("SELECT COUNT(*) FROM alerts WHERE kind='newly_indexed'").fetchone()[0] == 1,
          "a page entering Google's index raises a good-news alert")

    path = report.write(db, res)
    html = path.read_text(encoding="utf-8")
    check(base in html and "Diagnosis" in html, "HTML report written")
    logs = "".join(p.read_text(encoding="utf-8") for p in (tmp / "logs").glob("*.txt"))
    check(KEY not in logs and KEY not in html, "IndexNow key never appears in logs or report")

    # ---- link placement: running text only, never labels or quoted terms; context is plain text
    run_ok = "<p>Most runners replace their shoes around 300 miles, so a good training shoe for lifting matters a lot here.</p>"
    hit = links.find(run_ok, "training shoe", "https://x.example/y/")
    check(bool(hit) and run_ok[hit[0]:hit[1]] == "training shoe", "an anchor inside a full sentence is accepted")
    refused = {
        "a quoted term": "<p>Meanwhile, searches for &#8220;running injury prevention&#8221; plateaued across the whole year.</p>",
        "a straight-quoted term": '<p>The calculator shows your "shadow number" talents that you are suppressing every single day.</p>',
        "a list label": "<ul><li>Fish Oil (Omega-3 Fatty Acids):</li></ul>",
        "a short fragment": "<p>Buy fish oil now</p>",
        "a lead-in": "<p>Here is what to know about fish oil for older dogs with stiff hips:</p>",
    }
    phrases = {"a quoted term": "running injury prevention", "a straight-quoted term": "shadow number"}
    check(all(not links.find(raw, phrases.get(k, "fish oil"), "https://x.example/y/") for k, raw in refused.items()),
          "no anchor inside quotation marks, a list label, a fragment or a lead-in sentence")
    ctx = links.find("<p>Women&#8217;s running shoes with a carbon plate can feel very bouncy for most beginners.</p>",
                     "carbon plate", "https://x.example/y/")
    check(bool(ctx) and "&#" not in ctx[2] and "\u2019" in ctx[2], "the context shown to the owner has its HTML entities decoded")
    db.execute("INSERT OR REPLACE INTO link_corpus(url, site, post_id, post_type, modified, raw) VALUES(?,?,?,?,?,?)",
               (base + "/", base, POST_IDS["/good-indexed/"], "pages", "2026-10-20T10:00:00", zlib.compress(b"x")))
    check(links.locate(db, wpc, base + "/") == (POST_IDS["/good-indexed/"], "pages")
          and links.locate(db, wpc, base + "/good-crawled/") == (POST_IDS["/good-crawled/"], "posts"),
          "a source is found through the stored corpus (front page, odd permalinks), else by its slug")
    db.execute("DELETE FROM link_corpus WHERE url=?", (base + "/",))

    # ---- Bing GetUrlInfo: the throttle is per account, so sites take turns and the first throttle ends the check
    long_ago = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=5)).isoformat()
    hosts = {f"t{i}.example": f"https://t{i}.example/" for i in (1, 2)}
    for host in hosts:
        for i in range(6):
            u = f"https://{host}/p{i}/"
            db.execute("INSERT INTO urls(url, site, kind, in_sitemap, first_seen, last_seen) VALUES(?,?,?,?,?,?)",
                       (u, host, "post", 1, long_ago, long_ago))
            db.execute("INSERT INTO submissions(url, channel, submitted_at, lastmod, http_status) VALUES(?,?,?,?,?)",
                       (u, "bing", long_ago, None, 200))
    bing.PAUSE_S = 0
    thr = ThrottlingBing(base, ok=5)
    n_done = bing.check_url_info(db, thr, hosts, max_per_site=6)
    got = Counter(r[0].split("/")[2] for r in db.execute("SELECT url FROM bing_info WHERE url LIKE 'https://t%'"))
    check(n_done == 5 and thr.n == 6 and got == {"t1.example": 3, "t2.example": 2},
          "Bing URL checks alternate between sites, stop at the first throttle, and record only answered URLs")
    flaky = ThrottlingBing(base, ok=99, fail_hosts=("t1.example",))
    db.execute("DELETE FROM bing_info")
    n_done = bing.check_url_info(db, flaky, hosts, max_per_site=6)
    got = Counter(r[0].split("/")[2] for r in db.execute("SELECT url FROM bing_info WHERE url LIKE 'https://t%'"))
    check(n_done == 6 and got == {"t2.example": 6} and flaky.n == 3 + 6,
          "a site whose checks keep failing is dropped after 3 errors without starving the others")

    # ---- the engine's own orchestration (imported as a module so its functions can be called)
    import indexengine as ie
    db.execute("DELETE FROM bing_info")
    for host, burl in hosts.items():
        store.set_meta(db, host, bing_site=burl)
    real_creds, real_client = ie.load_credentials, bing.working_client
    ie.load_credentials = lambda: (None, ["fake-key"])
    bing.working_client = lambda keys: ThrottlingBing(base, ok=7)
    targs = ie.build_parser().parse_args(["tick"])
    n_tr, _ = ie.bing_trickle(targs, db, list(hosts), {})
    off = ie.bing_trickle(targs, db, list(hosts), {"bing_trickle": False})
    ie.load_credentials, bing.working_client = real_creds, real_client
    check(n_tr == 7 and off == (0, 0), "idle ticks trickle a few Bing crawl checks, stop at the first throttle, and can be switched off")
    config.LOCK_FILE = tmp / "run.lock"
    with ie.RunLock():
        try:
            with ie.RunLock():
                second = True
        except ie.Locked:
            second = False
        holder = ie.lock_holder()
    check(not second and holder and holder[0] == os.getpid() and not config.LOCK_FILE.exists() and ie.lock_holder() is None,
          "the run lock is exclusive while held and released afterwards")
    config.LOCK_FILE.write_text(json.dumps({"pid": 2_000_000_000, "at": util.now_iso()}), encoding="utf-8")
    try:
        with ie.RunLock():
            took_over = True
    except ie.Locked:
        took_over = False
    check(took_over and ie.lock_holder() is None, "a lock left by a crashed run (its process is gone) is taken over at once")
    config.LOCK_FILE.write_text("", encoding="utf-8")                              # a power cut left it empty
    check(ie.lock_holder() == ("?", None), "an unreadable lock is honoured for a moment (it may be being written)")
    os.utime(config.LOCK_FILE, (time.time() - 300, time.time() - 300))
    check(ie.lock_holder() is None, "an unreadable lock older than a minute is not honoured")
    config.LOCK_FILE.unlink()

    now_local = dt.datetime.now().replace(hour=12, minute=0, second=0, microsecond=0)
    due = now_local.replace(hour=10, minute=30)

    def sched(status, minutes_after_due, pid=None):
        t = (due + dt.timedelta(minutes=minutes_after_due)).astimezone(dt.timezone.utc).isoformat()
        db.execute("INSERT INTO local_runs(started_at, status, trigger, pid) VALUES(?,?,'schedule',?)", (t, status, pid))

    db.execute("DELETE FROM local_runs")
    ok = [ie.daily_due(db, "10:30", now_local.replace(hour=9)) is False, ie.daily_due(db, "10:30", now_local) is True]
    sched("failed", 1)
    ok.append(ie.daily_due(db, "10:30", now_local) is True)                        # failed 89 minutes ago: retry
    sched("failed", 85)
    ok.append(ie.daily_due(db, "10:30", now_local) is False)                       # failed 5 minutes ago: wait
    sched("failed", 50)
    ok.append(ie.daily_due(db, "10:30", now_local.replace(hour=14)) is False)      # 3 failures: give up for today
    db.execute("DELETE FROM local_runs")
    sched("running", 10, pid=2_000_000_000)                                       # "running" since 10:40, its process gone
    db.commit()
    real_log, ie.log = ie.log, lambda *a, **k: None
    try:
        with ie.RunLock():                                                        # holding the lock proves it is dead
            reaped = ie.reap_dead_runs(db, None)
    finally:
        ie.log = real_log
    ok.append(reaped == 1 and db.execute("SELECT status FROM local_runs").fetchone()[0] == "killed")
    ok.append(ie.daily_due(db, "10:30", now_local.replace(hour=11)) is False)      # 20 minutes after it started: wait
    ok.append(ie.daily_due(db, "10:30", now_local.replace(hour=11, minute=11)) is True)    # 31 minutes: run again
    db.execute("DELETE FROM local_runs")
    sched("running", 10, pid=os.getpid())                                          # this process holds the lock: alive
    db.commit()
    with ie.RunLock():
        ie.reap_dead_runs(db, None)
        ok.append(db.execute("SELECT status FROM local_runs").fetchone()[0] == "running")
        ok.append(ie.daily_due(db, "10:30", now_local.replace(hour=11)) is False)  # 20 minutes in: let it finish
    db.execute("DELETE FROM local_runs")
    db.execute("DELETE FROM alerts WHERE kind='engine_run_killed'")
    sched("ok", 1)
    ok.append(ie.daily_due(db, "10:30", now_local) is False)
    db.execute("DELETE FROM local_runs")
    db.commit()
    check(all(ok), "the daily run is retried after a failure (30 min apart, 3 tries), a run whose process died is closed "
                   f"and retried 30 minutes after it started, a live one is left alone, and none after success {ok}")

    # nothing writes to a WordPress site unless every switch allows it; undo is stopped only by a dry run or no access
    plain = ie.build_parser().parse_args(["run"])
    parsed = {f: ie.build_parser().parse_args(["run", f]) for f in ("--dry-run", "--no-submit", "--no-links", "--no-creds", "--no-wp")}
    paused_site = {"writes_paused_sites": ["a.example"]}
    check(ie.changes_allowed(plain, {}) and not any(ie.changes_allowed(a, {}) for a in parsed.values())
          and not ie.changes_allowed(plain, {"submit_paused": True})
          and not ie.changes_allowed(plain, paused_site, "a.example") and ie.changes_allowed(plain, paused_site, "b.example")
          and not ie.changes_allowed(plain, {"sites_disabled": ["a.example"]}, "a.example")
          and ie.undo_allowed(plain) and ie.undo_allowed(parsed["--no-submit"]) and ie.undo_allowed(parsed["--no-links"])
          and not any(ie.undo_allowed(parsed[f]) for f in ("--dry-run", "--no-creds", "--no-wp")),
          "site changes happen only when not paused (everything or that site), dry-run, measure-only, offline or without "
          "links; undo is stopped only by a dry run, no credentials or no WordPress")

    class NoDash:
        def link_result(self, *a, **k):
            raise AssertionError("a paused site's link must not even be reported on")

    skipped_links = ie.apply_links(db, NoDash(), {"links": [{"id": "0" * 16, "site": "gearuptofit.com", "status": "approved",
                                                              "source": "https://gearuptofit.com/a/", "target": "https://gearuptofit.com/b/",
                                                              "anchor": "x"}]}, {"sites_disabled": ["gearuptofit.com"]})
    check(skipped_links == set(), "approved links on a paused site are left alone")

    # the dashboard's pause / disabled sites stay in force when it cannot be reached
    dashboard.apply_state(db, {"url_state": [], "settings": {"sites_disabled": ["gearuptofit.com"], "submit_paused": True}})
    check(dashboard.cached_settings(db) == {"sites_disabled": ["gearuptofit.com"], "submit_paused": True},
          "the last dashboard settings are kept locally")
    try:
        ie.run(ie.build_parser().parse_args(["run", "--no-dashboard", "--site", "gearuptofit.com"]))
        skipped = None
    except ie.Skipped as e:
        skipped = str(e)
    check(skipped is not None and "gearuptofit.com" in skipped,
          "a run for a paused site is skipped, say why, and works offline from the cached settings")
    dashboard.apply_state(db, {"url_state": [], "settings": {}})
    check(dashboard.cached_settings(db) == {}, "settings the owner has cleared are not resurrected from the local copy")

    # a quick tick that crashes closes its run as failed and does not move the watermark
    store.set_meta(db, base, fresh_watermark="2026-10-01T00:00:00+00:00")
    real_changed, real_analyze = fresh.changed, brain.analyze
    fresh.changed = lambda d, s: {base: [(base + "/brand-new/", "post", "2026-10-25T12:00:00+00:00", None)]}

    def boom(*a, **k):
        raise RuntimeError("boom")

    brain.analyze, real_log = boom, ie.log
    ie.log = lambda *a, **k: None                  # the engine logs the traceback; keep it out of the test output
    db.commit()
    try:
        ie.quick(ie.build_parser().parse_args(["tick", "--no-creds", "--no-submit", "--no-dashboard"]), None, None, {})
        crashed = False
    except RuntimeError:
        crashed = True
    finally:
        fresh.changed, brain.analyze, ie.log = real_changed, real_analyze, real_log
    last = db.execute("SELECT status FROM local_runs WHERE trigger='fresh' ORDER BY rowid DESC LIMIT 1").fetchone()
    check(crashed and last and last["status"] == "failed"
          and store.get_meta(db, base)["fresh_watermark"] == "2026-10-01T00:00:00+00:00" and not config.LOCK_FILE.exists(),
          "a crashed quick tick is recorded as failed, releases the lock and leaves the watermark so nothing is lost")

    server.shutdown()
    db.close()
    util.close_log()
    if fails:
        print(f"\n{len(fails)} of {len(checks)} checks FAILED - test files kept in {tmp}")
        return 1
    shutil.rmtree(tmp, ignore_errors=True)
    print(f"\nALL {len(checks)} CHECKS PASSED")
    return 0
