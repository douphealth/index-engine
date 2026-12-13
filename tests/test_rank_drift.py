# -*- coding: utf-8 -*-
"""Diminishing returns per site in the ranked list (value.diversify) and drift of the live model's forecast skill
(model.drift), 2026-12-13."""
import sqlite3
import unittest

from engine import model, store, value


def e(site, score, i):
    return (None, {"site": site, "clicks_lo": score, "id": f"{site}-{i}"})


class Diversify(unittest.TestCase):
    def test_one_site_cannot_fill_the_list_with_near_equal_items(self):
        entries = [e("a.com", 10 - i * 0.01, i) for i in range(40)] + [e("b.com", 8, 0), e("c.com", 7, 0)]
        entries.sort(key=lambda x: -x[1]["clicks_lo"])
        out = value.diversify(entries, lambda x: x[1]["clicks_lo"], decay=0.85, cap=30)
        top = [x[1]["site"] for x in out[:10]]
        self.assertEqual(top[0], "a.com")                       # the best item stays first
        self.assertIn("b.com", top)
        self.assertIn("c.com", top)
        self.assertEqual(len(out), len(entries))                # nothing dropped
        self.assertEqual(sorted(x[1]["id"] for x in out), sorted(x[1]["id"] for x in entries))

    def test_a_clearly_better_item_still_wins(self):
        entries = [e("a.com", 100, 0), e("a.com", 90, 1), e("b.com", 5, 0)]
        out = value.diversify(entries, lambda x: x[1]["clicks_lo"], decay=0.85)
        self.assertEqual([x[1]["id"] for x in out], ["a.com-0", "a.com-1", "b.com-0"])

    def test_off(self):
        entries = [e("a.com", 2, 0), e("a.com", 1, 1), e("b.com", 1, 0)]
        self.assertEqual(value.diversify(entries, lambda x: 1, decay=1.0), entries)


class Drift(unittest.TestCase):
    def db(self, skills):
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        db.executescript(store.SCHEMA)
        for i, sk in enumerate(skills):                         # oldest first
            at = f"2026-11-{i + 1:02d}T06:00:00+00:00"
            db.execute("INSERT INTO model_eval(evaluated_at, spec, role, cut, brier) VALUES(?,?,?,?,?)",
                       (at, "live-v1", "live", "c", 0.2 * (1 - sk)))
            db.execute("INSERT INTO model_eval(evaluated_at, spec, role, cut, brier) VALUES(?,?,?,?,?)",
                       (at, "baseline", "baseline", "c", 0.2))
        return db

    def test_stable_skill_is_ok(self):
        self.assertEqual(model.drift(self.db([0.10] * 28), "live-v1")["state"], "ok")

    def test_a_fall_is_drift(self):
        d = model.drift(self.db([0.12] * 21 + [0.03] * 7), "live-v1")
        self.assertEqual(d["state"], "drift")
        self.assertAlmostEqual(d["recent"], 0.03, places=3)

    def test_one_bad_day_is_not_drift(self):
        self.assertEqual(model.drift(self.db([0.10] * 27 + [-0.5]), "live-v1")["state"], "ok")

    def test_too_little_history(self):
        self.assertEqual(model.drift(self.db([0.1] * 10), "live-v1")["state"], "insufficient")


if __name__ == "__main__":
    unittest.main()
