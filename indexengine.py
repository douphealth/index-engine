# -*- coding: utf-8 -*-
"""Index Engine - find every URL your sites publish, find out why each one is or is not indexed, push the indexable
ones through every channel search engines accept, learn what gets pages indexed on YOUR sites, and act on it.
Results and controls live in the online dashboard (dashboard/).

    python indexengine.py tick                    # the scheduler, every 10 min: queued run > daily run > quick tick
    python indexengine.py run                     # everything, all enabled sites, now
    python indexengine.py run --site frenchyfab.com --dry-run
    python indexengine.py run --no-submit         # measure only
    python indexengine.py publish                 # re-analyse local data and re-upload to the dashboard (no crawling)
    python indexengine.py status                  # one line per site from the last run
    python indexengine.py selftest                # offline test with a fake site and fake APIs

Full run: [apply approved links] -> discover -> audit -> Google data + inspection -> Bing data -> submit ->
          analyse (triage, odds model, best actions, impact) -> link proposals -> report -> dashboard.
Quick tick (every 10 min): apply approved links; find posts published/updated since the last look; audit, inspect,
          gate and submit them within minutes; re-analyse and upload only when something changed. A tick with nothing
          new retries failed Google inspections and checks a few URLs with Bing.
Every tick leaves a row in the ticks table, a line in out/logs/ticks-YYYYMMDD.txt and a heartbeat on the dashboard.
Credentials come from ../GSC-Bing.txt and the sites' credentials.txt and never leave this PC.
"""
import argparse
import atexit
import datetime as dt
import faulthandler
import json
import os
import re
import shutil
import sqlite3
import sys
import threading
import time
import traceback
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import requests  # noqa: E402

from engine import (aiaccess, alerts, audit, bing, brain, cleanup, config, coordination, discover, fresh, google, links, publish,  # noqa: E402
                    queries, report, revival, sitemaps, store, submit, traffic, update, util, wp)
from engine import results as measured  # noqa: E402
from engine.dashboard import Dashboard, apply_state, cached_settings, register_sites, safe  # noqa: E402
from engine import crawl, holdout, model, power, prune, runner, statebackup  # noqa: E402
from engine.util import (days_since, load_credentials, log, log_text, now_iso, open_log, parse_ts, stage_report,  # noqa: E402
                         utf8_stdout)


class Locked(Exception):
    pass


class Skipped(Exception):
    """A run that had nothing it was allowed to do (every requested site is paused). Not a failure."""


# ---------------------------------------------------------------- one run at a time: the lock and its owner

BOOT_SLACK_S = 60               # a lock written this long before the last boot is certainly from before it


