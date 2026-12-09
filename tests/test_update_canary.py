"""Index Engine 3.0 item 5: release promotion and a read-only canary on a database copy (regression tests)."""
import hashlib
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import indexengine
from engine import canary, store, update
from tests import test_self_update as su

git = su.git


def live_db(path):
    db = store.connect(path)
    db.execute("INSERT INTO urls(url, site, kind, in_sitemap) VALUES('https://a.test/p/', 'a.test', 'post', 1)")
    db.execute("INSERT INTO audits(url, checked_at, status, hops, noindex, robots_bing, words) "
               "VALUES('https://a.test/p/', '2026-12-01T00:00:00+00:00', 200, 0, 0, 1, 500)")
    db.commit()
    db.close()


def digest(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class CanaryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ie-canary-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.live = self.tmp / "out" / "index_engine.db"
        live_db(self.live)

    def test_the_canary_runs_every_check_on_a_copy_and_never_touches_the_live_database(self):
        before = digest(self.live)
        copy = canary.snapshot(self.live, self.tmp / "copy" / "c.db")
        res = canary.run(copy)
        self.assertTrue(res["ok"], res)
        self.assertEqual([c["name"] for c in res["checks"]],
                         ["migrate", "integrity", "triage", "equity", "ledger", "submit"])
        self.assertEqual(digest(self.live), before)

    def test_a_damaged_copy_fails_the_canary(self):
        copy = self.tmp / "bad.db"
        copy.write_bytes(b"SQLite format 3\x00" + b"\xff" * 4000)
        self.assertFalse(canary.run(copy)["ok"])

    def test_the_command_refuses_the_live_database(self):
        with patch.object(indexengine.config, "DB_PATH", self.live), \
                patch("sys.argv", ["indexengine.py", "canary", "--db", str(self.live)]):
            with self.assertRaises(SystemExit) as e:
                indexengine.main()
        self.assertIn("never the live one", str(e.exception.code))


class PromotionTests(unittest.TestCase):
    setUp, head, run_row = su.SelfUpdateTest.setUp, su.SelfUpdateTest.head, su.SelfUpdateTest.run_row

    def candidate(self, canary_exit):
        (self.author / "tests").mkdir(exist_ok=True)
        (self.author / "tests" / "test_x.py").write_text("import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n")
        (self.author / "indexengine.py").write_text(
            "import sys, pathlib\n# commands: \"canary\"\na = sys.argv[1:]\n"
            "if a == ['selftest']: sys.exit(0)\n"
            f"if a[:2] == ['canary', '--db'] and pathlib.Path(a[2]).exists(): sys.exit({canary_exit})\n"
            "sys.exit(2)\n")
        git(self.author, "add", "-A")
        git(self.author, "commit", "--quiet", "-m", "candidate")
        git(self.author, "push", "--quiet", "origin", "HEAD:main")

    def real(self):
        live = self.tmp / "live" / "index_engine.db"
        live_db(live)
        return update.Updater(repo=self.pc, state_file=self.tmp / "out" / "state.json", db_path=live), live

    def test_a_candidate_whose_canary_fails_is_rejected_and_the_copy_removed(self):
        self.candidate(1)
        u, live = self.real()
        before, digest_before = self.head(), digest(live)
        self.assertEqual(u.check(self.db), "rejected")
        self.assertEqual(self.head(), before)
        self.assertEqual(digest(live), digest_before)
        self.assertIn("canary", self.db.execute("SELECT message FROM alerts").fetchone()[0])

    def test_a_candidate_whose_canary_passes_is_promoted_then_confirmed(self):
        self.candidate(0)
        u, _ = self.real()
        self.assertEqual(u.check(self.db), "updated")
        state = json.loads((self.tmp / "out" / "state.json").read_text())
        self.assertEqual((state["phase"], state["canary"]), ("promoted", "passed"))
        self.assertIn("read-only", update.writes_held(self.tmp / "out" / "state.json"))
        self.run_row("ok")
        self.assertEqual(u.watch(self.db), "confirmed")
        self.assertIsNone(update.writes_held(self.tmp / "out" / "state.json"))
        self.assertEqual(json.loads((self.tmp / "out" / "state.json").read_text())["phase"], "confirmed")

    def test_no_state_means_writes_are_not_held(self):
        self.assertIsNone(update.writes_held(self.tmp / "nothing.json"))


class HeldWritesTests(unittest.TestCase):
    def test_site_changes_wait_while_a_new_version_is_unconfirmed(self):
        args = indexengine.build_parser().parse_args(["run"])
        self.assertTrue(indexengine.changes_allowed(args, {}))
        with patch.object(update, "writes_held", return_value="new version"):
            self.assertFalse(indexengine.changes_allowed(args, {}))


if __name__ == "__main__":
    os.environ.pop("INDEX_ENGINE_NO_UPDATE", None)
    unittest.main()
