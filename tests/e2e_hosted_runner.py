# -*- coding: utf-8 -*-
"""End to end: the engine's own client code (engine/dashboard.py, runner.py, statebackup.py, portfolio_coord.py,
tools/coord_publish.py) against the real dashboard Functions (dashboard/tests/e2e-server.cjs: the same middleware and
handlers on node:sqlite). Two runners, the owner's PC and a hosted job, go through the failures the hosted runner is
for: a PC outage, a PC that comes back holding a stale lease, two runners claiming one command, both spending one
quota, and the state moving from one machine to the other.

Not part of the unit suite (the PC's self-update runs that, and the PC has no Node): CI runs it with
    INDEX_ENGINE_COORDINATION=off python tests/e2e_hosted_runner.py
It needs Node 22.13+ (node:sqlite) and the `cryptography` package; it prints one line per scenario and exits non-zero
on the first failure.
"""
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from engine import portfolio_coord, runner, statebackup, store  # noqa: E402
from engine.dashboard import Dashboard  # noqa: E402
import requests  # noqa: E402

RESULTS = []


def check(name, cond, detail=""):
    RESULTS.append((name, bool(cond)))
    print(f"{'PASS' if cond else 'FAIL'}  {name}{('  ' + detail) if detail else ''}")
    if not cond:
        raise SystemExit(1)


class Server:
    def __enter__(self):
        node = shutil.which("node")
        if not node:
            raise SystemExit("node is not installed")
        self.p = subprocess.Popen([node, str(ROOT / "dashboard" / "tests" / "e2e-server.cjs")], stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True)
        first = json.loads(self.p.stdout.readline())
        self.url, self.token = f"http://127.0.0.1:{first['port']}", first["token"]
        return self

    def sql(self, sql, *args):
        r = requests.post(self.url + "/__sql", json={"sql": sql, "args": list(args)}, timeout=10)
        r.raise_for_status()
        return r.json()

    def __exit__(self, *exc):
        self.p.terminate()
        self.p.wait(timeout=10)
        for f in (self.p.stdout, self.p.stderr):
            f.close()


def as_runner(rid, kind):
    return mock.patch.dict(os.environ, {"INDEX_ENGINE_RUNNER_ID": rid, "INDEX_ENGINE_RUNNER_KIND": kind})


def take(dash, rid, kind, settings):
    with as_runner(rid, kind):
        runner.CURRENT = None
        lease = runner.take(dash, settings)
    runner.CURRENT = None               # the test holds both runners' leases itself
    return lease


