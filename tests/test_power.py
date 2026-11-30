"""The PC's part in running unattended (engine/power.py): stay awake during a run, keep the wake task in step, run
the main task under pythonw.exe when the owner asks (and switch back when hidden ticks stop), and never trust a run lock
left from before a reboot or by a process whose pid was reused."""
import datetime as dt
import json
import os
import shutil
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from engine import config, power, store


def memory_db():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript(store.SCHEMA)
    for migration in store.MIGRATIONS:
        try:
            db.execute(migration)
        except sqlite3.OperationalError:
            pass
    return db


class Runner:
    def __init__(self, out="moved", code=0):
        self.calls, self.out, self.code = [], out, code

    def __call__(self, argv, **kw):
        self.calls.append(argv)
        return SimpleNamespace(returncode=self.code, stdout=self.out + "\r\n", stderr="")


class WakeTask(unittest.TestCase):
    def test_wake_time_is_one_minute_after_and_wraps(self):
        self.assertEqual(power.wake_time("10:30"), "10:31")
        self.assertEqual(power.wake_time("09:59"), "10:00")
        self.assertEqual(power.wake_time("23:59"), "00:00")

    def test_moved_once_then_only_when_the_time_changes(self):
        db, r = memory_db(), Runner()
        self.assertEqual(power.sync_wake_task(db, "10:30", runner=r, platform="win32", live=True), "10:31")
        self.assertIn("-At '10:31'", r.calls[0][-1])
        self.assertIn("Index Engine (wake)", r.calls[0][-1])
        self.assertIsNone(power.sync_wake_task(db, "10:30", runner=r, platform="win32", live=True))
        self.assertEqual(len(r.calls), 1, "no PowerShell call while the time is unchanged")
        self.assertEqual(power.sync_wake_task(db, "06:15", runner=r, platform="win32", live=True), "06:16")
        self.assertEqual(len(r.calls), 2)

    def test_no_task_is_remembered_and_not_created(self):
        db, r = memory_db(), Runner(out="absent")
        self.assertIsNone(power.sync_wake_task(db, "10:30", runner=r, platform="win32", live=True))
        self.assertNotIn("Register-ScheduledTask", r.calls[0][-1])
        power.sync_wake_task(db, "10:30", runner=r, platform="win32", live=True)
        self.assertEqual(len(r.calls), 1)

    def test_a_failure_is_retried_next_tick(self):
        db = memory_db()
        power.sync_wake_task(db, "10:30", runner=Runner(out="", code=1), platform="win32", live=True)
        r = Runner()
        self.assertEqual(power.sync_wake_task(db, "10:30", runner=r, platform="win32", live=True), "10:31")

    def test_never_outside_windows_or_the_engines_own_database(self):
        db, r = memory_db(), Runner()
        self.assertIsNone(power.sync_wake_task(db, "10:30", runner=r, platform="linux", live=True))
        self.assertIsNone(power.sync_wake_task(db, "10:30", runner=r, platform="win32", live=False))
        self.assertIsNone(power.sync_wake_task(db, "25:99x", runner=r, platform="win32", live=True))
        self.assertEqual(r.calls, [])
        self.assertIsNone(power.sync_wake_task(db, "10:30", runner=r, platform="win32"),
                          "the test database is not the engine's, so nothing is moved")


class KeepAwake(unittest.TestCase):
    def test_the_run_lock_holds_the_pc_awake_and_lets_go(self):
        import tempfile
        from pathlib import Path

        import indexengine
        from engine import config
        calls = []
        with patch.object(power, "keep_awake", side_effect=lambda on: calls.append(on) or True), \
                patch.object(config, "LOCK_FILE", Path(tempfile.mkdtemp()) / "run.lock"):
            with indexengine.RunLock():
                self.assertEqual(calls, [True])
        self.assertEqual(calls, [True, False])

    def test_off_windows_it_does_nothing(self):
        with patch.object(power.sys, "platform", "linux"):
            self.assertFalse(power.keep_awake(True))


