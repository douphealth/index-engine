"""Index Engine 3.0 item 10: shared intervention contract and per-URL writer coordination (regression tests)."""
import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import indexengine
from engine import runner, config, coordination, interventions
from test_equity_v3 import S, U, new_db

UTC = dt.timezone.utc


def iso(hours=0):
    return (dt.datetime.now(UTC) - dt.timedelta(hours=hours)).isoformat(timespec="seconds")


class Folder(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        p = mock.patch.object(config, "INTERVENTIONS_DIR", Path(self.tmp.name))
        p.start()
        self.addCleanup(p.stop)
        for q in (mock.patch.object(coordination, "log"), mock.patch.dict("os.environ", {"INDEX_ENGINE_COORDINATION": "enforce"})):
            q.start()
            self.addCleanup(q.stop)
        self.db = new_db()

    def record(self, writer, url, hours_ago, rid="rec-one"):
        rec = interventions.validate({"id": rid, "site": S, "urls": [url], "executed_at": iso(hours_ago),
                                      "change": "c", "hypothesis": "h", "writer": writer, "kind": "content"}, sites=[S])
        self.db.execute("INSERT INTO interventions(id, site, data) VALUES(?,?,?)", (rid, S, json.dumps(rec)))


class LeaseTests(Folder):
    def test_one_writer_at_a_time_per_page(self):
        a = coordination.acquire(U("p"), writer="aeo-optimization")
        self.assertTrue(a)
        self.assertIsNone(coordination.acquire(U("p"), writer="index-engine"))
        self.assertTrue(coordination.acquire(U("q"), writer="index-engine"))       # another page is free
        coordination.release(a)
        self.assertTrue(coordination.acquire(U("p"), writer="index-engine"))

    def test_an_expired_lease_is_taken_over(self):
        old = coordination.acquire(U("p"), writer="amazon-optimization", minutes=1,
                                   now=dt.datetime.now(UTC) - dt.timedelta(minutes=5))
        self.assertTrue(old)
        self.assertTrue(coordination.acquire(U("p"), writer="index-engine"))

    def test_only_the_holder_releases_it(self):
        a = coordination.acquire(U("p"), writer="aeo-optimization")
        coordination.release(dict(a, token="someone-else"))
        self.assertIsNotNone(coordination.holder(U("p")))

    def test_without_the_shared_folder_no_lease_is_granted(self):
        with mock.patch.object(config, "INTERVENTIONS_DIR", Path(self.tmp.name) / "missing"):
            self.assertIsNone(coordination.acquire(U("p")))
            self.assertFalse(coordination.may_write(self.db, S, U("p"))[0])

    def test_off_mode_grants_without_touching_the_folder(self):
        with mock.patch.dict("os.environ", {"INDEX_ENGINE_COORDINATION": "off"}):
            self.assertEqual(coordination.acquire(U("p")), {})
        self.assertFalse((Path(self.tmp.name) / "leases").exists())


class MayWriteTests(Folder):
    def test_another_writers_lease_holds_the_engine_back(self):
        coordination.acquire(U("p"), writer="backlink-command-center")
        ok, why = coordination.may_write(self.db, S, U("p"))
        self.assertFalse(ok)
        self.assertIn("backlink-command-center", why)

    def test_another_writers_recent_change_holds_it_back_for_the_cooldown(self):
        self.record("aeo-optimization", U("p"), hours_ago=5)
        self.assertFalse(coordination.may_write(self.db, S, U("p"))[0])
        self.assertTrue(coordination.may_write(self.db, S, U("p"), new_change=False)[0])     # an undo goes ahead

    def test_an_old_change_or_the_engines_own_does_not(self):
        self.record("aeo-optimization", U("p"), hours_ago=config.COORD_COOLDOWN_HOURS + 1)
        self.record("index-engine", U("q"), hours_ago=1, rid="rec-two")
        self.assertTrue(coordination.may_write(self.db, S, U("p"))[0])
        self.assertTrue(coordination.may_write(self.db, S, U("q"))[0])

    def test_a_save_by_someone_else_that_discovery_saw_holds_it_back(self):
        mod = (dt.datetime.now(UTC) - dt.timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%S")
        self.db.execute("INSERT INTO post_saves(url, site, modified, published, seen_at) VALUES(?,?,?,?,?)",
                        (U("p"), S, mod, "2025-01-01T00:00:00", iso()))
        ok, why = coordination.may_write(self.db, S, U("p"))
        self.assertFalse(ok)
        self.assertIn("someone else saved it", why)


class ApplyTests(Folder):
    def test_held_pages_wait_and_the_rest_are_applied_under_a_lease(self):
        coordination.acquire(U("busy"), writer="aeo-optimization")
        seen = {}

        class Module:
            __name__ = "engine.links"

            @staticmethod
            def apply(db, items, settings, clients, report_, undo_only=False):
                seen["items"] = [it["source"] for it in items]
                seen["leased"] = [coordination.holder(it["source"])["writer"] for it in items]
                return set()

        items = [{"id": "a", "site": S, "source": U("busy"), "status": "approved"},
                 {"id": "b", "site": S, "source": U("free"), "status": "approved"}]
        args = indexengine.build_parser().parse_args(["run"])
        with mock.patch.object(indexengine, "wp_clients", return_value={}), runner.local_context("test"):
            indexengine._apply(Module, self.db, items, {}, args, lambda *a: None)
        self.assertEqual(seen, {"items": [U("free")], "leased": ["index-engine"]})
        self.assertIsNone(coordination.holder(U("free")))                       # released after the batch

    def test_without_a_runner_context_nothing_is_applied(self):
        """Fail closed: coordination enforced and no runner lease in this process -> no change reaches the module."""
        seen = {}

        class Module:
            __name__ = "engine.links"

            @staticmethod
            def apply(db, items, settings, clients, report_, undo_only=False):
                seen.setdefault("calls", []).append((undo_only, [it["source"] for it in items]))
                return set()

        self.assertIsNone(runner.CURRENT)
        self.assertIn("no runner lease", runner.writes_blocked())
        items = [{"id": "b", "site": S, "source": U("free"), "status": "approved"}]
        args = indexengine.build_parser().parse_args(["run"])
        with mock.patch.object(indexengine, "wp_clients", return_value={}):
            indexengine._apply(Module, self.db, items, {}, args, lambda *a: None)
        self.assertEqual(seen, {})


class ContractTests(unittest.TestCase):
    def test_the_record_carries_writer_and_kind_and_rejects_bad_values(self):
        base = {"id": "aeo-optimization-0001", "site": S, "urls": [U("p")], "executed_at": "2026-12-01T10:00:00Z",
                "change": "c", "hypothesis": "h"}
        r = interventions.validate(dict(base, writer="aeo-optimization", kind="schema", schema="intervention.v1"), sites=[S])
        self.assertEqual((r["writer"], r["kind"]), ("aeo-optimization", "schema"))
        for bad in ({"writer": "AEO Bot"}, {"kind": "magic"}, {"schema": "intervention.v2"}):
            with self.assertRaises(ValueError):
                interventions.validate(dict(base, **bad), sites=[S])

    def test_the_published_schemas_parse_and_match_the_validator(self):
        root = Path(__file__).resolve().parents[1] / "contracts"
        rec = json.loads((root / "intervention.v1.schema.json").read_text(encoding="utf-8"))
        self.assertEqual(rec["properties"]["kind"]["enum"], list(interventions.KINDS))
        self.assertEqual(rec["properties"]["id"]["pattern"], interventions.ID_RE.pattern)
        lease = json.loads((root / "lease.v1.schema.json").read_text(encoding="utf-8"))
        self.assertIn("token", lease["required"])


if __name__ == "__main__":
    unittest.main()
