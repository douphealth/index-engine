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
