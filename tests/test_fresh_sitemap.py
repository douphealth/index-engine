"""New pages on sites without WordPress are found between daily runs from their sitemaps (engine/fresh.py).

Before: the fresh check used the WordPress REST API only, so the 14 Cloudflare sites' 250-450 new URLs a day waited for
the next daily run. Now each such site gets at most one conditional sitemap request an hour (ETag / Last-Modified, or a
hash of the body), and only a changed sitemap is read. The metered tenderatlas.shop pays one request an hour."""
import datetime as dt
import sqlite3
import unittest
from unittest.mock import patch

from engine import audit, config, fresh, store

SITE = "shop.example"
BASE = "https://" + SITE
ROOT = BASE + "/sitemap.xml"
NS = "http://www.sitemaps.org/schemas/sitemap/0.9"


def urlset(*entries):
    return (f'<urlset xmlns="{NS}">' + "".join(
        f"<url><loc>{u}</loc>" + (f"<lastmod>{lm}</lastmod>" if lm else "") + "</url>" for u, lm in entries) + "</urlset>")


def index(*entries):
    return (f'<sitemapindex xmlns="{NS}">' + "".join(
        f"<sitemap><loc>{u}</loc>" + (f"<lastmod>{lm}</lastmod>" if lm else "") + "</sitemap>" for u, lm in entries)
        + "</sitemapindex>")


class Resp:
    def __init__(self, status=200, body="", etag=None, modified=None):
        self.status_code, self.content = status, body.encode()
        self.headers = {k: v for k, v in (("ETag", etag), ("Last-Modified", modified)) if v}


class Server:
    """{url: Resp or Exception}; records every request with its conditional headers."""

    def __init__(self, pages):
        self.pages, self.requests = pages, []

    def get(self, url, timeout=None, headers=None, **kw):
        self.requests.append((url, dict(headers or {})))
        answer = self.pages[url]
        if isinstance(answer, Exception):
            raise answer
        if answer.status_code == 200 and headers and headers.get("If-None-Match") == answer.headers.get("ETag"):
            return Resp(304)
        return answer


