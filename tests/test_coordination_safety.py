"""Recovery directive P0: cross-engine coordination must fail closed and hold up across processes (regression tests).

Each test reproduces a defect of the 3.0 lease code: writes went ahead without the shared folder, an expired lease was
taken over with a plain overwrite (two takers could both win), release deleted whatever file was there, a hung batch
held its pages for ever or lost them silently, and the engine never left records of its own changes for the others."""
import datetime as dt
import json
import multiprocessing as mp
import os
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import indexengine
from engine import config, coordination
from test_equity_v3 import S, U, new_db

UTC = dt.timezone.utc


def _race(folder, url, writer, start, out):
    """A separate process: wait for the start signal, then try to take the lease."""
    os.environ["INDEX_ENGINE_COORDINATION"] = "enforce"
    config.INTERVENTIONS_DIR = Path(folder)
    start.wait()
    lease = coordination.acquire(url, writer=writer)
    out.put((writer, bool(lease)))


def _hold_and_die(folder, url, ready):
    """A separate process that takes the per-URL lock and the lease, then dies without releasing either."""
    os.environ["INDEX_ENGINE_COORDINATION"] = "enforce"
    config.INTERVENTIONS_DIR = Path(folder)
    _, lock = coordination._paths(url)
    cm = coordination._locked(lock)
    cm.__enter__()
    path, _ = coordination._paths(url)
    path.write_text(json.dumps(coordination._new_lease(url, "amazon-optimization", 1, None, None,
                                                       dt.datetime.now(UTC) - dt.timedelta(minutes=5))))
    ready.set()
    os._exit(1)                                   # a crash: no finally, no release


