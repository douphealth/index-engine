"""Missing Search Console data is not zero (engine/results.py window_complete, engine/ledger.py _traffic_cell).

An empty or cut-short Search Console answer used to score every page as 0 impressions after the change: a page that
gained looked like a collapse, and the effect estimates took it in. Now such a cell stays due, and after
ledger.TRAFFIC_GRACE days it is skipped with its reason. A traffic cell taken during a site-wide swing is counted but
left out of the effect.
"""
import datetime as dt
import json
import math
import sqlite3
import unittest
from unittest.mock import patch

from engine import crawl, ledger, results, store

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
SITE = "plants.test"


def page(n):
    return f"https://{SITE}/p{n}/"


def mkdb():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript(store.SCHEMA)
    for sql in store.MIGRATIONS:
        try:
            db.execute(sql)
        except sqlite3.OperationalError:
            pass
    db.executescript(crawl.SCHEMA)
    return db


class FakeGSC:
    """Before = windows ending before the change day; after = the others. Records whether final data was asked for."""

    def __init__(self, day, before, after):
        self.day, self.before, self.after, self.finals = day, before, after, []

    def search_pages(self, prop, start, end, final=False):
        self.finals.append(final)
        data = self.before if end < self.day else self.after
        return [{"keys": [u], "clicks": c, "impressions": i, "position": p} for u, (c, i, p) in data.items()]


class WindowCompleteTests(unittest.TestCase):
    def test_rules(self):
        before = {"a": (1, 100, 5.0), "b": (1, 100, 5.0)}
        self.assertTrue(results.window_complete(before, {"a": (1, 40, 5.0)}))        # 20% of 200: enough
        self.assertFalse(results.window_complete(before, {"a": (1, 39, 5.0)}))       # under 20%: cut short
        self.assertFalse(results.window_complete(before, {}))                         # no answer
        self.assertFalse(results.window_complete({}, {"a": (1, 40, 5.0)}))
        self.assertFalse(results.window_complete({"a": (0, 0, None)}, {"a": (0, 0, None)}))

    def test_measurement_reads_final_data_only(self):
        gsc = FakeGSC(dt.date(2026, 1, 10), {"https://x.test/": (1, 2, 3.0)}, {})
        results._pages(gsc, "p", dt.date(2026, 1, 1), dt.date(2026, 1, 5), {})
        self.assertEqual(gsc.finals, [True])


class TrafficCellTests(unittest.TestCase):
    def setUp(self):
        self.db = mkdb()
        self.addCleanup(self.db.close)
        for p in (patch.object(ledger, "log"), patch.object(results, "log")):
            p.start()
            self.addCleanup(p.stop)
        self.target = page(1)
        self.ctrl = {page(i): (10, 1000, 8.0) for i in range(10, 16)}

    def run_once(self, days_ago, after):
        t = NOW - dt.timedelta(days=days_ago)
        gsc = FakeGSC(t.date(), {self.target: (10, 1000, 8.0), **self.ctrl}, after)
        self.db.execute("INSERT OR IGNORE INTO urls(url, site) VALUES(?,?)", (self.target, SITE))
        self.db.execute("INSERT OR IGNORE INTO link_ops(id, site, source, target, anchor, status, applied_at) "
                        "VALUES('a',?,?,?,'a','applied',?)", (SITE, page(999), self.target, t.isoformat(timespec="seconds")))
        ledger.sync(self.db, NOW)
        ledger.measure(self.db, gsc, {SITE: "sc-domain:plants.test"}, cache={}, now=NOW)
        row = self.db.execute("SELECT outcomes, next_due FROM action_ledger WHERE id='link:a'").fetchone()
        return json.loads(row["outcomes"] or "{}").get("28", {}).get("google"), row["next_due"]

    def test_an_empty_answer_after_the_change_stays_due_instead_of_scoring_a_collapse(self):
        cell, next_due = self.run_once(40, {})
        self.assertIsNone(cell)
        self.assertIsNotNone(next_due)

    def test_a_cut_short_answer_stays_due(self):
        cell, _ = self.run_once(40, {self.target: (1, 50, 9.0)})          # 50 of 7000 impressions before: under 20%
        self.assertIsNone(cell)

    def test_past_the_grace_period_it_is_skipped_with_its_reason(self):
        cell, _ = self.run_once(28 + ledger.TRAFFIC_LAG + ledger.TRAFFIC_GRACE + 2, {})
        self.assertIn("skip", cell)
        self.assertIn("not scored", cell["skip"])

    def test_a_complete_answer_still_measures_and_a_page_absent_from_it_is_a_real_zero(self):
        cell, _ = self.run_once(40, dict(self.ctrl))                        # the page itself had no impressions after
        self.assertNotIn("skip", cell)
        self.assertEqual(cell["after_impr"], 0)
        self.assertLess(cell["impr_lift"], -0.9)


class SiteSwingTests(unittest.TestCase):
    def setUp(self):
        self.db = mkdb()
        self.addCleanup(self.db.close)

    def cell(self, i, log, swing):
        c = {"impr_lift": round(math.expm1(log), 3), "clicks_lift": round(math.expm1(log), 3), "pos_change": -1.0,
             "impr_log": log, "clicks_log": log, "before_impr": 50, "after_impr": 60, "n_c": 5, "site_swing": swing}
        t = (NOW - dt.timedelta(days=60 - i)).isoformat(timespec="seconds")
        self.db.execute("INSERT INTO action_ledger(id, kind, site, url, executed_at, actor, status, lead_id, baseline, "
                        "baseline_src, outcomes) VALUES(?,?,?,?,?,'unknown','live',?,?,'captured',?)",
                        (f"link:{i}", "link", SITE, page(i), t, f"link:{i}", json.dumps({"google": {"state": "indexed"}}),
                         json.dumps({"28": {"google": c}})))

    def test_swing_cells_are_counted_but_left_out_of_the_effect(self):
        for i in range(10):
            self.cell(i, 0.0, False)
        for i in range(10, 15):
            self.cell(i, 2.0, True)                                          # a site-wide surge, not the change
        imp = ledger.summary(self.db)["kinds"]["link"]["28"]["google_impr"]
        self.assertEqual(imp["n"], 10)
        self.assertEqual(imp["site_swing"], 5)
        self.assertAlmostEqual(imp["effect"], 0.0, places=3)


if __name__ == "__main__":
    unittest.main()
