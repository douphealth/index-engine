# -*- coding: utf-8 -*-
"""The PC's part in running unattended (Windows only; a no-op elsewhere).

keep_awake       While a run holds the run lock, Windows is told the system is needed, so a PC woken by the
                 "Index Engine (wake)" task is not put back to sleep after Windows' ~2-minute unattended timeout.
sync_wake_task   The wake task fires one minute after the dashboard's daily run time. When the owner changes that time,
                 the task is moved with it; nothing is done when the task does not exist (the owner never set it up).
sync_task_action With the dashboard setting run_hidden on, the "Index Engine" task starts pythonw.exe instead of
                 python.exe, so there is no console window a click can freeze or close. pythonw is tried first (a canary
                 must write a file within 20 s); turning the setting off switches the task back. The wake task stays on
                 python.exe as the fallback. Since 30 Nov 2026 run_hidden is on unless the owner turned it off
                 (hidden_wanted): nine daily runs in November died within about two minutes, with no traceback, in
                 the visible console window while the PC was on.
note_tick        Records each tick and which Python ran it. When a tick runs under python.exe (the wake task) while the
                 main task is meant to use pythonw and no pythonw tick has run for 3 hours, nor within 15 minutes of that
                 tick (after a night asleep both tasks start together), the main task is switched back to python.exe and
                 an urgent alert says so.
Nothing here needs administrator rights: the tasks belong to the signed-in owner.
"""
import datetime as dt
import os
import subprocess
import sys
import time
from pathlib import Path

from . import alerts, config, store
from .util import days_since, log, now_iso, parse_ts

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
MAIN_TASK = "Index Engine"
WAKE_TASK = "Index Engine (wake)"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
CANARY_S = 20                       # pythonw must write its marker within this long before the task is switched
REVERT_AFTER_H = 3                  # no pythonw tick for this long while the task should use it: switch back
RETRY_AFTER_H = 1                   # a failed switch to pythonw (canary or Set-ScheduledTask) is tried again this often
WAIT_FOR_HIDDEN_S = 15 * 60         # before switching back, wait this long for a pythonw tick (the main task repeats 10 min)
WAIT_POLL_S = 15
_clock, _sleep = time.monotonic, time.sleep         # tests replace these


def keep_awake(on):
    """True when Windows accepted the request."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        flags = ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if on else 0)
        return bool(ctypes.windll.kernel32.SetThreadExecutionState(flags))
    except Exception:
        return False


def wake_time(daily):
    """"10:30" -> "10:31"; "23:59" -> "00:00"."""
    h, m = (int(x) for x in daily.split(":"))
    t = (h * 60 + m + 1) % (24 * 60)
    return f"{t // 60:02d}:{t % 60:02d}"


def _is_engine_db(db):
    """True only for the engine's own database file (not the self-test's temporary one, not an in-memory one)."""
    try:
        path = db.execute("PRAGMA database_list").fetchone()[2]
        return bool(path) and Path(path).resolve() == (config.APP_DIR / "out" / "index_engine.db").resolve()
    except Exception:
        return False


def _powershell(runner, script, timeout=60):
    return runner(["powershell", "-NoProfile", "-NonInteractive", "-Command", script], capture_output=True, text=True,
                  timeout=timeout, creationflags=NO_WINDOW)


def sync_wake_task(db, daily, runner=subprocess.run, platform=None, live=None):
    """Moves the wake task to one minute after `daily` when that changed. Returns the new time, or None.
    Only the engine's own database counts (live): the self-test runs a tick on this PC against a temporary one."""
    if live is None:
        live = _is_engine_db(db)
    if (platform or sys.platform) != "win32" or not live:
        return None
    try:
        want = wake_time(daily)
    except (ValueError, AttributeError):
        return None
    if store.get_meta(db, "__engine__").get("wake_task_time") == want:
        return None
    ps = (f"$t = Get-ScheduledTask -TaskName '{WAKE_TASK}' -ErrorAction SilentlyContinue; "
          f"if ($t) {{ Set-ScheduledTask -TaskName '{WAKE_TASK}' -Trigger (New-ScheduledTaskTrigger -Daily -At '{want}') "
          f"| Out-Null; 'moved' }} else {{ 'absent' }}")
    try:
        r = _powershell(runner, ps)
    except Exception as e:
        log(f"[power] could not check the wake task: {type(e).__name__}")
        return None
    out = (r.stdout or "").strip()
    if r.returncode != 0 or out not in ("moved", "absent"):
        log(f"[power] could not move the wake task to {want}: {(r.stderr or out)[:160]}")
        return None
    store.set_meta(db, "__engine__", wake_task_time=want)
    if out == "moved":
        log(f"[power] wake task '{WAKE_TASK}' set to {want}, one minute after the daily run time")
        return want
    return None


