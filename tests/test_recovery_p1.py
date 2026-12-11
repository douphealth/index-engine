"""Recovery directive P1: recovery-first queue, index-transition measurement and the read-only runtime report."""
import datetime as dt
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from engine import config, recovery_queue, runtime, store, transitions

S = "plants.test"
UTC = dt.timezone.utc
NOW = dt.datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


def iso(days=0):
    return (NOW - dt.timedelta(days=days)).isoformat(timespec="seconds")


def new_db(path=":memory:"):
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.executescript(store.SCHEMA)
    for m in store.MIGRATIONS:
        try:
            db.execute(m)
        except sqlite3.OperationalError:
            pass
    return db


def U(p):
    return f"https://{S}/{p}/"


def page(db, p, coverage="Crawled - currently not indexed", inspected=3, checked=2, eq_clicks=0, eq_impr=0, links=None,
         status=200, noindex=0, canonical="self"):
    url = U(p)
    db.execute("INSERT INTO urls(url, site, kind, in_sitemap) VALUES(?,?,'post',1)", (url, S))
    db.execute("INSERT INTO audits(url, checked_at, status, hops, noindex, robots_google, robots_bing, canonical_state, words) "
               "VALUES(?,?,?,0,?,1,1,?,800)", (url, iso(checked), status, noindex, canonical))
    if coverage:
        db.execute("INSERT INTO gsc(url, inspected_at, coverage) VALUES(?,?,?)", (url, iso(inspected), coverage))
    if eq_clicks or eq_impr:
        db.execute("INSERT INTO page_equity(url, site, clicks, impr) VALUES(?,?,?,?)", (url, S, eq_clicks, eq_impr))
    if links is not None:
        db.execute("INSERT INTO inbound_links(url, site, links, at) VALUES(?,?,?,?)", (url, S, links, iso(3)))
    return url


class Queue(unittest.TestCase):
    def setUp(self):
        self.db = new_db()

    def test_only_valuable_excluded_urls_enter_ranked_by_recoverable_history(self):
        winner = page(self.db, "winner", eq_clicks=30, eq_impr=4000)
        linked = page(self.db, "linked", links=4)
        page(self.db, "worthless")                                                     # no history, no links
        page(self.db, "indexed", coverage="Submitted and indexed", eq_clicks=50)
        blocked = page(self.db, "blocked", coverage=None, noindex=1, eq_impr=500)
        rows = recovery_queue.candidates(self.db, S, now=NOW)
        self.assertEqual([x["url"] for x in rows], [winner, linked, blocked])
        w = rows[0]
        self.assertEqual((w["rank"], w["owner"], w["confidence"]), (1, "engine", "high"))
        self.assertIn("crawled, not indexed", w["reason"])
        self.assertIn("two inspections", w["success"])
        b = rows[2]
        self.assertEqual(b["owner"], "owner")
        self.assertIn("intentional noindex is kept", b["action"])

    def test_old_evidence_lowers_confidence_and_sets_the_next_check(self):
        page(self.db, "old", inspected=40, checked=30, eq_clicks=3)
        x = recovery_queue.candidates(self.db, S, now=NOW)[0]
        self.assertEqual(x["confidence"], "low")
        self.assertEqual(x["evidence_at"], iso(40))
        self.assertEqual(x["next_check"], (NOW - dt.timedelta(days=40) + dt.timedelta(days=config.REINSPECT_DAYS["crawled"]))
                         .isoformat(timespec="seconds"))

    def test_owner_ignored_urls_never_enter(self):
        u = page(self.db, "ignored", eq_clicks=10)
        self.db.execute("INSERT INTO owner_state(url, site, ignored) VALUES(?,?,1)", (u, S))
        self.assertEqual(recovery_queue.candidates(self.db, S, now=NOW), [])

    def test_build_persists_every_field(self):
        page(self.db, "winner", eq_clicks=30)
        recovery_queue.build(self.db, S, now=NOW)
        r = dict(self.db.execute("SELECT * FROM recovery_items").fetchone())
        for k in ("reason", "confidence", "evidence_at", "action", "dependency", "owner", "next_check", "success", "score"):
            self.assertTrue(r[k], k)

    def test_recovery_checks_take_every_third_inspection_slot(self):
        rest = [f"n{i}" for i in range(6)] + ["r1", "r2"]
        out = recovery_queue.interleave(rest, ["r2", "r1", "gone"])
        self.assertEqual(out, ["r2", "n0", "n1", "r1", "n2", "n3", "n4", "n5"])
        self.assertEqual(sorted(out), sorted(rest))

    def test_cohort_pairs_matched_controls_deterministically_and_saves_only_when_asked(self):
        for i in range(8):
            page(self.db, f"p{i}", eq_impr=200 + i)
        a = recovery_queue.cohort(self.db, S, n=3, now=NOW)
        b = recovery_queue.cohort(self.db, S, n=3, now=NOW)
        self.assertEqual(a, b)
        self.assertEqual((len(a["treated"]), len(a["control"])), (3, 3))
        self.assertFalse(set(a["treated"]) & set(a["control"]))
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM experiment").fetchone()[0], 0)
        recovery_queue.cohort(self.db, S, n=3, now=NOW, save=True)
        arms = dict(self.db.execute("SELECT arm, COUNT(*) FROM experiment WHERE kind='recovery_cohort' GROUP BY arm").fetchall())
        self.assertEqual(arms, {"treat": 3, "hold": 3})


