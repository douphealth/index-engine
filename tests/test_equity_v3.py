"""Index Engine 3.0 regressions: search equity (false recovery, stale evidence, redirects/canonicals, transient errors),
immutable coverage-aware history, and parallel resumable probes with host backoff."""
import datetime as dt
import sqlite3
import time
import unittest

from engine import alerts, equity, store

S = "site.example"
UTC = dt.timezone.utc


def new_db():
    db = sqlite3.connect(":memory:", check_same_thread=False)
    db.row_factory = sqlite3.Row
    db.executescript(store.SCHEMA)
    for sql in store.MIGRATIONS:
        try:
            db.execute(sql)
        except sqlite3.OperationalError:
            pass
    return db


def U(p):
    return f"https://{S}/{p}/" if p else f"https://{S}/"


def ago(days):
    return (dt.datetime.now(UTC) - dt.timedelta(days=days)).isoformat(timespec="seconds")


def audit(db, url, status=200, hops=0, final=None, noindex=0, canonical_state="self", canonical=None, error=None, at=None):
    db.execute("INSERT OR REPLACE INTO audits(url, checked_at, status, hops, final_url, noindex, noindex_src, canonical, "
               "canonical_state, robots_google, error) VALUES(?,?,?,?,?,?,?,?,?,1,?)",
               (url, at or ago(1), status, hops, final or url, noindex, "meta" if noindex else None, canonical,
                canonical_state, error))


def equity_page(db, path, clicks=0, impr=500, pos=5.0):
    db.execute("INSERT OR REPLACE INTO page_equity(url, site, clicks, impr, pos) VALUES(?,?,?,?,?)",
               (U(path), S, clicks, impr, pos))


def probe_row(db, url, **kw):
    rec = {"status": 200, "final_url": url, "hops": 0, "noindex": 0, "noindex_src": None, "canonical": None,
           "canonical_state": "self", "error": None, "at": ago(0)}
    rec.update(kw)
    db.execute("INSERT OR REPLACE INTO equity_probe(url, site, status, final_url, hops, noindex, noindex_src, canonical, "
               "canonical_state, error, at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
               (url, S, rec["status"], rec["final_url"], rec["hops"], rec["noindex"], rec["noindex_src"], rec["canonical"],
                rec["canonical_state"], rec["error"], rec["at"]))


def raise_for(db):
    equity.raise_alerts(db, {S: equity.check(db, S)})
    return db.execute("SELECT id FROM alerts WHERE kind='equity_at_risk' AND resolved_at IS NULL").fetchall()


class FalseRecoveryTests(unittest.TestCase):
    def test_server_error_after_alert_is_not_recovery(self):
        db = new_db()
        equity_page(db, "keto")
        audit(db, U("keto"), noindex=1)
        self.assertEqual(len(raise_for(db)), 1)
        audit(db, U("keto"), status=503, at=ago(0))
        alerts.resolve_cleared(db)
        self.assertEqual(len(db.execute("SELECT id FROM alerts WHERE resolved_at IS NULL").fetchall()), 1)

    def test_failed_fetch_is_not_recovery(self):
        db = new_db()
        equity_page(db, "keto")
        audit(db, U("keto"), noindex=1)
        raise_for(db)
        audit(db, U("keto"), status=None, error="ConnectTimeout", at=ago(0))
        alerts.resolve_cleared(db)
        self.assertEqual(len(db.execute("SELECT id FROM alerts WHERE resolved_at IS NULL").fetchall()), 1)

    def test_evidence_older_than_the_alert_cannot_clear_it(self):
        db = new_db()
        equity_page(db, "keto")
        audit(db, U("keto"), noindex=1)
        raise_for(db)
        probe_row(db, U("keto"), at=ago(5))       # a clean answer from before the alert
        alerts.resolve_cleared(db)
        self.assertEqual(len(db.execute("SELECT id FROM alerts WHERE resolved_at IS NULL").fetchall()), 1)

    def test_fresh_clean_answer_clears(self):
        db = new_db()
        equity_page(db, "keto")
        audit(db, U("keto"), noindex=1)
        raise_for(db)
        time.sleep(1.1)
        audit(db, U("keto"), at=dt.datetime.now(UTC).isoformat(timespec="seconds"))
        self.assertEqual(alerts.resolve_cleared(db), 1)


