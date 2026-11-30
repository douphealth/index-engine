"""Weekly maintenance at the end of the daily run (indexengine.maintenance): the database is checked, backed up to
out/backups/db/auto-YYYYMMDD.db (the newest 2 kept), logs older than 60 days and ticks rows older than 30 are deleted,
snapshots older than 90 days keep one per site and day, and a damaged database raises database_damaged with no backup.
Undo backups (backups/links, backups/cleanup) and the hand-made before-pr* copies are never touched."""
import datetime as dt
import io
import os
import shutil
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import indexengine as ie
from engine import config, store


def iso(days_ago, hour=12):
    t = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days_ago)).replace(hour=hour, minute=0, second=0,
                                                                                    microsecond=0)
    return t.isoformat()


def age(path, days):
    t = time.time() - days * 86400
    os.utime(path, (t, t))


class Sandbox(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ie-maint-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        for name, value in (("OUT", self.tmp), ("DB_PATH", self.tmp / "t.db"), ("LOG_DIR", self.tmp / "logs")):
            p = patch.object(config, name, value)
            p.start()
            self.addCleanup(p.stop)
        for p in (patch.object(ie, "log", lambda *a, **k: None), patch("sys.stdout", io.StringIO())):
            p.start()
            self.addCleanup(p.stop)
        self.db = store.connect()
        self.addCleanup(self.db.close)
        config.LOG_DIR.mkdir(parents=True, exist_ok=True)

    def file(self, rel, days_old=0, text="x"):
        p = self.tmp / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        age(p, days_old)
        return p


class Logs(Sandbox):
    def test_old_logs_go_and_new_ones_and_undo_backups_stay(self):
        old_run = self.file("logs/run-20260901-103000.txt", 61)
        old_ticks = self.file("logs/ticks-20260901.txt", 75)
        new_run = self.file("logs/run-20261130-103000.txt", 1)
        edge = self.file("logs/fresh-20261001-101000.txt", 59)
        undo_link = self.file("backups/links/abc.json", 400)
        undo_cleanup = self.file("backups/cleanup/def.json", 400)
        manual = self.file("backups/db/before-pr1.db", 400)
        done = ie.maintenance(self.db, force=True)
        self.assertEqual(done["logs_deleted"], 2)
        self.assertFalse(old_run.exists())
        self.assertFalse(old_ticks.exists())
        for p in (new_run, edge, undo_link, undo_cleanup, manual):
            self.assertTrue(p.exists(), p)


class Backups(Sandbox):
    def test_a_third_automatic_backup_removes_the_oldest(self):
        first = self.file("backups/db/auto-20261101.db")
        second = self.file("backups/db/auto-20261108.db")
        manual = self.file("backups/db/before-pr12.db")
        self.db.execute("INSERT INTO local_runs(started_at, status, trigger) VALUES('2026-11-30T08:30:00+00:00', 'ok', "
                        "'schedule')")
        self.db.commit()
        done = ie.maintenance(self.db, force=True)
        today = config.OUT / "backups" / "db" / f"auto-{dt.datetime.now():%Y%m%d}.db"
        self.assertEqual(Path(done["backup"]), today)
        self.assertFalse(first.exists())
        self.assertTrue(second.exists())
        self.assertTrue(manual.exists(), "a hand-made copy is the owner's to delete")
        self.assertEqual(sorted(p.name for p in today.parent.glob("auto-*.db")), [second.name, today.name])
        with closing(sqlite3.connect(str(today))) as copy:   # a real, readable copy of the database
            self.assertEqual(copy.execute("SELECT status FROM local_runs").fetchone()[0], "ok")

    def test_weekly_not_every_day(self):
        self.assertIsNotNone(ie.maintenance(self.db))
        self.assertIsNone(ie.maintenance(self.db), "done today: not again until a week has passed")
        store.set_meta(self.db, "__engine__", last_maintenance=iso(8))
        self.assertIsNotNone(ie.maintenance(self.db))


class Rows(Sandbox):
    def test_snapshots_older_than_90_days_keep_one_per_site_and_day(self):
        for site in ("a.example", "b.example"):
            for hour in (6, 12, 18):
                self.db.execute("INSERT INTO snapshots(run_at, site, data) VALUES(?,?,?)", (iso(120, hour), site, f"{hour}"))
                self.db.execute("INSERT INTO snapshots(run_at, site, data) VALUES(?,?,?)", (iso(100, hour), site, f"{hour}"))
                self.db.execute("INSERT INTO snapshots(run_at, site, data) VALUES(?,?,?)", (iso(10, hour), site, f"{hour}"))
        self.db.commit()
        done = ie.maintenance(self.db, force=True)
        self.assertEqual(done["snapshots_thinned"], 8)
        old = self.db.execute("SELECT site, substr(run_at, 1, 10) AS day, COUNT(*) AS n, MAX(data) AS kept FROM snapshots "
                              "WHERE run_at < ? GROUP BY site, day", (iso(90),)).fetchall()
        self.assertEqual(len(old), 4)
        self.assertTrue(all(r["n"] == 1 and r["kept"] == "18" for r in old), "the day's last snapshot is kept")
        recent = self.db.execute("SELECT COUNT(*) FROM snapshots WHERE run_at >= ?", (iso(90),)).fetchone()[0]
        self.assertEqual(recent, 6, "recent snapshots are all kept")

    def test_ticks_older_than_30_days_are_deleted(self):
        for days in (45, 31, 29, 0):
            self.db.execute("INSERT INTO ticks(at, outcome, ms, error) VALUES(?, 'idle', 5, NULL)", (iso(days),))
        self.db.commit()
        done = ie.maintenance(self.db, force=True)
        self.assertEqual(done["ticks_deleted"], 2)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM ticks").fetchone()[0], 2)


class Damaged(Sandbox):
    def corrupt(self, path):
        """A database whose big table has a garbage page: it opens, but its integrity check fails."""
        db = store.connect(path)
        db.execute("CREATE TABLE filler(x TEXT)")
        db.executemany("INSERT INTO filler(x) VALUES(?)", [("y" * 300,) for _ in range(3000)])
        db.commit()
        root = db.execute("SELECT rootpage FROM sqlite_master WHERE name='filler'").fetchone()[0]
        size = db.execute("PRAGMA page_size").fetchone()[0]
        db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        db.execute("PRAGMA journal_mode=DELETE")
        db.close()
        with open(path, "r+b") as fh:
            fh.seek((root - 1) * size)
            fh.write(b"\xff" * 64)
        return store.connect(path)

    def test_a_damaged_database_raises_the_alert_and_is_not_backed_up(self):
        good = self.file("backups/db/auto-20261101.db", text="the last good copy")
        db = self.corrupt(self.tmp / "damaged.db")
        self.addCleanup(db.close)
        done = ie.maintenance(db, force=True)
        self.assertTrue(done["damaged"])
        alert = db.execute("SELECT severity, message FROM alerts WHERE kind='database_damaged'").fetchone()
        self.assertEqual(alert["severity"], "high")
        self.assertIn("integrity check", alert["message"])
        self.assertEqual([p.name for p in good.parent.glob("auto-*.db")], [good.name], "no backup over the good one")
        self.assertEqual(good.read_text(encoding="utf-8"), "the last good copy")
        self.assertIsNone(store.get_meta(db, "__engine__").get("last_maintenance"), "tried again next daily run")


if __name__ == "__main__":
    unittest.main()
