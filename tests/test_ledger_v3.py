"""Index Engine 3.0 item 3: pre-intervention baselines and confounded observations (regression tests)."""
import datetime as dt
import json
import unittest

from engine import ledger
from tests.test_ledger import CRAWLED, INDEXED, NOW, LedgerCase, at, page, when


class PreChangeBaselineTests(LedgerCase):
    """A change synced within a day gets a 'captured' baseline. It must describe the page BEFORE the change."""

    def setUp(self):
        super().setUp()
        self.t = NOW - dt.timedelta(hours=6)
        self.inspected(page(1), at(5), CRAWLED)                       # Google's last look before the change
        self.link("a", page(1), self.t.isoformat(timespec="seconds"))

    def base(self):
        ledger.sync(self.db, NOW)
        return json.loads(self.db.execute("SELECT baseline FROM action_ledger WHERE id='link:a'").fetchone()[0])

    def test_an_inspection_after_the_change_is_not_the_baseline(self):
        after = at(hours=2)                                            # 4h after the change
        self.inspected(page(1), after, INDEXED)
        self.db.execute("INSERT INTO gsc(url, inspected_at, coverage) VALUES(?,?,?)", (page(1), after, INDEXED))
        g = self.base()["google"]
        self.assertEqual(g["state"], "crawled")
        self.assertEqual(g["inspected_at"], at(5))

    def test_an_inspection_before_the_change_is_kept(self):
        self.db.execute("INSERT INTO gsc(url, inspected_at, coverage) VALUES(?,?,?)", (page(1), at(5), CRAWLED))
        self.assertEqual(self.base()["google"]["state"], "crawled")

    def test_an_audit_read_after_the_change_is_not_the_baseline(self):
        self.db.execute("INSERT INTO audits(url, checked_at, status, noindex, words) VALUES(?,?,?,?,?)",
                        (page(1), at(hours=1), 200, 0, 900))
        base = self.base()
        self.assertIsNone(base["audit"])
        self.assertTrue(base["audit_after_change"])

    def test_an_audit_read_before_the_change_is_kept(self):
        self.db.execute("INSERT INTO audits(url, checked_at, status, noindex, words) VALUES(?,?,?,?,?)",
                        (page(1), at(1), 200, 1, 900))
        base = self.base()
        self.assertEqual(base["audit"]["noindex"], 1)
        self.assertNotIn("audit_after_change", base)


class ConfoundedTests(LedgerCase):
    """Clean treatment effects leave out pages that something else changed inside the measured window."""

    def setUp(self):
        super().setUp()
        for i in range(1, 7):
            self.traffic(i, 0.2)

    def cell(self, h="28", m="google_impr"):
        return ledger.summary(self.db, B=200, now=NOW)["kinds"]["link"][h][m]

    def test_a_page_saved_by_someone_else_is_left_out(self):
        out = json.loads(self.db.execute("SELECT outcomes FROM action_ledger WHERE id='link:2'").fetchone()[0])
        out["28"]["google"]["others_saved"] = True
        out["28"]["google"].update(impr_log=3.0, clicks_log=3.0)       # a large, confounded effect
        self.db.execute("UPDATE action_ledger SET outcomes=? WHERE id='link:2'", (json.dumps(out),))
        c = self.cell()
        self.assertEqual(c["n"], 5)
        self.assertEqual(c["confounded"], 1)
        self.assertAlmostEqual(c["effect"], round(__import__("math").expm1(0.2), 4), places=3)

    def test_another_engine_change_inside_the_window_is_left_out(self):
        self.db.execute("INSERT INTO action_ledger(id, kind, site, url, executed_at, actor, status, lead_id, baseline, "
                        "baseline_src, outcomes) VALUES('cleanup:x','cleanup',?,?,?,'unknown','live','cleanup:x','{}',"
                        "'captured','{}')", ("plants.test", page(3), when(3 + 10)))
        c = self.cell()
        self.assertEqual((c["n"], c["confounded"]), (5, 1))

    def test_a_change_after_the_horizon_does_not_confound_it(self):
        self.db.execute("INSERT INTO action_ledger(id, kind, site, url, executed_at, actor, status, lead_id, baseline, "
                        "baseline_src, outcomes) VALUES('cleanup:x','cleanup',?,?,?,'unknown','live','cleanup:x','{}',"
                        "'captured','{}')", ("plants.test", page(3), when(3 + 40)))
        c = self.cell()
        self.assertEqual((c["n"], c["confounded"]), (6, 0))

    def test_rows_folded_into_the_same_lead_do_not_confound_it(self):
        self.db.execute("INSERT INTO action_ledger(id, kind, site, url, executed_at, actor, status, lead_id, baseline, "
                        "baseline_src, outcomes) VALUES('link:3b','link',?,?,?,'unknown','live','link:3','{}',"
                        "'captured','{}')", ("plants.test", page(3), when(3 + 5)))
        self.assertEqual(self.cell()["confounded"], 0)


if __name__ == "__main__":
    unittest.main()
