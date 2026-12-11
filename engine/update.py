# -*- coding: utf-8 -*-
"""Self-update: the PC adopts new engine code from origin/main by itself, but only code that passes the full offline
test suite on this PC, and it goes back to the previous version by itself when the new one keeps failing.

Every gate must hold, or nothing changes:
  * git is installed, this folder is a git checkout on branch main, and no tracked file has local edits;
  * origin/main is a fast-forward of the commit running now (never a merge, rebase or force);
  * any new requirement in requirements.txt is already installed (a new dependency needs the owner);
  * the candidate passes `python -m unittest discover -s tests` and `python indexengine.py selftest`, run from a
    separate git worktree so the running copy is untouched while it is tested;
  * the candidate passes its read-only canary (engine/canary.py) on a copy of this PC's database: its migrations and
    analysis paths run on real data, with no network and nothing written outside the copy.
Release phases (state 'phase'): candidate -> verified -> promoted -> confirmed (or rolled_back). While promoted and not
yet confirmed, WordPress changes and submissions wait (writes_held) until a run of the new code succeeds.
A commit that fails verification is remembered and never tried again. After an update, if the new code fails twice
before any run succeeds, the previous commit is restored and the new one rejected. Only the engine's own failures count:
a run that failed with error_class 'engine' (a deadline timeout included) and a tick that stopped on a programming
error. A site that does not answer, a network error, a killed process or a closed console window never count: their
cause is outside the code, and rolling back would reject a good commit for good.

The owner can turn it off in the dashboard (Settings > Engine updates). It never touches credentials, data or the
sites; it only changes this folder's code, and only to a commit already on the repository's main branch.
"""
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

from . import alerts, config
from .util import days_since, log, now_iso, parse_ts

CHECK_EVERY_MIN = 60
VERIFY_TIMEOUT_S = 900
ROLLBACK_AFTER_FAILURES = 2
# Paths whose commits carry published data, never code (the coord-publish workflow writes data/coord/): adopted as they
# come, without the test run a code change needs.
DATA_ONLY = ("data/coord/",)
WINDOWS_GIT = (r"C:\Program Files\Git\cmd\git.exe", r"C:\Program Files (x86)\Git\cmd\git.exe")
# No console window for git or the test run when the engine itself has none (pythonw); 0 elsewhere, as POSIX requires.
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
# Exception types that mean the code itself is wrong. A tick that stopped on one of them counts towards a rollback; a
# network, HTTP or site error does not.
ENGINE_ERRORS = ("AttributeError", "TypeError", "NameError", "KeyError", "IndexError", "ValueError", "ImportError",
                 "ModuleNotFoundError", "SyntaxError", "UnboundLocalError", "ZeroDivisionError", "AssertionError",
                 "NotImplementedError", "RecursionError", "OperationalError", "IntegrityError", "ProgrammingError")


def git_exe():
    found = shutil.which("git")
    if found:
        return found
    return next((p for p in WINDOWS_GIT if os.path.exists(p)), None)