class EvidenceSelectionTests(unittest.TestCase):
    def test_newer_probe_beats_stale_audit(self):
        db = new_db()
        equity_page(db, "a")
        audit(db, U("a"), noindex=1, at=ago(30))
        probe_row(db, U("a"), at=ago(0))
        self.assertEqual(equity.check(db, S), [])

    def test_stale_audit_is_queued_for_a_live_read(self):
        db = new_db()
        equity_page(db, "a")
        audit(db, U("a"), noindex=1, at=ago(30))
        self.assertIn(U("a"), [u for u, _site in equity.due_probes(db, S)])

    def test_unverified_states_are_not_reported_as_lost(self):
        db = new_db()
        equity_page(db, "a")
        audit(db, U("a"), status=429)
        self.assertEqual(equity.check(db, S), [])


class DetectionTests(unittest.TestCase):
    def test_redirect_offsite_and_broken_chain_and_canonical(self):
        db = new_db()
        for p in ("off", "chain", "canon", "merged"):
            equity_page(db, p)
        audit(db, U("off"), hops=1, final="https://elsewhere.example/x/")
        audit(db, U("chain"), status=404, hops=2, final=U("gone-for-good"))
        audit(db, U("canon"), canonical_state="other", canonical=U("other"))
        audit(db, U("merged"), hops=1, final=U("better"))                   # a merge into a live page: kept
        audit(db, U("better"))
        got = {i["url"]: i["state"] for i in equity.check(db, S)}
        self.assertEqual(got, {U("off"): "redirect_offsite", U("chain"): "gone", U("canon"): "canonical_other"})

    def test_redirect_into_a_noindexed_page_is_lost(self):
        db = new_db()
        equity_page(db, "m")
        audit(db, U("m"), hops=1, final=U("target"))
        audit(db, U("target"), noindex=1)
        self.assertEqual([i["state"] for i in equity.check(db, S)], ["redirect_broken"])


class Rec(dict):
    pass


def fake_fetch(answers, calls=None, delay=0.0):
    def fetch(url, rp, prior=None):
        if calls is not None:
            calls.append(url)
        if delay:
            time.sleep(delay)
        a = dict(answers.get(url) or {"status": 200})
        rec = {"url": url, "checked_at": dt.datetime.now(UTC).isoformat(timespec="seconds"), "status": a.get("status"),
               "final_url": a.get("final_url", url), "hops": a.get("hops", 0), "noindex": a.get("noindex", 0),
               "noindex_src": "meta" if a.get("noindex") else None, "canonical": None,
               "canonical_state": a.get("canonical_state", "self"), "error": a.get("error")}
        if a.get("hold"):
            rec["hold"] = a["hold"]
        return rec
    return fetch


