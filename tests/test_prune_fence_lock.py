# -*- coding: utf-8 -*-
"""Prune rules are WordPress writes too: the runner fence and the portfolio's shared write lock apply to them as they
apply to WPClient.update (PR 31/32 covered post saves only). A safety write that takes the engine's own change back
at once still goes through."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from engine import prune, runner
from engine import sharedlocks as sl
from test_prune_crawl_holdout import S, U, FakeWP, new_db

LOST = "the runner lease was taken by another runner"


class PruneFenceLock(unittest.TestCase):
    def setUp(self):
        self.db = new_db()
        self.db.execute("INSERT INTO link_corpus(url, site, post_id, post_type) VALUES(?,?,?,?)", (U, S, 42, "posts"))
        self.reports = []
        self.it = {"id": "a" * 16, "site": S, "url": U, "action": "noindex", "status": "approved"}
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        sl._locker[:] = [None, None]
        self.addCleanup(lambda: sl._locker.__setitem__(slice(None), [None, None]))
        for p in (mock.patch.object(sl, "log"), mock.patch.object(sl.config, "LOCKS_FILE", self.root / "none.txt")):
            p.start()
            self.addCleanup(p.stop)

    def env(self, mode, store=True):
        p = mock.patch.dict(os.environ, {"INDEX_ENGINE_SHARED_LOCKS": mode, "ACE_LOCKS_URL": "",
                                         "INDEX_ENGINE_LOCKS_URL": self.root.as_uri() if store else "",
                                         "INDEX_ENGINE_LOCKS_FILE": str(self.root / "none.txt")})
        p.start()
        self.addCleanup(p.stop)

    def run_apply(self, items, wpc, live=(True, True)):
        with mock.patch.object(prune, "live_state", return_value=live), \
                mock.patch("engine.links.purge", return_value="purged"), mock.patch("engine.links._log_change"), \
                mock.patch("engine.recovery.revalidate", return_value=None):
            return prune.apply(self.db, items, {}, {S: wpc}, lambda *a: self.reports.append(a))

    def posts(self, wpc):
        return [c for c in wpc.calls if c[0] != "GET"]

    def test_a_fenced_runner_writes_no_rule(self):
        self.env("off")
        wpc = FakeWP()
        with mock.patch.object(runner, "writes_blocked", return_value=LOST):
            self.assertEqual(self.run_apply([self.it], wpc), set())
        self.assertEqual(self.posts(wpc), [], "a write left a runner that no longer holds the lease")
        self.assertEqual(wpc.rules["noindex"], {})
        self.assertEqual(self.reports[-1][1], "failed")
        self.assertIn("nothing was saved", self.reports[-1][2])

    def test_a_fenced_runner_installs_no_helper(self):
        self.env("off")
        wpc = FakeWP(helper=False)
        with mock.patch.object(runner, "writes_blocked", return_value=LOST):
            ok, msg = prune.install_helper(wpc)
        self.assertFalse(ok)
        self.assertEqual(self.posts(wpc), [])

    def test_the_safety_switch_off_still_runs_when_fenced(self):
        self.env("off")
        wpc = FakeWP(helper=False)
        wpc.snippets.append({"id": 7, "name": prune.HELPER_NAME, "active": True})
        # the helper is on but breaks the home page; meanwhile the lease was lost: switching it off must still happen
        with mock.patch.object(prune, "_wp", wraps=prune._wp) as w, \
                mock.patch.object(runner, "writes_blocked", return_value=LOST):
            prune._wp(wpc, "POST", "code-snippets/v1/snippets/7/deactivate", safety=True)
            self.assertTrue(w.called)
        self.assertIn(("POST", "code-snippets/v1/snippets/7/deactivate"), wpc.calls)

    def test_enforce_waits_while_another_engine_holds_the_page(self):
        self.env("enforce")
        lk = sl.Locker(sl.FileCAS(self.root), engine="ace")
        held = lk.acquire(U, ["content", "links"], key="ace-run")
        self.assertTrue(held.ok)
        wpc = FakeWP()
        self.run_apply([self.it], wpc)
        self.assertEqual(wpc.rules["noindex"], {}, "a rule was written under another engine's lock")
        self.assertEqual(self.reports[-1][1], "failed")
        self.assertIn("shared write lock", self.reports[-1][2])

    def test_enforce_takes_and_releases_the_lock_around_the_rule(self):
        self.env("enforce")
        wpc = FakeWP()
        self.assertEqual(self.run_apply([self.it], wpc), {S})
        self.assertIn("42", wpc.rules["noindex"])
        other = sl.Locker(sl.FileCAS(self.root), engine="ace").acquire(U, ["content"], key="after")
        self.assertTrue(other.ok, "the lock was not released after the rule was written")

    def test_enforce_without_a_store_writes_nothing(self):
        self.env("enforce", store=False)
        wpc = FakeWP()
        self.run_apply([self.it], wpc)
        self.assertEqual(wpc.rules["noindex"], {})


if __name__ == "__main__":
    unittest.main()
