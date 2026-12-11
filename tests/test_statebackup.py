"""Encrypted state snapshots (engine/statebackup.py): a round trip restores the same database, a wrong key, a damaged
file or a broken database never replaces anything, and a restore of an older snapshot holds writes for a day."""
import base64
import datetime as dt
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from engine import statebackup, store

try:
    import cryptography  # noqa: F401
    HAVE_CRYPTO = True
except ImportError:          # the PC's engine runs without it; the hosted runner installs it (requirements-hosted.txt)
    HAVE_CRYPTO = False

UTC = dt.timezone.utc
KEY = bytes(range(32))


def make_db(path, rows=3):
    db = sqlite3.connect(str(path))
    db.executescript(store.SCHEMA)
    for i in range(rows):
        db.execute("INSERT INTO urls(url, site) VALUES(?, 'a.example')", (f"https://a.example/{i}/",))
    db.commit()
    db.close()


@unittest.skipUnless(HAVE_CRYPTO, "cryptography is not installed (state backups are off on this machine)")
class RoundTrip(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.live = self.dir / "live.db"
        make_db(self.live)

    def test_round_trip_restores_the_same_rows_and_records_the_snapshot(self):
        blob, meta = statebackup.snapshot(self.live, key=KEY, meta={"runner": "OWNER-PC"})
        self.assertTrue(blob.startswith(statebackup.MAGIC))
        self.assertNotIn(b"a.example", blob, "the snapshot is encrypted")
        target = self.dir / "restored" / "index_engine.db"
        out = statebackup.restore_bytes(blob, KEY, target)
        self.assertEqual(out["runner"], "OWNER-PC")
        db = sqlite3.connect(str(target))
        try:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM urls").fetchone()[0], 3)
        finally:
            db.close()
        self.assertIsNone(statebackup.quiet(target=target), "a fresh snapshot needs no quiet period")

    def test_wrong_key_and_tampering_are_refused_and_nothing_is_written(self):
        blob, _ = statebackup.snapshot(self.live, key=KEY)
        target = self.dir / "t.db"
        with self.assertRaises(statebackup.BackupError):
            statebackup.restore_bytes(blob, bytes(32), target)
        bad = bytearray(blob)
        bad[-5] ^= 1
        with self.assertRaises(statebackup.BackupError):
            statebackup.restore_bytes(bytes(bad), KEY, target)
        with self.assertRaises(statebackup.BackupError):
            statebackup.restore_bytes(b"not a snapshot at all, long enough to parse", KEY, target)
        self.assertFalse(target.exists())

    def test_an_existing_database_is_replaced_only_with_force_and_kept(self):
        blob, _ = statebackup.snapshot(self.live, key=KEY)
        target = self.dir / "t.db"
        make_db(target, rows=9)
        with self.assertRaises(statebackup.BackupError):
            statebackup.restore_bytes(blob, KEY, target)
        statebackup.restore_bytes(blob, KEY, target, force=True)
        kept = target.with_name("t.db.pre-restore")
        self.assertTrue(kept.exists())
        db = sqlite3.connect(str(kept))
        try:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM urls").fetchone()[0], 9)
        finally:
            db.close()

    def test_a_database_without_the_engine_tables_is_never_installed(self):
        other = self.dir / "other.db"
        db = sqlite3.connect(str(other))
        db.execute("CREATE TABLE x(a)")
        db.commit()
        db.close()
        blob, _ = statebackup.snapshot(other, key=KEY)
        with self.assertRaises(statebackup.BackupError) as e:
            statebackup.restore_bytes(blob, KEY, self.dir / "t.db")
        self.assertIn("missing tables", str(e.exception))
        self.assertFalse((self.dir / "t.db").exists())

    def test_an_old_snapshot_holds_submissions_and_changes_for_a_day(self):
        blob, meta = statebackup.snapshot(self.live, key=KEY)
        target = self.dir / "t.db"
        later = dt.datetime.fromisoformat(meta["taken_at"]).astimezone(UTC) + dt.timedelta(hours=20)
        out = statebackup.restore_bytes(blob, KEY, target, now=later)
        self.assertIn("quiet_until", out)
        self.assertIn("state restored", statebackup.quiet(now=later + dt.timedelta(hours=1), target=target))
        self.assertIsNone(statebackup.quiet(now=later + dt.timedelta(hours=25), target=target))

    def test_upload_and_download_through_the_dashboard_parts(self):
        class Dash:
            def __init__(self):
                self.parts, self.rec = {}, None

            def backup_begin(self, meta):
                self.rec = {**meta, "generation": 4}
                return {"ok": True, "generation": 4}

            def backup_part(self, sid, n, text):
                base64.b64decode(text, validate=True)
                self.parts[n] = text

            def backup_complete(self, sid):
                assert len(self.parts) == self.rec["parts"]

            def backup_latest(self):
                return {"latest": self.rec}

            def backup_get_part(self, sid, n):
                return self.parts[n]

        d = Dash()
        blob, meta = statebackup.snapshot(self.live, key=KEY)
        with mock.patch.object(statebackup, "PART_BYTES", 1000):
            out = statebackup.upload(d, blob, meta)
        self.assertGreater(out["parts"], 1)
        back, rec = statebackup.download_latest(d)
        self.assertEqual(back, blob)
        d.parts[0] = base64.b64encode(b"x" * 1000).decode()
        with self.assertRaises(statebackup.BackupError):
            statebackup.download_latest(d)


def iso(d):
    return d.astimezone(UTC).isoformat(timespec="seconds")


NOW = dt.datetime.now(UTC)


class Continuity(unittest.TestCase):
    PREV = {"runner_id": "gha-1-1", "kind": "hosted", "fence": 5, "renewed_at": iso(NOW - dt.timedelta(minutes=5))}

    def state(self, **kw):
        return {"runner_id": "gha-1-1", "fence": 5, "taken_at": iso(NOW - dt.timedelta(minutes=1)), **kw}

    def test_the_previous_holders_last_word_is_continuous(self):
        self.assertIsNone(statebackup.continuity(self.state(), self.PREV, 6))
        self.assertIsNone(statebackup.continuity({}, None, 1), "nobody held the lease before")

    def test_anything_else_is_uncertain(self):
        cases = {
            "another runner's state": self.state(runner_id="OWNER-PC"),
            "an older fence of the same runner": self.state(fence=4),
            "saved before the holder's last renewal": self.state(taken_at=iso(NOW - dt.timedelta(minutes=9))),
            "no timestamp": self.state(taken_at=None),
        }
        for what, st in cases.items():
            self.assertIsNotNone(statebackup.continuity(st, self.PREV, 6), what)
        self.assertIn("changed hands", statebackup.continuity(self.state(), self.PREV, 8))


class FakeDash:
    """The dashboard's snapshot store as the engine sees it: the record carries the runner and fence the upload was
    sent under (the dashboard takes them from X-Runner-Id / X-Runner-Fence)."""

    def __init__(self, blob=None, runner_id=None, fence=None, taken_at=None, fail=False):
        self.blob, self.fail, self.reads = blob, fail, 0
        self.rec = None if blob is None else {"id": "s1", "parts": 1, "runner_id": runner_id, "fence": fence,
                                              "taken_at": taken_at, "sha256": __import__("hashlib").sha256(blob).hexdigest()}

    def backup_latest(self):
        self.reads += 1
        if self.fail:
            raise OSError("dashboard unreachable")
        return {"latest": self.rec}

    def backup_get_part(self, sid, n):
        return base64.b64encode(self.blob).decode()


@unittest.skipUnless(HAVE_CRYPTO, "cryptography is not installed (state backups are off on this machine)")
class Handoff(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        p = mock.patch.object(statebackup, "log")
        p.start()
        self.addCleanup(p.stop)

    def snap(self, name, rows, runner_id, fence, hours_ago=0):
        live = self.dir / f"{name}.db"
        make_db(live, rows)
        extra = {"taken_at": iso(dt.datetime.now(UTC) - dt.timedelta(hours=hours_ago))} if hours_ago else None
        with mock.patch.dict(os.environ, {"INDEX_ENGINE_RUNNER_ID": runner_id, "INDEX_ENGINE_RUNNER_FENCE": str(fence)}):
            blob, meta = statebackup.snapshot(live, key=KEY, meta=extra)
        self.assertEqual((meta["runner_id"], meta["fence"]), (runner_id, fence))
        return blob, meta

    def cache(self, blob):
        f = self.dir / "snapshot.iebk"
        f.write_bytes(blob)
        return f

    def rows(self, target):
        db = sqlite3.connect(str(target))
        try:
            return db.execute("SELECT COUNT(*) FROM urls").fetchone()[0]
        finally:
            db.close()

    def prev(self, runner_id, fence, renewed_min_ago):
        return {"runner_id": runner_id, "kind": "hosted" if runner_id.startswith("gha") else "pc", "fence": fence,
                "renewed_at": iso(dt.datetime.now(UTC) - dt.timedelta(minutes=renewed_min_ago))}

    def test_one_hosted_job_after_another_uses_the_cache_without_reading_the_dashboard(self):
        blob, _ = self.snap("a", 4, "gha-1-1", 5)
        d, target = FakeDash(fail=True), self.dir / "out" / "index_engine.db"
        out = statebackup.handoff(d, self.prev("gha-1-1", 5, 3), 6, KEY, self.cache(blob), target)
        self.assertEqual(out, {"source": "cache", "quiet": None})
        self.assertEqual(d.reads, 0)
        self.assertEqual(self.rows(target), 4)
        self.assertIsNone(statebackup.quiet(target=target))

    def test_taking_over_from_the_pc_installs_the_newer_snapshot_and_goes_quiet(self):
        old, _ = self.snap("old", 2, "gha-0-1", 3, hours_ago=30)                     # the hosted cache from an earlier outage
        pc, meta = self.snap("pc", 7, "OWNER-PC", 5, hours_ago=5)      # the PC's daily snapshot; it kept ticking after
        d, target = FakeDash(pc, "OWNER-PC", 5, meta["taken_at"]), self.dir / "out" / "index_engine.db"
        out = statebackup.handoff(d, self.prev("OWNER-PC", 5, 1), 6, KEY, self.cache(old), target)
        self.assertEqual(out["source"], "dashboard")
        self.assertEqual(self.rows(target), 7)
        self.assertIn("before OWNER-PC last renewed", out["quiet"])
        self.assertIn("uncertain", statebackup.quiet(target=target))

    def test_a_continuous_dashboard_snapshot_beats_a_stale_cache(self):
        old, _ = self.snap("old", 2, "gha-0-1", 3, hours_ago=30)
        last, meta = self.snap("last", 9, "gha-2-1", 8)
        d, target = FakeDash(last, "gha-2-1", 8, meta["taken_at"]), self.dir / "out" / "index_engine.db"
        out = statebackup.handoff(d, self.prev("gha-2-1", 8, 2), 9, KEY, self.cache(old), target)
        self.assertEqual(out, {"source": "dashboard", "quiet": None})
        self.assertEqual(self.rows(target), 9)

    def test_an_unreachable_dashboard_is_a_doubt_not_a_pass(self):
        old, _ = self.snap("old", 2, "gha-0-1", 3, hours_ago=30)
        target = self.dir / "out" / "index_engine.db"
        out = statebackup.handoff(FakeDash(fail=True), self.prev("OWNER-PC", 5, 1), 6, KEY, self.cache(old), target)
        self.assertEqual(out["source"], "cache")
        self.assertIn("could not be read", out["quiet"])
        self.assertTrue(statebackup.quiet(target=target))

    def test_no_state_anywhere_never_starts(self):
        with self.assertRaises(statebackup.BackupError):
            statebackup.handoff(FakeDash(), self.prev("OWNER-PC", 5, 1), 6, KEY, self.dir / "none.iebk",
                                self.dir / "out" / "index_engine.db")

    def test_a_quiet_period_survives_the_next_jobs_fresh_snapshot(self):
        blob, _ = self.snap("a", 3, "gha-1-1", 5)
        target = self.dir / "out" / "index_engine.db"
        statebackup.restore_bytes(blob, KEY, target)
        until = statebackup.mark_quiet("test: uncertain handoff", target=target)
        with mock.patch.dict(os.environ, {"INDEX_ENGINE_RUNNER_ID": "gha-1-1", "INDEX_ENGINE_RUNNER_FENCE": "5"}):
            again, meta = statebackup.snapshot(target, key=KEY)
        self.assertEqual(meta["quiet_until"], until)
        (self.dir / "out" / "restored.json").unlink()
        statebackup.restore_bytes(again, KEY, target, force=True)        # fresh: on its own it would not be quiet
        self.assertTrue(statebackup.quiet(target=target), "the running quiet period is not dropped")

    def test_pc_handback_installs_the_hosted_runners_last_word_or_goes_quiet(self):
        target = self.dir / "pc" / "index_engine.db"
        target.parent.mkdir()
        make_db(target, 1)
        last, meta = self.snap("last", 6, "gha-4-1", 11)
        lease = mock.Mock(id="OWNER-PC", fence=12, previous=self.prev("gha-4-1", 11, 2))
        with mock.patch.object(statebackup, "load_key", return_value=KEY):
            got = statebackup.pc_handback(FakeDash(last, "gha-4-1", 11, meta["taken_at"]), lease, target)
            self.assertEqual(got, "installed the other runner's last snapshot")
            self.assertEqual(self.rows(target), 6)
            self.assertIsNone(statebackup.quiet(target=target))
            lease.previous = self.prev("gha-5-1", 13, 2)                 # a later job left no snapshot
            lease.fence = 14
            got = statebackup.pc_handback(FakeDash(last, "gha-4-1", 11, meta["taken_at"]), lease, target)
        self.assertTrue(got.startswith("quiet"))
        self.assertEqual(self.rows(target), 6, "the local database is kept")
        self.assertIn("lease came back from gha-5-1", statebackup.quiet(target=target))
        self.assertIsNone(statebackup.pc_handback(None, mock.Mock(id="OWNER-PC", fence=3,
                                                                  previous={"runner_id": "OWNER-PC", "fence": 2}), target))

    def test_upload_due_follows_the_newest_snapshots_age(self):
        d = FakeDash(b"x", "gha", 1, iso(dt.datetime.now(UTC) - dt.timedelta(minutes=20)))
        self.assertFalse(statebackup.upload_due(d, 1))
        d.rec["taken_at"] = iso(dt.datetime.now(UTC) - dt.timedelta(minutes=70))
        self.assertTrue(statebackup.upload_due(d, 1))
        self.assertTrue(statebackup.upload_due(FakeDash(), 1))


class Keys(unittest.TestCase):
    def test_key_file_is_created_once_and_never_overwritten(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "k.txt"
            _, made = statebackup.new_key_file(p)
            self.assertTrue(made)
            first = p.read_text()
            _, made = statebackup.new_key_file(p)
            self.assertFalse(made)
            self.assertEqual(p.read_text(), first)
            with mock.patch.dict(os.environ, {"INDEX_ENGINE_BACKUP_KEY": ""}), \
                    mock.patch.object(statebackup.config, "BACKUP_KEY_FILE", p):
                self.assertEqual(len(statebackup.load_key()), 32)

    def test_bad_keys_are_refused(self):
        for raw in ("not base64!!", base64.b64encode(b"short").decode()):
            with mock.patch.dict(os.environ, {"INDEX_ENGINE_BACKUP_KEY": raw}):
                with self.assertRaises(statebackup.BackupError):
                    statebackup.load_key()

    def test_no_key_means_no_backup_and_no_error(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"INDEX_ENGINE_BACKUP_KEY": ""}), \
                mock.patch.object(statebackup.config, "BACKUP_KEY_FILE", Path(tmp) / "none.txt"), \
                mock.patch.object(statebackup, "log"):
            self.assertIsNone(statebackup.after_daily_run(object()))
            self.assertIsNone(statebackup.after_daily_run(None))


if __name__ == "__main__":
    unittest.main()
