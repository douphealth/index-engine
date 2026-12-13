"""The portfolio's shared URL write lock (engine/sharedlocks.py, the protocol of amazon-optimization ace/locks.py):
records ACE and this engine both read, a clash with another engine's holder, observe vs enforce, and WPClient.update
taking the lock around every save. With ACE_REPO pointing at a checkout of douphealth/amazon-optimization, ACE's own
Locker runs against the same store."""
import importlib
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from engine import sharedlocks as sl
from engine import wp

URL = "https://www.gearuptofit.com/fitness/keto-guide/"
T0 = datetime(2026, 12, 11, 17, 0, tzinfo=timezone.utc)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = sl.FileCAS(self.root)
        p = mock.patch.object(sl, "log")
        self.log = p.start()
        self.addCleanup(p.stop)
        sl._locker[:] = [None, None]
        self.addCleanup(lambda: sl._locker.__setitem__(slice(None), [None, None]))

    def env(self, mode="observe", url=True):
        e = {"INDEX_ENGINE_SHARED_LOCKS": mode, "INDEX_ENGINE_LOCKS_URL": self.root.as_uri() if url else "",
             "ACE_LOCKS_URL": "", "INDEX_ENGINE_LOCKS_FILE": str(self.root / "none.txt")}
        p = mock.patch.dict(os.environ, e)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(sl.config, "LOCKS_FILE", self.root / "none.txt")
        p.start()
        self.addCleanup(p.stop)

    def ace_holds(self, minutes=20):
        """A live ACE holder, written the way ace/locks.py writes it."""
        rec = {"url": URL, "fence": 4, "holders": [{
            "engine": "ace", "scopes": ["content", "links"], "token": 4, "key": "run-9:123", "revision": "abc",
            "acquired": sl._iso(datetime.now(timezone.utc)),
            "expires": sl._iso(datetime.now(timezone.utc) + timedelta(minutes=minutes))}]}
        _, version = self.store.read(sl.key_for(URL))
        assert self.store.write(sl.key_for(URL), rec, version)


class Protocol(Base):
    def test_key_matches_ace_for_every_variant_of_the_url(self):
        k = sl.key_for(URL)
        self.assertTrue(k.startswith("gearuptofit.com/") and k.endswith(".json"))
        for v in ("http://gearuptofit.com/fitness/keto-guide", "https://GEARUPTOFIT.com/fitness/keto-guide/?x=1#y"):
            self.assertEqual(sl.key_for(v), k)

    def test_acquire_clash_release(self):
        lk = sl.Locker(self.store, now=lambda: T0, sleep=lambda s: None)
        a = lk.acquire(URL, ["content", "links"], revision="r1", key="k1")
        self.assertTrue(a.ok)
        self.assertEqual(a.token, 1)
        other = sl.Locker(self.store, engine="ace", now=lambda: T0, sleep=lambda s: None)
        b = other.acquire(URL, ["content"], key="k2")
        self.assertFalse(b.ok)
        self.assertIn("locked by index-engine", b.detail)
        self.assertTrue(other.acquire(URL, ["title"], key="k3").ok, "another scope may proceed")
        self.assertTrue(lk.check(a))
        self.assertTrue(lk.acquire(URL, ["content", "links"], key="k1").ok, "a retry with the same key is ours")
        self.assertTrue(lk.release(a))
        self.assertFalse(lk.check(a))
        self.assertEqual(lk.acquire(URL, ["content"], key="k4").token, 3, "the fence only grows")

    def test_an_expired_holder_never_blocks(self):
        self.ace_holds(minutes=-1)
        self.assertTrue(sl.Locker(self.store).acquire(URL, list(sl.SCOPES)).ok)

    def test_a_lost_race_rereads_and_sees_the_winner(self):
        lk = sl.Locker(self.store, sleep=lambda s: None)
        real = self.store.write
        calls = []

        def racing(key, record, version):
            if not calls:
                calls.append(1)
                self.ace_holds()                   # ACE wins between our read and our write
            return real(key, record, version)
        with mock.patch.object(self.store, "write", side_effect=racing):
            got = lk.acquire(URL, ["content"])
        self.assertFalse(got.ok)
        self.assertIn("locked by ace", got.detail)


