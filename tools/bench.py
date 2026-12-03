# -*- coding: utf-8 -*-
"""Offline benchmark of the engine's own work on a copy of a real database: no network, no credentials, no dashboard.

    python tools/bench.py --db D:/path/ie.db [--runs 3] [--out bench.json] [--compare before.json] [--profile]

Every run starts from a fresh copy of --db (ie.db plus its -wal/-shm), made in a temporary folder that is deleted
afterwards, so the source is never opened and every run sees the same data. The workloads follow the daily run's order
after the network stages (indexengine.pipeline): audit due selection, analysis (brain.analyze, with its main steps timed
on their own, plus any OPTIONAL_STEPS this build has), the alerts and crawl summaries that follow it, link / cleanup / prune proposals from the stored content
(WordPress "unreachable", as when a read fails), the holdout summary, the CSV report and the dashboard payload
(publish.build). The fresh tick runs analysis + report + payload on every new post.

A first, untimed pass records every SQL statement (tracing slows SQLite) and warms the file cache; then --runs timed
passes follow. With --warm-memo every timed copy first gets the content memo (content_memo: per-post work such as
the anchors each post already links with) that the untimed pass left, untimed, as the PC keeps it between runs; without
it every timed pass also pays the one-time memo build. Reported: median and minimum seconds of each workload (the minimum is the least disturbed by other
work on the PC), the payload's size per key (JSON and gzip, what Dashboard.put
sends), whether each site table would be skipped as unchanged against the hashes the live engine stored, and every
distinct SQL statement's query plan: full scans (SCAN, with or without an index) of tables over --big rows, how often
each ran and its share of SQLite's work (virtual-machine steps, counted by a progress handler). Sockets are disabled
for the whole process, so a workload that tries the network fails instead of reaching out.
"""
import argparse
import contextlib
import gzip
import io
import json
import os
import re
import shutil
import socket
import sqlite3
import statistics
import sys
import tempfile
import time
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STEP_OPS = 1000                      # progress handler granularity: one call per 1000 SQLite VM steps


def _no_network():
    def refuse(*a, **k):
        raise OSError("bench: network disabled")
    socket.socket.connect = refuse
    socket.socket.connect_ex = refuse
    socket.create_connection = refuse
    socket.getaddrinfo = refuse


def _isolate(tmp):
    """Point every credential and connection file at nothing, before the engine is imported."""
    for k in ("INDEX_ENGINE_CREDS", "INDEX_ENGINE_DASHBOARD_FILE", "INDEX_ENGINE_CF_TOKEN_FILE"):
        os.environ[k] = str(Path(tmp) / f"none-{k.lower()}")
    os.environ["INDEX_ENGINE_DNS_TOKEN_FILES"] = str(Path(tmp) / "none-dns")
    os.environ["INDEX_ENGINE_NO_UPDATE"] = "1"


def _copy_db(src, dst_dir):
    src = Path(src)
    dst = Path(dst_dir) / "bench.db"
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(src) + suffix)
        if p.exists():
            shutil.copyfile(p, str(dst) + suffix)
    return dst


class SqlWatch:
    """Distinct statements (literals folded), how often each ran, and the VM steps spent while each was the latest."""

    def __init__(self):
        self.count, self.ops, self.example = Counter(), Counter(), {}
        self.current = None

    @staticmethod
    def shape(sql):
        s = re.sub(r"'(?:[^']|'')*'", "?", sql)
        s = re.sub(r"\b\d+(?:\.\d+)?\b", "?", s)
        s = re.sub(r"\(\s*\?(?:\s*,\s*\?)+\s*\)", "(?...)", s)
        return re.sub(r"\s+", " ", s).strip()

    def trace(self, sql):
        head = sql.lstrip()[:9].upper()
        if head.startswith(("PRAGMA", "BEGIN", "COMMIT", "SAVEPOINT", "RELEASE", "ROLLBACK", "CREATE", "ALTER", "--")):
            self.current = None
            return
        k = self.shape(sql)
        self.count[k] += 1
        self.example.setdefault(k, sql)
        self.current = k

    def progress(self):
        if self.current:
            self.ops[self.current] += STEP_OPS
        return 0

    def attach(self, db):
        db.set_trace_callback(self.trace)
        db.set_progress_handler(self.progress, STEP_OPS)

    def detach(self, db):
        db.set_trace_callback(None)
        db.set_progress_handler(None, STEP_OPS)