class ProbeQueueTests(unittest.TestCase):
    def test_transient_failure_is_retried_soon_not_in_a_week(self):
        db = new_db()
        equity_page(db, "a")
        equity.probe_all(db, [S], fetch=fake_fetch({U("a"): {"status": None, "error": "ConnectTimeout"}}))
        q = db.execute("SELECT attempts, next_at FROM equity_queue WHERE url=?", (U("a"),)).fetchone()
        self.assertEqual(q["attempts"], 1)
        wait_h = (dt.datetime.fromisoformat(q["next_at"]) - dt.datetime.now(UTC)).total_seconds() / 3600
        self.assertLess(wait_h, 3)

    def test_host_backoff_stops_a_site_that_asks_to_come_back(self):
        db = new_db()
        for i in range(10):
            equity_page(db, f"p{i}", impr=1000 - i)
        calls = []
        equity.probe_all(db, [S], fetch=fake_fetch({U("p0"): {"status": 503, "hold": 3600}}, calls))
        self.assertEqual(calls, [U("p0")])
        self.assertTrue(equity.host_backed_off(db, S))
        calls.clear()
        equity.probe_all(db, [S], fetch=fake_fetch({}, calls))
        self.assertEqual(calls, [])                                        # still backed off: nothing asked

    def test_queue_resumes_where_the_last_run_stopped(self):
        db = new_db()
        for i in range(6):
            equity_page(db, f"p{i}", impr=1000 - i)
        calls = []
        equity.probe_all(db, [S], fetch=fake_fetch({}, calls), limit=3)
        equity.probe_all(db, [S], fetch=fake_fetch({}, calls), limit=3)
        self.assertEqual(sorted(calls), sorted(U(f"p{i}") for i in range(6)))
        self.assertEqual(len(set(calls)), 6)

    def test_sites_are_probed_in_parallel(self):
        db = new_db()
        sites = [f"s{i}.example" for i in range(4)]
        for s in sites:
            for j in range(3):
                db.execute("INSERT INTO page_equity(url, site, clicks, impr) VALUES(?,?,0,500)", (f"https://{s}/p{j}/", s))
        t0 = time.time()
        equity.probe_all(db, sites, fetch=fake_fetch({}, delay=0.15))
        took = time.time() - t0
        self.assertLess(took, 4 * 3 * 0.15 * 0.6)                          # well under the sequential 1.8 s


class HistoryTests(unittest.TestCase):
    class G:
        def __init__(self, rows):
            self.rows = rows

        def search_pages(self, prop, start, end, final=False):
            return self.rows

    def rows(self, n, impr=100):
        return [{"keys": [U(f"p{i}")], "clicks": 1, "impressions": impr, "position": 5.0} for i in range(n)]

    def test_snapshots_are_kept_and_never_rewritten(self):
        db = new_db()
        equity.pull(db, self.G(self.rows(5)), {S: "p"}, force=True, today=dt.date(2026, 12, 1))
        equity.pull(db, self.G(self.rows(6)), {S: "p"}, force=True, today=dt.date(2026, 12, 8))
        snaps = db.execute("SELECT id, status, rows, method FROM equity_snapshots ORDER BY id").fetchall()
        self.assertEqual([(s["status"], s["rows"]) for s in snaps], [("superseded", 5), ("current", 6)])
        self.assertEqual(db.execute("SELECT COUNT(*) FROM equity_rows WHERE snapshot_id=?", (snaps[0]["id"],)).fetchone()[0], 5)
        self.assertEqual(snaps[1]["method"], equity.METHOD)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM page_equity WHERE site=?", (S,)).fetchone()[0], 6)

    def test_implausible_collapse_is_rejected_and_current_kept(self):
        db = new_db()
        equity.pull(db, self.G(self.rows(50)), {S: "p"}, force=True, today=dt.date(2026, 12, 1))
        equity.pull(db, self.G(self.rows(1, impr=1)), {S: "p"}, force=True, today=dt.date(2026, 12, 8))
        snaps = [s["status"] for s in db.execute("SELECT status FROM equity_snapshots ORDER BY id")]
        self.assertEqual(snaps, ["current", "rejected"])
        self.assertEqual(db.execute("SELECT COUNT(*) FROM page_equity WHERE site=?", (S,)).fetchone()[0], 50)

    def test_coverage_is_recorded_and_shown(self):
        db = new_db()
        db.executemany("INSERT INTO traffic_daily(site, day, src, clicks, impr) VALUES(?,?,?,?,?)",
                       [(S, "2026-06-01", "google", 0, 3), (S, "2026-06-02", "google", 1, 9)])
        equity.pull(db, self.G(self.rows(2)), {S: "p"}, force=True, today=dt.date(2026, 12, 9))
        s = db.execute("SELECT coverage_start, start FROM equity_snapshots").fetchone()
        self.assertEqual(s["coverage_start"], "2026-06-01")
        audit(db, U("p0"), noindex=1)
        item = equity.check(db, S)[0]
        self.assertIn("since Jun 2026", equity._detail(item))


if __name__ == "__main__":
    unittest.main()