def _process(pid):
    """(alive, creation time or None) of a process. The creation time tells a process from a later one that got the
    same pid (Windows reuses pids freely after a reboot)."""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False, None
    if pid <= 0:
        return False, None
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = ctypes.c_void_p
        handle = k32.OpenProcess(0x1000, False, pid)             # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() == 5, None            # access denied: it exists, it is just not ours to open
        try:
            code = ctypes.c_ulong()
            if not (k32.GetExitCodeProcess(ctypes.c_void_p(handle), ctypes.byref(code)) and code.value == 259):
                return False, None                                # STILL_ACTIVE is 259
            times = [wintypes.FILETIME() for _ in range(4)]       # creation, exit, kernel, user
            if not k32.GetProcessTimes(ctypes.c_void_p(handle), *(ctypes.byref(t) for t in times)):
                return True, None
            return True, (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
        finally:
            k32.CloseHandle(ctypes.c_void_p(handle))
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False, None
    except PermissionError:
        return True, None
    try:
        with open(f"/proc/{pid}/stat", encoding="ascii", errors="replace") as fh:
            return True, int(fh.read().rsplit(")", 1)[1].split()[19])    # field 22: start time after boot, in ticks
    except (OSError, ValueError, IndexError):
        return True, None


def _pid_alive(pid):
    return _process(pid)[0]


def process_created(pid):
    return _process(pid)[1]


def boot_time():
    """When the PC last started, in epoch seconds; None when unknown."""
    try:
        if os.name == "nt":
            import ctypes
            k32 = ctypes.WinDLL("kernel32")
            k32.GetTickCount64.restype = ctypes.c_ulonglong
            return time.time() - k32.GetTickCount64() / 1000
        with open("/proc/stat", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("btime "):
                    return float(line.split()[1])
    except Exception:
        return None
    return None


def lock_holder():
    """(pid, started_at) of the run that holds the lock, or None when it is free, stale or its process is gone. A lock
    written before the PC last started, or whose pid now belongs to a younger process, is stale."""
    f = config.LOCK_FILE
    try:
        mtime = f.stat().st_mtime
    except OSError:
        return None
    age = time.time() - mtime
    if age >= config.LOCK_STALE_HOURS * 3600:
        return None
    boot = boot_time()
    if boot and mtime < boot - BOOT_SLACK_S:
        return None
    try:
        data = json.loads(f.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("not a lock")
    except (OSError, ValueError):
        return ("?", None) if age < 60 else None      # being written right now, or left empty by a power cut
    alive, created = _process(data.get("pid"))
    if not alive:
        return None
    if data.get("created") is not None and created is not None and created != data["created"]:
        return None
    return data.get("pid"), data.get("at")


def _release_lock():
    try:
        if json.loads(config.LOCK_FILE.read_text(encoding="utf-8")).get("pid") == os.getpid():
            config.LOCK_FILE.unlink(missing_ok=True)
    except (OSError, ValueError, AttributeError):
        pass


class RunLock:
    """One run at a time on this PC (the scheduler tick and a manual run must not overlap). Taken atomically; a lock
    left by a crashed or killed run (its process is gone) is taken over at once instead of blocking for hours."""

    def __enter__(self):
        f = config.LOCK_FILE
        f.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(3):
            try:
                fd = os.open(str(f), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                holder = lock_holder()
                if holder:
                    raise Locked(f"another run (pid {holder[0]}, started {holder[1]}) is still going (lock {f})")
                f.unlink(missing_ok=True)          # its owner is gone
                continue
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(json.dumps({"pid": os.getpid(), "at": now_iso(), "created": process_created(os.getpid())}))
            power.keep_awake(True)                 # a PC woken for the daily run must not fall asleep mid-run
            return self
        raise Locked(f"could not take the run lock {f}")

    def __exit__(self, *exc):
        power.keep_awake(False)
        _release_lock()


# ---------------------------------------------------------------- the life of one run: from 'running' to one final status

RUN_DEADLINE_S = 105 * 60       # under the scheduled task's 2-hour limit: the engine stops a hung run itself, with a record
DEADLINE_LOG_WAIT_S = 5         # the deadline waits this long for the log lock before it writes to the log file only
HANG_DUMP_S = 20 * 60           # while a run is still going, every thread's stack goes into its log this often
BUSY_EVERY_S = 5 * 60           # a busy heartbeat this often while a run holds the lock
BUSY_TRIGGERS = ("schedule", "dashboard", "manual", "fresh")
RUN_LABEL = {"schedule": "daily", "fresh": "fresh-content", "dashboard": "dashboard", "manual": "manual",
             "publish": "re-upload"}
EXTERNAL_TYPES = ("TransportError", "RefreshError", "HTTPStatusError")


def error_class(e):
    """'external' when the cause lies outside the engine's code (a network or HTTP error, a site that does not answer,
    a process stopped from outside), else 'engine'. Only 'engine' failures can roll a self-update back."""
    if isinstance(e, (KeyboardInterrupt, SystemExit)):
        return "external"
    chain = util.causes(e)
    if util.is_transient(e) or any(isinstance(x, requests.RequestException) or type(x).__name__ in EXTERNAL_TYPES
                                   for x in chain):
        return "external"
    if re.search(r"\bHTTP \d{3}\b|unavailable", " ".join(str(x) for x in chain), re.I):
        return "external"
    return "engine"


def error_text(e, limit=400):
    msg = " ".join(util.scrub(str(e)).split())
    return (f"{type(e).__name__}: {msg}" if msg else type(e).__name__)[:limit]


def _db_path(db):
    try:
        return db.execute("PRAGMA database_list").fetchone()[2] or None
    except Exception:
        return None


def current_stage():
    """The stage the current run is in, else the last one that finished (util._stages); None when unknown."""
    rec = RunRecord.current
    if rec is not None and rec.stage:
        return rec.stage
    try:
        return str(util._stages[-1][0])
    except Exception:
        return None


class stage(util.stage):
    """util.stage that also records the stage on the running local_runs row, so a dead or hung run says where it was."""

    def __enter__(self):
        rec = RunRecord.current
        self.row = None
        if rec is not None:
            rec.at_stage(self.name)
            self.row = rec.stage_row(self.name)
        return super().__enter__()

    def __exit__(self, kind, e, tb):
        rec = RunRecord.current
        if rec is not None and self.row is not None:
            rec.stage_done(self.row, e)
        return super().__exit__(kind, e, tb)


def all_stacks():
    frames = sys._current_frames()
    out = []
    for th in threading.enumerate():
        frame = frames.get(th.ident)
        if frame is not None:
            out.append(f"--- thread {th.name}{' (daemon)' if th.daemon else ''}:\n" + "".join(traceback.format_stack(frame)))
    return "\n".join(out)


class RunRecord:
    """The local_runs row (and dashboard run) of one run or fresh tick, from 'running' to exactly one final status.

    Opened with this pid, the dashboard run id and the log file, so a later tick can tell a dead run from a live one and
    say what it was doing. On the way out, also on KeyboardInterrupt and SystemExit, the row is closed: 'ok' through
    finish(), 'failed' or 'interrupted' with the error, its class ('engine' or 'external') and the traceback in the log.
    While it is open a watch thread sends a busy heartbeat every BUSY_EVERY_S and, at RUN_DEADLINE_S, logs every thread's
    stack, closes the row as 'failed' ('timed out during <stage>'), releases the lock and ends the process (exit 3)."""

    current = None

    def __init__(self, db, dash, trigger, options=None, full=False):
        self.db, self.dash, self.trigger, self.options, self.full = db, dash, trigger, options or {}, bool(full)
        self.run_id = self.local_id = self.started_at = self.stage = self.base = None
        self.db_path = _db_path(db)
        self.log_path = str(util.LOG_PATH) if util.LOG_PATH else None
        self.closed = False
        self._lock, self._stop = threading.Lock(), threading.Event()

    def __enter__(self):
        self.run_id = safe(self.dash.run_start, self.trigger, self.options, what="open run") if self.dash else None
        self.started_at = now_iso()
        self.local_id = self.db.execute(
            "INSERT INTO local_runs(started_at, status, trigger, pid, dash_run_id, log_path, full) VALUES(?, 'running', ?, ?, ?, ?, ?)",
            (self.started_at, self.trigger, os.getpid(), self.run_id, self.log_path, int(self.full))).lastrowid
        self.db.commit()
        RunRecord.current = self
        if self.dash:
            self.base = health(self.db)
        if util._log_fh is not None:
            try:
                faulthandler.dump_traceback_later(HANG_DUMP_S, repeat=True, file=util._log_fh)
            except Exception:
                pass
        threading.Thread(target=self._watch, args=(RUN_DEADLINE_S, BUSY_EVERY_S), name="ie-watch", daemon=True).start()
        return self

    def __exit__(self, kind, e, tb):
        self._stop.set()
        try:
            faulthandler.cancel_dump_traceback_later()
        except Exception:
            pass
        try:
            if e is None:
                self.finish("ok")
            elif not self.closed:
                self._fail(e)
        except Exception as e2:
            log(f"[runs] could not close the run's record: {error_text(e2)}")
        finally:
            RunRecord.current = None
        return False

    def at_stage(self, name):
        self.stage = name
        try:
            self.db.execute("UPDATE local_runs SET stage=? WHERE rowid=?", (name, self.local_id))
            self.db.commit()
        except Exception:
            pass                                    # another thread, or a database busy for a moment: memory still has it

    def stage_row(self, name):
        """A run_stages row for a stage that starts now (rowid), or None when it cannot be written."""
        try:
            cur = self.db.execute("INSERT INTO run_stages(run_id, stage, started_at, status) VALUES(?,?,?,'running')",
                                  (self.local_id, name, now_iso()))
            self.db.commit()
            return cur.lastrowid
        except Exception:
            return None

    def stage_done(self, row, e=None):
        try:
            self.db.execute("UPDATE run_stages SET finished_at=?, status=?, error_class=? WHERE rowid=?",
                            (now_iso(), "ok" if e is None else "failed", type(e).__name__ if e is not None else None, row))
            self.db.commit()
        except Exception:
            pass

    def close(self, status, error=None, error_class=None, own_connection=False):
        """Write the final status once. False when it was closed already (by the deadline, say)."""
        with self._lock:
            if self.closed:
                return False
            self.closed = True
        sql = ("UPDATE local_runs SET finished_at=?, status=?, error=?, error_class=?, stage=? "
               "WHERE rowid=? AND status IN ('running', 'interrupted') AND finished_at IS NULL")
        values = (now_iso(), status, error, error_class, self.stage, self.local_id)
        if own_connection:                          # from the watch thread: sqlite connections stay on their thread
            with closing(sqlite3.connect(self.db_path or str(config.DB_PATH), timeout=15)) as c:
                c.execute(sql, values)
                c.commit()
        else:
            self.db.execute(sql, values)
            self.db.commit()
        return True

    def finish(self, status="ok", error=None, summary=None):
        """Close the run as it ended by itself; error is a note on an 'ok' run (a site that was skipped, say)."""
        if not self.close(status, error):
            return False
        if self.dash:
            safe(self.dash.run_finish, self.run_id, status, summary=summary, error=error, what="close run")
        return True

    def _fail(self, e):
        log("".join(traceback.format_exception(type(e), e, e.__traceback__)).rstrip())
        try:
            e.ie_recorded = True                    # the excepthook and the tick know it is logged and on record
        except Exception:
            pass
        interrupted = isinstance(e, (KeyboardInterrupt, SystemExit))
        text = ("interrupted: " if interrupted else "") + error_text(e)
        if not self.close("interrupted" if interrupted else "failed", text, error_class(e)):
            return
        if self.dash:
            safe(self.dash.put_log, self.run_id, log_text(), what="upload log")
            if self.trigger != "fresh":             # the plain 'log' is the last full run's, never a fresh tick's
                safe(self.dash.put, "log", log_text()[-200_000:], what="upload log")
            safe(self.dash.run_finish, self.run_id, "failed", error=text, what="close run")

    def busy(self):
        return {"trigger": self.trigger if self.trigger in BUSY_TRIGGERS else "manual", "started_at": self.started_at,
                "stage": current_stage(), "pid": os.getpid()}

    def _watch(self, deadline_s, every_s):
        t0 = time.monotonic()
        beat = t0 + every_s
        while not self._stop.wait(max(0.0, min(beat, t0 + deadline_s) - time.monotonic())):
            now = time.monotonic()
            if now - t0 >= deadline_s:
                self._deadline(deadline_s)
                return
            if now >= beat:
                beat += every_s
                if self.dash and self.base:
                    safe(self.dash.heartbeat, dict(self.base, at=now_iso(), busy=self.busy()), what="busy heartbeat")

    def _deadline(self, deadline_s):
        where = current_stage() or "the start"
        minutes = max(1, round(deadline_s / 60))
        # A hang inside log() itself (a console that stopped taking output holds the log lock) must not keep the
        # deadline from firing: from then on everything goes to the log file only (LC-4).
        util.log_file_only(DEADLINE_LOG_WAIT_S)
        log(f"[deadline] the {RUN_LABEL.get(self.trigger, self.trigger)} run has gone on for {minutes} minutes, during "
            f"{where}: the engine stops it before Windows' 2-hour limit does. Every thread's stack follows.")
        log(all_stacks())
        why = f"timed out during {where}"
        try:
            closed = self.close("failed", why, "engine", own_connection=True)
        except Exception as e:
            closed = True                           # the next tick finds the [deadline] line and records it the same way
            log(f"[deadline] could not record the timeout: {error_text(e)}")
        if closed and self.dash:
            safe(self.dash.put_log, self.run_id, log_text(), what="upload log")
            safe(self.dash.run_finish, self.run_id, "failed",
                 error=f"The run {why} and was stopped after {minutes} minutes; the stacks are in its log.", what="close run")
        _release_lock()
        os._exit(3)


# ---------------------------------------------------------------- runs whose process is gone

def _read_log(path, limit=2_000_000):
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            fh.seek(max(0, fh.tell() - limit))
            return fh.read().decode("utf-8", "replace")
    except (OSError, TypeError):
        return ""


def _last_line(text):
    return next((line.strip() for line in reversed(text.splitlines()) if line.strip()), "")


def _guess_log(row):
    """The run-*/fresh-* log that a row without log_path (written before it was recorded) most likely wrote."""
    prefix = "fresh" if row["trigger"] == "fresh" else "run"
    started = parse_ts(row["started_at"])
    if not started:
        return None
    best = None
    for p in config.LOG_DIR.glob(f"{prefix}-*.txt"):
        try:
            t = dt.datetime.strptime(p.stem[len(prefix) + 1:], "%Y%m%d-%H%M%S").astimezone(dt.timezone.utc)
        except ValueError:
            continue
        if started - dt.timedelta(minutes=30) <= t <= started + dt.timedelta(minutes=2) and (best is None or t > best[0]):
            best = (t, p)
    return best[1] if best else None


def _death(row, text):
    """(status, error, error_class, last line) for a run whose process ended without closing it."""
    last = _last_line(text)[:300] or "(no log)"
    if row["status"] == "interrupted":              # the console handler or the exit hook marked it in passing
        return "interrupted", row["error"] or "interrupted", row["error_class"] or "external", last
    deadline = next((line for line in text.splitlines() if line.startswith("[deadline] ")), None)
    if deadline:
        return "failed", f"timed out during {row['stage'] or 'an unknown stage'}", "engine", deadline[:300]
    if "CTRL_CLOSE_EVENT" in text:
        return "interrupted", "the console window was closed", "external", last
    where = f" during {row['stage']}" if row["stage"] else ""
    return "killed", f"stopped without finishing{where}; last log line: {last}", None, last


def _killed_severity(db, row):
    """'high' when this is the second daily run today that was killed or failed, else 'warn'."""
    if row["trigger"] != "schedule":
        return "warn"
    today = dt.datetime.now().date()
    started = [parse_ts(r["started_at"]) for r in db.execute(
        "SELECT started_at FROM local_runs WHERE trigger='schedule' AND status IN ('killed', 'failed', 'interrupted')")]
    return "high" if sum(1 for t in started if t and t.astimezone().date() == today) >= 2 else "warn"


def reap_dead_runs(db, dash=None):
    """Close every run whose process is gone. Call it only while holding the run lock: that proves no other engine
    process exists, so each 'running' row of another pid is dead (killed, its console window closed, a power cut).
    Rows from the last 24 hours also get their dashboard run closed with the partial log and an engine_run_killed alert;
    older ones are closed quietly. Since 30 Nov 2026 there is no alert either when a later daily, dashboard or manual
    run already finished ok (the 08:30 daily run that died on 30 Nov was found at 20:20, eight hours after its retry had
    finished ok, and its alert asked the owner about a problem already over). Returns how many were closed."""
    rows = db.execute("SELECT rowid AS id, * FROM local_runs WHERE (status='running' OR (status='interrupted' AND "
                      "finished_at IS NULL)) AND COALESCE(pid, -1) != ?", (os.getpid(),)).fetchall()
    for row in rows:
        path = row["log_path"] or _guess_log(row)
        text = _read_log(path) if path else ""
        status, error, cls, last = _death(row, text)
        db.execute("UPDATE local_runs SET status=?, finished_at=?, error=?, error_class=?, log_path=? WHERE rowid=?",
                   (status, now_iso(), error, cls, str(path) if path else None, row["id"]))
        db.commit()
        label = RUN_LABEL.get(row["trigger"], row["trigger"] or "")
        log(f"[runs] the {label} run started {str(row['started_at'])[:16].replace('T', ' ')} UTC ended without closing "
            f"its record: {status} ({error[:160]})")
        if (days_since(row["started_at"]) or 0) >= 1:
            continue
        how = {"interrupted": error, "failed": error}.get(status, "window closed, PC shut down or process killed")
        if dash and row["dash_run_id"]:
            safe(dash.run_finish, row["dash_run_id"], "failed",
                 error=f"The engine stopped before finishing ({how}). Last log line: {last}", what="close run")
            if text:
                safe(dash.put_log, row["dash_run_id"], text, what="upload log")
        later = alerts.later_full_run_ok(db, row["started_at"])
        if later:
            log(f"[runs] no alert: the {alerts.FULL_RUNS.get(later[1], later[1])} run started "
                f"{str(later[0])[:16].replace('T', ' ')} UTC finished normally after it")
            continue
        started = parse_ts(row["started_at"])
        at = started.astimezone().strftime("%d %b %H:%M") if started else "earlier"
        again = " The daily run is tried again by the next ticks." if row["trigger"] == "schedule" else ""
        _killed_alert(db, _killed_severity(db, row),
                      f"The {label} run started {at} stopped before finishing ({how}). Last log line: {last[:200]}.{again}")
        db.commit()
    return len(rows)


def _killed_alert(db, severity, message):
    """engine_run_killed through alerts.add (one a week). A second dead daily run on one day is urgent news even after
    this week's first warning, so that one 'high' goes in once a day past the weekly rule."""
    if alerts.add(db, "", None, "engine_run_killed", severity, message) or severity != "high":
        return
    if not db.execute("SELECT 1 FROM alerts WHERE kind='engine_run_killed' AND severity='high' "
                      "AND julianday('now') - julianday(at) < 1").fetchone():
        db.execute("INSERT INTO alerts(at, site, url, kind, severity, message) VALUES(?, '', NULL, 'engine_run_killed', "
                   "'high', ?)", (now_iso(), message))


# ---------------------------------------------------------------- crash capture (main)

ENABLE_QUICK_EDIT_MODE = 0x40
ENABLE_EXTENDED_FLAGS = 0x80
CTRL_CLOSE_EVENT = 2
_CONSOLE = None                 # out/logs/console-YYYYMMDD.txt: stdout/stderr under pythonw, crash traces always
_CTRL_HANDLER = None            # kept referenced: Windows calls it from its own thread


def _interrupt_rows(reason):
    """Mark this process's running row 'interrupted' when Python is about to be stopped from outside. finished_at stays
    empty, so the next tick closes the dashboard run and raises the alert (there is no time for that here)."""
    rec = RunRecord.current
    path = (rec.db_path if rec else None) or str(config.DB_PATH)
    if not Path(path).exists():
        return
    try:
        with closing(sqlite3.connect(path, timeout=2)) as c:
            c.execute("UPDATE local_runs SET status='interrupted', error=?, error_class='external' "
                      "WHERE status='running' AND pid=?", (reason, os.getpid()))
            c.commit()
    except Exception:
        pass


def _write_raw(text):
    """Into the run log and the console file directly: the console window may already be going."""
    for fh in (util._log_fh, _CONSOLE):
        try:
            if fh is not None:
                fh.write(text + "\n")
                fh.flush()
        except Exception:
            pass


def _on_console_event(ctrl):
    if ctrl == CTRL_CLOSE_EVENT:
        _write_raw(f"[{now_iso()}] console window closed (CTRL_CLOSE_EVENT)")
        _interrupt_rows("the console window was closed")
    return False                                    # Windows' own handler then ends the process as before


def _at_exit():
    if RunRecord.current is not None:
        _interrupt_rows("the engine exited before the run finished")


def _excepthook(previous):
    def hook(kind, value, tb):
        text = "".join(traceback.format_exception(kind, value, tb))
        _write_raw(f"[{now_iso()}] uncaught {kind.__name__} (pid {os.getpid()}):\n{text}"
                   if not getattr(value, "ie_recorded", False) else f"[{now_iso()}] stopped: {kind.__name__}")
        if sys.stderr is not _CONSOLE:
            previous(kind, value, tb)
    return hook


def install_crash_capture():
    """Under pythonw.exe there is no console: stdout and stderr go to out/logs/console-YYYYMMDD.txt. Always: a hard crash
    (faulthandler) and an uncaught exception leave their traceback in that file and in the run log, and a run still
    'running' when Python exits is marked 'interrupted'. Returns the console file, or None."""
    global _CONSOLE
    try:
        config.LOG_DIR.mkdir(parents=True, exist_ok=True)
        _CONSOLE = open(config.LOG_DIR / f"console-{dt.datetime.now():%Y%m%d}.txt", "a", encoding="utf-8",
                        errors="replace", buffering=1)
    except OSError:
        return None
    if sys.stdout is None or sys.stderr is None:
        sys.stdout = sys.stdout or _CONSOLE
        sys.stderr = sys.stderr or _CONSOLE
        _CONSOLE.write(f"--- {now_iso()} pid {os.getpid()}: {' '.join(sys.argv[1:])}\n")
    try:
        faulthandler.enable(file=_CONSOLE, all_threads=True)
    except Exception:
        pass
    sys.excepthook = _excepthook(sys.excepthook)
    atexit.register(_at_exit)
    return _CONSOLE


def console_guards():
    """Windows only, best effort: note a closed console window before Windows ends the process, and switch QuickEdit
    off so a click in the window can no longer freeze the engine (the console mode is restored on exit)."""
    global _CTRL_HANDLER
    if sys.platform != "win32":
        return
    try:
        import ctypes
        k32 = ctypes.WinDLL("kernel32")
        _CTRL_HANDLER = ctypes.WINFUNCTYPE(ctypes.c_int, ctypes.c_uint)(_on_console_event)
        k32.SetConsoleCtrlHandler(_CTRL_HANDLER, True)
        k32.GetStdHandle.restype = ctypes.c_void_p
        handle = k32.GetStdHandle(-10)                              # STD_INPUT_HANDLE
        mode = ctypes.c_uint()
        if handle and k32.GetConsoleMode(ctypes.c_void_p(handle), ctypes.byref(mode)):
            new = (mode.value & ~ENABLE_QUICK_EDIT_MODE) | ENABLE_EXTENDED_FLAGS
            if new != mode.value and k32.SetConsoleMode(ctypes.c_void_p(handle), new):
                atexit.register(k32.SetConsoleMode, ctypes.c_void_p(handle), mode.value)
    except Exception:
        pass


# ---------------------------------------------------------------- tick health: the ticks table, its log and the heartbeat

FAILURE_LINE = re.compile(r"fail|error|unavailable|throttl|refused|rejected|did not answer|timed out", re.I)


class TickNote:
    """What one tick did: its ticks row, its line in ticks-YYYYMMDD.txt and the heartbeat say it."""

    def __init__(self):
        self.at, self.t0 = now_iso(), time.monotonic()
        self.outcome = self.busy = self.bing = self.google = self.run_error = None
        self.errors, self.lines, self.reaped = [], [], 0

    def error(self, what, e):
        """An error the tick survived (or that ended it outside a run's own record)."""
        self.errors.append(f"{error_text(e, 300)} (in {what})")

    def failed(self, e):
        if isinstance(e, Skipped):
            return
        if isinstance(e, Locked):
            self.outcome = "locked"
        elif getattr(e, "ie_recorded", False):
            # The run's own local_runs row has it (with its error_class); the tick is that run. The prefix keeps the
            # self-update watch (update.engine_tick_errors) from counting the same failure a second time.
            self.run_error = "run failed: " + error_text(e, 300)
        else:
            self.error("tick", e)

    def result(self):
        """(outcome, error) for the ticks row."""
        if self.errors:
            return "error", "; ".join(self.errors)[:1000]
        return self.outcome or "error", self.run_error

    def ms(self):
        return int((time.monotonic() - self.t0) * 1000)


TICK = TickNote()               # the current tick's note (quick, bing_trickle and google_retry add to it)


def _tick_error(what, e):
    log(f"[tick] {what} failed: {error_text(e)}")
    log(traceback.format_exc().rstrip())
    TICK.error(what, e)


def _last_tick(db):
    row = db.execute("SELECT at, outcome, ms, error FROM ticks ORDER BY rowid DESC LIMIT 1").fetchone()
    return {"at": row["at"], "outcome": row["outcome"], "ms": int(row["ms"] or 0), "error": row["error"]} if row else None


def _consecutive_errors(db):
    n = 0
    for r in db.execute("SELECT outcome, error FROM ticks ORDER BY rowid DESC LIMIT 500"):
        if r["outcome"] == "locked":
            continue
        if r["error"] is None:
            break
        n += 1
    return n


def _runs_7d(db):
    since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=7)).replace(microsecond=0).isoformat()
    out = {"ok": 0, "failed": 0, "killed": 0, "interrupted": 0}
    for r in db.execute("SELECT status, COUNT(*) AS n FROM local_runs WHERE started_at >= ? GROUP BY status", (since,)):
        if r["status"] in out:
            out[r["status"]] = r["n"]
    return out


def update_info():
    try:
        st = update.Updater().load()
    except Exception:
        st = {}
    return {"version": update.version() or None, "last_result": st.get("last_result"), "blocked": st.get("blocked")}


PC_INFO_MINUTES = 60            # boot time, shutdowns and the task's settings cost a PowerShell call: hourly at most


def utc_offset_min():
    """The PC's UTC offset in minutes: its own clock, so even a heartbeat without a database carries the true one (the
    dashboard's quiet hours, digest slot and daily due time are computed from it)."""
    offset = dt.datetime.now().astimezone().utcoffset() or dt.timedelta(0)
    return int(offset.total_seconds() // 60)


def pc_facts(db):
    """The heartbeat's pc block. The PowerShell part (doctor.pc_info) is read at most hourly, and only for the engine's
    own database (never in tests or the self-test)."""
    meta = store.get_meta(db, "__engine__").get("pc_info") or {}
    if power._is_engine_db(db) and (days_since(meta.get("at")) is None or days_since(meta["at"]) * 1440 >= PC_INFO_MINUTES):
        from engine import doctor
        try:
            got = doctor.pc_info()
        except Exception:
            got = {}
        meta = {"at": now_iso(), **{k: got.get(k) for k in ("boot_at", "unexpected_shutdowns_7d", "task_action", "task_logon")}}
        store.set_meta(db, "__engine__", pc_info=meta)
    path = _db_path(db)
    try:
        db_mb = round(os.path.getsize(path) / 1e6, 1) if path else 0.0
    except OSError:
        db_mb = 0.0
    try:
        free = round(shutil.disk_usage(config.OUT if config.OUT.exists() else config.APP_DIR).free / 1e9, 1)
    except OSError:
        free = 0.0
    shutdowns = meta.get("unexpected_shutdowns_7d")
    return {"utc_offset_min": utc_offset_min(), "boot_at": meta.get("boot_at"),
            "unexpected_shutdowns_7d": shutdowns if isinstance(shutdowns, int) else None, "db_mb": db_mb,
            "disk_free_gb": free,
            "task_action": meta.get("task_action") if meta.get("task_action") in ("python.exe", "pythonw.exe") else "unknown",
            "task_logon": meta.get("task_logon") if meta.get("task_logon") in ("Interactive", "S4U", "Password") else "unknown"}


def health(db, busy=None):
    """The heartbeat payload (contract: engine-lifecycle task 3). Each part is best effort; a part that cannot be read
    keeps its empty value, so a sick engine still reports."""
    p = {"at": now_iso(), "busy": busy, "last_tick": None, "consecutive_errors": 0, "last_ok_full_run_at": None,
         "runs_7d": {"ok": 0, "failed": 0, "killed": 0, "interrupted": 0}, "pending_retries": {"google_inspections": 0},
         "update": {"version": None, "last_result": None, "blocked": None},
         # utc_offset_min is the PC's real offset even when pc_facts cannot run: a placeholder 0 moved the dashboard's
         # quiet hours to UTC (BE-5).
         "pc": {"utc_offset_min": utc_offset_min(), "boot_at": None, "unexpected_shutdowns_7d": None, "db_mb": 0.0, "disk_free_gb": 0.0,
                "task_action": "unknown", "task_logon": "unknown"}}
    parts = (
        ("last_tick", lambda: _last_tick(db)),
        ("consecutive_errors", lambda: _consecutive_errors(db)),
        ("last_ok_full_run_at", lambda: db.execute(
            "SELECT MAX(COALESCE(finished_at, started_at)) FROM local_runs WHERE status='ok' "
            "AND trigger IN ('schedule', 'dashboard', 'manual')").fetchone()[0]),
        ("runs_7d", lambda: _runs_7d(db)),
        ("pending_retries", lambda: {"google_inspections": int(google.pending_retries(db))}),
        ("update", update_info),
        ("pc", lambda: pc_facts(db)),
    )
    if db is None:                                  # no database: only what needs none
        parts = tuple(p for p in parts if p[0] == "update")
    for key, read in parts:
        try:
            p[key] = read()
        except Exception as e:
            log(f"[heartbeat] {key} unreadable: {error_text(e, 160)}")
    return p


def busy_from_lock(db, holder):
    """The busy block for a tick that found the lock held: the holder's running row when there is one."""
    pid, at = holder
    row = None
    try:
        row = db.execute("SELECT trigger, started_at, stage, pid FROM local_runs WHERE status='running' AND pid=? "
                         "ORDER BY rowid DESC LIMIT 1", (pid,)).fetchone()
    except Exception:
        pass
    if row:
        return {"trigger": row["trigger"] if row["trigger"] in BUSY_TRIGGERS else "manual",
                "started_at": row["started_at"], "stage": row["stage"], "pid": int(row["pid"])}
    return {"trigger": "manual", "started_at": at or now_iso(), "stage": None, "pid": pid if isinstance(pid, int) else 0}


def tick_line(db, note, outcome, ms, error):
    """One line for out/logs/ticks-YYYYMMDD.txt: outcome, duration, fresh-check failures per site, Bing, Google."""
    parts = [f"{dt.datetime.now():%H:%M:%S}", outcome, f"{ms / 1000:.1f} s"]
    if note.busy:
        parts.append(f"busy: {note.busy['trigger']} run since {str(note.busy['started_at'])[:16]}"
                     + (f", {note.busy['stage']}" if note.busy.get("stage") else ""))
    if db is not None:
        failing = [f"{s} x{n}" for s in config.SITES if (n := store.get_meta(db, s).get("fresh_failures"))]
        if failing:
            parts.append("fresh check failing: " + ", ".join(failing))
    if note.bing:
        n, q, throttled, paused = (tuple(note.bing) + (None,))[:4]
        checks = (f"crawl checks paused {bing.pause_note(paused)} (daily lookups used up)" if paused and not n
                  else f"{n} crawl checks" + (", throttled" if throttled else ""))
        parts.append(f"Bing: {checks}" + (f", queries for {q} pages" if q else ""))
    if note.google and note.google.get("attempted"):
        parts.append(f"Google retries: {note.google['answered']} of {note.google['attempted']} answered")
    if note.reaped:
        parts.append(f"closed {note.reaped} run(s) whose process had ended")
    if error:
        parts.append(f"error: {error}")
    return " | ".join(parts) + "".join(f"\n    {line[:300]}" for line in note.lines[:20])


def record_tick(db, note):
    """The ticks row and the ticks-YYYYMMDD.txt line of a finished tick."""
    outcome, error = note.result()
    ms = note.ms()
    line = tick_line(db, note, outcome, ms, error)
    try:
        config.LOG_DIR.mkdir(parents=True, exist_ok=True)
        with open(config.LOG_DIR / f"ticks-{dt.datetime.now():%Y%m%d}.txt", "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError as e:
        log(f"[tick] could not write the ticks log: {error_text(e, 160)}")
    if db is not None:
        db.execute("INSERT INTO ticks(at, outcome, ms, error) VALUES(?,?,?,?)", (note.at, outcome, ms, error))
        db.commit()


def finish_tick(db, dash, note):
    """End of every tick, the failing ones included: its record, then pending alerts and the heartbeat."""
    try:
        if db is None:
            db = store.connect()
    except Exception as e:
        log(f"[tick] database unavailable: {error_text(e, 160)}")
    try:
        record_tick(db, note)
    except Exception as e:
        log(f"[tick] could not record this tick: {error_text(e, 160)}")
    if db is not None and note.outcome not in ("locked", "updated"):
        # Watch again now that this tick's own error is in the ticks table: a commit whose ticks die before
        # self_update() still rolls back after ROLLBACK_AFTER_FAILURES of them.
        try:
            update.Updater().watch(db)
        except Exception as e:
            log(f"[update] watch failed: {error_text(e, 160)}")
    if dash is None:
        return
    if db is None:                                  # the database cannot be opened: say so with what this tick knows
        outcome, error = note.result()
        payload = dict(health(None, note.busy), consecutive_errors=1,
                       last_tick={"at": note.at, "outcome": outcome, "ms": note.ms(), "error": error})
        safe(dash.heartbeat, payload, what="heartbeat")
        return
    if note.outcome != "locked":                    # the running process pushes its own; two pushes would double them
        safe(alerts.push, dash, db, what="push alerts")
    safe(dash.heartbeat, health(db, note.busy), what="heartbeat")


def _drop_idle_log():
    """An idle tick keeps no log file of its own (that would be 144 a day): the lines that report a problem go under the
    tick's line in ticks-YYYYMMDD.txt, and the file is removed."""
    path = util.LOG_PATH
    util.close_log()
    TICK.lines += [line for line in log_text().splitlines() if FAILURE_LINE.search(line)]
    try:
        if path:
            Path(path).unlink(missing_ok=True)
    except OSError:
        pass


# ---------------------------------------------------------------- credentials, access and WordPress clients

def auth_failure(e):
    """Why Google refused the engine's credentials (a refused token, HTTP 401/403), or None for any other failure."""
    for x in util.causes(e):
        if type(x).__name__ == "RefreshError":
            return "the access token was refused: " + " ".join(util.scrub(str(x)).split())[:160]
        status = getattr(getattr(x, "response", None), "status_code", None)
        if status in (401, 403):
            return f"HTTP {status}"
    m = re.search(r"\bHTTP (401|403)\b", str(e))
    return f"HTTP {m.group(1)}" if m else None


def _watch_auth(client):
    """Wrap client.list_sites so engines() learns whether Google accepted the credentials, without another call."""
    seen = {"called": False, "error": None}
    real = client.list_sites

    def list_sites():
        seen["called"] = True
        try:
            return real()
        except Exception as e:
            seen["error"] = e
            raise

    client.list_sites = list_sites
    return seen


def note_google_auth(db, seen):
    if not seen["called"]:
        return
    if seen["error"] is None:
        store.set_meta(db, "__engine__", google_auth={"ok": True, "at": now_iso()})
        return
    why = auth_failure(seen["error"])
    if not why:
        return                                      # a network failure says nothing about the engine's access
    store.set_meta(db, "__engine__", google_auth={"ok": False, "at": now_iso(), "why": why})
    alerts.add(db, "", None, "access_google", "high",
               f"Google refused the engine's service account ({why}): Search Console data, inspections and sitemap "
               "submissions stop. Check in Google Cloud (IAM > Service accounts > Keys) that the key in GSC-Bing.txt on "
               "the PC is still valid, and that the account still has access to the Search Console properties.")
    db.commit()


def _bing_rejection(keys):
    """'HTTP 4xx' when Bing refuses every key, None when one answers or the network failed or Bing throttled (neither
    is a rejection)."""
    codes = []
    for key in keys:
        try:
            bing.BingClient(key).user_sites()
            return None
        except Exception as e:
            m = re.search(r"HTTP (4\d\d)", str(e))
            if not m or m.group(1) == "429" or "throttle" in str(e).lower():
                return None
            codes.append(m.group(1) + (" InvalidApiKey" if "InvalidApiKey" in str(e) else ""))
    return ("HTTP " + codes[0]) if codes else None


def note_bing_auth(db, bclient, keys):
    if bclient:
        store.set_meta(db, "__engine__", bing_auth={"ok": True, "at": now_iso()})
        return
    why = _bing_rejection(keys)
    if not why:
        return
    store.set_meta(db, "__engine__", bing_auth={"ok": False, "at": now_iso(), "why": why})
    alerts.add(db, "", None, "access_bing", "high",
               f"Bing rejected the engine's API key ({why}): Bing data, crawl checks and the Bing URL Submission API stop "
               "(IndexNow still works). In Bing Webmaster Tools > Settings > API access, create a key and put it in "
               "GSC-Bing.txt on the PC.")
    db.commit()


def engines(args, db, sites):
    """Google and Bing clients plus each site's property / Bing site (None/{} when unavailable). Credentials that load
    but are refused raise access_google / access_bing (meta __engine__ google_auth / bing_auth)."""
    sa, bing_keys = (None, []) if args.no_creds else load_credentials()
    gclient = google.GSCClient(sa) if sa and not args.no_google else None
    bclient = bing.working_client(bing_keys) if bing_keys and not args.no_bing else None
    log(f"Credentials: Google service account {'found' if sa else 'not found'}, "
        f"Bing key {'valid' if bclient else 'not found or rejected' if bing_keys else 'not found'}")
    if bing_keys and not args.no_bing:
        note_bing_auth(db, bclient, bing_keys)
    seen = _watch_auth(gclient) if gclient else None
    props = google.resolve_properties(db, gclient, sites) if gclient else {}
    if seen is not None:
        note_google_auth(db, seen)
    bsites = bing.resolve_sites(db, bclient, sites) if bclient else {}
    if not (args.no_creds or getattr(args, "no_submit", False) or getattr(args, "no_onboard", False)):
        # A site without Google or Bing access is given it here (engine/onboard.py), then resolved again.
        from engine import onboard
        got_g, got_b = onboard.run(db, sites, sa=sa if gclient else None, bclient=bclient, props=props, bsites=bsites,
                                   dry_run=args.dry_run)
        if got_g and not args.dry_run:
            props.update(google.resolve_properties(db, gclient, list(got_g)))
        if got_b and not args.dry_run:
            bsites.update(bing.resolve_sites(db, bclient, list(got_b)))
    return gclient, bclient, props, bsites


def credentials_file(site):
    folder = wp.site_dir(site)
    return config.PORTFOLIO / folder / "credentials.txt" if folder else None


def wp_clients(sites, db=None):
    """A logged-in WordPress client per site that has a credentials folder. With db, each login's result is kept in
    site_meta wp_login, and a refused login (not a site that did not answer) raises a high access_wordpress alert."""
    out = {}
    for s in wp.wp_sites(sites):
        c = wp.WPClient(s)
        if c.ok:
            out[s] = c
            if db is not None:
                store.set_meta(db, s, wp_login={"ok": True, "at": now_iso()})
        elif db is not None and not c.unreachable:
            path = credentials_file(s)
            why = ("no credentials.txt in its folder" if path is None or not path.exists()
                   else "WordPress refused every saved application password")
            store.set_meta(db, s, wp_login={"ok": False, "at": now_iso(), "why": why})
            alerts.add(db, s, None, "access_wordpress", "high",
                       f"WordPress login failed for {s} ({why}). In wp-admin go to Users > Profile > Application "
                       f"Passwords, create one, and save it in {path or config.PORTFOLIO / '<folder>' / 'credentials.txt'} "
                       "on the PC.")
            db.commit()
    return out


# ---------------------------------------------------------------- what may change a site

WRITE_BLOCKERS = ("no_submit", "dry_run", "no_links", "no_creds", "no_wp")
UNDO_BLOCKERS = ("dry_run", "no_creds", "no_wp")


def changes_allowed(args, settings=None, site=None):
    """May the engine change a site (apply a link, cleanup or prune) now? Not while everything is paused, the site is
    paused (sites_disabled) or its changes are (writes_paused_sites), nor in measure-only, dry-run, no-links,
    no-credentials or no-WordPress modes. writes_paused_sites stops WordPress changes only; submissions follow
    submit_paused."""
    settings = settings or {}
    if settings.get("submit_paused") or any(getattr(args, flag, False) for flag in WRITE_BLOCKERS):
        return False
    if update.writes_held():                    # a new engine version runs read-only until its first good run
        return False
    if write_gate():                            # another runner holds the lease, or the state was just restored
        return False
    return site is None or (site not in set(settings.get("sites_disabled") or [])
                            and site not in set(settings.get("writes_paused_sites") or []))


def write_gate():
    """Why this process must not submit or change a site, beyond the owner's settings: it lost (or never got) the
    runner lease (engine/runner.py), or it restored an older state snapshot (engine/statebackup.py). None: it may."""
    return runner.writes_blocked() or statebackup.quiet()


def undo_allowed(args):
    """Taking a change back only lowers the risk, so a pause does not stop it; a dry run or a run without credentials
    or WordPress does."""
    return not any(getattr(args, flag, False) for flag in UNDO_BLOCKERS)


def _split(items, args, settings):
    """(items to process normally, undo requests of sites whose changes are not allowed now)."""
    ok, undo = [], []
    for it in items:
        if changes_allowed(args, settings, it.get("site")):
            ok.append(it)
        elif it.get("status") == "undo" and undo_allowed(args):
            undo.append(it)
    return ok, undo


def _apply(module, db, items, settings, args, report_):
    ok, undo = _split(items, args, settings)
    # Per-URL writer coordination (engine/coordination.py): a page another writer holds or changed recently waits for a
    # later run; the pages of this batch are leased while it is applied (autopilot may apply a proposal, so every item
    # that reaches module.apply is checked).
    held = {id(it) for it in coordination.gate(db, [it for it in ok if it.get("status") != "undo"])[1]}
    held |= {id(it) for it in coordination.gate(db, [it for it in ok if it.get("status") == "undo"] + undo,
                                                new_change=False)[1]}
    ok = [it for it in ok if id(it) not in held]
    undo = [it for it in undo if id(it) not in held]
    if not ok and not undo:
        return set()
    clients = wp_clients(sorted({it["site"] for it in ok + undo}), db)
    touched = set()
    kind = getattr(module, "__name__", "engine").rsplit(".", 1)[-1]
    since = util.now_iso()
    if ok:
        with coordination.Leases(ok, kind) as leased:
            touched |= module.apply(db, leased.items, settings, clients, report_) or set()
    if undo:
        with coordination.Leases(undo, kind) as leased:
            touched |= module.apply(db, leased.items, settings, clients, report_, undo_only=True) or set()
    coordination.record_changes(db, kind, since)   # durable records the other engines can see
    return touched


def apply_links(db, dash, state, settings, args=None):
    """Apply approved (or, with autopilot, auto-approved) internal links and process undo requests. While changes are
    paused (everything or this site), only the undo requests run."""
    def report_(lid, status, result, applied_at):
        safe(dash.link_result, lid, status, result, applied_at, what="report link result")

    if changes_allowed(args, settings):
        links.recheck(db, report_)      # applied earlier, hidden by an edge cache until now?
    todo = [lk for lk in (state or {}).get("links") or [] if lk.get("status") in ("approved", "undo", "proposed")]
    return _apply(links, db, todo, settings, args, report_)


def apply_cleanups(db, dash, state, settings, args=None):
    """Apply owner-approved cleanups (automated-content scaffolding) and process undo requests."""
    def report_(cid, status, result, applied_at):
        safe(dash.cleanup_result, cid, status, result, applied_at, what="report cleanup result")

    if changes_allowed(args, settings):
        cleanup.recheck(db, report_)
    todo = [c for c in (state or {}).get("cleanups") or [] if c.get("status") in ("approved", "undo", "proposed")]
    touched = _apply(cleanup, db, todo, settings, args, report_)
    if todo:
        safe(alerts.push, dash, db, what="push alerts")             # a tripped circuit breaker is urgent news
    return touched


def apply_prunes(db, dash, state, settings, args=None):
    """Apply owner-approved prunes (noindex / 301 through the sites' Index Engine helper) and process undo requests.
    Only rows the owner approved ever arrive here: the prune queue has no autopilot."""
    def report_(pid, status, result, applied_at):
        safe(dash.prune_result, pid, status, result, applied_at, what="report prune result")

    if changes_allowed(args, settings):
        prune.recheck(db, report_)
    todo = [p for p in (state or {}).get("prunes") or [] if p.get("status") in ("approved", "undo")]
    touched = _apply(prune, db, todo, settings, args, report_)
    if todo:
        safe(alerts.push, dash, db, what="push alerts")
    return touched


# ---------------------------------------------------------------- the full run

TRICKLE_ACTIVE_MINUTES = 60     # Bing crawl checks this recent mean the idle ticks are doing them


def trickle_active(db):
    """How many URLs the idle ticks checked with Bing's GetUrlInfo in the last hour."""
    since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=TRICKLE_ACTIVE_MINUTES)).replace(microsecond=0)
    return db.execute("SELECT COUNT(*) FROM bing_info WHERE checked_at >= ?", (since.isoformat(),)).fetchone()[0]


def growth_checks(db, args, sites):
    """Search equity at risk (16 months) and content churn by other writers: alerts on Today and
    out/equity_at_risk.csv. Read-only towards the sites; each check fails alone."""
    from engine import churn, equity
    if not args.no_creds:
        try:
            found = equity.run(db, sites)
            equity.raise_alerts(db, found)
            path = equity.write_csv(found)
            n = sum(len(v) for v in found.values())
            if found:
                log(f"[equity] {n} pages with 16-month search history are out of search now ({path})")
        except Exception as e:
            log(f"[equity] check failed: {type(e).__name__}: {str(e)[:160]}")
    for what, fn in (("churn", churn.raise_alerts),):
        try:
            fn(db, sites)
        except Exception as e:
            log(f"[{what}] alerts failed: {type(e).__name__}: {str(e)[:160]}")
    if not args.no_creds:                          # weekly, read-only: the prune helper's live rules vs prune_ops (P0)
        try:
            from engine import incident
            due = [s_ for s_ in sites if (days_since((store.get_meta(db, s_).get(incident.META_RULES) or {}).get("at"))
                                          or incident.RULES_AUDIT_DAYS) >= incident.RULES_AUDIT_DAYS]
            clients = wp_clients(due) if due else {}
            for s_, wpc in clients.items():
                try:
                    incident.audit_rules(db, s_, wpc)
                except Exception as e:
                    log(f"[incident] {s_}: rules audit failed: {type(e).__name__}: {str(e)[:160]}")
        except Exception as e:
            log(f"[incident] rules audit failed: {type(e).__name__}: {str(e)[:160]}")


def pipeline(db, args, sites):
    """The full engine. Returns (results, {site: {channel: n}}, intel, proposals or None)."""
    if not args.skip_discover:
        with stage("discover"):
            discover.run(db, sites, use_wp=not args.no_wp)
    away = {}
    if not args.skip_audit:
        with stage("audit"):
            away = audit.run(db, sites, force=args.force_audit, max_per_site=args.audit_max) or {}

    gclient, bclient, props, bsites = engines(args, db, sites)
    with stage("search data"):
        if props or bsites:
            traffic.pull(db, gclient, props, bclient, bsites)      # daily history first: page windows end on its last day
        if props:
            google.pull_performance(db, gclient, props)
            queries.pull_google(db, gclient, props)                # every (query, page) pair: one call per property
            _mcache = {}; measured.measure(db, gclient, props, cache=_mcache)   # did the links the engine applied work? (read-only)
            try:                                                   # every change's outcomes at 7/28/56 days (read-only)
                from engine import ledger
                ledger.measure(db, gclient, props, cache=_mcache)
            except Exception as e:
                log(f"[ledger] measuring earlier changes failed: {type(e).__name__}: {str(e)[:160]}")
        if props:
            try:                                                   # weekly: 16 months of page history (search equity)
                from engine import equity
                equity.pull(db, gclient, props)
            except Exception as e:
                log(f"[equity] the 16-month page history could not be read: {type(e).__name__}: {str(e)[:160]}")
        if bsites:
            bing.pull_performance(db, bclient, bsites)
            bing.pull_inbound_links(db, bclient, bsites)           # weekly: pages other sites link to (prune plan safety)
            queries.pull_bing(db, bclient, bsites, max_total=QUERY_DAILY_MAX)   # more pages are read on idle ticks
        if not args.no_creds:
            aiaccess.run(db, sites)                                # can search and AI crawlers read each site?
            try:                                                   # llms.txt: one read per site, never written
                from engine import aeo as _aeo
                _aeo.fetch_llms(db, sites)
            except Exception as e:
                log(f"[aeo] llms.txt check failed: {type(e).__name__}: {str(e)[:160]}")
            crawl.pull(db, sites)                                  # which pages Googlebot/Bingbot fetched (Cloudflare analytics)
            try:                                                   # v3: the owner's revenue files and GA4 (read-only)
                from engine import revenue, ga4
                try:
                    revenue.import_folder(db)                      # Index-Engine-Revenue: new files only, counts logged
                except Exception as e:
                    log(f"[revenue] the revenue folder could not be imported: {str(e)[:160]}")
                c = ga4.client()
                if c:
                    ga4.resolve(db, c, sites)                      # weekly: which GA4 property collects each site
                    ga4.pull(db, c, sites)                         # 90 days of landing pages, organic and all
            except Exception as e:
                log(f"[ga4] Google Analytics could not be read: {str(e)[:160]}")
    with stage("recovery queue"):                     # local table only: which valuable excluded URLs to check first
        from engine import recovery_queue
        for s_ in sites:
            try:
                recovery_queue.build(db, s_)
            except Exception as e:
                log(f"[recovery] {s_}: queue not rebuilt ({type(e).__name__}: {str(e)[:120]})")
    if props and args.inspect_max != 0:
        with stage("Google inspection"):
            google.inspect_due(db, gclient, props, max_per_site=args.inspect_max, include_taxonomy=args.include_taxonomy)

    submitted = {}
    held = update.writes_held() or write_gate()
    if held and not args.no_submit:
        log(f"[submit] waiting: {held}")
    with stage("submit"):
        if not args.no_submit and not held:
            # A site that answered "come back later" during the audit is down right now: nothing of it is submitted, and
            # its sitemaps are not re-announced, until a run finds it answering again.
            up = [s for s in sites if s not in away]
            for s in away:
                log(f"[submit] {s}: skipped - the site answered that it is temporarily unavailable during this run's audit")
            submitted = submit.run(db, up, bing_client=bclient, bing_sites=bsites, dry_run=args.dry_run, both=args.both,
                                   include_taxonomy=args.include_taxonomy, max_per_site=args.submit_max)
            if props:
                google.sync_sitemaps(db, gclient, {s: p for s, p in props.items() if s not in away}, dry_run=args.dry_run)
            if bsites:
                bing.sync_feeds(db, bclient, {s: b for s, b in bsites.items() if s not in away}, dry_run=args.dry_run)
            sitemaps.ping_hubs(db, up, dry_run=args.dry_run)
    with stage("Bing crawl checks"):
        if bsites and args.bing_check:
            busy = trickle_active(db)
            if busy:
                # Bing limits GetUrlInfo per account; the idle ticks are using that allowance right now.
                log(f"[bing] crawl checks left to the idle ticks: they checked {busy} URLs in the last hour, and Bing "
                    "allows only a few of these lookups at a time per account")
            else:
                bing.check_url_info(db, bclient, bsites, max_per_site=args.bing_check)

        if not args.no_creds and not args.no_wp:
            revival.probe_missing(db, sites)                       # live GETs for URLs that earned clicks but are unlisted
    with stage("analysis"):
        results, intel = brain.analyze(db, config.SITES)
        if props or bsites:
            revival.raise_alerts(db, results, set(sites))
        crawl.raise_alerts(db, sites)
        intel["crawl_after"] = crawl.after_changes(db)
        growth_checks(db, args, sites)
    m = intel["model"]
    log(f"[model] trained on {m.get('n')} Google verdicts ({m.get('indexed')} indexed), held-out AUC {m.get('auc')}, "
        f"quality {m.get('quality')}, forecast {m.get('forecast_quality') or 'not checked yet'}, "
        f"live spec {(m.get('live') or {}).get('name') or 'base-v1'}; {len(intel['actions'])} best next actions")
    proposals = None
    wp_sites = wp.wp_sites(sites)
    if not args.no_links and not args.no_creds:
        with stage("link proposals"):
            clients = wp_clients(wp_sites, db)
            proposals = links.propose(db, results, intel["link_gain"], clients)
            safe(model.mark_anchors, db, intel["actions"], proposals,
                 scanned=[s for s, c in clients.items() if getattr(c, "ok", False)], what="anchor status")
    if not args.no_wp:                                              # from the stored content: no WordPress calls
        with stage("cleanup proposals"):
            intel["cleanups"] = cleanup.propose(db, results, wp_sites)
        with stage("prune proposals"):
            intel["prunes"] = prune.propose(db, results, wp_sites)
    intel["experiment"] = holdout.summary(db)                      # after the proposals: they enrol this run's pages
    db.commit()
    with stage("report"):
        path = report.write(db, results)
    log("")
    print_status(db, config.SITES)
    log(f"\nReport: {path}")
    log(stage_report())
    return results, (submitted if not args.dry_run else {}), intel, proposals


def upload(dash, db, results, intel, submitted, disabled, proposals=None, proposal_sites=(), *, run_id=None, trigger=None):
    """Results, proposals and alerts to the dashboard. Returns (run_summary, failed_keys). An incomplete upload raises
    'upload_incomplete' (the next run sends everything again); a complete one is meta __engine__.last_upload_ok_at."""
    res = safe(publish.push, dash, db, results, now_iso(), submitted, log_text(), disabled, intel, run_id=run_id,
               full=(trigger != "fresh"), trigger=trigger, what="upload results")
    run_summary, failed = res if res else (None, ["summary"])
    failed = list(failed or [])
    if failed:
        label = RUN_LABEL.get(trigger)
        alerts.add(db, "", None, "upload_incomplete", "warn",
                   f"The dashboard did not receive all the results of the last {label + ' ' if label else ''}run "
                   f"({', '.join(failed[:8])}{' ...' if len(failed) > 8 else ''}), so some pages show older data. The "
                   "next run sends them again.")
        db.commit()
    else:
        store.set_meta(db, "__engine__", last_upload_ok_at=now_iso())
    if proposals is not None:
        safe(dash.proposals, proposals, sorted(proposal_sites), what="upload link proposals")
    if intel.get("cleanups") is not None:
        safe(dash.cleanups, intel["cleanups"][:1000], sorted(proposal_sites), what="upload cleanup proposals")
    if intel.get("prunes") is not None:
        safe(dash.prunes, intel["prunes"][:3000], sorted(proposal_sites), what="upload prune proposals")
    safe(alerts.push, dash, db, what="push alerts")
    return run_summary, failed


def full_scope(args):
    """True when a run does the whole job on every enabled site (local_runs.full): no --site, --dry-run, --skip-*,
    --no-submit, --no-creds, --no-wp, --no-google or --no-bing. Only such a run proves a dead daily run's problem over
    (alerts.later_full_run_ok): since 1 Dec 2026, a one-site measuring run no longer closes that alert."""
    return not any(getattr(args, k, None) for k in ("site", "dry_run", "skip_discover", "skip_audit", "no_submit",
                                                     "no_creds", "no_wp", "no_google", "no_bing"))


def run(args, dash=None, state=None, trigger="manual"):
    with RunLock():
        db = store.connect()
        open_log("run")
        if dash is None and not args.no_dashboard:
            dash = Dashboard.from_config()
        reap_dead_runs(db, dash)
        if dash and state is None:
            state = safe(dash.state, what="pull state")
        settings = apply_state(db, state) if (dash and state) else cached_settings(db)
        own_lease = runner.CURRENT is None          # a tick took it already; a run from the command line takes its own
        if own_lease:
            lease = runner.take(dash, settings)
            if not lease.ok:
                runner.release()
                raise Skipped(lease.why)
        try:
            return _run_locked(args, db, dash, state, settings, trigger)
        finally:
            if own_lease:
                runner.release()


def _run_locked(args, db, dash, state, settings, trigger):
    """The body of run(), under its RunLock and the runner lease."""
    disabled = set(settings.get("sites_disabled") or [])
    # Disabled sites are excluded even when explicitly requested from the dashboard.
    # A local CLI override would need an explicit, separately audited policy.
    sites = [s for s in (args.site or config.SITES) if s in config.SITES and s not in disabled]
    if not sites:
        why = ("paused in Settings: " + ", ".join(sorted(set(args.site or []) & disabled))) if set(args.site or []) & disabled \
            else "no known site selected"
        log(f"No enabled sites to run ({why}); nothing was done.")
        raise Skipped(why)
    full = full_scope(args)          # before the paused-submissions setting turns a full run into a measuring one
    if settings.get("submit_paused") and not args.no_submit:
        log("Submissions are paused in the dashboard settings: measuring only.")
        args.no_submit = True
    if settings.get("manual_queue_per_site") is not None:
        config.MANUAL_QUEUE_PER_SITE = int(settings["manual_queue_per_site"])
    if settings.get("manual_queue_total") is not None:
        config.MANUAL_QUEUE_TOTAL = int(settings["manual_queue_total"])
    if settings.get("holdout_pct") is not None:
        config.HOLDOUT_PCT = max(0, min(30, int(settings["holdout_pct"])))
    if args.inspect_max is None and settings.get("inspect_max_per_site") is not None:
        args.inspect_max = int(settings["inspect_max_per_site"])
    options = {k: v for k, v in (("site", ",".join(args.site or [])), ("no_submit", args.no_submit),
                                 ("dry_run", args.dry_run), ("force_audit", args.force_audit)) if v}
    log(f"Index Engine run ({trigger}) - {len(sites)} sites{' (dry run: nothing is submitted)' if args.dry_run else ''}"
        f"{' | dashboard connected' if dash else ''}")

    with RunRecord(db, dash, trigger, options, full=full) as rec:
        if dash and state and undo_allowed(args):
            apply_links(db, dash, state, settings, args)
            apply_cleanups(db, dash, state, settings, args)
            apply_prunes(db, dash, state, settings, args)
        results, submitted, intel, proposals = pipeline(db, args, sites)
        run_summary, failed = (upload(dash, db, results, intel, submitted, disabled, proposals, wp.wp_sites(sites),
                                      run_id=rec.run_id, trigger=trigger) if dash else (None, []))
        rec.finish("ok", f"upload incomplete: {', '.join(failed)}" if failed else None, summary=run_summary)
        if run_summary:
            log(f"Dashboard updated: {dash.url}")
    if trigger == "schedule":
        after_daily_run(db, dash)
        statebackup.after_daily_run(dash)
    return results


def after_daily_run(db, dash):
    """After the scheduled daily run: the weekly maintenance, then the read-only connection check (doctor), uploaded
    so the Connections page is never older than a day."""
    try:
        maintenance(db)
    except Exception as e:
        log(f"[maintenance] failed: {error_text(e)}")
    from engine import doctor
    safe(doctor.run, online=True, publish=bool(dash), what="connection check")


# ---------------------------------------------------------------- weekly maintenance

MAINTENANCE_DAYS = 7
LOG_KEEP_DAYS = 60
TICKS_KEEP_DAYS = 30
SNAPSHOT_THIN_DAYS = 90
AUTO_BACKUPS = 2


def _iso_days_ago(days):
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).replace(microsecond=0).isoformat()


def maintenance(db, force=False):
    """Once a week, at the end of the daily run: check the database, back it up (out/backups/db/auto-YYYYMMDD.db, the
    newest 2 kept), delete logs older than 60 days and ticks rows older than 30, keep one snapshot per site and day after
    90 days, and let SQLite tune itself. A damaged database raises database_damaged and is not backed up (a copy would
    overwrite a good one). Undo backups (backups/links, backups/cleanup) and before-pr* copies are never touched.
    Returns what it did, or None when it was not due."""
    age = days_since(store.get_meta(db, "__engine__").get("last_maintenance"))
    if not force and age is not None and age < MAINTENANCE_DAYS:
        return None
    done = {"logs_deleted": _prune_logs()}
    try:
        check = [r[0] for r in db.execute("PRAGMA quick_check").fetchall()]
    except sqlite3.DatabaseError as e:
        check = [error_text(e, 200)]
    if check != ["ok"]:
        log(f"[maintenance] the database failed its integrity check: {'; '.join(map(str, check[:3]))}")
        alerts.add(db, "", None, "database_damaged", "high",
                   f"The engine's database failed its integrity check ({'; '.join(map(str, check[:2]))[:200]}). No "
                   "automatic backup was made, so the last good one in out/backups/db is kept. Stop the scheduled task "
                   "and restore that copy as out/index_engine.db, or ask for help before the next run.")
        db.commit()
        return dict(done, damaged=True)
    done["backup"] = str(_backup(db))
    cut = _iso_days_ago(TICKS_KEEP_DAYS)
    done["ticks_deleted"] = db.execute("DELETE FROM ticks WHERE at < ?", (cut,)).rowcount
    done["snapshots_thinned"] = thin_snapshots(db)
    db.commit()
    db.execute("PRAGMA optimize")
    store.set_meta(db, "__engine__", last_maintenance=now_iso())
    log(f"[maintenance] backup {Path(done['backup']).name}; deleted {done['logs_deleted']} old logs, "
        f"{done['ticks_deleted']} old tick rows; thinned {done['snapshots_thinned']} old snapshots")
    return done


def _prune_logs():
    cut, n = time.time() - LOG_KEEP_DAYS * 86400, 0
    for p in config.LOG_DIR.glob("*.txt"):
        try:
            if p.is_file() and p.stat().st_mtime < cut:
                p.unlink()
                n += 1
        except OSError:
            pass
    return n


def _backup(db):
    folder = config.OUT / "backups" / "db"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"auto-{dt.datetime.now():%Y%m%d}.db"
    with closing(sqlite3.connect(str(target))) as copy:
        db.backup(copy)
    for old in sorted(folder.glob("auto-*.db"))[:-AUTO_BACKUPS]:
        try:
            old.unlink()
        except OSError:
            pass
    return target


def thin_snapshots(db):
    """Snapshots older than 90 days: keep the last of each site and day."""
    cut = _iso_days_ago(SNAPSHOT_THIN_DAYS)
    return db.execute("""DELETE FROM snapshots WHERE rowid IN (
                           SELECT rowid FROM (SELECT rowid, ROW_NUMBER() OVER (PARTITION BY site, substr(run_at, 1, 10)
                                                                         ORDER BY run_at DESC, rowid DESC) AS n
                                              FROM snapshots WHERE run_at < ?) WHERE n > 1)""", (cut,)).rowcount


# ---------------------------------------------------------------- between daily runs

TRICKLE_MAX = 15            # Bing crawl-status lookups per tick
QUERY_TRICKLE = 6           # Bing page-query reads per idle tick (about 2 s each): ~800 a day in time the PC is idle anyway
QUERY_DAILY_MAX = 40        # ... and in the daily run, so a fresh install has data the same day
GOOGLE_RETRY_MAX = 40       # failed Google inspections tried again per idle tick
GOOGLE_RETRY_WORKERS = 4


class _ThrottleWatch:
    """A Bing client that notes whether GetUrlInfo was throttled (for the tick's line)."""

    def __init__(self, client):
        self.client, self.throttled = client, False

    def __getattr__(self, name):
        return getattr(self.client, name)

    def url_info(self, *a, **kw):
        try:
            return self.client.url_info(*a, **kw)
        except Exception as e:
            self.throttled = self.throttled or "throttle" in str(e).lower()
            raise


def bing_trickle(args, db, sites, settings):
    """Between daily runs: a few Bing crawl-status lookups and page-query reads on every tick that has nothing else to
    do. Bing throttles GetUrlInfo for the whole account (it stops after about ten calls in a burst), so asking a little,
    often, and stopping at the first throttle finds the highest rate Bing really allows without ever hammering it.
    Read-only: it stays on while everything else is paused. Returns (crawl checks, pages whose queries were read)."""
    if args.no_creds or args.no_bing or settings.get("bing_trickle") is False:
        return 0, 0
    _, keys = load_credentials()
    client = bing.working_client(keys) if keys else None
    bsites = {s: store.get_meta(db, s).get("bing_site") for s in sites}
    bsites = {s: burl for s, burl in bsites.items() if burl}           # resolved by the daily run
    if not client or not bsites:
        return 0, 0
    watched = _ThrottleWatch(client)
    n = bing.check_url_info(db, watched, bsites, max_per_site=50, max_total=TRICKLE_MAX)
    q = queries.pull_bing(db, client, bsites, max_total=QUERY_TRICKLE, max_per_site=QUERY_TRICKLE)
    # A ThrottleUser on the first lookup pauses the crawl checks until Bing's day ends: the tick line says until when.
    TICK.bing = (n, q, watched.throttled, bing.url_info_paused(db))
    return n, q


def google_retry(args, db, sites, settings):
    """Between daily runs: inspect again the URLs whose Google inspection failed on the network or Google's server at
    least 30 minutes ago (google.retry_transient: at most 40 a tick, 4 at a time, within the day's quota). Read-only, so
    it runs while changes are paused; off with the setting google_retry=false. Returns its counts, or None."""
    if args.no_creds or args.no_google or settings.get("google_retry", True) is False:
        return None
    sa, _ = load_credentials()
    if not sa:
        return None
    got = google.retry_transient(db, google.GSCClient(sa), sites, max_total=GOOGLE_RETRY_MAX, workers=GOOGLE_RETRY_WORKERS)
    TICK.google = got
    if got and got.get("attempted"):
        log(f"[google] retried {got['attempted']} inspections that had failed on the network: {got['answered']} answered, "
            f"{got['still_failing']} still failing")
    return got


def _prephase(db, dash, state, settings, args, sites):
    """The start of a quick tick: approved changes and undo requests, then the fresh check. An error here is logged,
    counted against the tick and survived, so one bad step does not stop the rest. Returns (touched sites, changes)."""
    touched = set()
    if dash and state and undo_allowed(args):
        for what, fn in (("applying links", apply_links), ("applying cleanups", apply_cleanups),
                         ("applying prunes", apply_prunes)):
            try:
                touched |= fn(db, dash, state, settings, args) or set()
            except Exception as e:
                _tick_error(what, e)
    changes = {}
    if settings.get("fresh_check", True):
        try:
            changes = fresh.changed(db, sites)
        except Exception as e:
            _tick_error("the fresh check", e)
    return touched, changes


def _idle(args, db, sites, settings):
    """A tick with nothing new: Bing crawl checks and failed Google inspections, both read-only."""
    n = q = 0
    try:
        n, q = bing_trickle(args, db, sites, settings)
    except Exception as e:
        _tick_error("the Bing trickle", e)
    got = None
    try:
        got = google_retry(args, db, sites, settings)
    except Exception as e:
        _tick_error("the Google retry", e)
    extra = [f"{n} Bing crawl checks"] * bool(n) + [f"Bing queries read for {q} pages"] * bool(q)
    if got and got.get("attempted"):
        extra.append(f"{got['answered']} of {got['attempted']} failed Google inspections answered")
    print(f"Quick tick: nothing new{'; ' + ', '.join(extra) if extra else ''}.")


def quick(args, dash, state, settings):
    """Between daily runs: apply approved links, then catch new/updated posts and get them indexed within minutes.
    Returns 'idle' or 'fresh'."""
    with RunLock():
        db = store.connect()
        TICK.reaped += reap_dead_runs(db, dash)
        if state:
            apply_state(db, state)
        disabled = set(settings.get("sites_disabled") or [])
        sites = [s for s in config.SITES if s not in disabled]
        open_log("fresh")                       # before anything can fail: its lines then land in a file
        touched, changes = _prephase(db, dash, state, settings, args, sites)
        if not changes and not touched:
            db.commit()
            _idle(args, db, sites, settings)
            _drop_idle_log()
            return "idle"
        log(f"Quick tick: {sum(len(v) for v in changes.values())} new/updated URLs on {len(changes)} sites; "
            f"links applied on {len(touched)} sites")
        submitted, notes, run_summary = {}, [], None
        with RunRecord(db, dash, "fresh", {"site": ",".join(sorted(changes))}) as rec:
            if changes:
                before = set(changes)
                urls = fresh.ingest(db, changes)    # drops a site whose pages did not answer from `changes`
                skipped = sorted(before - set(changes))
                if skipped:
                    notes.append(f"fresh check skipped: {', '.join(skipped)}")
            if changes:
                gclient, bclient, props, bsites = engines(args, db, list(changes))
                if props:
                    google.inspect_due(db, gclient, props, only_urls=urls)
                if not (settings.get("submit_paused") or args.no_submit or args.dry_run or update.writes_held()
                        or write_gate()):
                    submitted = submit.run(db, list(changes), bing_client=bclient, bing_sites=bsites)
                    signal_fresh(db, changes, gclient, props, bclient, bsites)
            results, intel = brain.analyze(db, config.SITES)
            report.write(db, results)
            if dash:
                run_summary, failed = upload(dash, db, results, intel, submitted, disabled, run_id=rec.run_id,
                                             trigger="fresh")
                if failed:
                    notes.append(f"upload incomplete: {', '.join(failed)}")
            rec.finish("ok", "; ".join(notes) or None, summary=run_summary)
        # Only advance after processing succeeds; a crash must not silently lose WordPress updates. A site the fresh
        # check skipped is no longer in `changes`, so its watermark stays and the next tick tries it again.
        if changes:
            fresh.acknowledge(db, changes)
        return "fresh"


def signal_fresh(db, changes, gclient, props, bclient, bsites):
    """Tell Google and Bing that a sitemap or feed changed, but only the ones that already list the new post, so no
    submission is spent on a cached copy. Best effort: a failure here never costs the fresh tick (the daily run
    resubmits whatever changed)."""
    try:
        ready = sitemaps.fresh_ready(db, changes)
        if not ready:
            return
        if props:
            google.sync_sitemaps(db, gclient, props, only=ready)
        if bsites:
            bing.sync_feeds(db, bclient, bsites, only=ready)
        sitemaps.ping_hubs(db, list(ready), only=ready)
    except Exception as e:
        log(f"[sitemaps] fresh signals failed: {type(e).__name__}: {str(e)[:150]}")


FAILED_PER_DAY = 3              # failed daily runs (the engine's own errors) tried again per day
KILLED_PER_DAY = 4              # ... and runs stopped from outside (killed, window closed), counted apart
RETRY_AFTER = dt.timedelta(minutes=30)


def daily_due(db, hhmm, now=None):
    """Is today's scheduled run due? Once the set time has passed, yes until one run has finished ok. A run that failed
    or was stopped from outside is tried again 30 minutes after it started: up to 3 failed and 4 killed tries a day.
    A 'running' row counts as alive only while a live process holds the run lock (tick reaps the others first)."""
    now = now or dt.datetime.now()
    due = now.replace(hour=int(hhmm[:2]), minute=int(hhmm[3:5]), second=0, microsecond=0)
    if now < due:
        return False
    since, now_utc = due.astimezone(dt.timezone.utc), now.astimezone(dt.timezone.utc)
    failed, killed = [], []
    for r in db.execute("SELECT started_at, status FROM local_runs WHERE trigger='schedule' ORDER BY started_at"):
        t = parse_ts(r["started_at"])
        if not t or t < since:
            continue
        if r["status"] == "ok":
            return False
        if r["status"] == "running" and lock_holder():
            return False
        (failed if r["status"] == "failed" else killed).append(t)
    if not failed and not killed:
        return True
    if len(failed) >= FAILED_PER_DAY or len(killed) >= KILLED_PER_DAY:
        return False
    return now_utc - max(failed + killed) >= RETRY_AFTER


def self_update(args, db, dash, settings):
    """Watch a recent update (roll back if it keeps failing), then adopt new tested code from origin/main at most hourly.
    Off when the dashboard setting auto_update is false; the rollback watch always runs."""
    updater = update.Updater()
    result = None
    try:
        updater.watch(db)
        if settings.get("auto_update", True) is not False and not args.no_update:
            with RunLock():
                result = updater.check(db)
    except Locked:
        return None
    except Exception as e:
        log(f"[update] {type(e).__name__}: {str(e)[:200]}")
    db.commit()
    if dash and result in ("updated", "rejected", "blocked"):
        safe(alerts.push, dash, db, what="push alerts")
    return result


def claim_command(dash, command_id):
    """Fail closed: a queued command must be atomically claimed before any run."""
    response = safe(dash.command, command_id, "running", what="claim command") if dash else None
    return isinstance(response, dict) and response.get("ok") is True


def tick(args):
    """Scheduler entry point (every 10 minutes): close dead runs, then a queued dashboard run, else the daily run when
    due, else a quick tick. Every path, the failing and the locked ones included, ends with a ticks row, a line in
    ticks-YYYYMMDD.txt and a heartbeat."""
    global TICK
    note = TICK = TickNote()
    db = dash = None
    try:
        dash = None if args.no_dashboard else Dashboard.from_config()     # first: even a tick without its database reports
        holder = lock_holder()
        if holder:
            note.outcome = "locked"
            print("A run is in progress; nothing to do.")
            db = store.connect()
            note.busy = busy_from_lock(db, holder)
            return
        db = store.connect()
        # Every step before self_update() is survived (and recorded): a bug in one of them must never keep the tick
        # from the rollback watch and from adopting a fix from main. finish_tick() watches again after the ticks row.
        try:
            with RunLock():                         # holding it proves every 'running' row of another process is dead
                note.reaped += reap_dead_runs(db, dash)
        except Locked:
            pass
        except Exception as e:
            _tick_error("closing dead runs", e)
        state = safe(dash.state, what="pull state") if dash else None
        # When the dashboard cannot be reached, keep honouring the last settings (paused / disabled sites) it gave us.
        settings = (state.get("settings") or {}) if state is not None else cached_settings(db)
        hidden = power.hidden_wanted(settings)      # on unless turned off: a console window can be closed or frozen
        for what, step in (("registering sites", lambda: register_sites(settings)),
                           ("the wake task", lambda: power.sync_wake_task(
                               db, settings.get("daily_run_time") or config.DAILY_RUN_TIME)),
                           # What these two do goes under the tick's line in ticks-YYYYMMDD.txt (note.lines): the
                           # switching tick runs under python.exe, before any log file is open.
                           ("power.note_tick", lambda: power.note_tick(db, hidden, note=note.lines)),
                           ("power.sync_task_action", lambda: power.sync_task_action(
                               db, hidden, asked_at=settings.get("run_hidden_at"), note=note.lines))):
            try:
                step()
            except Exception as e:
                _tick_error(what, e)
        if self_update(args, db, dash, settings) == "updated":
            note.outcome = "updated"
            print("Engine updated; the next tick runs the new version.")
            return
        # One runner at a time across the PC and a hosted runner (engine/runner.py): without the lease this tick does
        # nothing but its heartbeat.
        lease = runner.take(dash, settings)
        if not lease.ok:
            note.outcome = "standby"
            print(f"Standing by: {lease.why}")
            return
        if lease.previous and lease.previous.get("runner_id") != lease.id and runner.runner_kind() == "pc":
            # The lease came back from another runner (a hosted job): adopt its last state or go quiet.
            db.close()
            db = None
            what = safe(statebackup.pc_handback, dash, lease, what="state handback")
            db = store.connect()
            if what:
                note.lines.append(f"state handback: {what}")
        cmd = next((c for c in (state or {}).get("commands", []) if c.get("kind") in ("run", "doctor")), None)
        if cmd:
            note.outcome = "doctor" if cmd.get("kind") == "doctor" else "dashboard"
            run_command(args, dash, state, cmd)
            return
        if daily_due(db, settings.get("daily_run_time") or config.DAILY_RUN_TIME):
            note.outcome = "run"
            run(build_parser().parse_args(["run"]), dash, state, trigger="schedule")
            return
        note.outcome = quick(args, dash, state, settings)
    except BaseException as e:
        note.failed(e)
        raise
    finally:
        if db is not None and runner.CURRENT is not None and runner.CURRENT.ok and not runner.writes_blocked():
            # This engine's claims for the sibling engines (portfolio-coord/1), every 6 hours at most; never fails the tick.
            from engine import portfolio_coord
            safe(portfolio_coord.publish, db, dash, config.SITES, what="publish coordination claims")
        runner.release()
        finish_tick(db, dash, note)


def run_command(args, dash, state, cmd):
    o = cmd.get("options") or {}
    argv = ["run"] + (["--site", o["site"]] if o.get("site") else []) + (["--no-submit"] if o.get("no_submit") else []) \
        + (["--force-audit"] if o.get("force_audit") else []) + (["--dry-run"] if o.get("dry_run") else [])
    # A command is owned only if the Worker atomically accepted its claim.
    # Never execute after an HTTP failure, cancelled command or competing worker claim.
    if not claim_command(dash, cmd["id"]):
        log("[queue] command not claimed; skipping execution to prevent duplicate writes")
        return
    try:
        if cmd.get("kind") == "doctor":
            from engine import doctor
            result = doctor.run(online=True, publish=True)
            if not isinstance(result, dict) or not result.get("uploaded"):
                raise RuntimeError("connection diagnostic report was not confirmed uploaded")
        else:
            run(build_parser().parse_args(argv), dash, state, trigger="dashboard")
        safe(dash.command, cmd["id"], "done", "ok", what="close command")
    except Skipped as e:
        safe(dash.command, cmd["id"], "done", f"skipped: {e}", what="close command")
    except Exception as e:
        safe(dash.command, cmd["id"], "failed", f"{type(e).__name__}: {str(e)[:400]}", what="close command")
        raise


STATUS_HEAD = ("URLs", "indexed", "crawled", "discov.", "unknown", "stale/other", "no data", "conflict", "kept out")


def status_columns(d):
    """A snapshot's columns for print_status; every URL is in exactly one, so they add up to its URLs (the first)."""
    b = d["buckets"]
    return [d["total"], b.get("INDEXED", 0), b.get("CRAWLED_NOT_INDEXED", 0), b.get("DISCOVERED_NOT_INDEXED", 0),
            b.get("UNKNOWN_TO_GOOGLE", 0), b.get("GOOGLE_STALE", 0) + b.get("GOOGLE_PICKED_OTHER", 0),
            b.get("NOT_INSPECTED", 0) + b.get("NOT_CHECKED", 0), d.get("conflicts", 0), d.get("excluded", 0)]


def print_status(db, sites):
    widths = [6] + [max(8, len(h)) for h in STATUS_HEAD[1:]]
    log(f"{'site':34s} " + " ".join(f"{h:>{w}s}" for h, w in zip(STATUS_HEAD, widths)))
    for site in sites:
        row = db.execute("SELECT data FROM snapshots WHERE site=? ORDER BY run_at DESC LIMIT 1", (site,)).fetchone()
        if not row:
            continue
        cols = status_columns(json.loads(row["data"]))
        log(f"{site:34s} " + " ".join(f"{v:{w}d}" for v, w in zip(cols, widths)))


def onboard_cmd(args):
    """Give the sites (or --site) Google and Bing access now; --dry-run only checks what would happen."""
    from engine import onboard
    open_log("onboard")
    db = store.connect()
    register_sites(cached_settings(db))
    sites = args.site or config.SITES
    sa, keys = load_credentials()
    gclient = google.GSCClient(sa) if sa else None
    bclient = bing.working_client(keys) if keys else None
    with RunLock():
        props = google.resolve_properties(db, gclient, sites) if gclient else {}
        bsites = bing.resolve_sites(db, bclient, sites) if bclient else {}
        got_g, got_b = onboard.run(db, sites, sa=sa, bclient=bclient, props=props, bsites=bsites, dry_run=args.dry_run,
                                   force=args.force)
        if got_g and not args.dry_run:
            google.resolve_properties(db, gclient, list(got_g))
        if got_b and not args.dry_run:
            bing.resolve_sites(db, bclient, list(got_b))
    db.commit()
    no_g = [s for s in sites if s not in props and s not in got_g]
    no_b = [s for s in sites if s not in bsites and s not in got_b]
    log(f"Onboarding: {len(props)} of {len(sites)} sites already had Google access and {len(bsites)} Bing; "
        f"{'would set up' if args.dry_run else 'set up'} {len(got_g)} Google and {len(got_b)} Bing; "
        f"still without Google: {len(no_g)}, without Bing: {len(no_b)}")


def lease_cmd(args):
    """The runner lease from the command line: a hosted job probes it before restoring state (75: another runner holds
    it, so the job ends there) and releases it when it fails part-way. The tick that follows renews the same lease."""
    dash = Dashboard.from_config()
    if dash is None:
        print("No dashboard configured.")
        return 2
    if args.release:
        status, body = dash.lease("release", {"runner_id": runner.runner_id(),
                                              "fence": int(os.environ.get("INDEX_ENGINE_RUNNER_FENCE") or 0)})
        print(json.dumps({"status": status, "ok": bool((body or {}).get("ok"))}))
        return 0
    status, body = runner.lease_request(dash, int(args.ttl or runner.TTL_S))
    held = status == 200 and (body or {}).get("ok")
    lease = (body or {}).get("lease") or {}
    env_file = os.environ.get("GITHUB_ENV")
    if env_file and held:   # preserve the original fence on failure; never relabel restored state
        with open(env_file, "a", encoding="utf-8") as f:
            f.write(f"INDEX_ENGINE_RUNNER_FENCE={int(lease.get('fence') or 0)}\n")
    print(json.dumps({"status": status, "held": bool(held), "fence": lease.get("fence"),
                      "previous": (body or {}).get("previous") if held else None,
                      "why": None if held else (body or {}).get("why")}))
    return 0 if held else 75 if status == 409 else 2


def build_parser():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["run", "tick", "publish", "status", "seed", "selftest", "doctor", "update", "onboard",
                                        "interventions", "canary", "runtime", "recovery", "transitions", "rules-audit",
                                        "backup", "restore", "coord-export", "lease", "noindex-restore"])
    ap.add_argument("--site", action="append", help="limit to a site (repeatable)")
    ap.add_argument("--dry-run", action="store_true", help="decide everything, submit and change nothing")
    ap.add_argument("--no-submit", action="store_true", help="skip the submission stage")
    ap.add_argument("--no-google", action="store_true")
    ap.add_argument("--no-bing", action="store_true")
    ap.add_argument("--no-creds", action="store_true", help="ignore the credential files entirely")
    ap.add_argument("--no-wp", action="store_true", help="do not query the WordPress REST API")
    ap.add_argument("--no-links", action="store_true", help="no link proposals and no link changes")
    ap.add_argument("--no-dashboard", action="store_true", help="do not sync with the online dashboard")
    ap.add_argument("--no-onboard", action="store_true", help="do not give new sites Google/Bing access automatically")
    ap.add_argument("--force", action="store_true", help="onboard: try now even if a site was tried in the last hours")
    ap.add_argument("--no-update", action="store_true", help="tick: do not update the engine code from origin/main")
    ap.add_argument("--both", action="store_true", help="use the Bing API even where IndexNow works")
    ap.add_argument("--include-taxonomy", action="store_true", help="also inspect/submit category, tag and author archives")
    ap.add_argument("--skip-discover", action="store_true")
    ap.add_argument("--skip-audit", action="store_true")
    ap.add_argument("--force-audit", action="store_true", help="re-fetch every page even if checked recently")
    ap.add_argument("--audit-max", type=int, help="max pages to fetch per site this run")
    ap.add_argument("--inspect-max", type=int, help="max URL inspections per property this run (0 = none)")
    ap.add_argument("--submit-max", type=int, help="max URLs to submit per site per channel this run")
    ap.add_argument("--bing-check", type=int, default=200, help="GetUrlInfo checks per site this run")
    ap.add_argument("--db", help="canary: the database COPY to check (never the live one); noindex-restore: read the "
                                 "list from this database (a copy is fine)")
    ap.add_argument("--apply", action="store_true", help="noindex-restore: undo the engine's own noindex for the rows of "
                                                         "--list (owner-approved only; without it: dry run, list only)")
    ap.add_argument("--list", dest="restore_list", help="noindex-restore --apply: the reviewed noindex_restore_list.json")
    ap.add_argument("--url", action="append", help="noindex-restore --apply: only these URLs of the list (repeatable)")
    ap.add_argument("--max-gets", type=int, default=40, help="noindex-restore: live GETs for the dry-run list (default 40)")
    ap.add_argument("--top", type=int, default=20, help="recovery: rows to print per site")
    ap.add_argument("--cohort", type=int, default=0, help="recovery: pick this many treated URLs and matched controls")
    ap.add_argument("--save", action="store_true", help="recovery: record the cohort (local database only)")
    ap.add_argument("--since", help="transitions: baseline date (ISO; default 28 days ago)")
    ap.add_argument("--new-key", action="store_true", help="backup: create the backup key file if it does not exist")
    ap.add_argument("--upload", action="store_true", help="backup: send the encrypted snapshot to the dashboard")
    ap.add_argument("--to-file", help="backup: write the encrypted snapshot to this file")
    ap.add_argument("--from-file", help="restore: an encrypted snapshot file (default: the dashboard's newest)")
    ap.add_argument("--handoff", help="restore: the JSON `lease` printed; install the newest state this runner can trust "
                                      "(cache file from --from-file, else the dashboard) and go quiet when uncertain")
    ap.add_argument("--ttl", type=int, help="lease: seconds to hold it (60-1800; default 900)")
    ap.add_argument("--upload-if-older", type=float, metavar="HOURS",
                    help="backup: upload only when the dashboard's newest snapshot is older than this")
    ap.add_argument("--if-newer", action="store_true",
                    help="restore: replace the database only when the snapshot is newer than its last tick")
    ap.add_argument("--release", action="store_true", help="lease: give the runner lease back (end of a hosted job)")
    ap.add_argument("--out", help="coord-export: folder for data/coord/<domain>.json (default out/coord)")
    ap.add_argument("--from", dest="seed_from", default=str(config.PORTFOLIO / "portfolio-audit-2026-09-17" / "data"),
                    help="seed: folder with an export_gsc_bing.py export")
    return ap