class TaskRunner:
    """Stands in for subprocess.run: PowerShell calls are recorded; a pythonw.exe canary runs its -c code for real
    (it writes the marker file) unless the canary is meant to fail."""

    def __init__(self, canary_ok=True, out="set"):
        self.ps, self.canaries, self.canary_ok, self.out = [], [], canary_ok, out

    def __call__(self, argv, **kw):
        if str(argv[0]).endswith("pythonw.exe"):
            self.canaries.append(argv)
            if self.canary_ok:
                exec(argv[2])
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        self.ps.append(argv[-1])
        return SimpleNamespace(returncode=0, stdout=self.out + "\r\n", stderr="")


class TaskAction(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ie-task-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        for name in ("python.exe", "pythonw.exe"):
            (self.tmp / name).write_text("", encoding="utf-8")
        self.python, self.pythonw = self.tmp / "python.exe", self.tmp / "pythonw.exe"
        self.clock, self.on_sleep = [0.0], None

        def sleep(s):
            self.clock[0] += s
            if self.on_sleep:
                self.on_sleep()
        for p in (patch.object(config, "OUT", self.tmp), patch.object(power, "log", lambda *a, **k: None),
                  patch.object(power, "_clock", lambda: self.clock[0]), patch.object(power, "_sleep", sleep),
                  patch.object(power, "keep_awake", lambda on: False)):
            p.start()
            self.addCleanup(p.stop)
        self.db = memory_db()

    def sync(self, enabled, runner, exe=None):
        return power.sync_task_action(self.db, enabled, runner=runner, platform="win32", live=True, exe=exe or self.python)

    def meta(self):
        return store.get_meta(self.db, "__engine__")

    def test_switched_to_pythonw_once_after_its_canary(self):
        r = TaskRunner()
        self.assertEqual(self.sync(True, r), "pythonw.exe")
        self.assertEqual(len(r.canaries), 1)
        self.assertEqual(len(r.ps), 1)
        self.assertIn("Set-ScheduledTask -TaskName 'Index Engine' -Action", r.ps[0])
        self.assertIn(f"Execute='{self.pythonw}'", r.ps[0])
        self.assertIn("$a.Arguments", r.ps[0], "the arguments and working directory are kept")
        self.assertIn("$a.WorkingDirectory", r.ps[0])
        self.assertNotIn("(wake)", r.ps[0], "the wake task stays on python.exe")
        self.assertEqual(self.meta()["task_action"], "pythonw.exe")
        self.assertIsNone(self.sync(True, r))
        self.assertEqual((len(r.ps), len(r.canaries)), (1, 1), "nothing more on the next tick")
        self.assertEqual(list(self.tmp.glob("pythonw-canary-*")), [], "the canary cleans up its marker")

    def test_turning_it_off_switches_back(self):
        r = TaskRunner()
        self.sync(True, r)
        self.assertEqual(self.sync(False, r), "python.exe")
        self.assertIn(f"Execute='{self.python}'", r.ps[-1])
        self.assertEqual(self.meta()["task_action"], "python.exe")
        self.assertIsNone(self.sync(False, r))
        self.assertEqual(len(r.ps), 2)

    def test_turned_off_it_never_touches_a_task_it_did_not_change(self):
        r = TaskRunner()
        self.assertIsNone(self.sync(False, r))
        self.assertEqual(r.ps, [])

    def test_on_unless_the_owner_turned_it_off(self):
        """Since 30 Nov 2026: a key the owner never set means on; only an explicit false keeps the console window."""
        for settings, want in (({}, True), (None, True), ({"run_hidden": None}, True), ({"run_hidden": True}, True),
                               ({"run_hidden": False}, False)):
            self.assertIs(power.hidden_wanted(settings), want, settings)
        r = TaskRunner()
        self.assertEqual(self.sync(power.hidden_wanted({}), r), "pythonw.exe", "the canary still decides")
        self.assertEqual(len(r.canaries), 1)

    def test_a_failed_canary_leaves_the_task_unchanged(self):
        r = TaskRunner(canary_ok=False)
        with patch.object(power, "CANARY_S", 0.3):
            self.assertIsNone(self.sync(True, r))
            self.assertIsNone(self.sync(True, r))
        self.assertEqual((len(r.canaries), r.ps), (1, []), "tried once an hour, not on every tick")
        self.assertIsNone(self.meta().get("task_action"))
        two_hours_ago = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=2)).isoformat()
        store.set_meta(self.db, "__engine__", task_action_failed_at=two_hours_ago)
        r.canary_ok = True
        self.assertEqual(self.sync(True, r), "pythonw.exe")
        self.assertEqual(len(r.canaries), 2)
        self.assertIsNone(self.meta().get("task_action_failed_at"))

    def test_a_refused_task_change_after_a_good_start_test_is_kept_apart(self):
        """Review of 30 Nov 2026 (PC-1): the canary passed, Set-ScheduledTask said 'Access is denied', and the doctor's PC
        row said pythonw.exe had failed its start test."""
        from engine import doctor

        class Denied(TaskRunner):
            def __call__(self, argv, **kw):
                got = super().__call__(argv, **kw)
                if str(argv[0]).endswith("pythonw.exe"):
                    return got
                return SimpleNamespace(returncode=1, stdout="", stderr="Set-ScheduledTask : Access is denied.\r\nAt line:1 char:262")
        said = []
        self.assertIsNone(power.sync_task_action(self.db, True, runner=Denied(), platform="win32", live=True, exe=self.python,
                                                 note=said))
        meta = self.meta()
        self.assertIsNone(meta.get("task_action_failed_at"))
        self.assertEqual(meta["task_action_set_failed"]["why"], "Set-ScheduledTask : Access is denied. At line:1 char:262")
        self.assertEqual(said, ["[power] pythonw.exe passed its start test, but the task 'Index Engine' could not be pointed "
                                "at it: Set-ScheduledTask : Access is denied. At line:1 char:262. It keeps python.exe; tried "
                                "again in an hour"])
        fix = doctor.hidden_fix({"__engine__": meta})
        self.assertIn("passed its start test", fix)
        self.assertIn("Access is denied", fix)
        self.assertNotIn("failed its start test", fix)
        r = TaskRunner()
        self.assertIsNone(self.sync(True, r), "tried again in an hour, not on the next tick")
        self.assertEqual((r.canaries, r.ps), ([], []))
        two_hours_ago = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=2)).isoformat()
        store.set_meta(self.db, "__engine__", task_action_set_failed={"at": two_hours_ago, "why": "x"})
        self.assertEqual(self.sync(True, r), "pythonw.exe")
        self.assertIsNone(self.meta().get("task_action_set_failed"))

    def test_off_and_on_between_two_ticks_retries_after_a_revert(self):
        """Review of 30 Nov 2026 (PC-3): after the switch back, the owner unticks, saves, ticks and saves within one
        10-minute tick interval; every tick sees only 'on'. The dashboard now sends when run_hidden was last saved."""
        r = TaskRunner()
        self.sync(True, r)
        old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=5)).isoformat()
        store.set_meta(self.db, "__engine__", last_pythonw_tick_at=old, task_action_at=old)
        heal = dict(runner=r, platform="win32", live=True)
        self.assertEqual(power.note_tick(self.db, True, exe=self.python, wait_s=0, **heal), "reverted")
        before = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=3)).isoformat()
        sync = lambda asked: power.sync_task_action(self.db, True, exe=self.python, asked_at=asked, **heal)  # noqa: E731
        self.assertIsNone(sync(None), "an engine with an older dashboard: as before")
        self.assertIsNone(sync(before), "a save from before the switch back is not a retry")
        self.assertEqual(self.meta()["task_action"], "python.exe")
        said = []
        just_now = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=1)).isoformat()
        self.assertEqual(power.sync_task_action(self.db, True, exe=self.python, asked_at=just_now, note=said, **heal),
                         "pythonw.exe")
        self.assertIsNone(self.meta().get("task_reverted_at"))
        self.assertTrue(said[0].startswith("[power] 'Run without a console window' was saved again at "), said)
        self.assertIn("now runs pythonw.exe", said[-1])

    def test_turning_it_off_and_on_retries_a_failed_switch_at_once(self):
        r = TaskRunner(canary_ok=False)
        with patch.object(power, "CANARY_S", 0.3):
            self.sync(True, r)
        r.canary_ok = True
        self.assertIsNone(self.sync(False, r))
        self.assertEqual(self.sync(True, r), "pythonw.exe")

    def test_no_pythonw_means_no_change(self):
        self.pythonw.unlink()
        r = TaskRunner()
        self.assertIsNone(self.sync(True, r))
        self.assertEqual((r.ps, r.canaries), ([], []))

    def test_never_outside_windows_or_the_engines_own_database(self):
        r = TaskRunner()
        self.assertIsNone(power.sync_task_action(self.db, True, runner=r, platform="linux", live=True, exe=self.python))
        self.assertIsNone(power.sync_task_action(self.db, True, runner=r, platform="win32", live=False, exe=self.python))
        self.assertIsNone(power.sync_task_action(self.db, True, runner=r, platform="win32", exe=self.python))
        self.assertEqual((r.ps, r.canaries), ([], []))

    def test_hidden_ticks_that_stopped_are_noticed_by_the_wake_task_and_reverted(self):
        r = TaskRunner()
        self.sync(True, r)
        four_hours_ago = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=4)).isoformat()
        store.set_meta(self.db, "__engine__", task_action_at=four_hours_ago)
        heal = dict(runner=r, platform="win32", live=True)
        self.assertIsNone(power.note_tick(self.db, True, exe=self.pythonw, **heal), "a pythonw tick is the good case")
        self.assertIsNone(power.note_tick(self.db, True, exe=self.python, **heal), "the last pythonw tick is recent")
        store.set_meta(self.db, "__engine__", last_pythonw_tick_at=four_hours_ago)
        self.assertEqual(power.note_tick(self.db, True, exe=self.python, **heal), "reverted")
        self.assertIn(f"Execute='{self.python}'", r.ps[-1])
        alert = self.db.execute("SELECT severity, message FROM alerts WHERE kind='engine_task_reverted'").fetchone()
        self.assertEqual(alert["severity"], "high")
        self.assertIn("off and on", alert["message"])
        self.assertEqual(self.meta()["task_action"], "python.exe")
        n = len(r.ps)
        self.assertIsNone(self.sync(True, r), "not switched again by itself")
        self.assertEqual(len(r.ps), n)
        self.sync(False, r)                                         # the owner turns it off and on again
        self.assertEqual(self.sync(True, r), "pythonw.exe")

    def test_a_night_asleep_is_not_taken_for_broken_hidden_ticks(self):
        """LC-2: the PC slept 11 h; at 10:31 the wake task (python.exe) and the main task (pythonw) start together. The
        python tick must wait for the pythonw one instead of switching the task back with an urgent alert."""
        r = TaskRunner()
        self.sync(True, r)
        n = len(r.ps)
        night = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=11)).isoformat()
        store.set_meta(self.db, "__engine__", last_pythonw_tick_at=night, task_action_at=night)
        heal = dict(runner=r, platform="win32", live=True)
        self.on_sleep = lambda: power.note_tick(self.db, True, exe=self.pythonw, **heal)    # the main task's tick
        self.assertIsNone(power.note_tick(self.db, True, exe=self.python, **heal))
        self.assertLessEqual(self.clock[0], power.WAIT_POLL_S, "it waited only until the hidden tick showed up")
        self.assertEqual((len(r.ps), self.meta()["task_action"]), (n, "pythonw.exe"))
        self.assertIsNone(self.meta().get("task_reverted_at"))
        self.assertIsNone(self.db.execute("SELECT 1 FROM alerts WHERE kind='engine_task_reverted'").fetchone())

    def test_a_main_task_that_produces_no_hidden_tick_is_switched_back_after_the_wait(self):
        r = TaskRunner()
        self.sync(True, r)
        night = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=11)).isoformat()
        store.set_meta(self.db, "__engine__", last_pythonw_tick_at=night, task_action_at=night)
        self.assertEqual(power.note_tick(self.db, True, runner=r, platform="win32", live=True, exe=self.python), "reverted")
        self.assertGreaterEqual(self.clock[0], power.WAIT_FOR_HIDDEN_S)

    def test_a_recent_switch_counts_over_an_older_hidden_tick(self):
        r = TaskRunner()
        self.sync(True, r)
        old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=4)).isoformat()
        recent = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=20)).isoformat()
        store.set_meta(self.db, "__engine__", last_pythonw_tick_at=old, task_action_at=recent)
        self.assertIsNone(power.note_tick(self.db, True, runner=r, platform="win32", live=True, exe=self.python))
        self.assertEqual(self.clock[0], 0, "no wait: the switch 20 minutes ago is the latest sign")

    def test_a_python_tick_with_run_hidden_off_changes_nothing(self):
        r = TaskRunner()
        self.assertIsNone(power.note_tick(self.db, False, runner=r, platform="win32", live=True, exe=self.python))
        self.assertEqual(r.ps, [])
        self.assertEqual(self.meta()["last_launcher"], "python")