ALIAS = re.compile(r"\b(?:FROM|JOIN)\s+([A-Za-z_]\w*)(?:\s+(?:AS\s+)?([A-Za-z_]\w*))?", re.I)
NOT_ALIAS = {"WHERE", "ON", "LEFT", "JOIN", "USING", "ORDER", "GROUP", "LIMIT", "INNER", "CROSS", "NATURAL", "UNION",
             "WINDOW", "HAVING", "SET", "VALUES", "EXCEPT", "INTERSECT", "AND", "OR"}


def _aliases(sql):
    out = {}
    for t, a in ALIAS.findall(sql):
        out[t] = t
        if a and a.upper() not in NOT_ALIAS:
            out[a] = t
    return out


def plans(db, watch, sizes, big):
    """[(shape, runs, vm_kops, [full scans of big tables], plan text)] for every statement seen."""
    out = []
    for k, n in watch.count.items():
        sql = watch.example[k]
        try:
            rows = db.execute("EXPLAIN QUERY PLAN " + sql).fetchall()
        except sqlite3.Error as e:
            out.append((k, n, watch.ops[k] // 1000, [], f"(no plan: {e})"))
            continue
        alias = _aliases(sql)
        scans = []
        for r in rows:
            m = re.match(r"SCAN (\w+)", r[3])
            if m:
                t = alias.get(m.group(1), m.group(1))
                if sizes.get(t, 0) >= big:
                    scans.append(f"{t}{' (' + r[3].split(' USING ', 1)[1] + ')' if ' USING ' in r[3] else ''}")
        out.append((k, n, watch.ops[k] // 1000, scans, " | ".join(r[3] for r in rows)))
    return out


class FakeWP:
    """A WordPress client whose site cannot be read: links.propose then works from the stored content."""
    ok = True

    def __getattr__(self, name):
        def fail(*a, **k):
            raise RuntimeError("bench: WordPress not reachable (offline benchmark)")
        return fail


SUB = defaultdict(float)             # seconds inside the analysis' main steps, this run
ANALYSIS_STEPS = [("triage", "run"), ("recovery", "analyze"), ("model", "score"), ("impact", "request_rate"),
                  ("opportunities", "portfolio_curves"), ("opportunities", "analyze"), ("aiaccess", "summary"),
                  ("linkgaps", "analyze"), ("traffic", "site_traffic"), ("traffic", "bing_health"),
                  ("traffic", "data_health"), ("revival", "analyze"), ("triage", "manual_portfolio"),
                  ("results", "summary"), ("results", "calibration"), ("impact", "compute"),
                  ("triage", "listing_outcomes"), ("alerts", "resolve_cleared")]


# Steps of later builds, timed only when this build has them (getattr finds them); the rest are reported as
# 'steps_absent', so the same command times a newer build without an edit here.
OPTIONAL_STEPS = ["engine.diagnose.run", "engine.aeo.analyze", "engine.keywords.analyze", "engine.value.site_values",
                  "engine.value.rank", "engine.modeleval.daily", "engine.ledger.sync", "engine.ledger.summary",
                  "engine.actioncards.verification"]


def _wrap_step(module, name, label):
    fn = getattr(module, name)

    def wrapper(*a, _fn=fn, _label=label, **k):
        t0 = time.perf_counter()
        try:
            return _fn(*a, **k)
        finally:
            SUB[_label] += time.perf_counter() - t0
    setattr(module, name, wrapper)


def _wrap_optional(names):
    """Wrap each dotted 'package.module.function' that exists; return the names this build does not have."""
    import importlib
    absent = []
    for dotted in names:
        modname, _, name = dotted.rpartition(".")
        try:
            module = importlib.import_module(modname)
        except ModuleNotFoundError as e:
            if e.name and (modname == e.name or modname.startswith(e.name + ".")):
                absent.append(dotted)
                continue
            raise                                # the module is there but one of its own imports is broken
        if not callable(getattr(module, name, None)):
            absent.append(dotted)
            continue
        _wrap_step(module, name, dotted[len("engine."):] if dotted.startswith("engine.") else dotted)
    return absent


def _time_analysis_steps():
    """Time the analysis' main steps and every OPTIONAL_STEPS name found; returns the optional names absent."""
    import importlib
    for mod, name in ANALYSIS_STEPS:
        _wrap_step(importlib.import_module(f"engine.{mod}"), name, f"{mod}.{name}")
    return _wrap_optional(OPTIONAL_STEPS)


def one_run(src, tmp, run_no, watch=None, profile=None, memo_rows=None):
    """Times of every workload on a fresh copy; with watch, every statement is recorded; returns (times, extra)."""
    work = Path(tmp) / f"run{run_no}"
    work.mkdir()
    path = _copy_db(src, work)
    return _workloads(path, work, watch, profile, memo_rows)


def memo_snapshot(db):
    """Every content_memo row the untimed pass left ([] on an engine without the table)."""
    try:
        return db.execute("SELECT url, kind, site, digest, data FROM content_memo").fetchall()
    except sqlite3.OperationalError:
        return []


def _workloads(path, work, watch, profile, memo_rows=None):
    from engine import (audit, brain, cleanup, config, crawl, holdout, links, prune, publish, report, revival, store)
    from engine.util import now_iso
    config.OUT = work / "out"                    # report.write's CSVs
    times, extra = {}, {}
    SUB.clear()

    @contextlib.contextmanager
    def step(name):
        t0 = time.perf_counter()
        if profile is not None:
            profile.enable()
        try:
            yield
        finally:
            if profile is not None:
                profile.disable()
            times[name] = time.perf_counter() - t0

    quiet = io.StringIO()
    with contextlib.redirect_stdout(quiet):
        with step("connect"):
            db = store.connect(path)
        if memo_rows:                            # --warm-memo: the memo as the PC keeps it between runs (untimed)
            db.executemany("INSERT OR REPLACE INTO content_memo(url, kind, site, digest, data) VALUES(?,?,?,?,?)",
                           memo_rows)
            db.commit()
        if watch:
            watch.attach(db)
        sites = list(config.SITES)
        corpus_sites = [r[0] for r in db.execute("SELECT DISTINCT site FROM link_corpus ORDER BY site")]
        with step("audit.due_rows"):
            due = audit.due_rows(db, sites)
        extra["due_pages"] = sum(len(v) for v in due.values())
        with step("analysis"):
            results, intel = brain.analyze(db, sites)
            revival.raise_alerts(db, results, set(sites))
            crawl.raise_alerts(db, sites)
            intel["crawl_after"] = crawl.after_changes(db)
        with step("link proposals"):
            proposals = links.propose(db, results, intel["link_gain"], {s: FakeWP() for s in corpus_sites})
        with step("cleanup proposals"):
            intel["cleanups"] = cleanup.propose(db, results, corpus_sites)
        with step("prune proposals"):
            intel["prunes"] = prune.propose(db, results, corpus_sites)
        with step("holdout.summary"):
            intel["experiment"] = holdout.summary(db)
        db.commit()
        with step("report.write"):
            report.write(db, results)
        with step("publish.build"):
            summary, tables, _ = publish.build(db, results, now_iso(), {}, (), intel)
        extra["proposals"] = {"links": len(proposals or []), "cleanups": len(intel["cleanups"] or []),
                              "prunes": len(intel["prunes"] or [])}
        # What the run POSTs to the queues (indexengine.upload: dash.proposals / cleanups[:1000] / prunes[:3000]).
        extra["proposal_bytes"] = {k: len(json.dumps(v, separators=(",", ":")).encode("utf-8")) for k, v in
                                   (("links", proposals or []), ("cleanups", (intel["cleanups"] or [])[:1000]),
                                    ("prunes", (intel["prunes"] or [])[:3000]))}
        if watch:
            watch.detach(db)
    times.update({f"  {k}": v for k, v in sorted(SUB.items(), key=lambda x: -x[1])})
    extra["payload"] = payload_sizes(db, summary, tables)
    extra["db"] = db
    return times, extra


def payload_sizes(db, summary, tables):
    from engine import dashboard, publish, store
    stored = (store.get_meta(db, dashboard.HASHES_KEY).get("keys") or {})
    out = {}

    def add(key, body):
        raw = json.dumps(body, separators=(",", ":")).encode("utf-8")
        tracked = key.startswith("site:")
        same = tracked and (stored.get(key) or {}).get("sha") == dashboard.content_hash(body)
        out[key] = {"json": len(raw), "gzip": len(gzip.compress(raw, 6)), "unchanged": bool(same) if tracked else None}

    for site, table in tables.items():
        key = publish.site_key(site)
        # Measure what publish uploads under site:<s>: without the '_' keys that travel only as parts (the diagnosis
        # evidence), which publish.full_table strips. Older engines have no full_table and no '_' keys.
        add(key, getattr(publish, "full_table", lambda t: t)(table))
        for name, body in publish.parts(table).items():
            add(f"{key}:{name}", body)
    add("summary", summary)
    return out


def table_sizes(db):
    names = [r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
    return {n: db.execute(f"SELECT COUNT(*) FROM [{n}]").fetchone()[0] for n in names}


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--db", required=True, help="a copy of out/index_engine.db (never the live one); it is copied again")
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--big", type=int, default=5000, help="a table with at least this many rows counts as big")
    ap.add_argument("--out", help="write the results as JSON here")
    ap.add_argument("--compare", help="a JSON written by an earlier --out: print before -> after")
    ap.add_argument("--profile", action="store_true", help="cProfile the first run (top functions by own time)")
    ap.add_argument("--keep", action="store_true", help="keep the temporary copies")
    ap.add_argument("--warm-memo", action="store_true",
                    help="time each pass with the content memo the untimed pass built (the PC's steady state)")
    ap.add_argument("--tmp", help="folder for the temporary copies (default: the system's temp folder)")
    args = ap.parse_args(argv)
    sys.path.insert(0, str(ROOT))
    tmp = tempfile.mkdtemp(prefix="ie-bench-", dir=args.tmp)
    _isolate(tmp)
    _no_network()
    steps_absent = _time_analysis_steps()
    prof = None
    if args.profile:
        import cProfile
        prof = cProfile.Profile()
    runs, watch = [], SqlWatch()
    try:
        # Pass 0 is not timed: it records every statement (tracing slows SQLite down) and the payload, and warms the
        # OS file cache, so the timed passes that follow start alike.
        _, extra0 = one_run(args.db, tmp, 0, watch=watch)
        db = extra0.pop("db")
        memo_rows = memo_snapshot(db) if args.warm_memo else None
        sizes = table_sizes(db)
        plan_rows = plans(db, watch, sizes, args.big)
        db.close()
        drop = (lambda i: None) if args.keep else (lambda i: shutil.rmtree(Path(tmp) / f"run{i}", ignore_errors=True))
        drop(0)
        for i in range(1, args.runs + 1):
            t, extra = one_run(args.db, tmp, i, profile=prof if i == 1 else None, memo_rows=memo_rows)
            extra.pop("db").close()
            drop(i)
            runs.append(t)
            print(f"run {i}/{args.runs}: " + ", ".join(f"{k.strip()} {v:.2f}s" for k, v in t.items() if not k.startswith(" ")),
                  file=sys.stderr)
    finally:
        if not args.keep:
            shutil.rmtree(tmp, ignore_errors=True)
    keys = list(runs[0])
    med = {k: round(statistics.median(r[k] for r in runs), 3) for k in keys}
    low = {k: round(min(r[k] for r in runs), 3) for k in keys}     # least disturbed by other work on the PC
    work = [k for k in keys if k != "connect" and not k.startswith(" ")]
    total = round(sum(med[k] for k in work), 3)
    pay = extra0["payload"]
    scans = [p for p in plan_rows if p[3]]
    result = {
        "db": str(args.db), "runs": args.runs, "warm_memo": bool(args.warm_memo), "python": sys.version.split()[0], "sqlite": sqlite3.sqlite_version,
        "seconds_median": med, "seconds_min": low, "seconds_total_excl_connect": total,
        "seconds_min_total_excl_connect": round(sum(low[k] for k in work), 3),
        "seconds_fresh_tick_cpu": round(med["analysis"] + med["report.write"] + med["publish.build"], 3),
        "due_pages": extra0["due_pages"], "proposals": extra0["proposals"], "proposal_bytes": extra0["proposal_bytes"],
        "payload": {"keys": len(pay), "json_bytes": sum(v["json"] for v in pay.values()),
                    "gzip_bytes": sum(v["gzip"] for v in pay.values()),
                    "site_keys_unchanged": sum(1 for v in pay.values() if v["unchanged"]),
                    "site_keys": sum(1 for v in pay.values() if v["unchanged"] is not None),
                    "largest": sorted(([k, v["json"], v["gzip"]] for k, v in pay.items()), key=lambda x: -x[1])[:10]},
        "sql": {"distinct_statements": len(plan_rows), "executions": sum(p[1] for p in plan_rows),
                "vm_ksteps": sum(p[2] for p in plan_rows),
                "full_scan_statements": len(scans), "full_scan_executions": sum(p[1] for p in scans),
                "full_scan_vm_ksteps": sum(p[2] for p in scans),
                "full_scans_by_table": dict(Counter(t.split(" ")[0] for p in scans for t in p[3])),
                "top_full_scans": [{"runs": p[1], "vm_ksteps": p[2], "scans": p[3], "sql": p[0][:400], "plan": p[4][:300]}
                                   for p in sorted(scans, key=lambda p: -p[2])[:25]],
                "top_statements": [{"runs": p[1], "vm_ksteps": p[2], "sql": p[0][:300], "plan": p[4][:200]}
                                   for p in sorted(plan_rows, key=lambda p: -p[2])[:15]]},
        "big_tables": {k: v for k, v in sorted(sizes.items(), key=lambda x: -x[1]) if v >= args.big},
        "steps_absent": steps_absent,
    }
    print(json.dumps({k: result[k] for k in ("seconds_median", "seconds_min", "seconds_total_excl_connect",
                                             "seconds_min_total_excl_connect", "seconds_fresh_tick_cpu", "due_pages",
                                             "proposals", "proposal_bytes")}, indent=1))
    print(json.dumps({"payload": {k: v for k, v in result["payload"].items() if k != "largest"},
                      "sql": {k: v for k, v in result["sql"].items() if not k.startswith("top_")}}, indent=1))
    if steps_absent:
        print("steps absent in this build: " + ", ".join(steps_absent))
    if args.out:
        Path(args.out).write_text(json.dumps(result, indent=1), encoding="utf-8")
    if args.compare:
        old = json.loads(Path(args.compare).read_text(encoding="utf-8"))
        print(f"{'workload':32s} {'median before -> after':>26s}   {'min before -> after':>24s}")
        for k, v in med.items():
            o, ol = old["seconds_median"].get(k), (old.get("seconds_min") or {}).get(k)
            if o is not None:
                tail = f"   {ol:8.2f}s -> {low[k]:8.2f}s" if ol is not None else ""
                print(f"{k.strip():32s} {o:8.2f}s -> {v:8.2f}s ({(v - o) / o * 100 if o else 0:+4.0f}%){tail}")
        for k in ("json_bytes", "gzip_bytes"):
            print(f"payload {k:14s} {old['payload'][k]:>12,} -> {result['payload'][k]:>12,}")
        for k in ("full_scan_statements", "full_scan_executions", "full_scan_vm_ksteps", "vm_ksteps"):
            print(f"sql {k:22s} {old['sql'][k]:>12,} -> {result['sql'][k]:>12,}")
    if prof is not None:
        import pstats
        s = io.StringIO()
        pstats.Stats(prof, stream=s).sort_stats("tottime").print_stats(30)
        print(s.getvalue()[:12000])
    return result


if __name__ == "__main__":
    main()