def noindex_restore_cmd(args):
    """Without --apply (the default): read-only. Every live engine noindex judged by today's noindex guard, at most
    --max-gets polite live GETs, written to out/noindex_restore_list.{md,csv,json} (or --out). With --apply --list FILE:
    undo exactly the engine's own rule for that file's 'restore' rows (--site/--url narrow it), with a backup of the
    site's rules and a live re-check. Applying needs the owner's explicit approval of that list."""
    from engine import noindex_restore
    if not args.apply:
        db = store.connect(Path(args.db)) if args.db else store.connect()
        rows = noindex_restore.build(db, args.site)
        gets = noindex_restore.live(rows, max(0, min(40, args.max_gets)))     # read-only GETs, at most 40
        paths = noindex_restore.write(rows, args.out or config.OUT, gets)
        for site, s_ in sorted(noindex_restore.summary(rows).items()):
            print(f"{site}: restore {s_['restore']}, unconfirmed {s_['unconfirmed']}, keep {s_['keep']}; "
                  f"trust pages: {len(s_['trust'])}")
        print(f"Dry run, nothing changed. List: {paths['md']}")
        return 0
    if not args.restore_list:
        print("noindex-restore --apply needs --list <the reviewed noindex_restore_list.json>", file=sys.stderr)
        return 2
    blocked = write_gate()
    if blocked:
        print(f"noindex-restore: writes are blocked here: {blocked}", file=sys.stderr)
        return 2
    rows = json.loads(Path(args.restore_list).read_text(encoding="utf-8"))["rows"]
    rows = [r for r in rows if (not args.site or r["site"] in args.site) and (not args.url or r["url"] in args.url)]
    db = store.connect()
    dash = None if args.no_dashboard else Dashboard.from_config()

    def report_(pid, status, result, applied_at):
        if dash is not None:
            safe(dash.prune_result, pid, status, result, applied_at, what="report prune restore")

    with RunLock():
        clients = wp_clients(sorted({r["site"] for r in rows if r.get("verdict") == "restore"}), db)
        out = noindex_restore.restore(db, rows, clients, report_)
    for url, status, msg in out:
        print(f"{status:<13} {url}  {msg}")
    return 0 if all(st in ("restored", "skipped") for _, st, _ in out) else 1