def main():
    with Server() as srv, mock.patch.object(runner, "log"), mock.patch.object(portfolio_coord, "log"):
        pc, hosted = Dashboard(srv.url, srv.token), Dashboard(srv.url, srv.token)
        setting = lambda k, v: srv.sql("INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES (?, ?, ?)",  # noqa: E731
                                       k, json.dumps(v), "2026-12-11T00:00:00Z")

        # 1. Today's set-up: only the PC runs.
        a = take(pc, "OWNER-PC", "pc", {})
        check("PC takes the runner lease (fence 1)", a.ok and a.fence == 1 and not a.legacy)
        b = take(hosted, "gha-1", "hosted", {})
        check("a hosted job is refused while runner_hosted is off", not b.ok and "switched off" in b.why)

        # 2. Migration stage 'standby': the hosted job is the PC's fallback, not a second runner.
        setting("runner_hosted", "standby")
        b = take(hosted, "gha-1", "hosted", {"runner_hosted": "standby"})
        check("standby: refused while the PC holds a live lease", not b.ok and "OWNER-PC" in b.why)
        a.release()
        b = take(hosted, "gha-2", "hosted", {"runner_hosted": "standby"})
        check("standby: refused between two PC ticks (inside the 30-minute grace)", not b.ok)

        # 3. PC outage: no renewal for 31 minutes.
        a = take(pc, "OWNER-PC", "pc", {"runner_hosted": "standby"})
        srv.sql("UPDATE runner_lease SET renewed_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now', '-31 minutes'), "
                "expires_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now', '-16 minutes')")
        b = take(hosted, "gha-3", "hosted", {"runner_hosted": "standby"})
        check("PC outage: the hosted job takes over with a new fence", b.ok and b.fence == a.fence + 1, f"fence {b.fence}")
        check("... and the grant names the PC as the previous holder (state handoff check)",
              (b.previous or {}).get("runner_id") == "OWNER-PC" and (b.previous or {}).get("fence") == a.fence)

        # 4. The PC comes back with its old lease.
        check("the PC's renewal is refused", a.renew() is False)
        check("... and its local gate closes (no writes, submissions or inspections)", bool(a.blocked()))
        pc.set_fence("OWNER-PC", a.fence)
        r = requests.post(srv.url + "/api/engine/alerts", json={"items": []},
                          headers={**pc.s.headers, "Content-Type": "application/json"}, timeout=10)
        events = srv.sql("SELECT event FROM runner_events WHERE event LIKE 'fence_%'")
        check("observe mode: the stale write is recorded", any(e["event"] == "fence_observed" for e in events), f"HTTP {r.status_code}")
        setting("runner_fencing", "enforce")
        r = requests.post(srv.url + "/api/engine/alerts", json={"items": []},
                          headers={**pc.s.headers, "Content-Type": "application/json"}, timeout=10)
        check("enforce mode: the stale write is refused (409)", r.status_code == 409, r.text[:80])
        c = take(pc, "OWNER-PC", "pc", {"runner_hosted": "standby"})
        check("the PC cannot take the lease back while the hosted job holds it", not c.ok)

        # 5. One queued command, two runners claiming it at once.
        srv.sql("INSERT INTO commands (created_at, kind, options) VALUES (strftime('%Y-%m-%dT%H:%M:%fZ','now'), 'run', '{}')")
        cid = srv.sql("SELECT MAX(id) AS id FROM commands")[0]["id"]
        winners = []
        for dash, rid, fence in ((hosted, "gha-3", b.fence), (pc, "OWNER-PC", a.fence)):
            dash.set_fence(rid, fence)
            try:
                if (dash.command(cid, "running") or {}).get("ok"):
                    winners.append(rid)
            except Exception as e:
                winners.append(f"error:{type(e).__name__}") if "409" not in str(e) else None
        check("duplicate claim: exactly one runner owns the command", winners == ["gha-3"], str(winners))
        row = srv.sql("SELECT status, picked_by, claim_fence, attempts FROM commands WHERE id = ?", cid)[0]
        check("... recorded with its runner, fence and attempt", row["picked_by"] == "gha-3" and row["claim_fence"] == b.fence
              and row["attempts"] == 1, str(row))

        # 6. The hosted job dies mid-command: the claim lapses, the command is retried by the next holder.
        srv.sql("UPDATE commands SET lease_until = strftime('%Y-%m-%dT%H:%M:%fZ', 'now', '-1 minutes') WHERE id = ?", cid)
        srv.sql("UPDATE runner_lease SET expires_at = strftime('%Y-%m-%dT%H:%M:%fZ', 'now', '-1 minutes')")
        requests.post(srv.url + "/__sweep", timeout=10).raise_for_status()     # the watchdog cron's sweep
        check("the lapsed claim goes back to pending", srv.sql("SELECT status FROM commands WHERE id = ?", cid)[0]["status"] == "pending")
        d = take(hosted, "gha-4", "hosted", {"runner_hosted": "standby"})
        hosted.set_fence("gha-4", d.fence)
        check("the next hosted job takes over without the grace (same kind)", d.ok and d.fence == b.fence + 1)
        check("... and re-claims the lapsed command (attempt 2)", (hosted.command(cid, "running") or {}).get("ok")
              and srv.sql("SELECT attempts FROM commands WHERE id = ?", cid)[0]["attempts"] == 2)
        check("... and closes it under its own fence", (hosted.command(cid, "done", "ok") or {}).get("ok"))

        # 7. One inspection quota for both runners (and a sibling's 300).
        runner.CURRENT = d
        try:
            hosted.quota({"action": "external", "op": "inspect", "property": "sc-domain:gearuptofit.com",
                          "day": "2026-12-11", "n": 300})
            g1 = runner.reserve("inspect", "sc-domain:gearuptofit.com", "2026-12-11", 1500, 1950)
            g2 = runner.reserve("inspect", "sc-domain:gearuptofit.com", "2026-12-11", 1500, 1950)
            check("shared quota: two reservations never exceed 1950 - 300", g1["granted"] + g2["granted"] == 1650,
                  f"{g1['granted']} + {g2['granted']}")
            check("settling returns what was not used", runner.settle(g1["id"], 10) and
                  runner.reserve("inspect", "sc-domain:gearuptofit.com", "2026-12-11", 2000, 1950)["granted"] == 1490)
        finally:
            runner.CURRENT = None

        # 8. State moves between machines: the PC's snapshot restored on the hosted runner.
        key = os.urandom(32)
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = Path(tmp) / "pc.db", Path(tmp) / "hosted" / "index_engine.db"
            db = sqlite3.connect(str(src))
            db.executescript(store.SCHEMA)
            db.executemany("INSERT INTO urls(url, site) VALUES(?, 'gearuptofit.com')",
                           [(f"https://gearuptofit.com/p{i}/",) for i in range(500)])
            db.commit()
            db.close()
            blob, meta = statebackup.snapshot(src, key=key)
            up = statebackup.upload(hosted, blob, meta)
            back, rec = statebackup.download_latest(pc)
            check("snapshot uploaded encrypted and read back byte for byte", back == blob and rec["generation"] == up["generation"])
            statebackup.restore_bytes(back, key, dst)
            db = sqlite3.connect(str(dst))
            n = db.execute("SELECT COUNT(*) FROM urls").fetchone()[0]
            db.close()
            check("restored on the other machine: same rows, integrity ok", n == 500)
            check("the snapshot is ciphertext (no page address readable in it)", b"gearuptofit" not in blob)

        # 9. Coordination claims: published by the engine, served to the workflow, readable by the siblings.
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        db.executescript(store.SCHEMA)
        for sql in store.MIGRATIONS:
            try:
                db.execute(sql)
            except sqlite3.OperationalError:
                pass
        db.execute("INSERT INTO urls(url, site, kind, in_sitemap) VALUES('https://gearuptofit.com/a/', 'gearuptofit.com', 'post', 1)")
        db.execute("INSERT INTO gsc_history(url, inspected_at, coverage) VALUES('https://gearuptofit.com/a/', "
                   "strftime('%Y-%m-%dT%H:%M:%S+00:00','now'), 'Crawled - currently not indexed')")
        db.execute("INSERT INTO submissions(url, channel, submitted_at, http_status) VALUES('https://gearuptofit.com/a/', "
                   "'indexnow', strftime('%Y-%m-%dT%H:%M:%S+00:00','now'), 200)")
        sent = portfolio_coord.publish(db, hosted, ["gearuptofit.com"], force=True)
        check("claims uploaded to the dashboard", sent == 1)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"DASHBOARD_URL": srv.url, "ENGINE_TOKEN": srv.token}):
            sys.path.insert(0, str(ROOT / "tools"))
            import coord_publish
            coord_publish.main(tmp)
            doc = json.loads((Path(tmp) / "gearuptofit.com.json").read_text())
            check("the workflow writes data/coord/gearuptofit.com.json", doc["schema"] == "portfolio-coord/1"
                  and {c["kind"] for c in doc["claims"]} == {"inspect", "indexnow"})
            aeo = os.environ.get("AEO_REPO")
            if aeo and Path(aeo, "aeo", "coord.py").exists():
                sys.path.insert(0, aeo)
                from aeo import coord as aeo_coord
                claims, covers, usage = aeo_coord.parse_coord((Path(tmp) / "gearuptofit.com.json").read_text(),
                                                              "douphealth/index-engine", "gearuptofit.com")
                check("AEO Optimization's own parser reads it", len(claims) == 2 and covers == {"bing", "edit", "indexnow", "inspect"})
        r = requests.get(srv.url + "/api/engine/coord", timeout=10)
        check("the claims endpoint needs the engine token", r.status_code == 401)

    print(f"\n{sum(ok for _, ok in RESULTS)} of {len(RESULTS)} end-to-end checks passed")


if __name__ == "__main__":
    main()
