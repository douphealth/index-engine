"""Index Engine 3.0 item 6: DataforSEO spend is reserved before each call and reconciled after it (regression tests)."""
import datetime as dt
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import requests

from engine import config, dataforseo, store
from tests.test_growth_engine import ANSWER, Resp

S = "one.example"


class BudgetTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "t.db"
        self.db = store.connect(self.path)
        self.addCleanup(self.db.close)
        for p in (mock.patch.object(dataforseo, "credentials", return_value=("login-x", "secret-pw")),
                  mock.patch.object(dataforseo, "_month", return_value="2026-12"),
                  mock.patch.object(dataforseo, "log")):
            p.start()
            self.addCleanup(p.stop)

    def pull(self, sess, sites=(S,), cap=1.0):
        with mock.patch.object(config, "DATAFORSEO_MONTHLY_USD", cap):
            return dataforseo.pull(self.db, list(sites), session=sess, force=True)

    def test_the_first_call_of_a_fresh_install_is_reserved_at_the_estimate(self):
        sess = mock.Mock()
        sess.post.return_value = Resp(200, body=ANSWER)
        self.assertEqual(self.pull(sess, cap=config.DATAFORSEO_EST_COST_USD / 2), 0)
        sess.post.assert_not_called()

    def test_a_call_that_times_out_still_counts_at_its_reservation(self):
        sess = mock.Mock()
        sess.post.side_effect = requests.Timeout("read timed out")
        self.pull(sess)
        self.assertAlmostEqual(dataforseo.spent(self.db), config.DATAFORSEO_EST_COST_USD)
        self.assertEqual(dataforseo.reconcile(self.db)["unknown"], 1)

    def test_a_task_error_is_settled_at_the_cost_the_answer_states(self):
        sess = mock.Mock()
        sess.post.return_value = Resp(200, body={"cost": 0.003, "tasks": [{"status_code": 40501, "status_message": "x"}]})
        self.pull(sess)
        self.assertAlmostEqual(dataforseo.spent(self.db), 0.003)

    def test_a_refused_request_is_released(self):
        sess = mock.Mock()
        sess.post.return_value = Resp(401, body={})
        self.pull(sess)
        self.assertEqual(dataforseo.spent(self.db), 0.0)
        self.assertEqual(dataforseo.reconcile(self.db)["released"], 1)

    def test_settled_calls_use_the_actual_cost(self):
        sess = mock.Mock()
        sess.post.return_value = Resp(200, body=ANSWER)
        self.pull(sess, sites=(S, "two.example"))
        self.assertAlmostEqual(dataforseo.spent(self.db), 0.0204)
        self.assertEqual(dataforseo.reconcile(self.db)["settled"], 2)

    def test_two_processes_cannot_both_reserve_the_last_of_the_budget(self):
        other = store.connect(self.path)
        self.addCleanup(other.close)
        with mock.patch.object(config, "DATAFORSEO_MONTHLY_USD", config.DATAFORSEO_EST_COST_USD * 1.5):
            a = dataforseo.reserve(self.db, S, config.DATAFORSEO_EST_COST_USD)
            b = dataforseo.reserve(other, "two.example", config.DATAFORSEO_EST_COST_USD)
        self.assertIsNotNone(a)
        self.assertIsNone(b)

    def test_a_reservation_left_by_a_crashed_run_is_kept_as_unknown_spend(self):
        rid = dataforseo.reserve(self.db, S, 0.02)
        old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=3)).isoformat(timespec="seconds")
        self.db.execute("UPDATE dataforseo_spend SET at=? WHERE id=?", (old, rid))
        self.db.commit()
        r = dataforseo.reconcile(self.db)
        self.assertEqual((r["unknown"], r["open"]), (1, 0))
        self.assertAlmostEqual(dataforseo.spent(self.db), 0.02)

    def test_spend_recorded_before_the_ledger_carries_over(self):
        store.set_meta(self.db, dataforseo.META, month="2026-12", spent=0.5, last_cost=0.0102)
        self.assertAlmostEqual(dataforseo.spent(self.db), 0.5)
        self.assertAlmostEqual(dataforseo.spent(self.db), 0.5)          # carried once, not on every read


if __name__ == "__main__":
    unittest.main()
