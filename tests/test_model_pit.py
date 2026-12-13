# -*- coding: utf-8 -*-
"""Point-in-time features for the out-of-time evaluation (temporal-leakage repair, 2026-12-13): inputs recorded only
when they change, read strictly before the cut, and a leaky input (Bing demand that exists because the page got
indexed after the cut) no longer inflates the evaluation."""
import random
import sqlite3
import unittest

import numpy as np

from engine import model, modeleval as me


def rec(url, site, raw_over=None, age=200.0):
    raw = {"site_rate": 0.3, "inl_all": 2, "inl_body": 1, "inl_indexed": 0, "words": 900, "near_dup": 0, "thin": 0,
           "trust": 0, "bing_impr": 0, "bing_click": 0, "age": age, "depth": 1, "in_sitemap": 1, "is_post": 1,
           "pagerank": 1.0, "click_depth": 2}
    raw.update(raw_over or {})
    return {"url": url, "site": site, "bucket": "UNKNOWN_TO_GOOGLE", "raw": raw}


class Snapshots(unittest.TestCase):
    def test_only_changes_are_recorded_and_reads_stop_before_the_cut(self):
        db = sqlite3.connect(":memory:")
        a = rec("https://s.example/a/", "s.example")
        self.assertEqual(model.snapshot_features(db, [a], "2026-11-01"), 1)
        self.assertEqual(model.snapshot_features(db, [a], "2026-11-02"), 0)          # unchanged: nothing written
        b = rec("https://s.example/a/", "s.example", {"words": 1500, "bing_impr": 40})
        self.assertEqual(model.snapshot_features(db, [b], "2026-11-10"), 1)
        self.assertEqual(model.features_asof(db, "2026-11-10")["https://s.example/a/"]["words"], 900)  # same day: not yet
        self.assertEqual(model.features_asof(db, "2026-11-11")["https://s.example/a/"]["words"], 1500)
        self.assertEqual(model.features_asof(db, "2026-11-01"), {})
        self.assertEqual(model.features_asof(sqlite3.connect(":memory:"), "2026-11-01"), {})  # no table yet

    def test_a_page_without_a_snapshot_reads_bing_demand_as_none(self):
        raw = model.pit_raw({"bing_impr": 500, "bing_click": 1, "words": 10}, "u", {})
        self.assertEqual((raw["bing_impr"], raw["bing_click"], raw["words"]), (0, 0, 10))


class Leakage(unittest.TestCase):
    def test_post_cut_bing_demand_no_longer_inflates_the_out_of_time_score(self):
        """Today, every page indexed after the cut has Bing impressions (a consequence of being indexed). At the cut
        nobody had any. The legacy view (today's inputs) scores a near-perfect forecast; the point-in-time view, with
        snapshots from before the cut, sees no signal: the honest answer."""
        rnd = random.Random(7)
        db = sqlite3.connect(":memory:")
        train, test, past = [], [], []
        for i in range(400):
            y = float(rnd.random() < 0.4)
            site = f"s{i % 4}.example"
            url = f"https://{site}/p{i}/"
            r = rec(url, site, {"bing_impr": 30 * y + rnd.random(), "bing_click": int(y)})
            past.append(rec(url, site))                                          # as recorded before the cut
            (train if i < 200 else test).append((r, y, "2026-10-20" if i < 200 else "2026-11-20"))
        model.snapshot_features(db, past, "2026-10-01")
        spec = me.Spec("x")
        legacy, _ = me.fit_and_score(spec, train, test)
        pit = {"cut": "2026-11-15", "feats": model.features_asof(db, "2026-11-15")}
        fixed, _ = me.fit_and_score(spec, train, test, pit=pit)
        y = np.array([t[1] for t in test])
        self.assertGreater(model.auc(y, legacy), 0.95)
        self.assertLess(abs(model.auc(y, fixed) - 0.5), 0.12)

    def test_age_is_the_age_at_prediction_time(self):
        spec = me.Spec("x")
        r = rec("https://s.example/a/", "s.example", age=100.0)
        pit = {"cut": "2026-01-01", "feats": {}}
        X_pit = spec.X([(r, 0.0, "2030-01-01")], None, pit=pit)                # test row: aged at the cut
        X_now = spec.X([(r, 0.0, "2030-01-01")], None)
        i = model.NAMES.index("log_age")
        self.assertLess(X_pit[0, i], X_now[0, i])


if __name__ == "__main__":
    unittest.main()
