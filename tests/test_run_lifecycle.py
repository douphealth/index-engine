"""The run lifecycle (indexengine.RunRecord, reap_dead_runs, daily_due): a dead run is closed within one tick and the
daily run tried again 30 minutes later, a run never stays 'running' while Python can still run code, a hung run stops
itself with every thread's stack in its log, and a fresh tick goes on without a site that does not answer."""
import datetime as dt
import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import indexengine as ie
from engine import alerts, config, store, util


class FakeDash:
    url = "https://dash.example"

    def __init__(self, state=None):
        self.calls, self.heartbeats, self.next_id = [], [], 100
        self._state = state if state is not None else {"settings": {}, "commands": [], "url_state": []}

    def state(self):
        return json.loads(json.dumps(self._state))

    def run_start(self, trigger, options):
        self.next_id += 1
        self.calls.append(("run_start", trigger))
        return self.next_id

    def run_finish(self, run_id, status, summary=None, error=None):
        self.calls.append(("run_finish", run_id, status, error))

    def put_log(self, run_id, text):
        self.calls.append(("put_log", run_id, text))

    def put(self, key, body, timeout=180):
        self.calls.append(("put", key))

    def heartbeat(self, payload):
        self.heartbeats.append(payload)

    def alerts(self, items, resolved=None):
        self.calls.append(("alerts", [i["kind"] for i in items]))

    def track(self, db):
        pass

    def named(self, name):
        return [c for c in self.calls if c[0] == name]


