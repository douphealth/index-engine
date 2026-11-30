"""Tick health: every tick (idle, locked, failing) leaves a ticks row, a line in ticks-YYYYMMDD.txt and exactly one
heartbeat whose payload matches the dashboard contract; a run sends busy heartbeats; an idle tick retries the Google
inspections that failed on the network."""
import datetime as dt
import io
import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import indexengine as ie
from engine import config, store, util

def check_payload(test, p):
    """The heartbeat contract (engine-lifecycle task 3; dashboard-api validates the same shape)."""
    test.assertEqual(set(p), {"at", "busy", "last_tick", "consecutive_errors", "last_ok_full_run_at", "runs_7d",
                              "pending_retries", "update", "pc"})
    test.assertIsNotNone(util.parse_ts(p["at"]))
    if p["busy"] is not None:
        test.assertEqual(set(p["busy"]), {"trigger", "started_at", "stage", "pid"})
        test.assertIn(p["busy"]["trigger"], ("schedule", "dashboard", "manual", "fresh"))
        test.assertIsNotNone(util.parse_ts(p["busy"]["started_at"]))
        test.assertIsInstance(p["busy"]["stage"], (str, type(None)))
        test.assertIsInstance(p["busy"]["pid"], int)
    if p["last_tick"] is not None:
        test.assertEqual(set(p["last_tick"]), {"at", "outcome", "ms", "error"})
        test.assertIn(p["last_tick"]["outcome"], ("idle", "fresh", "run", "dashboard", "doctor", "locked", "updated", "error"))
        test.assertIsInstance(p["last_tick"]["ms"], int)
        test.assertIsInstance(p["last_tick"]["error"], (str, type(None)))
    test.assertIsInstance(p["consecutive_errors"], int)
    test.assertIsInstance(p["last_ok_full_run_at"], (str, type(None)))
    test.assertEqual(set(p["runs_7d"]), {"ok", "failed", "killed", "interrupted"})
    test.assertTrue(all(isinstance(v, int) for v in p["runs_7d"].values()))
    test.assertEqual(set(p["pending_retries"]), {"google_inspections"})
    test.assertIsInstance(p["pending_retries"]["google_inspections"], int)
    test.assertEqual(set(p["update"]), {"version", "last_result", "blocked"})
    pc = p["pc"]
    test.assertEqual(set(pc), {"utc_offset_min", "boot_at", "unexpected_shutdowns_7d", "db_mb", "disk_free_gb",
                               "task_action", "task_logon"})
    test.assertIsInstance(pc["utc_offset_min"], int)
    test.assertIsInstance(pc["db_mb"], (int, float))
    test.assertIsInstance(pc["disk_free_gb"], (int, float))
    test.assertIn(pc["task_action"], ("python.exe", "pythonw.exe", "unknown"))
    test.assertIn(pc["task_logon"], ("Interactive", "S4U", "Password", "unknown"))
    json.dumps(p)                                   # it must travel as JSON


class FakeDash:
    url = "https://dash.example"

    def __init__(self, state=None):
        self.heartbeats, self.calls, self.next_id = [], [], 10
        self._state = state if state is not None else {"settings": {}, "commands": [], "url_state": []}

    def state(self):
        return json.loads(json.dumps(self._state))

    def heartbeat(self, payload):
        self.heartbeats.append(json.loads(json.dumps(payload)))

    def alerts(self, items, resolved=None):
        self.calls.append(("alerts", len(items)))

    def run_start(self, trigger, options):
        self.next_id += 1
        return self.next_id

    def run_finish(self, *a, **k):
        self.calls.append(("run_finish",) + a)

    def put_log(self, *a, **k):
        pass

    def put(self, *a, **k):
        pass

    def track(self, db):
        pass