def forbidden_spend():
    """What DataForSEO credentials are present (file paths and env names; never values). DataForSEO is forbidden in this
    engine by the owner's hard rule: a budget cap on a forbidden thing is not compliance, so the engine refuses to run
    at all while any credential for it is on the machine."""
    found = [str(p) for p in config.FORBIDDEN_CREDENTIAL_FILES if Path(p).exists()]
    found += [f"${name}" for name in config.FORBIDDEN_CREDENTIAL_ENV if os.environ.get(name)]
    return found


def main():
    install_crash_capture()
    utf8_stdout()
    args = build_parser().parse_args()
    if args.command in ("tick", "run", "publish"):
        found = forbidden_spend()
        if found:
            msg = ("REFUSING TO RUN: DataForSEO credentials are present (" + ", ".join(found) + "). DataForSEO is "
                   "forbidden in the Index Engine. Delete them (or move them out of the portfolio folder) and run again.")
            log(msg)
            print(msg, file=sys.stderr)
            sys.exit(3)
        console_guards()
    try:
        if args.command == "run":
            run(args)
        elif args.command == "tick":
            tick(args)
        elif args.command == "publish":
            for flag in ("skip_discover", "skip_audit", "no_submit", "no_creds", "no_links"):
                setattr(args, flag, True)
            args.inspect_max, args.bing_check = 0, 0
            run(args, trigger="publish")
        elif args.command == "doctor":
            from engine import doctor
            doctor.run(online=not args.no_creds, publish=not args.no_dashboard and not args.no_creds)
        elif args.command == "update":
            db = store.connect()
            with RunLock():
                print(f"Self-update: {update.Updater().check(db, force=True)}")
            db.commit()
        elif args.command == "onboard":
            onboard_cmd(args)
        elif args.command == "rules-audit":           # read-only: the prune helper's live rules vs this PC's prune_ops
            from engine import incident
            db = store.connect()
            sites_ = args.site or config.SITES
            clients = wp_clients(sites_)
            for s_ in sites_:
                if s_ not in clients:
                    print(f"{s_}: no WordPress login on this PC; not checked")
                    continue
                rec = incident.audit_rules(db, s_, clients[s_], force=True)
                print(f"{s_}: helper {rec['helper']}; live {rec['noindex']} noindex + {rec['redirects']} redirect rules; "
                      f"{incident.engine_rules_count(db, s_)} applied by this PC; "
                      f"{len(rec['unexplained'])} UNEXPLAINED" + (f": {', '.join(rec['unexplained'][:10])}" if rec["unexplained"] else ""))
                inc = incident.open_incident(db, s_)
                if inc:
                    print(f"   OPEN noindex incident: {inc['n']} pages since {inc['first'][:10]}, {inc['equity_pages']} with equity")
        elif args.command == "interventions":         # read the records, sync the ledger, print what was measured
            from engine import interventions, ledger
            db = store.connect()
            with RunLock():                           # the ledger is written: not while a run or tick holds it
                interventions.load(db)
                ledger.sync(db)
            interventions.print_report(db)
        elif args.command == "runtime":               # read-only: version, ticks, runs, stages, queues, data age
            from engine import runtime
            sys.exit(runtime.run(args.db))
        elif args.command == "recovery":              # the recovery queue (local table) and, with --cohort, a cohort
            from engine import recovery_queue
            db = store.connect()
            for s_ in args.site or config.SITES:
                rows = recovery_queue.build(db, s_)
                print(f"{s_}: {len(rows)} valuable URLs Google does not index")
                for x in rows[:args.top]:
                    print(f"  {x['rank']:>3}. {x['score']:>8} {x['confidence']:<6} {x['url']}\n"
                          f"       {x['reason']} -> {x['action']} [{x['owner']}; next check {x['next_check'][:10]}]")
                if args.cohort:
                    c = recovery_queue.cohort(db, s_, n=args.cohort, save=args.save)
                    print(f"  cohort ({'saved' if args.save else 'not saved; --save records it'}): "
                          f"{len(c['treated'])} treated, {len(c['control'])} matched controls, {c['unmatched']} unmatched")
                    for t_, c_ in zip(c["treated"], c["control"]):
                        print(f"    treat {t_}\n    hold  {c_}")
        elif args.command == "transitions":           # the primary outcome, measured from Google's verdicts only
            from engine import transitions
            db = store.connect()
            since = args.since or (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=28)).isoformat(timespec="seconds")
            for s_ in args.site or config.SITES:
                print(json.dumps(transitions.report(db, s_, since), indent=2))
        elif args.command == "canary":                # read-only check of this code against a database copy
            from engine import canary
            if not args.db or Path(args.db).resolve() == Path(config.DB_PATH).resolve():
                sys.exit("canary needs --db pointing at a copy of the database, never the live one")
            sys.exit(canary.main(args.db))
        elif args.command == "backup":              # encrypted snapshot of the database (engine/statebackup.py)
            sys.exit(statebackup.cli_backup(args, Dashboard.from_config() if (args.upload or args.upload_if_older) else None))
        elif args.command == "restore":
            sys.exit(statebackup.cli_restore(args, None if (args.from_file and not args.handoff) else Dashboard.from_config()))
        elif args.command == "lease":               # take (exit 0) or report the holder (exit 75); --release gives it back
            sys.exit(lease_cmd(args))
        elif args.command == "noindex-restore":     # dry run: the restore list; --apply: owner-approved undo
            sys.exit(noindex_restore_cmd(args))
        elif args.command == "coord-export":        # this engine's portfolio-coord/1 claims, one file per site
            from engine import portfolio_coord
            out = portfolio_coord.export(store.connect(), args.site or config.SITES, args.out or (config.OUT / "coord"))
            print(json.dumps(out, indent=2))
        elif args.command == "status":
            print_status(store.connect(), args.site or config.SITES)
        elif args.command == "seed":
            from engine import seed
            seed.run(store.connect(), args.seed_from)
        else:
            from engine import selftest
            sys.exit(selftest.main())
    except Skipped as e:
        print(f"Nothing to do: {e}")
    except Locked as e:
        print(e)
        sys.exit(0 if args.command == "tick" else 3)


if __name__ == "__main__":
    main()