class Sandbox(unittest.TestCase):
    """Every path the engine writes to points into a temporary folder."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ie-lifecycle-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        for name, value in (("OUT", self.tmp), ("DB_PATH", self.tmp / "t.db"), ("LOG_DIR", self.tmp / "logs"),
                            ("LOCK_FILE", self.tmp / "run.lock")):
            p = patch.object(config, name, value)
            p.start()
            self.addCleanup(p.stop)
        # No real credentials, no real dashboard, and the engine's log lines stay out of the test output.
        for p in (patch.object(ie, "load_credentials", return_value=(None, [])),
                  patch.object(ie.Dashboard, "from_config", return_value=None),
                  patch.object(ie, "log", lambda *a, **k: None),
                  patch("sys.stdout", io.StringIO())):
            p.start()
            self.addCleanup(p.stop)
        self.db = store.connect()
        self.addCleanup(self.db.close)
        self.addCleanup(util.close_log)
        self.addCleanup(setattr, ie.RunRecord, "current", None)

    def row(self, started, status="running", trigger="schedule", pid=2_000_000_000, dash_run_id=None, log_path=None,
            stage=None):
        rid = self.db.execute("INSERT INTO local_runs(started_at, status, trigger, pid, dash_run_id, log_path, stage) "
                              "VALUES(?,?,?,?,?,?,?)", (started, status, trigger, pid, dash_run_id, log_path, stage)).lastrowid
        self.db.commit()
        return rid

    def status(self, rid):
        return dict(self.db.execute("SELECT * FROM local_runs WHERE rowid=?", (rid,)).fetchone())


def day_window(now=None):
    """A local start time 1 to 4 hours ago, on the hour, between 01:00 and 22:00: start - 5 minutes (the daily time the
    tests set) and start + 31 minutes (the retry) then fall on start's own date whatever the clock says, as daily_due
    compares the times of one day. Until 1 Dec 2026 it was 20 minutes ago, moved to 00:01 after midnight: from 00:00 to
    00:25 the daily time became 23:5x and the retry test failed, and the PC's self-update rejects a commit whose tests
    fail (engine/update.py)."""
    start = (now or dt.datetime.now()).replace(minute=0, second=0, microsecond=0) - dt.timedelta(hours=1)
    while not 1 <= start.hour <= 22:
        start -= dt.timedelta(hours=1)
    return start


def earlier_today(now=None):
    """A local time earlier today (about 20 minutes ago, or midnight just after it): two dead daily runs started then
    are 'two today' (indexengine._killed_severity)."""
    now = (now or dt.datetime.now()).replace(microsecond=0)
    return max(now - dt.timedelta(minutes=20), now.replace(hour=0, minute=0, second=0))


class Clock(unittest.TestCase):
    def test_the_test_windows_hold_at_any_time_of_day(self):
        """The retry test failed from 00:00 to 00:25 local (1 Dec 2026): every minute of a day, DST days included."""
        for day in (dt.datetime(2026, 12, 1), dt.datetime(2026, 3, 29), dt.datetime(2026, 10, 25)):
            for minute in range(0, 1440):
                now = day + dt.timedelta(minutes=minute, seconds=30)
                start = day_window(now)
                with self.subTest(now=now):
                    self.assertTrue(dt.timedelta(hours=1) <= now - start <= dt.timedelta(hours=4, minutes=1))
                    self.assertEqual((start - dt.timedelta(minutes=5)).date(), start.date())
                    self.assertEqual((start + dt.timedelta(minutes=31)).date(), start.date())
                    today = earlier_today(now)
                    self.assertEqual(today.date(), now.date())
                    self.assertLessEqual(today, now)


class Reaper(Sandbox):
    def test_a_dead_daily_run_is_killed_reported_and_retried_after_30_minutes(self):
        start = day_window()
        log_file = config.LOG_DIR / "run-x.txt"
        config.LOG_DIR.mkdir(parents=True, exist_ok=True)
        log_file.write_text("Index Engine run (schedule) - 22 sites | dashboard connected\n[audit] 400 pages due\n",
                            encoding="utf-8")
        rid = self.row(start.astimezone(dt.timezone.utc).isoformat(), dash_run_id=77, log_path=str(log_file), stage="audit")
        dash = FakeDash()
        args = ie.build_parser().parse_args(["tick", "--no-update", "--no-creds"])
        with patch.object(ie.Dashboard, "from_config", return_value=dash), \
                patch.object(ie, "daily_due", return_value=False), patch.object(ie, "quick", return_value="idle"):
            ie.tick(args)
        r = self.status(rid)
        self.assertEqual(r["status"], "killed")
        self.assertIsNotNone(r["finished_at"])
        self.assertIn("last log line: [audit] 400 pages due", r["error"])
        self.assertIn("during audit", r["error"])
        finish = dash.named("run_finish")
        self.assertEqual([(c[1], c[2]) for c in finish], [(77, "failed")])
        self.assertIn("The engine stopped before finishing", finish[0][3])
        self.assertEqual([(c[1], "[audit]" in c[2]) for c in dash.named("put_log")], [(77, True)])
        kinds = [r["kind"] for r in self.db.execute("SELECT kind, severity FROM alerts WHERE kind='engine_run_killed'")]
        self.assertEqual(kinds, ["engine_run_killed"])
        hhmm = (start - dt.timedelta(minutes=5)).strftime("%H:%M")
        self.assertFalse(ie.daily_due(self.db, hhmm, start + dt.timedelta(minutes=20)))
        self.assertTrue(ie.daily_due(self.db, hhmm, start + dt.timedelta(minutes=31)))

    def test_a_dead_run_after_which_a_full_run_finished_ok_is_closed_without_an_alert(self):
        """30 Nov 2026: the 08:30 UTC daily run died after two log lines, its 12:30 retry finished ok at 12:50, and the
        reaper (new that evening) found the dead row at 20:20 and raised 'A daily run stopped before finishing'."""
        now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        dead = self.row((now - dt.timedelta(hours=12)).isoformat(), dash_run_id=31)
        self.db.execute("INSERT INTO local_runs(started_at, finished_at, status, trigger) VALUES(?,?, 'ok', 'fresh')",
                        ((now - dt.timedelta(hours=11)).isoformat(), (now - dt.timedelta(hours=11)).isoformat()))
        self.db.commit()
        with ie.RunLock():
            self.assertEqual(ie.reap_dead_runs(self.db, FakeDash()), 1)
        self.assertEqual(self.status(dead)["status"], "killed")
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM alerts").fetchone()[0], 1, "a fresh tick is not a full run")
        self.db.execute("DELETE FROM alerts")
        for trigger in ("schedule", "dashboard", "manual"):
            with self.subTest(trigger=trigger):
                dead = self.row((now - dt.timedelta(hours=12)).isoformat(), dash_run_id=32)
                ok = self.db.execute("INSERT INTO local_runs(started_at, finished_at, status, trigger, full) VALUES(?,?, 'ok', ?, 1)",
                                     ((now - dt.timedelta(hours=8)).isoformat(), (now - dt.timedelta(hours=7)).isoformat(),
                                      trigger)).lastrowid
                self.db.commit()
                dash = FakeDash()
                with ie.RunLock():
                    self.assertEqual(ie.reap_dead_runs(self.db, dash), 1)
                self.assertEqual(self.status(dead)["status"], "killed")
                self.assertEqual([c[1] for c in dash.named("run_finish")], [32], "its dashboard run is still closed")
                self.assertEqual(self.db.execute("SELECT COUNT(*) FROM alerts").fetchone()[0], 0)
                self.db.execute("DELETE FROM local_runs WHERE rowid=?", (ok,))
        # A full run that finished ok but started BEFORE the dead one says nothing about it.
        dead = self.row((now - dt.timedelta(hours=2)).isoformat(), dash_run_id=33)
        self.db.execute("INSERT INTO local_runs(started_at, finished_at, status, trigger) VALUES(?,?, 'ok', 'schedule')",
                        ((now - dt.timedelta(hours=3)).isoformat(), (now - dt.timedelta(hours=2, minutes=40)).isoformat()))
        self.db.commit()
        with ie.RunLock():
            ie.reap_dead_runs(self.db, FakeDash())
        self.assertEqual([r["kind"] for r in self.db.execute("SELECT kind FROM alerts")], ["engine_run_killed"])

    def test_only_a_run_of_every_site_and_stage_closes_a_dead_daily_runs_alert(self):
        """Review of 30 Nov 2026: `run --site X --no-wp ... --no-submit` (trigger 'manual') closed the alert of a dead
        daily run of all 22 sites, and would have kept the reaper from raising it."""
        now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        self.row((now - dt.timedelta(minutes=40)).isoformat(), dash_run_id=9)
        with ie.RunLock():
            ie.reap_dead_runs(self.db, FakeDash())
        open_ = lambda: [r[0] for r in self.db.execute("SELECT kind FROM alerts WHERE resolved_at IS NULL")]  # noqa: E731
        self.assertEqual(open_(), ["engine_run_killed"])
        scoped = ["run", "--site", config.SITES[0], "--no-wp", "--skip-discover", "--skip-audit", "--no-submit", "--no-creds",
                  "--no-links", "--inspect-max", "0", "--bing-check", "0", "--no-dashboard"]
        with patch.object(ie, "pipeline", return_value=({}, {}, {}, None)):
            for argv in (scoped, ["run", "--dry-run", "--no-dashboard"], ["run", "--site", config.SITES[0], "--no-dashboard"]):
                ie.run(ie.build_parser().parse_args(argv))
        self.assertEqual([tuple(r) for r in self.db.execute("SELECT trigger, status, full FROM local_runs WHERE status='ok'")],
                         [("manual", "ok", 0)] * 3)
        self.assertEqual(alerts.resolve_cleared(self.db), 0, "a scoped run proves nothing about the daily run")
        self.assertEqual(open_(), ["engine_run_killed"])
        with patch.object(ie, "pipeline", return_value=({}, {}, {}, None)):
            ie.run(ie.build_parser().parse_args(["run", "--no-dashboard"]))
        self.assertEqual(alerts.resolve_cleared(self.db), 1, "a run of every site and stage does")
        # Paused submissions make every run measure only: such a run still counts as the whole job.
        self.assertTrue(ie.full_scope(ie.build_parser().parse_args(["run", "--force-audit", "--inspect-max", "5"])))

    def test_a_live_run_holding_the_lock_is_left_alone(self):
        start = day_window()
        rid = self.row(start.astimezone(dt.timezone.utc).isoformat(), pid=os.getpid())
        hhmm = (start - dt.timedelta(minutes=5)).strftime("%H:%M")
        with ie.RunLock():
            self.assertEqual(ie.reap_dead_runs(self.db, FakeDash()), 0)
            self.assertEqual(self.status(rid)["status"], "running")
            self.assertFalse(ie.daily_due(self.db, hhmm, start + dt.timedelta(minutes=31)))

    def test_after_three_killed_runs_a_fourth_is_still_tried_but_not_a_fifth(self):
        now = dt.datetime.now().replace(hour=12, minute=0, second=0, microsecond=0)
        for minutes in (1, 36, 71):
            self.row((now.replace(hour=10, minute=30) + dt.timedelta(minutes=minutes)).astimezone(dt.timezone.utc).isoformat(),
                     status="killed")
        self.assertTrue(ie.daily_due(self.db, "10:30", now.replace(hour=12, minute=12)))
        self.row((now.replace(hour=12, minute=12)).astimezone(dt.timezone.utc).isoformat(), status="interrupted")
        self.assertFalse(ie.daily_due(self.db, "10:30", now.replace(hour=14)), "4 runs stopped from outside: enough today")

    def test_killed_and_failed_runs_have_their_own_caps(self):
        now = dt.datetime.now().replace(hour=12, minute=0, second=0, microsecond=0)
        for minutes, status in ((1, "failed"), (36, "failed"), (71, "killed")):
            self.row((now.replace(hour=10, minute=30) + dt.timedelta(minutes=minutes)).astimezone(dt.timezone.utc).isoformat(),
                     status=status)
        self.assertTrue(ie.daily_due(self.db, "10:30", now.replace(hour=12, minute=12)))
        self.row((now.replace(hour=12, minute=12)).astimezone(dt.timezone.utc).isoformat(), status="failed")
        self.assertFalse(ie.daily_due(self.db, "10:30", now.replace(hour=14)), "3 failures: give up for today")

    def test_a_second_dead_daily_run_today_is_urgent_and_legacy_rows_are_closed_quietly(self):
        start = earlier_today()
        self.row(start.astimezone(dt.timezone.utc).isoformat(), status="failed")
        self.row(start.astimezone(dt.timezone.utc).isoformat(), dash_run_id=5)
        old = self.row((dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=12)).isoformat(), dash_run_id=6)
        dash = FakeDash()
        with ie.RunLock():
            self.assertEqual(ie.reap_dead_runs(self.db, dash), 2)
        self.assertEqual([r["severity"] for r in self.db.execute("SELECT severity FROM alerts")], ["high"])
        self.assertEqual([c[1] for c in dash.named("run_finish")], [5], "the 12-day-old row is closed without a report")
        self.assertEqual(self.status(old)["status"], "killed")

    def test_a_second_dead_daily_run_is_urgent_even_after_this_weeks_warning(self):
        start = earlier_today()
        self.row(start.astimezone(dt.timezone.utc).isoformat(), dash_run_id=1)
        with ie.RunLock():
            ie.reap_dead_runs(self.db, FakeDash())
        self.db.execute("UPDATE alerts SET pushed=1")      # the warning already reached the dashboard
        self.row(start.astimezone(dt.timezone.utc).isoformat(), dash_run_id=2)
        self.row(start.astimezone(dt.timezone.utc).isoformat(), dash_run_id=3)
        with ie.RunLock():
            self.assertEqual(ie.reap_dead_runs(self.db, FakeDash()), 2)
        sev = [r["severity"] for r in self.db.execute("SELECT severity FROM alerts WHERE kind='engine_run_killed' "
                                                      "ORDER BY id")]
        self.assertEqual(sev, ["warn", "high"], "one urgent alert a day past the weekly rule, not one per dead run")

    def test_a_row_marked_by_the_console_handler_is_finished_by_the_next_tick(self):
        start = day_window()
        rid = self.row(start.astimezone(dt.timezone.utc).isoformat(), pid=os.getpid(), dash_run_id=9)
        config.LOG_DIR.mkdir(parents=True, exist_ok=True)
        util.open_log("run")
        self.db.execute("UPDATE local_runs SET log_path=? WHERE rowid=?", (str(util.LOG_PATH), rid))
        self.db.commit()
        ie._on_console_event(ie.CTRL_CLOSE_EVENT)
        util.close_log()
        r = self.status(rid)
        self.assertEqual((r["status"], r["error"], r["finished_at"]), ("interrupted", "the console window was closed", None))
        self.assertIn("console window closed (CTRL_CLOSE_EVENT)", Path(r["log_path"]).read_text(encoding="utf-8"))
        dash = FakeDash()
        with patch.object(ie.os, "getpid", return_value=os.getpid() + 1):      # the next tick is another process
            ie.reap_dead_runs(self.db, dash)
        r = self.status(rid)
        self.assertEqual((r["status"], r["error"]), ("interrupted", "the console window was closed"))
        self.assertIsNotNone(r["finished_at"])
        self.assertEqual([c[1] for c in dash.named("run_finish")], [9])


class RunEnds(Sandbox):
    def args(self, *extra):
        return ie.build_parser().parse_args(["run", "--site", config.SITES[0], *extra])

    def test_keyboard_interrupt_in_the_pipeline_leaves_an_interrupted_row_and_the_traceback(self):
        dash = FakeDash()

        def stop(*a, **k):
            raise KeyboardInterrupt

        with patch.object(ie, "log", util.log), patch.object(ie, "pipeline", side_effect=stop):
            with self.assertRaises(KeyboardInterrupt):
                ie.run(self.args(), dash=dash, state={"settings": {}, "url_state": []})
        r = dict(self.db.execute("SELECT * FROM local_runs ORDER BY rowid DESC LIMIT 1").fetchone())
        self.assertEqual((r["status"], r["error_class"], r["pid"]), ("interrupted", "external", os.getpid()))
        self.assertIsNotNone(r["finished_at"])
        text = Path(r["log_path"]).read_text(encoding="utf-8")
        self.assertIn("Traceback", text)
        self.assertIn("KeyboardInterrupt", text)
        self.assertEqual([c[2] for c in dash.named("run_finish")], ["failed"])
        self.assertFalse(config.LOCK_FILE.exists())

    def test_an_engine_error_is_failed_engine_and_a_network_error_failed_external(self):
        import requests
        for exc, cls in ((KeyError("summary"), "engine"), (requests.ConnectionError("connection reset"), "external"),
                         (RuntimeError("fresh audit failed for https://a.example/x/ (HTTP unavailable)"), "external")):
            with patch.object(ie, "pipeline", side_effect=exc):
                with self.assertRaises(type(exc)):
                    ie.run(self.args(), dash=None)
            r = self.db.execute("SELECT status, error_class, error FROM local_runs ORDER BY rowid DESC LIMIT 1").fetchone()
            self.assertEqual((r["status"], r["error_class"]), ("failed", cls), r["error"])
            self.assertTrue(r["error"].startswith(type(exc).__name__))

    def test_a_hung_run_stops_itself_at_the_deadline(self):
        dash, seen, exits = FakeDash(), {}, []

        def slow(db, args, sites):
            with ie.stage("audit"):
                time.sleep(3)
            seen["lock_after_deadline"] = config.LOCK_FILE.exists()
            return {}, {}, {}, None

        with patch.object(ie, "log", util.log), patch.object(ie, "RUN_DEADLINE_S", 1), \
                patch.object(ie, "pipeline", side_effect=slow), patch.object(ie, "upload", return_value=(None, [])), \
                patch.object(ie.os, "_exit", side_effect=exits.append):
            ie.run(self.args(), dash=dash, state={"settings": {}, "url_state": []})
        r = dict(self.db.execute("SELECT * FROM local_runs ORDER BY rowid DESC LIMIT 1").fetchone())
        self.assertEqual((r["status"], r["error"], r["error_class"]), ("failed", "timed out during audit", "engine"))
        text = Path(r["log_path"]).read_text(encoding="utf-8")
        self.assertIn("[deadline]", text)
        self.assertIn("--- thread MainThread", text)
        self.assertIn("time.sleep(3)", text)
        self.assertEqual(exits, [3])
        self.assertFalse(seen["lock_after_deadline"], "the deadline released the lock")
        self.assertEqual([c[2] for c in dash.named("run_finish")], ["failed"], "the later 'ok' does not overwrite it")

    def test_the_deadline_fires_while_a_log_call_is_stuck_on_the_console(self):
        """LC-4: the main thread is inside util.log() with print() blocked (Mark mode, the Pause key, a hung conhost),
        holding the log lock. The deadline must still record the timeout in the run log, close the row and exit."""
        import threading
        exited = threading.Event()
        util.open_log("run")
        self.addCleanup(setattr, util, "_console_stuck", False)
        rec = ie.RunRecord(self.db, None, "schedule")
        rec.run_id = None
        rec.local_id = self.db.execute("INSERT INTO local_runs(started_at, status, trigger, pid, log_path) "
                                       "VALUES(?, 'running', 'schedule', ?, ?)",
                                       (util.now_iso(), os.getpid(), str(util.LOG_PATH))).lastrowid
        self.db.commit()
        with patch.object(ie.os, "_exit", lambda code: exited.set()), patch.object(ie, "DEADLINE_LOG_WAIT_S", 0.5), \
                patch.object(ie, "log", util.log):
            util._log_lock.acquire()
            try:
                threading.Thread(target=rec._watch, args=(1, 60), daemon=True).start()
                fired = exited.wait(10)
            finally:
                util._log_lock.release()
        self.assertTrue(fired, "the deadline stopped the run although a log() call held the lock")
        row = self.db.execute("SELECT status, error FROM local_runs WHERE rowid=?", (rec.local_id,)).fetchone()
        self.assertEqual(row["status"], "failed")
        self.assertTrue(row["error"].startswith("timed out during"), row["error"])
        self.assertIn("[deadline]", Path(util.LOG_PATH).read_text(encoding="utf-8"))

    def test_a_daily_run_ends_with_the_connection_check(self):
        from engine import doctor
        with patch.object(ie, "pipeline", return_value=({}, {}, {}, None)), \
                patch.object(ie, "upload", return_value=({"totals": {}}, [])), \
                patch.object(ie, "maintenance") as maint, patch.object(doctor, "run") as doc:
            ie.run(self.args(), dash=FakeDash(), state={"settings": {}, "url_state": []}, trigger="schedule")
        doc.assert_called_once_with(online=True, publish=True)
        maint.assert_called_once()
        with patch.object(ie, "pipeline", return_value=({}, {}, {}, None)), patch.object(doctor, "run") as doc:
            ie.run(self.args(), dash=None, trigger="manual")
        doc.assert_not_called()

    def test_an_incomplete_upload_closes_the_run_ok_with_a_note_and_an_alert(self):
        dash = FakeDash()
        with patch.object(ie, "pipeline", return_value=({}, {}, {}, None)), \
                patch.object(ie.publish, "push", return_value=({"totals": {}}, ["site:b.com"])):
            ie.run(self.args(), dash=dash, state={"settings": {}, "url_state": []})
        r = self.db.execute("SELECT status, error FROM local_runs ORDER BY rowid DESC LIMIT 1").fetchone()
        self.assertEqual((r["status"], r["error"]), ("ok", "upload incomplete: site:b.com"))
        self.assertEqual([c[2:] for c in dash.named("run_finish")], [("ok", "upload incomplete: site:b.com")])
        alert = self.db.execute("SELECT severity, message FROM alerts WHERE kind='upload_incomplete'").fetchone()
        self.assertEqual(alert["severity"], "warn")
        self.assertIn("site:b.com", alert["message"])
        self.assertIsNone(store.get_meta(self.db, "__engine__").get("last_upload_ok_at"))
        with patch.object(ie, "pipeline", return_value=({}, {}, {}, None)), \
                patch.object(ie.publish, "push", return_value=({"totals": {}}, [])) as push:
            ie.run(self.args(), dash=dash, state={"settings": {}, "url_state": []})
        self.assertTrue(store.get_meta(self.db, "__engine__").get("last_upload_ok_at"))
        self.assertEqual((push.call_args.kwargs["full"], push.call_args.kwargs["trigger"]), (True, "manual"))
        self.assertTrue(push.call_args.kwargs["run_id"])


class FreshSkip(Sandbox):
    def test_a_site_whose_pages_do_not_answer_waits_while_the_others_go_through(self):
        a, b = "a.example", "b.example"
        changes = {a: [(f"https://{a}/new/", "post", "2026-11-30T10:00:00+00:00", None)],
                   b: [(f"https://{b}/new/", "post", "2026-11-30T10:00:00+00:00", None)]}
        seen = {}

        def ingest(db, ch):
            del ch[a]
            return [f"https://{b}/new/"]

        with patch.object(ie.fresh, "changed", return_value=changes), patch.object(ie.fresh, "ingest", side_effect=ingest), \
                patch.object(ie, "engines", side_effect=lambda args, db, sites: seen.update(engines=sites)
                             or ("g", "b", {s: f"sc-domain:{s}" for s in sites}, {})), \
                patch.object(ie.google, "inspect_due", side_effect=lambda db, c, props, only_urls=None:
                             seen.update(inspect=sorted(props), urls=only_urls)), \
                patch.object(ie.submit, "run", side_effect=lambda db, sites, **kw: seen.update(submit=sites) or {}), \
                patch.object(ie, "signal_fresh"), patch.object(ie.brain, "analyze", return_value=({}, {})), \
                patch.object(ie.report, "write"), \
                patch.object(ie.fresh, "acknowledge", side_effect=lambda db, ch: seen.update(ack=sorted(ch))):
            out = ie.quick(ie.build_parser().parse_args(["tick", "--no-update"]), None, None, {})
        self.assertEqual(out, "fresh")
        self.assertEqual(seen, {"engines": [b], "inspect": [b], "urls": [f"https://{b}/new/"], "submit": [b], "ack": [b]})
        r = self.db.execute("SELECT status, error, trigger FROM local_runs ORDER BY rowid DESC LIMIT 1").fetchone()
        self.assertEqual((r["status"], r["error"], r["trigger"]), ("ok", "fresh check skipped: a.example", "fresh"))

    def test_when_every_site_failed_nothing_is_inspected_but_the_results_are_still_analysed(self):
        a = "a.example"
        with patch.object(ie.fresh, "changed", return_value={a: [(f"https://{a}/x/", "post", None, None)]}), \
                patch.object(ie.fresh, "ingest", side_effect=lambda db, ch: ch.clear() or []), \
                patch.object(ie, "engines") as eng, patch.object(ie.brain, "analyze", return_value=({}, {})) as brain, \
                patch.object(ie.report, "write"), patch.object(ie.fresh, "acknowledge") as ack:
            ie.quick(ie.build_parser().parse_args(["tick", "--no-update"]), None, None, {})
        eng.assert_not_called()
        brain.assert_called_once()
        ack.assert_not_called()


class Access(Sandbox):
    """Lost access becomes an alert with the fix, and its state is kept where the dashboard and the alert resolver read it."""

    def clients(self, ok, unreachable=False):
        class Stub:
            def __init__(self, site):
                self.site, self.ok, self.unreachable = site, ok, unreachable

        with patch.object(ie.wp, "wp_sites", side_effect=lambda sites: list(sites)), \
                patch.object(ie.wp, "site_dir", return_value="09-a"), patch.object(ie.wp, "WPClient", Stub):
            return ie.wp_clients(["a.example"], self.db)

    def wp_alerts(self):
        return self.db.execute("SELECT site, severity, message FROM alerts WHERE kind='access_wordpress'").fetchall()

    def test_a_refused_wordpress_login_raises_one_high_alert_with_the_fix(self):
        self.assertEqual(self.clients(ok=False), {})
        self.clients(ok=False)                                       # the next run: no second alert this week
        rows = self.wp_alerts()
        self.assertEqual([(r["site"], r["severity"]) for r in rows], [("a.example", "high")])
        self.assertIn("Application Passwords", rows[0]["message"])
        self.assertIn(str(config.PORTFOLIO / "09-a" / "credentials.txt"), rows[0]["message"])
        login = store.get_meta(self.db, "a.example")["wp_login"]
        self.assertFalse(login["ok"])
        self.assertTrue(login["why"])
        self.assertTrue(login["at"])

    def test_a_site_that_did_not_answer_is_not_a_login_problem(self):
        self.clients(ok=False, unreachable=True)
        self.assertEqual(self.wp_alerts(), [])
        self.assertNotIn("wp_login", store.get_meta(self.db, "a.example"))

    def test_a_site_that_is_down_is_not_a_refused_password(self):
        """LC-3: a stopped origin behind Cloudflare (522), a maintenance page (503) or a rate limit (429) answers the
        login check with no word about the password: no 'create a new application password' alert. A 401 is one."""
        from types import SimpleNamespace
        creds = [("tester", "abcd efgh ijkl mnop qrst uvwx"), ("admin", "second-saved-password")]
        for status, alert in ((522, False), (503, False), (429, False), (404, False), (401, True), (403, True)):
            with self.subTest(status=status):
                self.db.execute("DELETE FROM alerts")
                calls = []

                def get(self_, url, **kw):
                    calls.append(url)
                    return SimpleNamespace(status_code=status)
                with patch.object(ie.wp.requests.Session, "get", get), \
                        patch.object(ie.wp, "wp_sites", side_effect=lambda sites: list(sites)), \
                        patch.object(ie.wp, "_candidates", return_value=creds), \
                        patch.object(ie.wp, "site_dir", return_value="09-a"), patch.object(ie.wp, "log"):
                    self.assertEqual(ie.wp_clients(["a.example"], self.db), {})
                self.assertEqual(bool(self.wp_alerts()), alert)
                self.assertEqual(len(calls), len(creds) if alert else 1, "a site that is down is asked once")

    def test_a_working_login_is_recorded(self):
        self.assertEqual(list(self.clients(ok=True)), ["a.example"])
        self.assertTrue(store.get_meta(self.db, "a.example")["wp_login"]["ok"])
        self.assertEqual(self.wp_alerts(), [])

    def google(self, list_sites):
        class Client:
            def __init__(self, sa):
                pass

        Client.list_sites = lambda self: list_sites()
        args = ie.build_parser().parse_args(["run", "--no-onboard", "--no-bing"])
        with patch.object(ie, "load_credentials", return_value=({"type": "service_account"}, [])), \
                patch.object(ie.google, "GSCClient", Client):
            ie.engines(args, self.db, ["a.example"])
        return store.get_meta(self.db, "__engine__").get("google_auth")

    def test_google_refusing_the_service_account_raises_access_google(self):
        import requests

        def refused():
            raise requests.HTTPError("403 Client Error: Forbidden", response=SimpleNamespace(status_code=403))

        def offline():
            raise requests.ConnectionError("connection reset")

        auth = self.google(refused)
        self.assertEqual((auth["ok"], auth["why"]), (False, "HTTP 403"))
        alert = self.db.execute("SELECT severity, message FROM alerts WHERE kind='access_google'").fetchone()
        self.assertEqual(alert["severity"], "high")
        self.assertIn("GSC-Bing.txt", alert["message"])
        self.assertFalse(self.google(offline)["ok"], "a network failure says nothing new about access")
        self.assertTrue(self.google(lambda: [])["ok"])
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM alerts WHERE kind='access_google'").fetchone()[0], 1)

    def bing(self, user_sites):
        class Client:
            def __init__(self, key, http=None):
                pass

        Client.user_sites = lambda self: user_sites()
        args = ie.build_parser().parse_args(["run", "--no-onboard", "--no-google"])
        with patch.object(ie, "load_credentials", return_value=(None, ["k1", "k2"])), \
                patch.object(ie.bing, "working_client", return_value=None), patch.object(ie.bing, "BingClient", Client):
            ie.engines(args, self.db, ["a.example"])
        return store.get_meta(self.db, "__engine__").get("bing_auth")

    def test_bing_rejecting_every_key_raises_access_bing(self):
        def throttled():
            raise RuntimeError("GetUserSites HTTP 400: ThrottleUser")

        def rejected():
            raise RuntimeError('GetUserSites HTTP 400: {"ErrorCode":3,"Message":"ERROR!!! InvalidApiKey"}')

        self.assertIsNone(self.bing(throttled), "a throttle is not a rejected key")
        auth = self.bing(rejected)
        self.assertEqual((auth["ok"], auth["why"]), (False, "HTTP 400 InvalidApiKey"))
        alert = self.db.execute("SELECT severity, message FROM alerts WHERE kind='access_bing'").fetchone()
        self.assertEqual(alert["severity"], "high")
        self.assertIn("API access", alert["message"])
        with patch.object(ie, "load_credentials", return_value=(None, ["k1"])), \
                patch.object(ie.bing, "working_client", return_value=object()), \
                patch.object(ie.bing, "resolve_sites", return_value={}):
            ie.engines(ie.build_parser().parse_args(["run", "--no-onboard", "--no-google"]), self.db, ["a.example"])
        self.assertTrue(store.get_meta(self.db, "__engine__")["bing_auth"]["ok"])


class Status(Sandbox):
    def test_the_status_columns_add_up_to_the_urls(self):
        buckets = {"INDEXED": 925, "CRAWLED_NOT_INDEXED": 1200, "DISCOVERED_NOT_INDEXED": 2000, "UNKNOWN_TO_GOOGLE": 300,
                   "GOOGLE_STALE": 251, "GOOGLE_PICKED_OTHER": 12, "NOT_INSPECTED": 140, "NOT_CHECKED": 5,
                   "NOINDEX": 150, "REDIRECTS": 30, "BROKEN": 15, "CANONICAL_ELSEWHERE": 3}
        snap = {"total": sum(buckets.values()), "buckets": buckets, "conflicts": 120, "excluded": 78}
        self.db.execute("INSERT INTO snapshots(run_at, site, data) VALUES(?,?,?)",
                        (util.now_iso(), "tenderatlas.shop", json.dumps(snap)))
        self.db.commit()
        lines = []
        with patch.object(ie, "log", lines.append):
            ie.print_status(self.db, ["tenderatlas.shop"])
        self.assertIn("stale/other", lines[0])
        values = [int(v) for v in lines[1].split()[1:]]
        self.assertEqual(len(values), len(ie.STATUS_HEAD))
        self.assertEqual(values[0], snap["total"])
        self.assertEqual(sum(values[1:]), values[0], "every URL is in exactly one column")
        self.assertEqual(values[ie.STATUS_HEAD.index("stale/other")], 263)

    def pipeline(self, checked_minutes_ago):
        at = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=checked_minutes_ago)).replace(microsecond=0)
        self.db.execute("INSERT INTO bing_info(url, checked_at) VALUES('https://a.example/x/', ?)", (at.isoformat(),))
        self.db.commit()
        args = ie.build_parser().parse_args(["run", "--skip-discover", "--skip-audit", "--no-creds", "--no-submit",
                                             "--no-links", "--no-wp"])
        intel = {"model": {}, "actions": [], "link_gain": {}}
        with patch.object(ie, "engines", return_value=(None, "bing", {}, {"a.example": "https://a.example/"})), \
                patch.object(ie.traffic, "pull"), patch.object(ie.bing, "pull_performance"), \
                patch.object(ie.bing, "pull_inbound_links"), patch.object(ie.queries, "pull_bing"), \
                patch.object(ie.bing, "check_url_info", return_value=0) as check, \
                patch.object(ie.brain, "analyze", return_value=({}, intel)), patch.object(ie.revival, "raise_alerts"), \
                patch.object(ie.crawl, "raise_alerts"), patch.object(ie.crawl, "after_changes"), \
                patch.object(ie.holdout, "summary"), patch.object(ie.report, "write"):
            ie.pipeline(self.db, args, ["a.example"])
        return check

    def test_the_daily_run_leaves_bing_crawl_checks_to_an_active_trickle(self):
        self.pipeline(checked_minutes_ago=12).assert_not_called()
        self.db.execute("DELETE FROM bing_info")
        self.pipeline(checked_minutes_ago=90).assert_called_once()


class ConsoleFile(Sandbox):
    def test_without_stdout_the_engine_writes_to_the_console_file(self):
        hook = sys.excepthook
        with patch.object(sys, "argv", ["indexengine.py", "status", "--site", "nothing.example"]), \
                patch.object(sys, "stdout", None), patch.object(sys, "stderr", None), \
                patch.object(sys, "excepthook", hook), patch.object(ie.faulthandler, "enable") as fault, \
                patch.object(ie.atexit, "register"), patch.object(ie, "console_guards"), patch.object(ie, "log", util.log):
            ie.main()
            console = ie._CONSOLE
            self.assertIs(sys.stdout, console)
            self.assertIsNot(sys.excepthook, hook)
            sys.excepthook(ValueError, ValueError("boom in a tick"), None)
        console.close()
        text = (config.LOG_DIR / f"console-{dt.datetime.now():%Y%m%d}.txt").read_text(encoding="utf-8")
        self.assertIn("status --site nothing.example", text)
        self.assertIn("stale/other", text, "print_status went to the file")
        self.assertIn("uncaught ValueError", text)
        self.assertIs(fault.call_args.kwargs["file"], console)


if __name__ == "__main__":
    unittest.main()