class TickSandbox(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ie-ticks-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.dash = FakeDash()
        for p in (patch.object(config, "OUT", self.tmp), patch.object(config, "DB_PATH", self.tmp / "t.db"),
                  patch.object(config, "LOG_DIR", self.tmp / "logs"), patch.object(config, "LOCK_FILE", self.tmp / "run.lock"),
                  patch.object(ie, "load_credentials", return_value=(None, [])),
                  patch.object(ie.Dashboard, "from_config", side_effect=lambda: self.dash),
                  patch.object(ie.fresh, "changed", return_value={}),
                  patch.object(ie, "daily_due", return_value=False),
                  patch.object(ie, "log", lambda *a, **k: None),
                  patch("sys.stdout", io.StringIO())):
            p.start()
            self.addCleanup(p.stop)
        self.db = store.connect()
        self.addCleanup(self.db.close)
        self.addCleanup(util.close_log)
        self.addCleanup(setattr, ie.RunRecord, "current", None)

    def tick(self, *flags):
        ie.tick(ie.build_parser().parse_args(["tick", "--no-update", *flags]))

    def ticks(self):
        return [dict(r) for r in self.db.execute("SELECT * FROM ticks ORDER BY rowid")]

    def ticks_log(self):
        return (config.LOG_DIR / f"ticks-{dt.datetime.now():%Y%m%d}.txt").read_text(encoding="utf-8")


class Paths(TickSandbox):
    def test_an_idle_tick_writes_one_row_one_line_and_one_heartbeat(self):
        self.tick()
        rows = self.ticks()
        self.assertEqual([(r["outcome"], r["error"]) for r in rows], [("idle", None)])
        self.assertIsInstance(rows[0]["ms"], int)
        self.assertEqual(len(self.dash.heartbeats), 1)
        p = self.dash.heartbeats[0]
        check_payload(self, p)
        self.assertIsNone(p["busy"])
        self.assertEqual((p["last_tick"]["outcome"], p["consecutive_errors"]), ("idle", 0))
        self.assertIn(" idle ", self.ticks_log())
        self.assertEqual(list(config.LOG_DIR.glob("fresh-*.txt")), [], "an idle tick keeps no fresh log of its own")

    def test_a_locked_tick_reports_the_run_in_progress(self):
        config.LOCK_FILE.write_text(json.dumps({"pid": os.getpid(), "at": util.now_iso()}), encoding="utf-8")
        self.db.execute("INSERT INTO local_runs(started_at, status, trigger, pid, stage) VALUES(?, 'running', 'schedule', ?, "
                        "'Google inspection')", (util.now_iso(), os.getpid()))
        self.db.commit()
        with patch.object(ie, "quick") as quick:
            self.tick()
        quick.assert_not_called()
        self.assertEqual([r["outcome"] for r in self.ticks()], ["locked"])
        self.assertEqual(len(self.dash.heartbeats), 1)
        p = self.dash.heartbeats[0]
        check_payload(self, p)
        self.assertEqual((p["busy"]["trigger"], p["busy"]["stage"], p["busy"]["pid"]),
                         ("schedule", "Google inspection", os.getpid()))
        self.assertEqual(self.dash.calls, [], "no state pull, no alert push while another process runs")
        self.assertIn("locked", self.ticks_log())

    def test_a_failing_tick_is_recorded_and_still_sends_its_heartbeat(self):
        with patch.object(ie, "quick", side_effect=RuntimeError("settings went wrong")):
            with self.assertRaises(RuntimeError):
                self.tick()
        rows = self.ticks()
        self.assertEqual(rows[0]["outcome"], "error")
        self.assertTrue(rows[0]["error"].startswith("RuntimeError: settings went wrong"))
        self.assertEqual(len(self.dash.heartbeats), 1)
        check_payload(self, self.dash.heartbeats[0])
        self.assertEqual(self.dash.heartbeats[0]["consecutive_errors"], 1)
        self.assertIn("error: RuntimeError: settings went wrong", self.ticks_log())

    def test_an_error_while_applying_links_is_survived_and_counted(self):
        with patch.object(ie, "apply_links", side_effect=TypeError("bad link row")), \
                patch.object(ie, "apply_cleanups", return_value=set()) as cleanups, \
                patch.object(ie, "apply_prunes", return_value=set()):
            self.tick()                              # does not raise: the rest of the tick goes on
        cleanups.assert_called_once()
        rows = self.ticks()
        self.assertEqual(rows[0]["outcome"], "error")
        self.assertTrue(rows[0]["error"].startswith("TypeError: bad link row"), rows[0]["error"])
        self.assertEqual(self.dash.heartbeats[-1]["consecutive_errors"], 1)
        self.tick()
        self.assertEqual([r["outcome"] for r in self.ticks()], ["error", "idle"])
        self.assertEqual(self.dash.heartbeats[-1]["consecutive_errors"], 0)

    def test_a_bug_before_self_update_is_survived_and_rolls_the_update_back(self):
        """LC-1: a self-updated commit whose ticks die in note_tick (or the reaper, or the task switch) must still reach
        the rollback watch: two such ticks roll it back, and the update check still runs on each tick."""
        from engine import update
        state_file = self.tmp / "update_state.json"
        state_file.write_text(json.dumps({"updated_at": "2000-01-01T00:00:00+00:00", "updated_to": "b" * 40,
                                          "updated_from": "a" * 40}), encoding="utf-8")
        resets = []

        class Upd(update.Updater):
            def __init__(self, *a, **k):
                super().__init__(state_file=state_file)

            def head(self):
                return "b" * 40

            def git(self, *a, **k):
                resets.append(a)

            def check(self, db=None, force=False):
                resets.append(("check",))
                return "current"

        bug = TypeError("unsupported operand type(s) for *: 'NoneType' and 'int'")
        with patch.object(ie.update, "Updater", Upd), patch.object(ie.power, "note_tick", side_effect=bug),                 patch.object(ie.power, "sync_task_action", side_effect=KeyError("action")):
            for _ in range(2):
                ie.tick(ie.build_parser().parse_args(["tick"]))     # survives: the rest of the tick goes on
        rows = self.ticks()
        self.assertEqual([r["outcome"] for r in rows], ["error", "error"])
        self.assertIn("(in power.note_tick)", rows[0]["error"])
        self.assertIn("(in power.sync_task_action)", rows[0]["error"])
        self.assertIn(("check",), resets, "the update check still runs, so a fix pushed to main is adopted")
        self.assertIn(("reset", "--keep", "a" * 40), resets)
        st = json.loads(state_file.read_text(encoding="utf-8"))
        self.assertTrue(st.get("rolled_back_at"), "two ticks that died on an engine error roll the update back")
        self.assertIn("b" * 40, st.get("rejected", []))

    def test_a_tick_that_cannot_open_its_database_still_reports(self):
        import sqlite3
        with patch.object(ie.store, "connect", side_effect=sqlite3.OperationalError("database is locked")):
            with self.assertRaises(sqlite3.OperationalError):
                self.tick()
        self.assertEqual(len(self.dash.heartbeats), 1)
        p = self.dash.heartbeats[0]
        check_payload(self, p)
        self.assertEqual((p["last_tick"]["outcome"], p["consecutive_errors"]), ("error", 1))
        self.assertIn("database is locked", p["last_tick"]["error"])
        self.assertIn("error: OperationalError: database is locked", self.ticks_log())
        # BE-5: even without its database the heartbeat carries the PC's real UTC offset, never a placeholder 0.
        real = int((dt.datetime.now().astimezone().utcoffset() or dt.timedelta(0)).total_seconds() // 60)
        self.assertEqual(p["pc"]["utc_offset_min"], real)

    def test_a_failed_fresh_run_is_one_failure_not_two(self):
        from engine import update
        new_post = {"a.example": [("https://a.example/new/", "post", None, None)]}
        with patch.object(ie.fresh, "changed", return_value=new_post), \
                patch.object(ie.fresh, "ingest", side_effect=KeyError("summary")):
            with self.assertRaises(KeyError):
                self.tick()
        run = self.db.execute("SELECT status, error_class FROM local_runs").fetchone()
        self.assertEqual((run["status"], run["error_class"]), ("failed", "engine"))
        tick = self.ticks()[-1]
        self.assertEqual(tick["outcome"], "error")
        self.assertTrue(tick["error"].startswith("run failed: KeyError"), tick["error"])
        self.assertEqual(update.engine_tick_errors(self.db, util.parse_ts("2000-01-01T00:00:00+00:00")), 0,
                         "the run's own row counts towards a rollback; its tick does not count it again")
        self.assertEqual(self.dash.heartbeats[-1]["consecutive_errors"], 1)

    def test_the_heartbeat_counts_runs_and_the_last_full_run(self):
        now = dt.datetime.now(dt.timezone.utc)
        for status, trigger, ago in (("ok", "schedule", 1), ("ok", "fresh", 0), ("failed", "fresh", 2), ("killed", "schedule", 3),
                                     ("interrupted", "manual", 4), ("ok", "schedule", 9)):
            t = (now - dt.timedelta(days=ago)).replace(microsecond=0).isoformat()
            self.db.execute("INSERT INTO local_runs(started_at, finished_at, status, trigger) VALUES(?,?,?,?)",
                            (t, t, status, trigger))
        self.db.commit()
        p = ie.health(self.db)
        check_payload(self, p)
        self.assertEqual(p["runs_7d"], {"ok": 2, "failed": 1, "killed": 1, "interrupted": 1})
        self.assertEqual(util.parse_ts(p["last_ok_full_run_at"]).date(), (now - dt.timedelta(days=1)).date())


class BusyHeartbeat(TickSandbox):
    def test_a_run_sends_busy_heartbeats_while_it_works(self):
        def slow(db, args, sites):
            with ie.stage("audit"):
                time.sleep(0.5)
            return {}, {}, {}, None

        with patch.object(ie, "BUSY_EVERY_S", 0.1), patch.object(ie, "pipeline", side_effect=slow), \
                patch.object(ie, "upload", return_value=(None, [])):
            ie.run(ie.build_parser().parse_args(["run", "--site", config.SITES[0]]), dash=self.dash,
                   state={"settings": {}, "url_state": []})
        busy = [p for p in self.dash.heartbeats if p["busy"]]
        self.assertGreaterEqual(len(busy), 1)
        for p in busy:
            check_payload(self, p)
        self.assertEqual((busy[-1]["busy"]["trigger"], busy[-1]["busy"]["stage"], busy[-1]["busy"]["pid"]),
                         ("manual", "audit", os.getpid()))
        self.assertEqual(self.db.execute("SELECT stage FROM local_runs").fetchone()[0], "audit")


class GoogleRetry(TickSandbox):
    def add_errors(self, n=2, minutes_ago=40):
        site = config.SITES[0]
        store.set_meta(self.db, site, gsc_property=f"sc-domain:{site}")
        at = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=minutes_ago)).replace(microsecond=0).isoformat()
        for i in range(n):
            url = f"https://{site}/p{i}/"
            self.db.execute("INSERT INTO urls(url, site, kind, in_sitemap) VALUES(?,?,?,1)", (url, site, "post"))
            self.db.execute("INSERT INTO gsc(url, property, error, last_attempt_at) VALUES(?,?,?,?)",
                            (url, f"sc-domain:{site}", "SSLError/SSLEOFError: UNEXPECTED_EOF_WHILE_READING", at))
        self.db.commit()

    def test_an_idle_tick_retries_failed_inspections_and_logs_the_count(self):
        self.add_errors()
        got = {"attempted": 2, "answered": 2, "still_failing": 0}
        with patch.object(ie, "load_credentials", return_value=({"type": "service_account"}, [])), \
                patch.object(ie.google, "GSCClient") as client, \
                patch.object(ie.google, "retry_transient", return_value=got) as retry:
            self.tick()
        retry.assert_called_once()
        self.assertIs(retry.call_args.args[1], client.return_value)
        self.assertEqual(retry.call_args.kwargs, {"max_total": 40, "workers": 4})
        self.assertIn(config.SITES[0], retry.call_args.args[2])
        self.assertIn("Google retries: 2 of 2 answered", self.ticks_log())
        self.assertEqual(self.dash.heartbeats[0]["pending_retries"], {"google_inspections": 2})

    def test_no_credentials_or_the_setting_off_means_no_retry(self):
        self.add_errors()
        with patch.object(ie.google, "retry_transient") as retry:
            self.tick()                                              # load_credentials gives no service account
        retry.assert_not_called()
        self.dash._state["settings"] = {"google_retry": False}
        with patch.object(ie, "load_credentials", return_value=({"type": "service_account"}, [])), \
                patch.object(ie.google, "GSCClient"), patch.object(ie.google, "retry_transient") as retry:
            self.tick()
        retry.assert_not_called()

    def test_it_also_runs_while_changes_are_paused(self):
        self.dash._state["settings"] = {"submit_paused": True}
        with patch.object(ie, "load_credentials", return_value=({"type": "service_account"}, [])), \
                patch.object(ie.google, "GSCClient"), \
                patch.object(ie.google, "retry_transient", return_value={"attempted": 0, "answered": 0,
                                                                         "still_failing": 0}) as retry:
            self.tick()
        retry.assert_called_once()


