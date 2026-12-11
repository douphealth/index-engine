# -*- coding: utf-8 -*-
"""Submissions are external mutations: a runner that loses its lease mid-run stops before the next send, so a PC and a
hosted runner that overlap never both submit (the batch start was gated; each send was not)."""
from unittest.mock import patch

from engine import runner
import test_indexnow_shared_key_and_bing_allowance as base
from test_indexnow_shared_key_and_bing_allowance import BASE, SHARED, FakeBing, FakeIndexNow, add_pages

LOST = "the runner lease was taken by another runner"


class SubmitFence(base.KeysFile):
    run_submit = base.Submitting.run_submit

    def test_a_fenced_runner_sends_nothing(self):
        add_pages(self.db, 20)
        self.write({"*": {"key": SHARED}})
        bing = FakeBing(daily=100)
        with patch.object(runner, "writes_blocked", return_value=LOST):
            summary, inow = self.run_submit({f"{BASE}/{SHARED}.txt": SHARED}, bing=bing, both=True)
        self.assertEqual((inow.calls, bing.sent), ([], []))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM submissions").fetchone()[0], 0)

    def test_a_lease_lost_between_bing_batches_stops_the_rest(self):
        add_pages(self.db, 30)
        bing = FakeBing(daily=100)
        answers = iter([None, None] + [LOST] * 10)          # site start, first batch: held; then lost
        with patch("engine.config.BING_BATCH", 10), patch.object(runner, "writes_blocked", lambda: next(answers)):
            summary, _ = self.run_submit({}, bing=bing)
        self.assertEqual(len(bing.sent), 10, "batches went out after the lease was lost")

    def test_dry_run_is_not_affected(self):
        add_pages(self.db, 5)
        self.write({"*": {"key": SHARED}})
        with patch.object(runner, "writes_blocked", return_value=LOST):
            summary, inow = self.run_submit({f"{BASE}/{SHARED}.txt": SHARED}, inow=FakeIndexNow(), dry_run=True)
        self.assertEqual(inow.calls, [])
        self.assertTrue([line for line in self.logs if "would send" in line])