class FreshSitemap(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript(store.SCHEMA)
        for migration in store.MIGRATIONS:
            self.db.execute(migration)
        self.known = [BASE + f"/p{i}/" for i in range(3)]
        self.db.executemany("INSERT INTO urls(url, site, in_sitemap, lastmod) VALUES(?,?,1,?)",
                            [(u, SITE, "2026-11-01T00:00:00+00:00") for u in self.known])
        store.set_meta(self.db, SITE, wp=False, base=BASE, sitemap_roots=[ROOT])
        self.db.commit()
        for name, value in (("log", lambda *a, **k: None), ("_sleep", lambda s: None)):
            p = patch.object(fresh, name, value)
            p.start()
            self.addCleanup(p.stop)

    def serve(self, pages):
        server = Server(pages)
        p = patch.object(fresh, "get", server.get)
        p.start()
        self.addCleanup(p.stop)
        return server

    def later(self, minutes=61):
        """As if `minutes` had passed since the last sitemap check."""
        at = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=minutes)).isoformat()
        store.set_meta(self.db, SITE, fresh_sitemap_at=at)

    def meta(self):
        return store.get_meta(self.db, SITE)

    def test_one_new_url_is_returned_and_the_etag_is_kept_after_processing(self):
        new = BASE + "/brand-new/"
        server = self.serve({ROOT: Resp(body=urlset(*[(u, None) for u in self.known], (new, "2026-11-30T09:00:00Z")),
                                        etag='"v2"', modified="Sun, 30 Nov 2026 09:00:00 GMT")})
        store.set_meta(self.db, SITE, fresh_sitemap_etag={ROOT: '"v1"'})
        changes = fresh.changed(self.db, [SITE])
        self.assertEqual(changes, {SITE: [(new, "page", "2026-11-30T09:00:00+00:00", None)]})
        self.assertEqual(server.requests, [(ROOT, {"If-None-Match": '"v1"'})])
        self.assertEqual(self.meta()["fresh_sitemap_etag"], {ROOT: '"v1"'}, "the new ETag waits until the site is processed")
        with patch.object(audit, "fetch_page", return_value={"status": 200, "error": None}), patch.object(audit, "save"):
            self.assertEqual(fresh.ingest(self.db, changes), [new])
        row = self.db.execute("SELECT in_sitemap, in_wp FROM urls WHERE url=?", (new,)).fetchone()
        self.assertEqual(tuple(row), (1, 0), "a page found in the sitemap is recorded as listed there, not in WordPress")
        fresh.acknowledge(self.db, changes)
        meta = self.meta()
        self.assertEqual(meta["fresh_sitemap_etag"], {ROOT: '"v2"'})
        self.assertEqual(meta["fresh_sitemap_lastmod"], {ROOT: "Sun, 30 Nov 2026 09:00:00 GMT"})
        self.assertIsNone(meta["fresh_sitemap_pending"])

    def test_an_unchanged_etag_fetches_no_pages_and_finds_nothing(self):
        server = self.serve({ROOT: Resp(body=urlset((BASE + "/brand-new/", None)), etag='"v1"')})
        store.set_meta(self.db, SITE, fresh_sitemap_etag={ROOT: '"v1"'})
        with patch.object(audit, "fetch_page") as fetch:
            self.assertEqual(fresh.changed(self.db, [SITE]), {})
            fetch.assert_not_called()
        self.assertEqual(server.requests, [(ROOT, {"If-None-Match": '"v1"'})])

    def test_the_same_body_without_validators_is_unchanged(self):
        body = urlset((BASE + "/brand-new/", None))
        server = self.serve({ROOT: Resp(body=body)})
        self.assertEqual(len(fresh.changed(self.db, [SITE])[SITE]), 1)
        fresh.acknowledge(self.db, {SITE: []})
        self.assertTrue(self.meta()["fresh_sitemap_sha1"][ROOT])
        self.later()
        self.db.execute("DELETE FROM urls WHERE url=?", (BASE + "/brand-new/",))   # would be new again if it were read
        self.assertEqual(fresh.changed(self.db, [SITE]), {})
        self.assertEqual(len(server.requests), 2)

    def test_at_most_one_request_an_hour(self):
        server = self.serve({ROOT: Resp(body=urlset(), etag='"v1"')})
        fresh.changed(self.db, [SITE])
        fresh.changed(self.db, [SITE])
        self.later(30)
        fresh.changed(self.db, [SITE])
        self.assertEqual(len(server.requests), 1)
        self.later(config.FRESH_SITEMAP_MINUTES + 1)
        fresh.changed(self.db, [SITE])
        self.assertEqual(len(server.requests), 2)

    def test_a_failed_sitemap_request_keeps_the_old_etag(self):
        server = self.serve({ROOT: OSError("connection reset")})
        store.set_meta(self.db, SITE, fresh_sitemap_etag={ROOT: '"v1"'})
        self.assertEqual(fresh.changed(self.db, [SITE]), {})
        self.assertEqual(self.meta()["fresh_sitemap_etag"], {ROOT: '"v1"'})
        server.pages[ROOT] = Resp(body=urlset((BASE + "/brand-new/", None)), etag='"v2"')
        self.later()
        self.assertEqual([u for u, *_ in fresh.changed(self.db, [SITE])[SITE]], [BASE + "/brand-new/"])
        self.assertEqual(server.requests[-1], (ROOT, {"If-None-Match": '"v1"'}), "the next check starts from the old ETag")

    def test_a_site_that_fails_processing_keeps_its_old_etag_and_its_pages_come_back(self):
        new = BASE + "/brand-new/"
        server = self.serve({ROOT: Resp(body=urlset((new, None)), etag='"v2"')})
        store.set_meta(self.db, SITE, fresh_sitemap_etag={ROOT: '"v1"'})
        changes = fresh.changed(self.db, [SITE])
        with patch.object(audit, "fetch_page", return_value={"status": 503, "error": None}):
            self.assertEqual(fresh.ingest(self.db, changes), [])
        self.assertEqual(changes, {})
        fresh.acknowledge(self.db, changes)
        self.assertEqual(self.meta()["fresh_sitemap_etag"], {ROOT: '"v1"'})
        again = fresh.changed(self.db, [SITE])                  # the next tick, within the hour: no new request
        self.assertEqual([u for u, *_ in again[SITE]], [new])
        self.assertEqual(len(server.requests), 1)

    def test_a_newer_lastmod_marks_a_known_page_updated(self):
        self.serve({ROOT: Resp(body=urlset((self.known[0], "2026-11-29T00:00:00+00:00"),
                                           (self.known[1], "2026-11-01T00:00:00+00:00"), (self.known[2], None)))})
        got = fresh.changed(self.db, [SITE])
        self.assertEqual([u for u, *_ in got[SITE]], [self.known[0]])

    def test_untrusted_lastmod_values_never_mark_pages_updated(self):
        store.set_meta(self.db, SITE, lastmod_health={"checked": 100, "missing": 0, "uniform": 1.0})
        self.serve({ROOT: Resp(body=urlset((self.known[0], "2026-11-29T00:00:00+00:00")))})
        self.assertEqual(fresh.changed(self.db, [SITE]), {})

    def test_an_index_is_followed_only_into_changed_children_five_at_a_time(self):
        kids = [BASE + f"/sitemap-{i}.xml" for i in range(8)]
        pages = {ROOT: Resp(body=index(*[(k, "2026-11-30" if i else "2026-11-01") for i, k in enumerate(kids)]), etag='"i2"')}
        for i, k in enumerate(kids):
            pages[k] = Resp(body=urlset((BASE + f"/new-{i}/", None)))
        server = self.serve(pages)
        store.set_meta(self.db, SITE, fresh_sitemap_listed={kids[0]: "2026-11-01"}, fresh_sitemap_etag={ROOT: '"i1"'})
        got = fresh.changed(self.db, [SITE])
        read = [u for u, _ in server.requests]
        self.assertEqual(read, [ROOT] + kids[1:6], "an unchanged child is skipped; at most 5 children per check")
        self.assertEqual(sorted(u for u, *_ in got[SITE]), sorted(BASE + f"/new-{i}/" for i in range(1, 6)))
        fresh.acknowledge(self.db, got)
        self.assertEqual(self.meta()["fresh_sitemap_etag"], {ROOT: '"i1"'}, "the index is read again for the rest")
        self.later()
        got = fresh.changed(self.db, [SITE])
        self.assertEqual([u for u, _ in server.requests[6:]], [ROOT] + kids[6:])
        self.assertEqual(sorted(u for u, *_ in got[SITE]), [BASE + "/new-6/", BASE + "/new-7/"])
        fresh.acknowledge(self.db, got)
        self.assertEqual(self.meta()["fresh_sitemap_etag"], {ROOT: '"i2"'})

    def test_an_index_without_lastmod_reads_every_child_over_the_checks(self):
        """net-5: with no <lastmod> in the index every child is a candidate; the 5-child budget must walk on to child 6
        and 7 instead of reading the same first five at every check."""
        kids = [BASE + f"/sitemap-{i}.xml" for i in range(1, 8)]
        pages = {ROOT: Resp(body=index(*[(k, None) for k in kids]))}
        for i, k in enumerate(kids, 1):
            pages[k] = Resp(body=urlset(*([(self.known[0], None)] + ([(BASE + "/brand-new/", None)] if i == 7 else []))))
        server = self.serve(pages)
        found = []
        for _ in range(3):
            self.later()
            got = fresh.changed(self.db, [SITE])
            found += [u for u, *_ in got.get(SITE, [])]
            fresh.acknowledge(self.db, got)
        self.assertIn(BASE + "/brand-new/", found)
        self.assertEqual({u for u, _ in server.requests}, {ROOT, *kids})

    def test_new_pages_are_capped_per_tick_and_the_rest_come_next_time(self):
        new = [(BASE + f"/n{i:03d}/", None) for i in range(130)]
        self.serve({ROOT: Resp(body=urlset(*new), etag='"v2"')})
        got = fresh.changed(self.db, [SITE])
        self.assertEqual(len(got[SITE]), fresh.SITEMAP_ITEMS_DEFAULT)
        with patch.object(audit, "fetch_page", return_value={"status": 200, "error": None}), patch.object(audit, "save"):
            fresh.ingest(self.db, got)
        fresh.acknowledge(self.db, got)
        self.assertNotIn("fresh_sitemap_etag", {k for k, v in self.meta().items() if v}, "capped: not marked as read")
        self.later()
        self.assertEqual(len(fresh.changed(self.db, [SITE])[SITE]), 30)

    def test_a_site_with_no_known_sitemap_is_left_to_the_daily_run(self):
        store.set_meta(self.db, SITE, sitemap_roots=[])
        server = self.serve({})
        self.assertEqual(fresh.changed(self.db, [SITE]), {})
        self.assertEqual(server.requests, [])


if __name__ == "__main__":
    unittest.main()
