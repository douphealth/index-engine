"""The per-site reads that used to scan whole tables use the v3 indexes (store.SCHEMA).

The SQL is read from the functions themselves, so a query that changes shape is checked as it now is."""
import ast
import inspect
import tempfile
import textwrap
import unittest
from pathlib import Path

from engine import impact, linkgaps, publish, report, results, store


def sql_in(func, marker):
    """The one string literal in func's source that contains marker."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(func)))
    found = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)
             and marker in n.value]
    assert len(found) == 1, (func.__name__, marker, found)
    return found[0]


class QueryPlans(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = store.connect(Path(self.tmp.name) / "state.db")
        self.addCleanup(self.db.close)

    def plan(self, sql, args=()):
        return " | ".join(r["detail"] for r in self.db.execute("EXPLAIN QUERY PLAN " + sql, args))

    def test_the_site_table_query_reads_triage_by_site(self):
        sql = sql_in(publish.build, "FROM triage t JOIN urls u")
        self.assertIn("USING INDEX triage_site", self.plan(sql, ("a.example",)))

    def test_link_gaps_reads_triage_by_site(self):
        sql = sql_in(linkgaps.analyze, "FROM triage t JOIN urls u")
        self.assertIn("USING INDEX triage_site", self.plan(sql, ("a.example",)))

    def test_snapshots_by_site_and_time_use_their_index(self):
        sql = sql_in(report.indexed_change, "FROM snapshots WHERE site=?")
        plan = self.plan(sql, ("a.example", "2026-11-01"))
        self.assertIn("snapshots_site", plan)
        self.assertNotIn("SCAN snapshots", plan)

    def test_the_inspection_history_is_read_in_order_without_a_sort(self):
        sql = "SELECT url, inspected_at, coverage FROM gsc_history ORDER BY url, inspected_at"
        for module in (impact, results):
            self.assertIn(sql, inspect.getsource(module))
        plan = self.plan(sql)
        self.assertIn("gsc_history_url", plan)
        self.assertNotIn("TEMP B-TREE", plan)


if __name__ == "__main__":
    unittest.main()