class StaleLock(unittest.TestCase):
    def setUp(self):
        import indexengine
        self.ie = indexengine
        self.tmp = Path(tempfile.mkdtemp(prefix="ie-lock-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        p = patch.object(config, "LOCK_FILE", self.tmp / "run.lock")
        p.start()
        self.addCleanup(p.stop)
        self.created = self.ie.process_created(os.getpid())

    def write(self, **extra):
        config.LOCK_FILE.write_text(json.dumps(dict({"pid": os.getpid(), "at": "2026-11-30T10:00:00+00:00"}, **extra)),
                                    encoding="utf-8")

    def test_the_lock_records_when_its_process_started(self):
        with patch.object(power, "keep_awake", return_value=True), self.ie.RunLock():
            data = json.loads(config.LOCK_FILE.read_text(encoding="utf-8"))
        self.assertEqual((data["pid"], data["created"]), (os.getpid(), self.created))

    def test_a_pid_now_used_by_another_process_does_not_hold_the_lock(self):
        if self.created is None:
            self.skipTest("this platform does not say when a process started")
        self.write(created=self.created + 1)
        self.assertIsNone(self.ie.lock_holder())
        self.write(created=self.created)
        self.assertEqual(self.ie.lock_holder(), (os.getpid(), "2026-11-30T10:00:00+00:00"))
        self.write()                                                # an older lock without the field: pid only
        self.assertEqual(self.ie.lock_holder()[0], os.getpid())

    def test_a_lock_written_before_the_last_boot_is_stale(self):
        self.write(created=self.created)
        os.utime(config.LOCK_FILE, (time.time() - 600, time.time() - 600))
        with patch.object(self.ie, "boot_time", return_value=time.time() - 120):
            self.assertIsNone(self.ie.lock_holder())
        with patch.object(self.ie, "boot_time", return_value=time.time() - 3600):
            self.assertEqual(self.ie.lock_holder()[0], os.getpid())
        with patch.object(self.ie, "boot_time", return_value=None):
            self.assertEqual(self.ie.lock_holder()[0], os.getpid())


if __name__ == "__main__":
    unittest.main()