# ---------------------------------------------------------------- the main task's python.exe / pythonw.exe

def hidden_wanted(settings):
    """The dashboard setting run_hidden: on unless the owner turned it off. A key the owner never set (absent, or
    null) counts as on; only an explicit false keeps the console window."""
    return (settings or {}).get("run_hidden") is not False


def launcher(exe=None):
    """'pythonw' when this process is pythonw.exe (no console), else 'python'."""
    return "pythonw" if Path(exe or sys.executable).name.lower() == "pythonw.exe" else "python"


def interpreters(exe=None):
    """(python.exe, pythonw.exe or None) next to the running interpreter."""
    here = Path(exe or sys.executable)
    python, pythonw = here.with_name("python.exe"), here.with_name("pythonw.exe")
    return python, (pythonw if pythonw.exists() else None)


def canary(pythonw, runner=subprocess.run, wait_s=None):
    """True when pythonw.exe starts and writes a marker file within wait_s (CANARY_S) seconds."""
    wait_s = CANARY_S if wait_s is None else wait_s
    marker = config.OUT / f"pythonw-canary-{os.getpid()}.txt"
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.unlink(missing_ok=True)
        runner([str(pythonw), "-c", f"open({str(marker)!r}, 'w', encoding='utf-8').write('ok')"], capture_output=True,
               text=True, timeout=wait_s, creationflags=NO_WINDOW)
        deadline = time.monotonic() + wait_s
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(0.2)
        return marker.exists() and marker.read_text(encoding="utf-8").strip() == "ok"
    except Exception as e:
        log(f"[power] pythonw.exe did not start: {type(e).__name__}: {str(e)[:120]}")
        return False
    finally:
        try:
            marker.unlink(missing_ok=True)
        except OSError:
            pass


def _say(note, message):
    """Log a line about the task, and add it to `note` (the tick's TickNote.lines) when given. The switching tick runs
    under python.exe before any log file of its own is open: without this, what it did reached only the console window
    (review of 30 Nov 2026), and the ticks-YYYYMMDD.txt line is where it is kept."""
    log(message)
    if note is not None:
        note.append(message)


def _set_task_action(runner, exe, task=MAIN_TASK):
    """(done, why not): point the task's first action at `exe`, keeping its arguments and working directory."""
    q = str(exe).replace("'", "''")
    ps = (f"$t = Get-ScheduledTask -TaskName '{task}' -ErrorAction SilentlyContinue; "
          "if (-not $t) { 'absent' } else { $a = $t.Actions[0]; "
          f"$p = @{{Execute='{q}'}}; if ($a.Arguments) {{ $p.Argument = $a.Arguments }}; "
          "if ($a.WorkingDirectory) { $p.WorkingDirectory = $a.WorkingDirectory }; "
          f"Set-ScheduledTask -TaskName '{task}' -Action (New-ScheduledTaskAction @p) | Out-Null; 'set' }}")
    try:
        r = _powershell(runner, ps)
    except Exception as e:
        return False, type(e).__name__
    out = (r.stdout or "").strip()
    if r.returncode != 0 or out != "set":
        why = " ".join(((r.stderr or "").strip() or out or f"exit code {r.returncode}").split())
        return False, ("the task does not exist" if out == "absent" else why)[:160]
    return True, None


