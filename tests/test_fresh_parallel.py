"""The fresh check reads its sites side by side (engine/fresh.py changed): at most config.WP_WORKERS at once, one request
per site in flight, the database on the calling thread only, and the same answer, meta, alerts and log as one by one.

The database is an in-memory SQLite connection with check_same_thread=True, so any use of it from a worker raises."""
import sqlite3
import threading
import time
import unittest
from collections import Counter
from unittest.mock import patch
from urllib.parse import urlsplit

from engine import config, fresh, store, util

WM = "2026-11-01T00:00:00+00:00"
NOW = "2026-12-03T10:00:00+00:00"
# A real, recent sitemap-check time, taken once: both runs of a scenario must see the same stored value, and
# the engine judges "not due yet" against the real clock (FRESH_SITEMAP_MINUTES).
RECENT = util.now_iso()
NS = "http://www.sitemaps.org/schemas/sitemap/0.9"


class Resp:
    def __init__(self, status=200, data=None, body="", etag=None):
        self.status_code, self._data, self.content = status, data, body.encode()
        self.headers = {"Content-Type": "application/json"} if data is not None else {}
        if etag:
            self.headers["ETag"] = etag

    def json(self):
        return self._data


def post(host, slug, modified):
    return {"link": f"https://{host}/{slug}/", "modified_gmt": modified, "date_gmt": modified}


def urlset(*urls):
    return f'<urlset xmlns="{NS}">' + "".join(f"<url><loc>{u}</loc></url>" for u in urls) + "</urlset>"


class Web:
    """Answers by (host, kind): kind is 'posts' or 'pages' for the WordPress listing, 'sitemap' for a sitemap. An answer
    is a Resp, an Exception (raised) or a callable. Records requests in flight overall and per host."""

    def __init__(self, answers, delay=0.0):
        self.answers, self.delay = answers, delay
        self.lock = threading.Lock()
        self.now, self.peak, self.host_now, self.host_peak = 0, 0, Counter(), Counter()
        self.calls = []

    def get(self, url, timeout=None, params=None, headers=None, **kw):
        host = urlsplit(url).netloc
        kind = "sitemap" if url.endswith(".xml") else url.rsplit("/", 1)[-1]
        with self.lock:
            self.calls.append((host, kind, threading.get_ident()))
            self.now += 1
            self.host_now[host] += 1
            self.peak = max(self.peak, self.now)
            self.host_peak[host] = max(self.host_peak[host], self.host_now[host])
        try:
            if self.delay:
                time.sleep(self.delay)
            answer = self.answers.get((host, kind), Resp(data=[]))
            if isinstance(answer, Exception):
                raise answer
            return answer() if callable(answer) else answer
        finally:
            with self.lock:
                self.now -= 1
                self.host_now[host] -= 1


