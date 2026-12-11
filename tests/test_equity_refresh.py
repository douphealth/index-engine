# -*- coding: utf-8 -*-
"""A snapshot attempt is not a refresh: a rejected or failed 16-month answer is asked again with bounded backoff, the
success time moves only when a snapshot becomes current, an old current snapshot is 'stale' evidence, and Search
Console history is kept past Google's 16 months."""
import datetime as dt
import unittest

from engine import config, equity, recovery, store, traffic
from test_equity_v3 import S, U, new_db

UTC = dt.timezone.utc


def rows(n, impr=100):
    return [{"keys": [U(f"p{i}")], "clicks": 1, "impressions": impr, "position": 5.0} for i in range(n)]


class G:
    def __init__(self, answer):
        self.answer, self.calls = answer, 0

    def search_pages(self, prop, start, end, final=False):
        self.calls += 1
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def hours_until(db, key="equity_retry_at"):
    at = store.get_meta(db, S).get(key)
    return None if at is None else (dt.datetime.fromisoformat(at) - dt.datetime.now(UTC)).total_seconds() / 3600


class EquityRefreshTests(unittest.TestCase):
    def test_rejected_snapshot_does_not_count_as_a_refresh_and_is_retried_with_backoff(self):
        db = new_db()
        equity.pull(db, G(rows(50)), {S: "p"}, force=True)
        ok_at = store.get_meta(db, S)["equity_at"]
        equity.pull(db, G(rows(1, impr=1)), {S: "p"}, force=True)
        meta = store.get_meta(db, S)
        self.assertEqual(meta["equity_at"], ok_at, "a rejected answer moved the success time")
        self.assertEqual(meta["equity_last_outcome"], "rejected")
        self.assertEqual(meta["equity_reject_n"], 1)
        self.assertAlmostEqual(hours_until(db), 24, delta=0.1)
        self.assertFalse(equity.due(db, S))
        self.assertTrue(equity.due(db, S, now=dt.datetime.now(UTC) + dt.timedelta(hours=25)))
        equity.pull(db, G(rows(1, impr=1)), {S: "p"}, force=True)
        self.assertAlmostEqual(hours_until(db), 48, delta=0.1)
        for _ in range(5):                                            # bounded: never longer than the weekly refresh
            equity.pull(db, G(rows(1, impr=1)), {S: "p"}, force=True)
        self.assertLessEqual(hours_until(db), config.EQUITY_REFRESH_DAYS * 24 + 0.1)

    def test_a_complete_answer_clears_the_backoff(self):
        db = new_db()
        equity.pull(db, G(rows(50)), {S: "p"}, force=True)
        equity.pull(db, G(rows(1, impr=1)), {S: "p"}, force=True)
        equity.pull(db, G(rows(49)), {S: "p"}, force=True)
        meta = store.get_meta(db, S)
        self.assertEqual((meta["equity_last_outcome"], meta["equity_reject_n"], meta["equity_retry_at"]),
                         ("current", 0, None))
        self.assertEqual(meta["equity_at"], meta["equity_attempt_at"])
        self.assertFalse(equity.due(db, S))                           # the weekly cadence again

    def test_a_failed_call_backs_off_instead_of_retrying_every_tick(self):
        db = new_db()
        g = G(RuntimeError("searchAnalytics HTTP 500"))
        equity.pull(db, g, {S: "p"})
        self.assertEqual(g.calls, 1)
        meta = store.get_meta(db, S)
        self.assertNotIn("equity_at", meta)
        self.assertEqual((meta["equity_last_outcome"], meta["equity_fail_n"]), ("failed", 1))
        self.assertAlmostEqual(hours_until(db), 6, delta=0.1)
        equity.pull(db, g, {S: "p"})                                   # the next tick: not due yet, no call
        self.assertEqual(g.calls, 1)

    def test_an_old_current_snapshot_is_stale_evidence(self):
        db = new_db()
        equity.pull(db, G(rows(5)), {S: "p"}, force=True)
        self.assertEqual(recovery.site_evidence(db, S)["equity"], "known")
        old = (dt.datetime.now(UTC) - dt.timedelta(days=recovery.EQUITY_FRESH_DAYS + 1)).isoformat()
        db.execute("UPDATE equity_snapshots SET at=?", (old,))
        self.assertEqual(recovery.site_evidence(db, S)["equity"], "stale")


class HistoryRetentionTests(unittest.TestCase):
    def test_search_console_days_older_than_16_months_are_kept(self):
        db = new_db()
        old = (dt.date.today() - dt.timedelta(days=900)).isoformat()
        db.execute("INSERT INTO traffic_daily(site, day, src, clicks, impr) VALUES(?,?,?,?,?)", (S, old, "google", 3, 40))

        class Quiet:
            def search_dates(self, *a, **k):
                return []
        traffic.pull(db, Quiet(), {S: "p"}, None, {})
        self.assertEqual(db.execute("SELECT COUNT(*) FROM traffic_daily WHERE day=?", (old,)).fetchone()[0], 1)


if __name__ == "__main__":
    unittest.main()