def set_task_action(runner, exe, task=MAIN_TASK):
    """Point the task's first action at `exe`, keeping its arguments and working directory. True when done."""
    done, why = _set_task_action(runner, exe, task)
    if not done:
        log(f"[power] could not point the task '{task}' at {Path(exe).name}: {why}")
    return done


def sync_task_action(db, enabled, runner=subprocess.run, platform=None, live=None, exe=None, asked_at=None, note=None):
    """Keep the main task's action in step with the run_hidden setting. Returns the action set now, or None.
    Idempotent through meta __engine__.task_action; only an action this function set is ever switched back.
    asked_at: when the owner last saved run_hidden (the dashboard's run_hidden_at). After note_tick switched the task
    back, a save newer than that switch retries the hidden mode, also when the owner turned it off and on between two
    ticks (each tick then saw only 'on'). note: a list that receives what this did (the tick's TickNote.lines).
    Since 1 Dec 2026 a refused Set-ScheduledTask after a good start test is kept apart from a failed start test (meta
    task_action_set_failed {at, why}): the doctor's PC row had blamed pythonw.exe for a permissions problem."""
    if live is None:
        live = _is_engine_db(db)
    if (platform or sys.platform) != "win32" or not live:
        return None
    meta = store.get_meta(db, "__engine__")
    current = meta.get("task_action")
    python, pythonw = interpreters(exe)
    retry = dict(task_reverted_at=None, task_action_failed_at=None, task_action_set_failed=None)
    if not enabled:
        if any(meta.get(k) for k in retry):
            store.set_meta(db, "__engine__", **retry)                         # off and on: retry now
        if current != "pythonw.exe":
            return None
        if not set_task_action(runner, python):
            return None
        store.set_meta(db, "__engine__", task_action="python.exe", task_action_at=now_iso())
        _say(note, f"[power] the task '{MAIN_TASK}' runs python.exe again (run_hidden is off)")
        return "python.exe"
    reverted = parse_ts(meta.get("task_reverted_at"))
    asked = parse_ts(asked_at)
    if reverted and asked and asked > reverted:
        _say(note, f"[power] 'Run without a console window' was saved again at {str(asked_at)[:16].replace('T', ' ')} UTC, "
                   f"after the task was switched back: the hidden mode is tried again")
        store.set_meta(db, "__engine__", **retry)
        meta = store.get_meta(db, "__engine__")
    if current == "pythonw.exe" or meta.get("task_reverted_at"):
        return None                                  # done, or switched back by note_tick until the owner retries
    if not pythonw:
        if meta.get("task_action_missing") != str(python.parent):
            _say(note, f"[power] run_hidden is on, but there is no pythonw.exe in {python.parent}; the task keeps python.exe")
            store.set_meta(db, "__engine__", task_action_missing=str(python.parent))
        return None
    tried = days_since(meta.get("task_action_failed_at") or (meta.get("task_action_set_failed") or {}).get("at"))
    if tried is not None and tried * 24 < RETRY_AFTER_H:
        return None                                  # the last try failed: once an hour, not on every tick
    if not canary(pythonw, runner):
        _say(note, "[power] pythonw.exe failed its start test; the task keeps python.exe and it is tried again in an hour")
        store.set_meta(db, "__engine__", task_action_failed_at=now_iso(), task_action_set_failed=None)
        return None
    done, why = _set_task_action(runner, pythonw)
    if not done:
        _say(note, f"[power] pythonw.exe passed its start test, but the task '{MAIN_TASK}' could not be pointed at it: "
                   f"{why}. It keeps python.exe; tried again in an hour")
        store.set_meta(db, "__engine__", task_action_set_failed={"at": now_iso(), "why": why}, task_action_failed_at=None)
        return None
    store.set_meta(db, "__engine__", task_action="pythonw.exe", task_action_at=now_iso(), task_action_missing=None,
                   task_action_failed_at=None, task_action_set_failed=None)
    _say(note, f"[power] the task '{MAIN_TASK}' now runs pythonw.exe: no console window (the wake task keeps python.exe)")
    return "pythonw.exe"


