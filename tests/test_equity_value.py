"""Index Engine 3.0 item 9: 16-month search equity counts in page value and in the ranked work (regression tests)."""
import unittest

from engine import submit, triage, value
from tests.test_equity_v3 import S, U, audit, equity_page, new_db


class ValueScoreTests(unittest.TestCase):
    def test_a_page_that_earned_clicks_before_is_worth_more_than_one_that_never_did(self):
        lost = {"kind": "post", "gsc_clicks": 0, "eq_clicks": 160, "eq_impr": 4000, "eq_start": "2025-08-01",
                "eq_end": "2026-11-28"}
        never = {"kind": "post", "gsc_clicks": 0}
        self.assertGreater(triage.value_score(lost), triage.value_score(never))

    def test_history_the_page_still_earns_adds_nothing(self):
        steady = {"kind": "post", "gsc_clicks": 30, "gsc_impr": 900, "eq_clicks": 160, "eq_impr": 4800,
                  "eq_start": "2025-08-01", "eq_end": "2026-11-28"}       # ~30 per 90 days: the same rate as now
        now_only = {"kind": "post", "gsc_clicks": 30, "gsc_impr": 900}
        self.assertEqual(triage.value_score(steady), triage.value_score(now_only))


class JoinedRowsTests(unittest.TestCase):
    def setUp(self):
        self.db = new_db()
        for p, clicks in (("lost", 200), ("never", 0)):
            self.db.execute("INSERT INTO urls(url, site, kind, in_sitemap, lastmod) VALUES(?,?,'post',1,NULL)", (U(p), S))
            audit(self.db, U(p))
            self.db.execute("UPDATE audits SET robots_bing=1, words=500 WHERE url=?", (U(p),))
            if clicks:
                equity_page(self.db, p, clicks=clicks, impr=5000)
        self.db.execute("UPDATE page_equity SET start='2025-08-01', end='2026-11-28'")
        self.db.execute("UPDATE audits SET words=900 WHERE url=?", (U("never"),))   # wins every tie without history

    def test_triage_stores_the_value_with_the_history(self):
        triage.run(self.db, [S], with_manual=False)
        v = {r["url"]: r["value"] for r in self.db.execute("SELECT url, value FROM triage")}
        self.assertGreater(v[U("lost")], v[U("never")])

    def test_submissions_go_out_for_the_page_with_lost_equity_first(self):
        rows = submit.indexable_rows(self.db, S)
        order = [u for u, _ in submit.due(self.db, rows, "indexnow")]
        self.assertEqual(order[0], U("lost"))


class RankedEquityTests(unittest.TestCase):
    def test_an_equity_page_out_of_search_is_ranked_work_with_its_own_history(self):
        db = new_db()
        equity_page(db, "gone", clicks=240, impr=6000)
        db.execute("UPDATE page_equity SET start='2025-08-01', end='2026-11-28'")
        audit(db, U("gone"), status=404)
        items = value.equity_items(db, [S])
        self.assertEqual(len(items), 1)
        it = items[0]
        self.assertEqual((it["kind"], it["url"], it["state"]), ("recover_equity", U("gone"), "gone"))
        self.assertTrue(0 < it["clicks_lo"] < it["gain"] < it["clicks_hi"])
        self.assertAlmostEqual(it["gain"], round(240 * 28 / 485, 2), places=1)
        ranked = value.rank({S: {}}, [], {}, equity=items)
        self.assertEqual(ranked["clicks"][0]["kind"], "recover_equity")
        self.assertIsNone(ranked["clicks"][0]["money"])

    def test_a_page_still_in_search_is_not_listed(self):
        db = new_db()
        equity_page(db, "fine", clicks=240, impr=6000)
        audit(db, U("fine"))
        self.assertEqual(value.equity_items(db, [S]), [])


if __name__ == "__main__":
    unittest.main()
