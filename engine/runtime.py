# -*- coding: utf-8 -*-
"""Read-only runtime report: is the engine on this PC actually running, on which code, and on how fresh data?

`python indexengine.py runtime` opens the database read-only (sqlite mode=ro) and writes nothing anywhere: not the
database, not the shared interventions folder, not the dashboard. It reports

  * version: the commit running, the self-update state, and whether site writes are held;
  * heartbeat: the last tick (the scheduled task runs one every 10 minutes) and the ticks of the last 24 hours;
  * runs: the last runs with their status and the stage each one reached; per-stage timings of the last run;
  * queues: pages waiting for an audit, for a fresh read before submission, and for a recovery check;
  * data: per site, the age of every evidence source (recovery.site_evidence) and which are stale or unknown;
  * coordination: the mode, whether the shared folder exists, and the active leases in it (read, never probed);
  * credentials: which configured files exist (never their contents).

Anything it cannot read is reported as 'unknown', never as zero or as fine. `stale` lists every check that needs
attention; an empty list is the only all-clear.
"""
import datetime as dt
import json
import os
import sqlite3
from pathlib import Path

from . import config, coordination
from .util import parse_ts

TICK_STALE_MINUTES = 30          # three missed ticks
RUN_STALE_HOURS = 30             # the daily run plus some slack
UTC = dt.timezone.utc


def _ro(path=None):
    p = Path(path or config.DB_PATH)
    if not p.exists():
        return None
    db = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True, timeout=10)
    db.row_factory = sqlite3.Row
    return db


def _q(db, sql, args=()):
    try:
        return [dict(r) for r in db.execute(sql, args).fetchall()]
    except sqlite3.Error as e:
        return {"unknown": f"{type(e).__name__}: {str(e)[:80]}"}


def _age_minutes(stamp, now):
    t = parse_ts(stamp)
    return None if t is None else round((now - t).total_seconds() / 60, 1)


def report(db, now=None, sites=None):
    now = now or dt.datetime.now(UTC)
    out, stale = {"at": now.isoformat(timespec="seconds")}, []
    try:
        from . import update
        out["version"] = {"running": update.version() or "unknown", "writes_held": bool(update.writes_held())}
    except Exception as e:
        out["version"] = {"unknown": type(e).__name__}

    ticks = _q(db, "SELECT at, outcome, ms, error FROM ticks ORDER BY at DESC LIMIT 1")
    day = (now - dt.timedelta(hours=24)).isoformat(timespec="seconds")
    counts = _q(db, "SELECT outcome, COUNT(*) AS n FROM ticks WHERE at>=? GROUP BY outcome", (day,))
    last = ticks[0] if isinstance(ticks, list) and ticks else None
    age = _age_minutes(last["at"], now) if last else None
    out["heartbeat"] = {"last_tick": last, "minutes_ago": age,
                        "last_24h": counts if isinstance(counts, dict) else {r["outcome"]: r["n"] for r in counts}}
    if age is None or age > TICK_STALE_MINUTES:
        stale.append(f"no tick for {age if age is not None else 'an unknown number of'} minutes (scheduled every 10)")

    runs = _q(db, """SELECT rowid AS id, started_at, finished_at, status, trigger, stage, error_class, full
                     FROM local_runs ORDER BY started_at DESC LIMIT 5""")
    out["runs"] = runs
    if isinstance(runs, list):
        ok = [r for r in runs if r["status"] == "ok"]
        run_age = _age_minutes(ok[0]["finished_at"], now) if ok else None
        out["last_ok_run_hours_ago"] = None if run_age is None else round(run_age / 60, 1)
        if run_age is None or run_age > RUN_STALE_HOURS * 60:
            stale.append("no successful run in the last 30 hours")
        bad = [r for r in runs[:3] if r["status"] not in ("ok", "running")]
        if bad:
            stale.append(f"{len(bad)} of the last 3 runs did not finish ok (last: {bad[0]['status']} during "
                         f"{bad[0]['stage'] or 'an unknown stage'})")
        if runs:
            out["last_run_stages"] = _q(db, """SELECT stage, status, error_class,
                                                  ROUND((julianday(finished_at) - julianday(started_at)) * 86400) AS seconds
                                               FROM run_stages WHERE run_id=? ORDER BY rowid""", (runs[0]["id"],))
    else:
        stale.append("runs unknown")

    sites = sites or [r["site"] for r in (_q(db, "SELECT DISTINCT site FROM urls") or []) if isinstance(r, dict)]
    data = {}
    try:
        from .recovery import site_evidence
        for s in sites:
            ev = site_evidence(db, s)
            data[s] = ev
            bad = sorted(k for k, v in ev.items() if k != "at" and v != "fresh")
            if bad:
                stale.append(f"{s}: evidence not fresh: " + ", ".join(f"{k}={ev[k]}" for k in bad))
    except Exception as e:
        data = {"unknown": type(e).__name__}
        stale.append("evidence freshness unknown")
    out["data"] = data

    queues = {}
    for name, sql in (
            ("audit_never_read", "SELECT COUNT(*) AS n FROM urls u LEFT JOIN audits a ON a.url=u.url "
                                 "WHERE (u.in_sitemap=1 OR u.in_wp=1) AND a.checked_at IS NULL"),
            ("audit_older_than_7_days", "SELECT COUNT(*) AS n FROM urls u JOIN audits a ON a.url=u.url "
                                        "WHERE (u.in_sitemap=1 OR u.in_wp=1) AND julianday('now') - julianday(a.checked_at) > 7"),
            ("recovery_checks_due", "SELECT COUNT(*) AS n FROM recovery_items WHERE next_check <= datetime('now')"),
            ("inspections_last_24h", "SELECT COUNT(*) AS n FROM gsc_history WHERE inspected_at >= ?"),
            ("submissions_accepted_last_24h", "SELECT COUNT(*) AS n FROM submissions WHERE http_status BETWEEN 200 AND 299 "
                                              "AND submitted_at >= ?")):
        r = _q(db, sql, (day,) if "?" in sql else ())
        queues[name] = r[0]["n"] if isinstance(r, list) and r else "unknown"
    out["queues"] = queues

    folder = Path(config.INTERVENTIONS_DIR)
    leases = []
    if (folder / "leases").is_dir():
        for f in (folder / "leases").glob("*.json"):
            try:
                rec = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                rec = {"unreadable": f.name}
            exp = parse_ts(rec.get("expires_at"))
            if exp and exp > now:
                leases.append({k: rec.get(k) for k in ("writer", "url", "expires_at", "holder")})
    out["coordination"] = {"mode": coordination.mode(), "folder_exists": folder.is_dir(), "active_leases": leases}
    if coordination.mode() == "enforce" and not folder.is_dir():
        stale.append(f"coordination enforced but {folder} does not exist: every site write is held")

    creds = {}
    for name in ("CRED_FILE", "CF_TOKEN_FILE", "INDEXNOW_KEYS_FILE", "DASHBOARD_FILE"):
        p = getattr(config, name, None)
        creds[name] = None if p is None else Path(p).exists()
    out["credential_files_present"] = creds
    out["stale"] = stale
    out["verdict"] = "attention" if stale else "ok"
    return out


def run(db_path=None):
    db = _ro(db_path)
    if db is None:
        print(json.dumps({"verdict": "unknown", "stale": [f"no database at {db_path or config.DB_PATH}"]}, indent=2))
        return 2
    try:
        print(json.dumps(report(db), indent=2, default=str))
    finally:
        db.close()
    return 0


if __name__ == "__main__":       # pragma: no cover
    raise SystemExit(run(os.environ.get("INDEX_ENGINE_DB")))