class Transitions(unittest.TestCase):
    def setUp(self):
        self.db = new_db()

    def verdicts(self, url, *pairs):
        for days, cov in pairs:
            self.db.execute("INSERT INTO gsc_history(url, inspected_at, coverage) VALUES(?,?,?)", (url, iso(days), cov))

    def test_outcomes_denominator_persistence_and_reversals(self):
        C, I = "Crawled - currently not indexed", "Submitted and indexed"
        kept = page(self.db, "kept", coverage=None)
        self.verdicts(kept, (40, C), (20, I), (10, I))
        fresh = page(self.db, "fresh", coverage=None)
        self.verdicts(fresh, (40, C), (5, I))
        back = page(self.db, "back", coverage=None)
        self.verdicts(back, (40, C), (20, I), (10, C))
        stuck = page(self.db, "stuck", coverage=None)
        self.verdicts(stuck, (40, C), (10, C))
        was = page(self.db, "was", coverage=None)
        self.verdicts(was, (40, I), (10, I))                                              # not in the baseline
        never = page(self.db, "never", coverage=None)                                     # never inspected: not counted
        blocked = page(self.db, "blocked", coverage=None, noindex=1)
        self.verdicts(blocked, (40, C), (20, I), (10, I))                                 # not eligible
        self.db.execute("INSERT INTO submissions(url, channel, submitted_at, http_status) VALUES(?,?,?,200)",
                        (stuck, "indexnow", iso(15)))
        r = transitions.report(self.db, S, iso(30), now=NOW)
        self.assertEqual(r["baseline_not_indexed"], 4)
        self.assertEqual((r["persistent"], r["unconfirmed"], r["reversed"], r["no_change"]), (1, 1, 1, 1))
        self.assertEqual(r["transitions"], 2)
        self.assertEqual(r["rate"], 0.5)
        self.assertEqual(r["urls"]["persistent"][0], {"url": kept, "observed_at": iso(20)})
        self.assertEqual(r["not_indexation"]["submissions_accepted"], {"indexnow": 1})     # reported, never counted
        self.assertNotIn(never, str(r["urls"]))

    def test_by_cohort(self):
        C, I = "Crawled - currently not indexed", "Submitted and indexed"
        t, h = page(self.db, "t", coverage=None), page(self.db, "h", coverage=None)
        self.verdicts(t, (40, C), (20, I), (10, I))
        self.verdicts(h, (40, C), (10, C))
        self.db.executemany("INSERT INTO experiment(kind, site, url, arm, since, state) VALUES('recovery_cohort',?,?,?,?,?)",
                            [(S, t, "treat", iso(30), "crawled"), (S, h, "hold", iso(30), "crawled")])
        r = transitions.report(self.db, S, iso(30), now=NOW)
        self.assertEqual(r["by_cohort"]["treat"]["persistent"], 1)
        self.assertEqual(r["by_cohort"]["hold"]["none"], 1)


class Runtime(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "e.db"
        db = new_db(str(self.path))
        db.execute("INSERT INTO ticks(at, outcome, ms) VALUES(?,?,?)", (iso(0), "idle", 40))
        db.execute("INSERT INTO local_runs(started_at, finished_at, status, trigger, stage) VALUES(?,?,?,?,?)",
                   (iso(0.5), iso(0.4), "ok", "scheduled", "submit"))
        db.execute("INSERT INTO run_stages(run_id, stage, started_at, finished_at, status) VALUES(1,'audit',?,?,'ok')",
                   (iso(0.5), iso(0.45)))
        db.commit()
        db.close()
        for p in (mock.patch.object(config, "INTERVENTIONS_DIR", Path(self.tmp.name) / "shared"),
                  mock.patch.dict(os.environ, {"INDEX_ENGINE_COORDINATION": "enforce"})):
            p.start()
            self.addCleanup(p.stop)

    def test_read_only_and_says_what_needs_attention(self):
        before = self.path.stat().st_mtime_ns
        db = runtime._ro(self.path)
        r = runtime.report(db, now=NOW, sites=[])
        db.close()
        self.assertEqual(self.path.stat().st_mtime_ns, before)
        self.assertEqual(r["heartbeat"]["minutes_ago"], 0.0)
        self.assertEqual(r["last_run_stages"][0]["stage"], "audit")
        self.assertEqual(r["verdict"], "attention")                                       # the shared folder is missing
        self.assertTrue(any("coordination enforced" in s for s in r["stale"]))
        self.assertFalse((Path(self.tmp.name) / "shared").exists())                       # nothing was created
        ro = runtime._ro(self.path)
        self.addCleanup(ro.close)                                     # Windows cannot delete a file still open
        with self.assertRaises(sqlite3.OperationalError):
            ro.execute("CREATE TABLE x(y)")

    def test_a_silent_scheduler_is_reported(self):
        db = runtime._ro(self.path)
        self.addCleanup(db.close)
        r = runtime.report(db, now=NOW + dt.timedelta(hours=2), sites=[])
        self.assertTrue(any("no tick for" in s for s in r["stale"]))

    def test_no_database_is_unknown_not_fine(self):
        self.assertEqual(runtime.run(Path(self.tmp.name) / "missing.db"), 2)


if __name__ == "__main__":
    unittest.main()