class FreshParallel(unittest.TestCase):
    def setUp(self):
        self.lines = []
        for target, name, value in ((util, "_to_file", self.lines.append), (util, "print", lambda *a, **k: None),
                                    (fresh, "now_iso", lambda: NOW)):
            p = patch.object(target, name, value, create=(name == "print"))
            p.start()
            self.addCleanup(p.stop)

    def new_db(self):
        db = sqlite3.connect(":memory:", check_same_thread=True)
        db.row_factory = sqlite3.Row
        db.executescript(store.SCHEMA)
        for migration in store.MIGRATIONS:
            db.execute(migration)
        self.addCleanup(db.close)
        return db

    def wp_sites(self, db, n):
        sites = [f"wp{i}.test" for i in range(n)]
        for s in sites:
            store.set_meta(db, s, wp=True, base=f"https://{s}", fresh_watermark=WM)
        db.commit()
        return sites

    def changed(self, db, sites, web, workers):
        with patch.object(fresh, "get", web.get), patch.object(config, "WP_WORKERS", workers):
            return fresh.changed(db, sites)

    def test_wordpress_sites_are_read_four_at_a_time_one_request_per_site(self):
        db = self.new_db()
        sites = self.wp_sites(db, 8)
        web = Web({(s, "posts"): Resp(data=[post(s, "new", "2026-11-02T00:00:00")]) for s in sites}, delay=0.2)
        t0 = time.perf_counter()
        got = self.changed(db, sites, web, 4)
        elapsed = time.perf_counter() - t0
        # One by one this takes 8 sites x 2 requests x 0.2 s = 3.2 s; four at a time about 0.8 s. The bound leaves room for
        # a busy PC (the self-update runs this suite), and the peak counts below prove the overlap exactly.
        self.assertLess(elapsed, 2.8, "one by one this takes 8 sites x 2 requests x 0.2 s = 3.2 s")
        self.assertEqual(len(web.calls), 16)
        self.assertLessEqual(web.peak, 4)
        self.assertGreaterEqual(web.peak, 2)
        self.assertEqual(max(web.host_peak.values()), 1, "one request per site in flight")
        self.assertEqual(list(got), sites, "the answer keeps the sites' order")
        self.assertEqual(got[sites[0]], [(f"https://{sites[0]}/new/", "post", "2026-11-02T00:00:00+00:00",
                                          "2026-11-02T00:00:00")])
        self.assertNotIn(threading.get_ident(), {t for _, _, t in web.calls}, "the reads ran on workers")

    def scenario(self, workers):
        """WordPress and sitemap sites in every state the check knows; returns everything it leaves behind."""
        db = self.new_db()
        wp = ["changed.test", "fresh-start.test", "failing.test", "quiet.test", "flaky-pages.test"]
        for s in wp:
            store.set_meta(db, s, wp=True, base=f"https://{s}", fresh_watermark=WM)
        store.set_meta(db, "fresh-start.test", fresh_watermark=None)
        store.set_meta(db, "quiet.test", fresh_failures=2)
        store.set_meta(db, "failing.test", fresh_failures=5)
        store.set_meta(db, "changed.test", fresh_retry=[["https://changed.test/again/", "post", WM, None,
                                                         "2000-01-01T00:00:00+00:00", 1],
                                                        ["https://changed.test/later/", "post", WM, None,
                                                         "2999-01-01T00:00:00+00:00", 1]])
        sm = ["new-page.test", "not-due.test", "down.test", "unchanged.test"]
        waiting = [["https://down.test/w/", "page", WM, None]]
        for s in sm:
            store.set_meta(db, s, wp=False, base=f"https://{s}", sitemap_roots=[f"https://{s}/sitemap.xml"])
        store.set_meta(db, "not-due.test", fresh_sitemap_at=RECENT,
                       fresh_sitemap_pending={"validators": None, "items": [["https://not-due.test/w/", "page", WM, None]]})
        store.set_meta(db, "down.test", fresh_sitemap_pending={"validators": None, "items": waiting})
        store.set_meta(db, "unchanged.test", fresh_failures=1, fresh_sitemap_sha1={})
        db.execute("INSERT INTO urls(url, site, in_sitemap) VALUES('https://unchanged.test/old/', 'unchanged.test', 1)")
        db.commit()
        web = Web({("changed.test", "posts"): Resp(data=[post("changed.test", "a", "2026-11-05T00:00:00"),
                                                        post("changed.test", "older", "2026-10-30T00:00:00")]),
                   ("changed.test", "pages"): Resp(data=[post("changed.test", "b", "2026-11-04T00:00:00")]),
                   ("failing.test", "posts"): Resp(500),
                   ("flaky-pages.test", "posts"): Resp(data=[post("flaky-pages.test", "p", "2026-11-05T00:00:00")]),
                   ("flaky-pages.test", "pages"): ConnectionError("reset"),
                   ("new-page.test", "sitemap"): Resp(body=urlset("https://new-page.test/n/"), etag='"e1"'),
                   ("down.test", "sitemap"): TimeoutError("timed out"),
                   ("unchanged.test", "sitemap"): Resp(body=urlset("https://unchanged.test/old/"), etag='"e2"')},
                  delay=0.01)
        sites = wp + sm
        got = self.changed(db, sites, web, workers)
        metas = {s: store.get_meta(db, s) for s in sites}
        alerts = [tuple(r) for r in db.execute("SELECT site, kind, severity, message FROM alerts ORDER BY id")]
        return list(got.items()), metas, alerts, list(self.lines), web

    def test_one_worker_and_four_leave_the_same_answer_meta_alerts_and_log(self):
        one = self.scenario(1)
        self.lines.clear()
        four = self.scenario(4)
        self.assertEqual(one[0], four[0])
        self.assertEqual(one[1], four[1])
        for s, meta in four[1].items():
            for k in ("fresh_failures", "fresh_watermark", "fresh_sitemap_at", "fresh_sitemap_pending"):
                self.assertEqual(meta.get(k), one[1][s].get(k), (s, k))
        self.assertEqual(one[2], four[2])
        self.assertEqual(one[3], four[3], "the log reads the same, in the sites' order")
        self.assertGreater(four[4].peak, 1)
        got, metas, alerts, lines, _ = four
        answer = dict(got)
        self.assertEqual([s for s, _ in got], ["changed.test", "new-page.test", "not-due.test", "down.test"])
        self.assertEqual([x[0] for x in answer["changed.test"]],
                         ["https://changed.test/a/", "https://changed.test/b/", "https://changed.test/again/"])
        self.assertEqual(metas["failing.test"]["fresh_failures"], 6)
        self.assertEqual(metas["flaky-pages.test"]["fresh_failures"], 1)
        self.assertEqual(metas["quiet.test"]["fresh_failures"], 0)
        self.assertEqual(metas["unchanged.test"]["fresh_failures"], 0)
        self.assertEqual(metas["fresh-start.test"]["fresh_watermark"], NOW)
        self.assertEqual(metas["new-page.test"]["fresh_sitemap_pending"]["items"],
                         [["https://new-page.test/n/", "page", NOW, None]])
        self.assertEqual(metas["unchanged.test"]["fresh_sitemap_etag"], {"https://unchanged.test/sitemap.xml": '"e2"'})
        self.assertEqual(alerts, [("failing.test", "fresh_site_unreachable", "warn",
                                   "failing.test has not answered the fresh check for an hour; its new posts wait")])
        self.assertIn("[fresh] down.test: sitemap check failed (TimeoutError: timed out); tried again at the next check",
                      lines)
        self.assertTrue(any(line.startswith("[fresh] failing.test: posts page 1 failed") for line in lines))

    def test_a_failing_pages_listing_costs_only_that_site(self):
        db = self.new_db()
        sites = self.wp_sites(db, 3)
        bad = sites[1]
        answers = {(s, "posts"): Resp(data=[post(s, "x", "2026-11-02T00:00:00")]) for s in sites}
        answers[(bad, "pages")] = OSError("connection reset")
        web = Web(answers)
        for tick in range(1, fresh.UNREACHABLE_AFTER + 1):
            got = self.changed(db, sites, web, 4)
            self.assertEqual(list(got), [sites[0], sites[2]], "the other sites still return their items")
            self.assertEqual(store.get_meta(db, bad)["fresh_failures"], tick)
            n = db.execute("SELECT COUNT(*) FROM alerts WHERE kind='fresh_site_unreachable' AND site=?", (bad,)).fetchone()
            self.assertEqual(n[0], 0 if tick < fresh.UNREACHABLE_AFTER else 1)
        self.changed(db, sites, web, 4)
        n = db.execute("SELECT COUNT(*) FROM alerts WHERE kind='fresh_site_unreachable'").fetchone()[0]
        self.assertEqual(n, 1, "exactly one alert")

    def test_a_sitemap_root_that_raises_keeps_its_waiting_pages_and_its_stamp(self):
        db = self.new_db()
        site, root = "down.test", "https://down.test/sitemap.xml"
        waiting = [["https://down.test/w/", "page", WM, None]]
        store.set_meta(db, site, wp=False, base=f"https://{site}", sitemap_roots=[root],
                       fresh_sitemap_at="2026-12-01T00:00:00+00:00",
                       fresh_sitemap_pending={"validators": None, "items": waiting})
        others = self.wp_sites(db, 2)
        events, real_set_meta = [], store.set_meta

        def set_meta(d, s, **kw):
            events.append(("set_meta", s, tuple(sorted(kw)), threading.get_ident()))
            return real_set_meta(d, s, **kw)

        def refuse():
            events.append(("get", root, threading.get_ident()))
            raise ConnectionError("refused")
        web = Web({(site, "sitemap"): refuse})
        with patch.object(store, "set_meta", set_meta):
            got = self.changed(db, others + [site], web, 4)
        self.assertEqual(got, {site: [tuple(waiting[0])]})
        self.assertEqual(store.get_meta(db, site)["fresh_sitemap_at"], NOW)
        self.assertEqual(store.get_meta(db, site)["fresh_sitemap_pending"]["items"], waiting)
        stamp = events.index(("set_meta", site, ("fresh_sitemap_at",), threading.get_ident()))
        read = next(i for i, e in enumerate(events) if e[0] == "get")
        self.assertLess(stamp, read, "the stamp is written before the sitemap is read")
        self.assertNotEqual(events[read][2], threading.get_ident())
        self.assertTrue(all(e[3] == threading.get_ident() for e in events if e[0] == "set_meta"))
        self.assertIn("[fresh] down.test: sitemap check failed (ConnectionError: refused); tried again at the next check",
                      self.lines)

    def test_an_unexpected_wordpress_error_is_raised_after_the_other_sites_results_are_kept(self):
        """EC10: the due sitemap sites are stamped when planned; a WordPress result that re-raised (a non-dict item in
        the REST list) dropped the later sites' results, so their new pages waited FRESH_SITEMAP_MINUTES for nothing."""
        db = self.new_db()
        bad = self.wp_sites(db, 1)[0]
        site, root = "maps.test", "https://maps.test/sitemap.xml"
        store.set_meta(db, site, wp=False, base=f"https://{site}", sitemap_roots=[root], fresh_sitemap_at="2026-12-01T00:00:00+00:00")
        web = Web({(bad, "posts"): Resp(data=["not a post"]),
                   (site, "sitemap"): Resp(body=urlset("https://maps.test/new-page/"))})
        with self.assertRaises(AttributeError):
            self.changed(db, [bad, site], web, 4)
        meta = store.get_meta(db, site)
        self.assertEqual(meta["fresh_sitemap_at"], NOW)
        self.assertEqual([x[0] for x in (meta.get("fresh_sitemap_pending") or {}).get("items") or []],
                         ["https://maps.test/new-page/"], "the sitemap site's new page is kept for the next check")
        with patch.object(fresh, "get", web.get):
            self.assertEqual([x[0] for x in fresh.changed(db, [site])[site]], ["https://maps.test/new-page/"])


if __name__ == "__main__":
    unittest.main()
