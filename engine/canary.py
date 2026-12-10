# -*- coding: utf-8 -*-
"""Read-only canary: run a candidate version of the engine against a COPY of this PC's database before it is adopted.

The self-update (engine/update.py) copies the live database with SQLite's online backup (a consistent snapshot while a
tick may be writing), then runs `indexengine.py canary --db <copy>` inside the candidate's worktree. The candidate:
  * opens the copy, which runs its schema migrations on real data;
  * checks the copy's integrity;
  * runs the read and analysis paths that every tick runs (page triage, search-equity check, ledger summary,
    submission eligibility) over every site in the copy.
It has no credentials, no network and no dashboard: nothing outside the copy is read or written, and the copy is
deleted afterwards. Any exception fails the canary and the candidate is not adopted.
"""
import json
import sqlite3
import time
from pathlib import Path


def snapshot(src, dst):
    """A consistent copy of the live database (WAL included) at dst, read-only on the source."""
    dst = Path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    if dst.exists():
        dst.unlink()
    source = sqlite3.connect(f"file:{Path(src).as_posix()}?mode=ro", uri=True, timeout=60)
    try:
        target = sqlite3.connect(str(dst))
        try:
            source.backup(target)
        finally:
            target.close()
    finally:
        source.close()
    return dst


def run(path):
    """Run every check on the copy at `path`. -> {ok, checks: [{name, ok, ms, detail}]}."""
    from . import equity, ledger, store, submit, triage
    checks = []

    def step(name, fn):
        t = time.perf_counter()
        try:
            detail = fn()
            checks.append({"name": name, "ok": True, "ms": round((time.perf_counter() - t) * 1000), "detail": detail})
            return True
        except Exception as e:                       # report it; the caller fails the canary
            checks.append({"name": name, "ok": False, "ms": round((time.perf_counter() - t) * 1000),
                           "detail": f"{type(e).__name__}: {str(e)[:300]}"})
            return False

    box = {}

    def open_():
        box["db"] = store.connect(Path(path))
        return box["db"].execute("PRAGMA user_version").fetchone()[0]

    if not step("migrate", open_):
        return {"ok": False, "checks": checks}
    db = box["db"]
    try:
        step("integrity", lambda: _ok(db.execute("PRAGMA quick_check").fetchone()[0]))
        sites = [r[0] for r in db.execute("SELECT DISTINCT site FROM urls ORDER BY site")]
        step("triage", lambda: len(triage.run(db, sites, with_manual=False) or {}))
        step("equity", lambda: sum(len(equity.check(db, s)) for s in sites))
        step("ledger", lambda: len(ledger.summary(db, B=50)["kinds"]))
        step("submit", lambda: sum(len(submit.indexable_rows(db, s)) for s in sites))
    finally:
        db.close()
    return {"ok": all(c["ok"] for c in checks), "checks": checks}


def _ok(v):
    if v != "ok":
        raise RuntimeError(f"quick_check: {v}")
    return v


def main(path):
    res = run(path)
    print(json.dumps(res, indent=1))
    return 0 if res["ok"] else 1