def _hidden_tick_after(db, t0, wait_s):
    """True once a pythonw tick has been recorded since shortly before t0 (the two ticks start together and either may
    write first), waiting up to wait_s with the PC kept awake meanwhile."""
    t0 = (t0 or parse_ts(now_iso())) - dt.timedelta(minutes=2)
    deadline = _clock() + max(0, wait_s)
    awake = wait_s > 0 and keep_awake(True)
    try:
        while True:
            seen = parse_ts(store.get_meta(db, "__engine__").get("last_pythonw_tick_at"))
            if seen and seen >= t0:
                return True
            if _clock() >= deadline:
                return False
            _sleep(WAIT_POLL_S)
    finally:
        if awake:
            keep_awake(False)


def note_tick(db, run_hidden, runner=subprocess.run, platform=None, live=None, exe=None, wait_s=None, note=None):
    """Record this tick (meta __engine__ last_tick_at, last_launcher, last_pythonw_tick_at) and switch the main task
    back to python.exe when hidden ticks have stopped: none for REVERT_AFTER_H, and none within WAIT_FOR_HIDDEN_S of
    this python.exe tick either (after a night asleep, the main task's pythonw tick starts with the wake task's).
    Returns 'reverted' when it did, else None. note: a list that receives the line saying so (TickNote.lines)."""
    me = launcher(exe)
    now = now_iso()
    store.set_meta(db, "__engine__", last_tick_at=now, last_launcher=me,
                   **({"last_pythonw_tick_at": now} if me == "pythonw" else {}))
    if live is None:
        live = _is_engine_db(db)
    if (platform or sys.platform) != "win32" or not live or me != "python" or not run_hidden:
        return None
    meta = store.get_meta(db, "__engine__")
    if meta.get("task_action") != "pythonw.exe":
        return None
    # The latest sign of the hidden mode: its last tick, or the switch itself when that came later (LC-2).
    marks = [(parse_ts(meta.get(k)), meta.get(k)) for k in ("last_pythonw_tick_at", "task_action_at")]
    marks = [m for m in marks if m[0]]
    since = max(marks)[1] if marks else None
    age_h = (days_since(since) or 0) * 24 if since else REVERT_AFTER_H
    if age_h < REVERT_AFTER_H:
        return None
    # A long gap the PC itself explains (asleep or off overnight) is no proof: the wake task and the main task start
    # together when it wakes. Give the main task's own (pythonw) tick time to show up before deciding.
    if _hidden_tick_after(db, parse_ts(now), WAIT_FOR_HIDDEN_S if wait_s is None else wait_s):
        return None
    python, _ = interpreters(exe)
    if not set_task_action(runner, python):
        return None
    store.set_meta(db, "__engine__", task_action="python.exe", task_action_at=now, task_reverted_at=now)
    last = f"since {str(since)[:16].replace('T', ' ')} UTC" if since else "since it was switched"
    _say(note, f"[power] no hidden (pythonw) tick has run {last}: the task '{MAIN_TASK}' runs python.exe again")
    alerts.add(db, "", None, "engine_task_reverted", "high",
               f"The scheduled task '{MAIN_TASK}' was switched back to python.exe: no tick ran under pythonw.exe (no "
               f"console window) {last}, and only the wake task still started the engine. A console window shows again "
               "on every tick. To try the hidden mode again, turn 'Run without a console window' off and on in Settings.")
    db.commit()
    return "reverted"
