"""Index Engine 3.0 item 4: a URL is submitted only on fresh evidence that it is indexable (regression tests)."""
import datetime as dt
import sqlite3
import unittest

from engine import config, store, submit

SITE = "plants.test"
NOW = dt.datetime.now(dt.timezone.utc)


def iso(days=0, hours=0):
    return (NOW - dt.timedelta(days=days, hours=hours)).isoformat(timespec="seconds")


class FreshEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript(store.SCHEMA)
        for m in store.MIGRATIONS:
            self.db.execute(m)
        self.addCleanup(self.db.close)

    def page(self, n, checked_at, lastmod=None, lastmod_at_check=None, canonical="self"):
        url = f"https://{SITE}/p{n}/"
        self.db.execute("INSERT INTO urls(url, site, kind, lastmod, in_sitemap) VALUES(?,?,'post',?,1)", (url, SITE, lastmod))
        self.db.execute("INSERT INTO audits(url, checked_at, lastmod_at_check, status, hops, noindex, robots_google, "
                        "robots_bing, words, canonical_state) VALUES(?,?,?,200,0,0,1,1,500,?)",
                        (url, checked_at, lastmod_at_check, canonical))
        return url

    def urls(self):
        return {r["url"] for r in submit.indexable_rows(self.db, SITE)}

    def test_a_fresh_audit_of_the_current_version_is_submitted(self):
        u = self.page(1, iso(1), lastmod=iso(3), lastmod_at_check=iso(3))
        self.assertEqual(self.urls(), {u})

    def test_an_audit_older_than_the_evidence_window_is_not(self):
        self.page(1, iso(config.SUBMIT_EVIDENCE_DAYS + 1), lastmod=iso(40), lastmod_at_check=iso(40))
        self.assertEqual(self.urls(), set())

    def test_an_audit_of_an_earlier_version_is_not(self):
        self.page(1, iso(1), lastmod=iso(hours=2), lastmod_at_check=iso(5))      # the page changed after the read
        self.assertEqual(self.urls(), set())

    def test_an_audit_without_a_stamp_is_not(self):
        self.page(1, None)
        self.assertEqual(self.urls(), set())

    def test_an_older_audit_row_without_lastmod_at_check_falls_back_to_the_times(self):
        ok = self.page(1, iso(1), lastmod=iso(3))
        self.page(2, iso(1), lastmod=iso(hours=1))
        self.assertEqual(self.urls(), {ok})

    def test_held_back_pages_are_counted(self):
        self.page(1, iso(30))
        self.page(2, iso(1))
        self.assertEqual(submit.stale_evidence(self.db, SITE), 1)


if __name__ == "__main__":
    unittest.main()