class HiddenByDefault(TickSandbox):
    """Since 30 Nov 2026 run_hidden is on unless the owner turned it off: nine daily runs in November died within about
    two minutes in the task's visible console window (closed, or frozen by a click) while the PC was on."""

    def test_run_hidden_is_on_unless_the_owner_turned_it_off(self):
        for settings, want in (({}, True), ({"run_hidden": None}, True), ({"run_hidden": True}, True),
                               ({"run_hidden": False}, False)):
            with self.subTest(settings=settings):
                self.dash._state["settings"] = settings
                with patch.object(ie.power, "sync_task_action") as sync, patch.object(ie.power, "note_tick") as note:
                    self.tick()
                self.assertEqual((sync.call_args[0][1], note.call_args[0][1]), (want, want))

    def test_without_the_dashboard_and_no_cached_settings_it_is_on(self):
        with patch.object(ie.power, "sync_task_action") as sync, patch.object(ie.power, "note_tick"):
            self.tick("--no-dashboard")
        self.assertIs(sync.call_args[0][1], True)

    def switch_tick(self, refuse):
        """An idle tick under python.exe that switches the task (a fake runner: no PowerShell, no real task)."""
        for name in ("python.exe", "pythonw.exe"):
            (self.tmp / name).write_text("", encoding="utf-8")

        def runner(argv, **kw):
            if str(argv[0]).endswith("pythonw.exe"):
                exec(argv[2])                                       # the start test writes its marker
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if refuse:
                return SimpleNamespace(returncode=1, stdout="", stderr="Set-ScheduledTask : Access is denied.")
            return SimpleNamespace(returncode=0, stdout="set\r\n", stderr="")
        real = ie.power.sync_task_action
        with patch.object(ie.power, "sync_task_action",
                          lambda db, enabled, **kw: real(db, enabled, runner=runner, live=True, platform="win32",
                                                         exe=self.tmp / "python.exe", **kw)), \
                patch.object(ie.power, "log", lambda *a, **k: None):
            self.tick()
        return self.ticks_log()

    def test_the_switch_to_pythonw_is_kept_in_the_ticks_log(self):
        """Review of 30 Nov 2026 (PC-2): the switching tick runs under python.exe before any log file is open, and what
        it did reached only the console window."""
        self.assertIn("\n    [power] the task 'Index Engine' now runs pythonw.exe", self.switch_tick(refuse=False))

    def test_a_refused_switch_is_kept_in_the_ticks_log_with_the_reason(self):
        text = self.switch_tick(refuse=True)
        self.assertIn("\n    [power] pythonw.exe passed its start test, but the task 'Index Engine' could not be pointed at "
                      "it: Set-ScheduledTask : Access is denied.", text)

    def test_the_owners_last_save_of_the_setting_reaches_the_task_switch(self):
        self.dash._state["settings"] = {"run_hidden": True, "run_hidden_at": "2026-12-01T09:01:00Z"}
        with patch.object(ie.power, "sync_task_action") as sync, patch.object(ie.power, "note_tick"):
            self.tick()
        self.assertEqual(sync.call_args.kwargs["asked_at"], "2026-12-01T09:01:00Z")