class Guard(Base):
    def test_off_without_a_store_changes_nothing(self):
        self.env("observe", url=False)
        with sl.guard(URL, "body") as g:
            g.check()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_observe_logs_but_never_blocks(self):
        self.env("observe")
        self.ace_holds()
        with sl.guard(URL, "body") as g:
            g.check()
        self.assertIn("enforce would not save", self.log.call_args[0][0])

    def test_enforce_refuses_a_page_another_engine_holds(self):
        self.env("enforce")
        self.ace_holds()
        with self.assertRaises(sl.Refused):
            with sl.guard(URL, "body"):
                self.fail("entered")

    def test_enforce_fails_closed_without_a_store_or_when_it_is_down(self):
        self.env("enforce", url=False)
        with self.assertRaises(sl.Refused):
            sl.guard(URL, "body").__enter__()
        self.env("enforce")
        sl._locker[:] = [None, None]
        with mock.patch.object(sl.FileCAS, "read", side_effect=OSError("down")):
            with self.assertRaises(sl.Refused):
                sl.guard(URL, "body").__enter__()

    def test_enforce_refuses_when_the_token_is_gone_before_the_save(self):
        self.env("enforce")
        with self.assertRaises(sl.Refused):
            with sl.guard(URL, "body") as g:
                (self.root / sl.key_for(URL)).unlink()      # dropped (expired and cleared by someone else)
                g.check()

    def test_the_lock_is_released_after_the_save(self):
        self.env("enforce")
        with sl.guard(URL, "body"):
            rec = json.loads((self.root / sl.key_for(URL)).read_text())
            self.assertEqual([h["engine"] for h in rec["holders"]], ["index-engine"])
            self.assertEqual(rec["holders"][0]["revision"], sl.revision("body"))
        self.assertEqual(json.loads((self.root / sl.key_for(URL)).read_text())["holders"], [])


class Update(Base):
    def setUp(self):
        super().setUp()
        from engine import runner           # a save needs a runner context (runner.writes_blocked fails closed)
        ctx = runner.local_context("test")
        ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)

    def client(self):
        c = wp.WPClient.__new__(wp.WPClient)
        c.raw = mock.Mock(return_value=("old", "2026-12-11T00:00:00"))
        c._call = mock.Mock(side_effect=lambda method, path, **kw: {"id": 5, "content": {"raw": kw["json"]["content"]}})
        c.helper_features = mock.Mock(return_value=frozenset())
        return c

    def test_update_saves_under_the_lock_and_refuses_in_enforce_when_held(self):
        self.env("enforce")
        c = self.client()
        self.assertEqual(c.update(5, "posts", "new", expect="old", url=URL), {"id": 5, "content": {"raw": "new"}})
        self.ace_holds()
        with self.assertRaises(wp.WriteConflict) as cm:          # callers already skip and retry a WriteConflict
            c.update(5, "posts", "newer", expect="old", url=URL)
        self.assertIsInstance(cm.exception, wp.LockRefused)
        self.assertEqual(c._call.call_count, 1, "nothing saved while ACE holds the page")

    def test_a_runner_that_lost_its_lease_saves_nothing(self):
        from engine import runner
        self.env("observe", url=False)
        c = self.client()
        with mock.patch.object(runner, "writes_blocked", return_value="the runner lease was taken by another runner"):
            with self.assertRaises(wp.LockRefused):
                c.update(5, "posts", "new", expect="old", url=URL)
        self.assertEqual(c._call.call_count, 0)

    def test_update_without_a_url_or_store_behaves_as_before(self):
        self.env("observe", url=False)
        c = self.client()
        c.update(5, "posts", "new", expect="old")
        with self.assertRaises(wp.WriteConflict):
            c.update(5, "posts", "new", expect="changed")
        self.assertEqual(c._call.call_count, 1)


@unittest.skipUnless(os.environ.get("ACE_REPO"), "ACE_REPO (a checkout of amazon-optimization) not set")
class AgainstAce(Base):
    def test_ace_and_this_engine_see_each_other(self):
        sys.path.insert(0, os.environ["ACE_REPO"])
        self.addCleanup(sys.path.remove, os.environ["ACE_REPO"])
        ace = importlib.import_module("ace.locks")
        theirs = ace.Locker(ace.FileCAS(self.root), sleep=lambda s: None)
        ours = sl.Locker(self.store, sleep=lambda s: None)
        self.assertEqual(ace.key_for(URL), sl.key_for(URL))
        a = theirs.acquire(URL, ["content", "links"], revision="r", key="run:1")
        self.assertTrue(a.ok)
        self.assertIn("locked by ace", ours.acquire(URL, list(sl.SCOPES)).detail)
        theirs.release(a)
        b = ours.acquire(URL, list(sl.SCOPES), key="ie:1")
        self.assertTrue(b.ok)
        self.assertEqual(b.token, 2)
        self.assertIn("locked by index-engine", theirs.acquire(URL, ["content"]).detail)


if __name__ == "__main__":
    unittest.main()
