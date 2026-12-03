import importlib.util
import sqlite3
import unittest
from pathlib import Path

SPEC = importlib.util.spec_from_file_location("bench", Path(__file__).resolve().parents[1] / "tools" / "bench.py")
bench = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(bench)


class BenchToolTests(unittest.TestCase):
    def test_statement_shapes_fold_literals_and_in_lists(self):
        a = bench.SqlWatch.shape("SELECT * FROM t WHERE site='a.com' AND n=3 AND x IN (1, 2, 3)")
        b = bench.SqlWatch.shape("SELECT  *  FROM t WHERE site='b''s.com' AND n=40 AND x IN (7,8)")
        self.assertEqual(a, b)
        self.assertEqual(a, "SELECT * FROM t WHERE site=? AND n=? AND x IN (?...)")

    def test_full_scans_of_big_tables_are_found_through_aliases(self):
        db = sqlite3.connect(":memory:")
        db.executescript("CREATE TABLE big(url TEXT PRIMARY KEY, site TEXT); CREATE TABLE small(url TEXT PRIMARY KEY);")
        watch = bench.SqlWatch()
        watch.attach(db)
        db.execute("SELECT b.url FROM big b JOIN small s ON s.url=b.url WHERE b.site='x'").fetchall()
        db.execute("SELECT url FROM big WHERE url='u'").fetchall()
        watch.detach(db)
        rows = {r[0]: r for r in bench.plans(db, watch, {"big": 10_000, "small": 10}, 5000)}
        scan = next(r for k, r in rows.items() if "JOIN" in k)
        self.assertEqual(scan[3], ["big"])                          # alias b resolved to its table
        lookup = next(r for k, r in rows.items() if "JOIN" not in k)
        self.assertEqual(lookup[3], [])                             # a primary-key SEARCH is not a scan

    def test_the_warm_memo_snapshot_is_every_memo_row_or_none_on_an_older_engine(self):
        db = sqlite3.connect(":memory:")
        self.assertEqual(bench.memo_snapshot(db), [])               # no content_memo table: nothing to warm
        db.execute("CREATE TABLE content_memo(url TEXT, kind TEXT, site TEXT, digest TEXT, data TEXT,"
                   " PRIMARY KEY(url, kind))")
        db.executemany("INSERT INTO content_memo VALUES(?,?,?,?,?)",
                       [("https://a.com/x", "out_anchors", "a.com", "d1", "[]"),
                        ("https://a.com/y", "tokens", "a.com", "d2", "{}")])
        self.assertEqual(sorted(bench.memo_snapshot(db)),
                         [("https://a.com/x", "out_anchors", "a.com", "d1", "[]"),
                          ("https://a.com/y", "tokens", "a.com", "d2", "{}")])

    def test_the_network_is_refused(self):
        import socket
        saved = (socket.socket.connect, socket.socket.connect_ex, socket.create_connection, socket.getaddrinfo)
        try:
            bench._no_network()
            with self.assertRaises(OSError):
                socket.create_connection(("example.com", 443), timeout=1)
        finally:
            socket.socket.connect, socket.socket.connect_ex, socket.create_connection, socket.getaddrinfo = saved

    def test_optional_steps_are_timed_when_present_and_reported_when_absent(self):
        import sys
        import types
        fake = types.ModuleType("bench_fake_steps")
        fake.work = lambda x: x * 2
        sys.modules["bench_fake_steps"] = fake
        try:
            bench.SUB.clear()
            absent = bench._wrap_optional(["bench_fake_steps.work", "bench_fake_steps.missing",
                                           "bench_no_such_module.run", "bench_no_such_pkg.sub.run"])
            self.assertEqual(absent, ["bench_fake_steps.missing", "bench_no_such_module.run",
                                      "bench_no_such_pkg.sub.run"])
            self.assertEqual(fake.work(21), 42)                      # wrapped, still returns the same
            self.assertIn("bench_fake_steps.work", bench.SUB)        # and its time was recorded
            self.assertNotIn("bench_fake_steps.missing", bench.SUB)
        finally:
            sys.modules.pop("bench_fake_steps", None)
            bench.SUB.clear()

    def test_optional_step_names_are_the_wave_two_stages(self):
        self.assertEqual(bench.OPTIONAL_STEPS, [
            "engine.diagnose.run", "engine.aeo.analyze", "engine.keywords.analyze", "engine.value.site_values",
            "engine.value.rank", "engine.modeleval.daily", "engine.ledger.sync", "engine.ledger.summary",
            "engine.actioncards.verification"])


if __name__ == "__main__":
    unittest.main()