class BingTrickleNote(TickSandbox):
    def test_the_tick_line_says_when_bing_throttled(self):
        class Throttling:
            def url_info(self, site_url, url):
                raise RuntimeError('GetUrlInfo HTTP 400: {"ErrorCode":4,"Message":"ERROR!!! ThrottleUser"}')

        def check(db, client, bsites, **kw):                         # like bing.check_url_info: stop at the throttle
            try:
                client.url_info(bsites[config.SITES[0]], "https://x/")
            except RuntimeError:
                return 0
            return 1

        store.set_meta(self.db, config.SITES[0], bing_site=f"https://{config.SITES[0]}/")
        with patch.object(ie, "load_credentials", return_value=(None, ["k"])), \
                patch.object(ie.bing, "working_client", return_value=Throttling()), \
                patch.object(ie.bing, "check_url_info", side_effect=check), \
                patch.object(ie.queries, "pull_bing", return_value=0):
            self.tick()
        self.assertIn("Bing: 0 crawl checks, throttled", self.ticks_log())

    def test_a_used_up_daily_allowance_pauses_the_checks_and_the_tick_line_says_until_when(self):
        """30 Nov 2026: four idle ticks in a row asked GetUrlInfo and were refused at once (ThrottleUser)."""
        site = config.SITES[0]

        class Throttling:
            calls = 0

            def url_info(self, site_url, url):
                Throttling.calls += 1
                raise RuntimeError('GetUrlInfo HTTP 400: {"ErrorCode":4,"Message":"ERROR!!! ThrottleUser"}')

        store.set_meta(self.db, site, bing_site=f"https://{site}/")
        at = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=3)).isoformat(timespec="seconds")
        self.db.execute("INSERT INTO urls(url, site, kind, in_sitemap) VALUES(?,?,'post',1)", (f"https://{site}/a/", site))
        self.db.execute("INSERT INTO submissions(url, channel, submitted_at, http_status) VALUES(?, 'bing', ?, 200)",
                        (f"https://{site}/a/", at))
        self.db.commit()
        with patch.object(ie, "load_credentials", return_value=(None, ["k"])), \
                patch.object(ie.bing, "working_client", return_value=Throttling()), \
                patch.object(ie.bing, "PAUSE_S", 0), patch.object(ie.queries, "pull_bing", return_value=0):
            self.tick()
            self.tick()
        self.assertEqual(Throttling.calls, 1, "the second tick does not ask Bing")
        lines = [line for line in self.ticks_log().splitlines() if " idle " in line]
        self.assertEqual(len(lines), 2)
        for line in lines:
            self.assertIn("Bing: crawl checks paused until ", line)
            self.assertIn("(00:00 UTC)", line)


if __name__ == "__main__":
    unittest.main()