class Updater:
    def __init__(self, repo=None, state_file=None, verify=None, branch="main", remote="origin", db_path=None):
        self.repo = Path(repo or config.APP_DIR)
        self.db_path = Path(db_path or config.DB_PATH)
        self.canary_result = None
        self.state_file = Path(state_file or (config.OUT / "update_state.json"))
        self.verify = verify or self.run_tests
        self.branch, self.remote = branch, remote
        self.git_path = git_exe()

    # ---------------------------------------------------------------- plumbing
    def git(self, *args, timeout=120, check=True):
        r = subprocess.run([self.git_path, *args], cwd=str(self.repo), capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout, creationflags=NO_WINDOW,
                           stdin=subprocess.DEVNULL)
        if check and r.returncode != 0:
            raise RuntimeError(f"git {args[0]} failed: {(r.stderr or r.stdout).strip()[:200]}")
        return r

    def load(self):
        try:
            return json.loads(self.state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def save(self, state):
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        self.state_file.write_text(json.dumps(state, indent=1), encoding="utf-8")

    def usable(self):
        """Why self-update cannot work here, or None."""
        if not self.git_path:
            return "git is not installed or not on PATH"
        if not (self.repo / ".git").exists():
            return f"{self.repo} is not a git checkout"
        branch = self.git("rev-parse", "--abbrev-ref", "HEAD").stdout.strip()
        if branch != self.branch:
            return f"the checkout is on '{branch}', not '{self.branch}'"
        if self.git("status", "--porcelain", "--untracked-files=no").stdout.strip():
            return "tracked files have local edits (commit or discard them to let the engine update itself)"
        return None

    def head(self):
        return self.git("rev-parse", "HEAD").stdout.strip()

    def data_only(self, head, cand):
        """True when every file that differs between head and cand is published data (DATA_ONLY), never code."""
        r = self.git("diff", "--name-only", head, cand, check=False)
        names = [n.strip() for n in (r.stdout or "").splitlines() if n.strip()]
        return r.returncode == 0 and bool(names) and all(n.startswith(DATA_ONLY) for n in names)

    def missing_requirements(self, sha):
        """Requirements of the candidate that are not installed here (names only; the tests check versions)."""
        from importlib import metadata
        text = self.git("show", f"{sha}:requirements.txt", check=False).stdout
        missing = []
        for line in text.splitlines():
            name = re.split(r"[<>=!~;\[\s]", line.strip(), maxsplit=1)[0]
            if not name or name.startswith("#"):
                continue
            try:
                metadata.version(name)
            except metadata.PackageNotFoundError:
                missing.append(name)
        return missing

    def run_tests(self, sha):
        """Run the offline test suites against `sha` in a separate worktree. Returns (ok, tail of output)."""
        work = self.state_file.parent / "update-candidate"
        self.git("worktree", "prune", check=False)
        if work.exists():
            self.git("worktree", "remove", "--force", str(work), check=False)
            shutil.rmtree(work, ignore_errors=True)
        self.git("worktree", "add", "--force", "--detach", str(work), sha)
        env = {k: v for k, v in os.environ.items() if not k.startswith("INDEX_ENGINE_")}
        env.update(PYTHONDONTWRITEBYTECODE="1", PYTHONIOENCODING="utf-8", INDEX_ENGINE_NO_UPDATE="1",
                   INDEX_ENGINE_CREDS=str(work / "no-credentials.txt"),                # the tests never see real ones
                   INDEX_ENGINE_DASHBOARD_FILE=str(work / "no-dashboard.json"),
                   INDEX_ENGINE_CF_TOKEN_FILE=str(work / "no-token.txt"),
                   INDEX_ENGINE_INTERVENTIONS_DIR=str(work / "no-interventions"),    # never the shared folder
                   INDEX_ENGINE_COORDINATION="off")
        out = []
        try:
            for cmd in ([sys.executable, "-m", "unittest", "discover", "-s", "tests"], [sys.executable, "indexengine.py", "selftest"]):
                try:
                    r = subprocess.run(cmd, cwd=str(work), env=env, capture_output=True, text=True, encoding="utf-8",
                                       errors="replace", timeout=VERIFY_TIMEOUT_S, creationflags=NO_WINDOW)
                except subprocess.TimeoutExpired:
                    return False, f"{' '.join(cmd[1:])} timed out after {VERIFY_TIMEOUT_S} s"
                out.append((r.stdout + r.stderr)[-600:])
                if r.returncode != 0:
                    return False, f"{' '.join(cmd[1:])} failed (exit {r.returncode}): " + out[-1][-400:]
            ok, detail = self.run_canary(sha, work, env)
            if not ok:
                return False, detail
            return True, out[-1][-200:]
        finally:
            self.git("worktree", "remove", "--force", str(work), check=False)
            shutil.rmtree(work, ignore_errors=True)

    def run_canary(self, sha, work, env):
        """The candidate's read-only canary on a copy of this PC's database (engine/canary.py). Skipped, and said so,
        when there is no database yet or the candidate predates the canary command."""
        from . import canary
        if not self.db_path.exists():
            self.canary_result = "skipped: no database yet"
            return True, self.canary_result
        if '"canary"' not in self.git("show", f"{sha}:indexengine.py", check=False).stdout:
            self.canary_result = "skipped: the candidate has no canary command"
            return True, self.canary_result
        copy = work / "canary" / "index_engine.db"
        try:
            canary.snapshot(self.db_path, copy)
            r = subprocess.run([sys.executable, "indexengine.py", "canary", "--db", str(copy)], cwd=str(work), env=env,
                               capture_output=True, text=True, encoding="utf-8", errors="replace",
                               timeout=VERIFY_TIMEOUT_S, creationflags=NO_WINDOW)
        except subprocess.TimeoutExpired:
            self.canary_result = f"failed: timed out after {VERIFY_TIMEOUT_S} s"
            return False, f"canary on a copy of the database timed out after {VERIFY_TIMEOUT_S} s"
        except (OSError, sqlite3.Error) as e:
            self.canary_result = f"failed: could not copy the database ({type(e).__name__})"
            return False, f"canary could not copy the database: {type(e).__name__}: {str(e)[:200]}"
        finally:
            for f in copy.parent.glob("index_engine.db*") if copy.parent.exists() else ():
                try:
                    f.unlink()
                except OSError:
                    pass
        tail = (r.stdout + r.stderr)[-600:]
        self.canary_result = "passed" if r.returncode == 0 else f"failed (exit {r.returncode})"
        if r.returncode != 0:
            return False, f"canary on a copy of the database failed (exit {r.returncode}): {tail[-400:]}"
        return True, "canary passed"

    # ---------------------------------------------------------------- the two decisions
    def check(self, db=None, force=False):
        """Adopt origin/main when every gate holds. Returns 'updated', 'current', 'skipped' or 'blocked'."""
        if os.environ.get("INDEX_ENGINE_NO_UPDATE"):
            return "skipped"                           # set while a candidate is being tested: never nest updates
        state = self.load()
        if not force and state.get("checked_at") and (days_since(state["checked_at"]) or 0) * 24 * 60 < CHECK_EVERY_MIN:
            return "skipped"
        state["checked_at"] = now_iso()
        try:
            why = self.usable()
            if why:
                return self._blocked(db, state, why)
            self.git("fetch", "--quiet", self.remote, self.branch, timeout=180)
            head, cand = self.head(), self.git("rev-parse", f"{self.remote}/{self.branch}").stdout.strip()
            if cand == head:
                state.pop("blocked", None)
                return self._done(state, "current")
            if cand in (state.get("rejected") or []):
                return self._done(state, "current")
            if self.git("merge-base", "--is-ancestor", head, cand, check=False).returncode != 0:
                return self._blocked(db, state, f"{self.remote}/{self.branch} is not a fast-forward of the running "
                                                 f"commit {head[:7]}: update by hand")
            if self.data_only(head, cand):
                # Only published data changed (the coord-publish workflow's data/coord/ commits): no code to test.
                self.git("merge", "--ff-only", "--quiet", cand)
                log(f"[update] {head[:7]} -> {cand[:7]}: data files only ({', '.join(DATA_ONLY)}), adopted without tests")
                return self._done(state, "current")
            missing = self.missing_requirements(cand)
            if missing:
                return self._blocked(db, state, f"the new version needs {', '.join(missing)}: run "
                                                 "`pip install -r requirements.txt`, then it updates itself")
            log(f"[update] testing {cand[:7]} (running {head[:7]}) before adopting it")
            state.update(phase="candidate", candidate=cand)
            ok, detail = self.verify(cand)
            if not ok:
                state.setdefault("rejected", []).append(cand)
                state["rejected"] = state["rejected"][-20:]
                log(f"[update] {cand[:7]} failed its tests and will not be used: {detail[-300:]}")
                if db is not None:
                    alerts.add(db, "", None, "engine_update_rejected", "warn",
                               f"The engine did not update to {cand[:7]}: its tests failed on this PC. "
                               f"It keeps running {head[:7]}. {detail[-300:]}")
                return self._done(state, "rejected")
            state.update(phase="verified", canary=self.canary_result)
            self.git("merge", "--ff-only", "--quiet", cand)
            # Promoted, not yet confirmed: WordPress changes and submissions wait (writes_held) until a run of the new
            # code succeeds, which confirms it, or two engine failures roll it back.
            state.update(updated_from=head, updated_to=cand, updated_at=now_iso(), confirmed=False, phase="promoted")
            state.pop("blocked", None)
            log(f"[update] engine updated {head[:7]} -> {cand[:7]} after its tests passed on this PC")
            if db is not None:
                alerts.add(db, "", None, "engine_updated", "good",
                           f"The engine updated itself to {cand[:7]} (from {head[:7]}) after the full test suite passed "
                           "on this PC. It rolls back by itself if the new version keeps failing.")
            return self._done(state, "updated")
        except Exception as e:
            log(f"[update] check failed: {type(e).__name__}: {str(e)[:200]}")
            return self._done(state, "error")

    def watch(self, db):
        """After an update: confirm it on the first successful run, or roll back after repeated engine failures."""
        state = self.load()
        if not state.get("updated_at") or state.get("confirmed"):
            return None
        since = parse_ts(state["updated_at"])
        runs = [r for r in db.execute("SELECT started_at, status, error_class FROM local_runs")
                if (parse_ts(r["started_at"]) or since) > since and r["status"] in ("ok", "failed")]
        if any(r["status"] == "ok" for r in runs):
            state.update(confirmed=True, phase="confirmed", confirmed_at=now_iso())
            self.save(state)
            return "confirmed"
        failures = sum(r["status"] == "failed" and r["error_class"] == "engine" for r in runs) + engine_tick_errors(db, since)
        if failures < ROLLBACK_AFTER_FAILURES:
            return None
        bad, good = state.get("updated_to"), state.get("updated_from")
        try:
            if self.head() != bad:
                state["confirmed"] = True          # someone changed the code by hand since: not ours to undo
                self.save(state)
                return None
            self.git("reset", "--keep", good)
        except Exception as e:
            log(f"[update] rollback failed: {type(e).__name__}: {str(e)[:200]}")
            return "error"
        state.setdefault("rejected", []).append(bad)
        state.update(confirmed=True, rolled_back_at=now_iso(), phase="rolled_back")
        self.save(state)
        log(f"[update] {failures} runs or ticks failed on {bad[:7]} and none succeeded: rolled back to {good[:7]}")
        alerts.add(db, "", None, "engine_rolled_back", "high",
                   f"The engine went back to {good[:7]}: {failures} runs or ticks failed on {bad[:7]} with an error in the "
                   "engine's own code, and none succeeded. That version will not be used again; the next commit on main "
                   "is tested as usual.")
        db.commit()
        return "rolled_back"

    def _blocked(self, db, state, why):
        if state.get("blocked") != why:
            log(f"[update] not updating: {why}")
            if db is not None:
                alerts.add(db, "", None, "engine_update_blocked", "warn", f"The engine cannot update itself: {why}.")
        state["blocked"] = why
        return self._done(state, "blocked")

    def _done(self, state, result):
        state["last_result"] = result
        self.save(state)
        return result


def writes_held(state_file=None):
    """Why site changes and submissions wait now, or None: a newly promoted version runs read-only until one of its runs
    succeeds (Updater.watch confirms it)."""
    try:
        state = json.loads(Path(state_file or (config.OUT / "update_state.json")).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if state.get("updated_at") and state.get("confirmed") is False:
        return f"engine version {str(state.get('updated_to'))[:7]} is new and runs read-only until one run succeeds"
    return None


def engine_tick_errors(db, since):
    """Ticks after `since` that stopped on an error in the engine's own code (the error text starts with its type)."""
    try:
        rows = db.execute("SELECT at, error FROM ticks WHERE outcome='error' AND error IS NOT NULL").fetchall()
    except sqlite3.OperationalError:                   # a database from before the ticks table
        return 0
    return sum(1 for r in rows if (parse_ts(r["at"]) or since) > since and str(r["error"]).startswith(ENGINE_ERRORS))


_VERSION = None


def version():
    """Short commit of the running code ('' when unknown). Sent with the heartbeat."""
    global _VERSION
    if _VERSION is None:
        try:
            u = Updater()
            _VERSION = u.head()[:7] if u.git_path and (u.repo / ".git").exists() else ""
        except Exception:
            _VERSION = ""
    return _VERSION
