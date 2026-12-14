"""Guard model throughput and experiment outcome integrity."""
import unittest
from unittest import mock

import numpy as np
from engine import holdout, model


class EvidenceInference(unittest.TestCase):
    def test_worst_case_bounds_and_differential_coverage(self):
        q = holdout.observation_quality([(1, 1)] * 18, [(0, 0)] * 20, 20, 20)
        self.assertTrue(q["ready"])
        self.assertEqual(q["itt_missing_bounds"], [0.9, 1.0])
        q = holdout.observation_quality([(1, 1)] * 16, [(0, 0)] * 20, 20, 20)
        self.assertFalse(q["ready"])
        self.assertEqual(q["reason"], "outcome observation coverage differs across arms")
        self.assertFalse(holdout.observation_quality([], [], 0, 0)["ready"])

    def test_batched_predictions_preserve_order_eligibility_and_bound_calls(self):
        records = [{"url": str(i), "bucket": "UNKNOWN_TO_GOOGLE", "ignored": False,
                    "flags": set(), "raw": {"near_dup": 0, "thin": 1, "words": 200, "trust": 0}}
                   for i in range(513)]
        records[1]["ignored"] = True
        records[2]["flags"] = {"CANNIBAL"}
        donors = {"3": []}
        calls = []

        def odds(rows):
            calls.append(len(rows))
            return np.array([r[0] for r in rows])

        with mock.patch.object(model, "simulate", side_effect=lambda raw, a, d: {"add_links": 0.2, "expand": 0.4}[a]), \
                mock.patch.object(model, "vector", side_effect=lambda raw, *args: [raw]):
            got = list(model._simulated_odds(records, donors, {"4"}, (), (), odds))
        self.assertEqual(len(got), len(records))
        self.assertEqual(got[0], {"add_links": 0.2, "expand": 0.4})
        self.assertEqual(got[1:3], [{}, {}])
        self.assertEqual(got[3], {"expand": 0.4})
        self.assertEqual(got[4], {})
        self.assertEqual(len(calls), 3)
        self.assertLessEqual(max(calls), 4 * 256)