class Shared(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for p in (mock.patch.object(config, "INTERVENTIONS_DIR", Path(self.tmp.name)),
                  mock.patch.dict("os.environ", {"INDEX_ENGINE_COORDINATION": "enforce"}),
                  mock.patch.object(coordination, "log")):
            p.start()
            self.addCleanup(p.stop)
        coordination._probe.update(ok=None)
        self.db = new_db()


class FailClosed(Shared):
    def test_enforce_is_the_default(self):
        with mock.patch.dict("os.environ", {}, clear=True):
            self.assertEqual(coordination.mode(), "enforce")

    def test_no_shared_folder_means_no_writes(self):
        with mock.patch.object(config, "INTERVENTIONS_DIR", Path(self.tmp.name) / "missing"):
            ok, why = coordination.may_write(self.db, S, U("p"))
            self.assertFalse(ok)
            self.assertIn("not operational", why)
            calls = []

            class Module:
                __name__ = "engine.links"

                @staticmethod
                def apply(db, items, *a, **k):
                    calls.append([it["id"] for it in items])
                    return set()

            items = [{"id": "a", "site": S, "source": U("p"), "status": "approved"}]
            with mock.patch.object(indexengine, "wp_clients", return_value={}):
                indexengine._apply(Module, self.db, items, {}, indexengine.build_parser().parse_args(["run"]),
                                   lambda *a: None)
            self.assertEqual(calls, [])                                       # nothing reached WordPress

    def test_a_folder_that_cannot_be_written_is_not_operational(self):
        with mock.patch.object(coordination, "acquire", return_value=None):
            self.assertFalse(coordination.operational(force=True)[0])

    def test_unreadable_records_hold_the_write(self):
        broken = sqlite3.connect(":memory:")
        why = coordination.recent_other_change(broken, S, U("p"))
        self.assertIn("could not be read", why)
        self.assertFalse(coordination.may_write(broken, S, U("p"))[0])

    def test_the_operational_probe_leaves_nothing_behind(self):
        self.assertEqual(coordination.operational(force=True), (True, None))
        self.assertEqual(list((Path(self.tmp.name) / "leases").glob("*.json")), [])


class Lifecycle(Shared):
    def test_simultaneous_acquisition_has_one_winner(self):
        ctx = mp.get_context("spawn")
        start, out = ctx.Event(), ctx.Queue()
        procs = [ctx.Process(target=_race, args=(self.tmp.name, U("p"), f"writer-{i}", start, out)) for i in range(6)]
        for p in procs:
            p.start()
        time.sleep(0.5)
        start.set()
        results = [out.get(timeout=30) for _ in procs]
        for p in procs:
            p.join(timeout=30)
        self.assertEqual(sum(won for _, won in results), 1, results)

    def test_simultaneous_takeover_of_an_expired_lease_has_one_winner(self):
        coordination.acquire(U("p"), writer="aeo-optimization", minutes=1, now=dt.datetime.now(UTC) - dt.timedelta(minutes=5))
        ctx = mp.get_context("spawn")
        start, out = ctx.Event(), ctx.Queue()
        procs = [ctx.Process(target=_race, args=(self.tmp.name, U("p"), f"writer-{i}", start, out)) for i in range(6)]
        for p in procs:
            p.start()
        time.sleep(0.5)
        start.set()
        results = [out.get(timeout=30) for _ in procs]
        for p in procs:
            p.join(timeout=30)
        self.assertEqual(sum(won for _, won in results), 1, results)

    def test_a_stale_release_does_not_free_the_new_holders_lease(self):
        old = coordination.acquire(U("p"), writer="index-engine", minutes=1, now=dt.datetime.now(UTC) - dt.timedelta(minutes=5))
        new = coordination.acquire(U("p"), writer="aeo-optimization")
        self.assertTrue(new)
        coordination.release(old)                                              # the slow first writer finishes late
        self.assertEqual(coordination.holder(U("p"))["token"], new["token"])
        self.assertFalse(coordination.renew(old))                              # and cannot extend what it lost

    def test_the_same_writer_in_another_process_is_held_back(self):
        ctx = mp.get_context("spawn")
        start, out = ctx.Event(), ctx.Queue()
        p = ctx.Process(target=_race, args=(self.tmp.name, U("p"), "index-engine", start, out))
        p.start()
        start.set()
        self.assertEqual(out.get(timeout=30), ("index-engine", True))
        p.join(timeout=30)
        ok, why = coordination.may_write(self.db, S, U("p"))
        self.assertFalse(ok)
        self.assertIn("index-engine", why)
        self.assertIsNone(coordination.acquire(U("p")))

    def test_a_crashed_holder_neither_wedges_the_lock_nor_keeps_the_page(self):
        ctx = mp.get_context("spawn")
        ready = ctx.Event()
        p = ctx.Process(target=_hold_and_die, args=(self.tmp.name, U("p"), ready))
        p.start()
        p.join(timeout=30)
        self.assertTrue(ready.is_set())
        lease = coordination.acquire(U("p"))                                    # the OS dropped the lock; the lease expired
        self.assertTrue(lease)
        coordination.release(lease)

    def test_url_identity_is_normalized(self):
        a = coordination.acquire("HTTPS://A.Example:443/page/#top", writer="aeo-optimization")
        self.assertTrue(a)
        self.assertIsNone(coordination.acquire("https://a.example/page/?utm_source=x"))
        self.assertEqual(a["url"], "https://a.example/page/")


class LongWrites(Shared):
    def test_a_long_batch_keeps_its_leases_by_renewing_them(self):
        items = [{"id": "a", "site": S, "source": U("p")}]
        with mock.patch.object(config, "COORD_LEASE_MINUTES", 0.02), mock.patch.object(config, "COORD_MAX_HOLD_MINUTES", 1):
            with coordination.Leases(items, "links") as leased:                 # 1.2 s leases, renewed every 0.4 s…
                time.sleep(2.5)                                                 # …but renewal waits at least 1 s
                h = coordination.holder(U("p"))
                self.assertIsNotNone(h)
                self.assertEqual(h["token"], leased.held[0]["token"])
                self.assertEqual(leased.lost, [])
        self.assertIsNone(coordination.holder(U("p")))

    def test_a_hung_batch_stops_renewing_after_the_maximum_hold(self):
        items = [{"id": "a", "site": S, "source": U("p")}]
        with mock.patch.object(config, "COORD_LEASE_MINUTES", 0.02), mock.patch.object(config, "COORD_MAX_HOLD_MINUTES", 0.03):
            with coordination.Leases(items, "links"):
                time.sleep(4)                                                   # max hold 1.8 s, lease 1.2 s
                self.assertIsNone(coordination.holder(U("p")))                  # others may take it now


class OwnRecords(Shared):
    def test_applied_changes_are_recorded_once_for_the_other_engines(self):
        self.db.execute("CREATE TABLE IF NOT EXISTS link_ops(id TEXT, site TEXT, source TEXT, status TEXT, applied_at TEXT)")
        now = dt.datetime.now(UTC).isoformat(timespec="seconds")
        self.db.execute("INSERT INTO link_ops(id, site, source, status, applied_at) VALUES('l1',?,?,'applied',?)", (S, U("p"), now))
        self.assertEqual(coordination.record_changes(self.db, "links", "2000-01-01"), 1)
        self.assertEqual(coordination.record_changes(self.db, "links", "2000-01-01"), 0)   # idempotent
        files = list((Path(self.tmp.name) / "index-engine").glob("*.json"))
        rec = json.loads(files[0].read_text(encoding="utf-8"))
        self.assertEqual((rec["writer"], rec["kind"], rec["urls"], rec["schema"]), ("index-engine", "links", [U("p")], "intervention.v1"))
        self.assertEqual(list((Path(self.tmp.name) / "index-engine").glob("*.tmp")), [])

    def test_off_mode_records_nothing(self):
        with mock.patch.dict("os.environ", {"INDEX_ENGINE_COORDINATION": "off"}):
            self.assertEqual(coordination.record_changes(self.db, "links", "2000-01-01"), 0)
        self.assertFalse((Path(self.tmp.name) / "index-engine").exists())


if __name__ == "__main__":
    unittest.main()
