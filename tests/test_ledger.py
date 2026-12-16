"""Action ledger (engine/ledger.py): one row per change, its baseline, and (later) its measured outcomes."""
import datetime as dt
import json
import sqlite3
import unittest
from unittest.mock import patch

from engine import alerts, cleanup, crawl, holdout, ledger, results, store

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
SITE = "plants.test"


def mkdb():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript(store.SCHEMA)
    for sql in store.MIGRATIONS:
        try:
            db.execute(sql)
        except sqlite3.OperationalError:
            pass
    db.executescript(crawl.SCHEMA)
    return db


def at(days=0, hours=0, base=NOW):
    return (base - dt.timedelta(days=days, hours=hours)).isoformat(timespec="seconds")


def page(n):
    return f"https://{SITE}/p{n}/"


class LedgerCase(unittest.TestCase):
    def setUp(self):
        self.db = mkdb()
        self.addCleanup(self.db.close)
        for patcher in (patch.object(ledger, "log"), patch.object(results, "log")):
            patcher.start()
            self.addCleanup(patcher.stop)

    def link(self, op, url, when, status="applied", auto=None):
        self.db.execute("INSERT INTO link_ops(id, site, source, target, anchor, status, applied_at) "
                        "VALUES(?,?,?,?,?,?,?)", (op, SITE, page(999), url, "a", status, when))
        if auto is not None:
            self.db.execute("INSERT INTO link_auto(id, auto) VALUES(?,?)", (op, auto))

    def cleanup(self, op, url, when, auto, status="applied"):
        self.db.execute("INSERT INTO cleanup_ops(id, site, url, status, applied_at, auto) VALUES(?,?,?,?,?,?)",
                        (op, SITE, url, status, when, auto))

    def inspected(self, url, when, coverage):
        self.db.execute("INSERT INTO gsc_history VALUES(?,?,?)", (url, when, coverage))
        self.db.execute("INSERT OR IGNORE INTO urls(url, site) VALUES(?,?)", (url, SITE))

    def traffic(self, i, log, kind="link", stored_log=True):
        import math
        cell = {"impr_lift": round(math.expm1(log), 3), "clicks_lift": round(math.expm1(log), 3), "pos_change": -1.0,
                "before_impr": 50, "after_impr": 60, "n_c": 5, "site_swing": False}
        if stored_log:
            cell.update(impr_log=log, clicks_log=log)
        self.db.execute("INSERT INTO action_ledger(id, kind, site, url, executed_at, actor, status, lead_id, baseline, "
                        "baseline_src, outcomes) VALUES(?,?,?,?,?,'unknown','live',?,?,'captured',?)",
                        (f"{kind}:{i}", kind, SITE, page(i), when(i), f"{kind}:{i}", json.dumps({"google": {"state": "indexed"}}),
                         json.dumps({"28": {"google": cell}})))

    def rows(self, kind=None):
        sql = "SELECT * FROM action_ledger" + (" WHERE kind=?" if kind else "") + " ORDER BY executed_at, id"
        return [dict(r) for r in self.db.execute(sql, (kind,) if kind else ())]


class SyncTests(LedgerCase):
    def test_three_link_ops_on_two_pages_give_three_rows_and_two_leads(self):
        self.link("a", page(1), at(20))
        self.link("b", page(1), at(10))
        self.link("c", page(2), at(5))
        self.assertEqual(ledger.sync(self.db, NOW)["new"], 3)
        rows = self.rows("link")
        self.assertEqual(len(rows), 3)
        self.assertEqual({r["lead_id"] for r in rows}, {"link:a", "link:c"})
        self.assertEqual(rows[1]["lead_id"], "link:a")              # the second link to p1 is folded into the first
        self.assertEqual({r["actor"] for r in rows}, {"unknown"})   # links applied before link_auto existed

    def test_a_link_after_the_lead_window_starts_a_new_lead(self):
        self.link("a", page(1), at(70))
        self.link("b", page(1), at(5))
        ledger.sync(self.db, NOW)
        self.assertEqual([r["lead_id"] for r in self.rows("link")], ["link:a", "link:b"])

    def test_actors_of_cleanups_and_prunes(self):
        self.cleanup("x", page(1), at(3), 1)
        self.cleanup("y", page(2), at(3), 0)
        self.db.execute("INSERT INTO prune_ops(id, site, url, action, status, applied_at) VALUES('n', ?, ?, 'noindex', "
                        "'applied', ?)", (SITE, page(3), at(2)))
        self.db.execute("INSERT INTO prune_ops(id, site, url, action, target, status, applied_at) VALUES('r', ?, ?, "
                        "'redirect', ?, 'applied', ?)", (SITE, page(4), page(5), at(2)))
        ledger.sync(self.db, NOW)
        got = {r["id"]: (r["kind"], r["actor"]) for r in self.rows()}
        self.assertEqual(got, {"cleanup:x": ("cleanup", "engine-auto"), "cleanup:y": ("cleanup", "owner-approved"),
                               "prune_noindex:n": ("prune_noindex", "owner-approved"),
                               "prune_redirect:r": ("prune_redirect", "owner-approved")})

    def test_an_unmarked_request_is_kept_as_withdrawn(self):
        self.db.execute("INSERT INTO owner_state(url, site, requested_at) VALUES(?,?,?)", (page(1), SITE, "2026-12-02T14:56:44.075Z"))
        ledger.sync(self.db, NOW)
        (row,) = self.rows("request")
        self.assertTrue(row["id"].startswith("request:"))
        self.assertEqual((row["actor"], row["status"], row["executed_at"]), ("owner", "live", "2026-12-02T14:56:44+00:00"))
        # the dashboard pull rebuilds owner_state; the owner unmarked the page
        self.db.execute("DELETE FROM owner_state")
        self.db.execute("INSERT INTO owner_state(url, site, ignored, requested_at) VALUES(?,?,0,NULL)", (page(1), SITE))
        self.assertEqual(ledger.sync(self.db, NOW + dt.timedelta(hours=1))["withdrawn"], 1)
        (row,) = self.rows("request")
        self.assertEqual(row["status"], "withdrawn")
        self.assertEqual(row["undone_at"], at(-1 / 24))

    def test_undone_at_is_set_once(self):
        self.link("a", page(1), at(5))
        ledger.sync(self.db, NOW)
        self.db.execute("UPDATE link_ops SET status='undone' WHERE id='a'")
        self.assertEqual(ledger.sync(self.db, NOW)["undone"], 1)
        first = self.rows()[0]["undone_at"]
        self.assertEqual(first, at(0))
        self.assertEqual(ledger.sync(self.db, NOW + dt.timedelta(days=2))["undone"], 0)
        self.assertEqual(self.rows()[0]["undone_at"], first)
        self.assertEqual(self.rows()[0]["status"], "undone")

    def test_a_second_sync_inserts_nothing(self):
        self.link("a", page(1), at(5))
        self.cleanup("x", page(2), at(3), 1)
        self.db.execute("INSERT INTO owner_state(url, site, requested_at) VALUES(?,?,?)", (page(3), SITE, at(1)))
        self.assertEqual(ledger.sync(self.db, NOW), {"new": 3, "undone": 0, "withdrawn": 0})
        self.assertEqual(ledger.sync(self.db, NOW), {"new": 0, "undone": 0, "withdrawn": 0})
        self.assertEqual(len(self.rows()), 3)

    def test_a_fresh_change_is_captured_and_an_old_one_reconstructed(self):
        fresh, old = page(1), page(2)
        for u in (fresh, old):
            self.inspected(u, at(20), "Discovered - currently not indexed")
        self.inspected(old, at(5), "Submitted and indexed")             # after the change: not its baseline
        self.db.execute("INSERT INTO gsc(url, inspected_at, coverage, last_crawl) VALUES(?,?,?,?)",
                        (fresh, at(20), "Discovered - currently not indexed", None))
        self.db.execute("INSERT INTO triage(url, site, bucket, flags, odds) VALUES(?,?,?,?,?)",
                        (fresh, SITE, "DISCOVERED_NOT_INDEXED", "", 0.31))
        self.db.execute("INSERT INTO page_trend(url, site, g_now, g_prev) VALUES(?,?,?,?)", (fresh, SITE, 4, 2))
        for i in range(10, 50):                                         # comparable pages, nearest odds first
            u = page(i)
            self.db.execute("INSERT INTO gsc(url, coverage) VALUES(?,?)", (u, "Discovered - currently not indexed"))
            self.db.execute("INSERT INTO triage(url, site, bucket, odds) VALUES(?,?,?,?)",
                            (u, SITE, "DISCOVERED_NOT_INDEXED", 0.31 + (i - 10) * 0.01))
        self.db.execute("INSERT INTO gsc(url, coverage) VALUES(?,?)", (page(60), "Submitted and indexed"))
        self.db.execute("INSERT INTO triage(url, site, bucket, odds) VALUES(?,?,?,?)", (page(60), SITE, "INDEXED", 0.31))
        self.link("new", fresh, at(hours=1))
        self.link("old", old, at(10))
        ledger.sync(self.db, NOW)
        rows = {r["url"]: r for r in self.rows()}
        new, prev = rows[fresh], rows[old]
        self.assertEqual(new["baseline_src"], "captured")
        b = json.loads(new["baseline"])
        self.assertEqual(b["google"]["state"], "discovered")
        self.assertEqual(b["triage"]["odds"], 0.31)
        self.assertEqual((b["trend"]["g_now"], b["trend"]["g_prev"]), (4, 2))
        self.assertEqual(len(b["controls"]), ledger.MAX_CONTROLS)
        self.assertEqual(b["controls"][0], [page(10), 0.31])            # nearest by odds
        self.assertNotIn(page(60), [c[0] for c in b["controls"]])       # another Google state is no control
        self.assertEqual(b["captured_at"], at(0))
        self.assertEqual(prev["baseline_src"], "reconstructed")
        rb = json.loads(prev["baseline"])
        self.assertEqual(rb["google"]["state"], "discovered")           # the state at t, not today's
        self.assertNotIn("controls", rb)
        # a discovered page: index at t+7+9, refetch at t+7, Google traffic at t+31: the refetch reading is due first
        self.assertEqual(new["next_due"], at(-7, 1))


class FakeGSC:
    """search_pages answers per window: before = a window ending before the change day, after = the others."""

    def __init__(self, day, before, after):
        self.day, self.before, self.after, self.calls = day, before, after, 0

    def search_pages(self, prop, start, end, final=False):
        self.calls += 1
        data = self.before if end < self.day else self.after
        return [{"keys": [u], "clicks": c, "impressions": i, "position": p} for u, (c, i, p) in data.items()]


T0 = NOW - dt.timedelta(days=60)


def when(days, base=T0):
    return (base + dt.timedelta(days=days)).isoformat(timespec="seconds")


CRAWLED, INDEXED, UNKNOWN = "Crawled - currently not indexed", "Submitted and indexed", "URL is unknown to Google"


class OutcomeTests(LedgerCase):
    """A link applied 60 days ago (reconstructed baseline) on a page Google had crawled but not indexed."""

    def setUp(self):
        super().setUp()
        self.inspected(page(1), when(-5), CRAWLED)
        self.link("a", page(1), when(0))

    def controls(self, n, later=CRAWLED, at=30):
        for i in range(10, 10 + n):
            self.inspected(page(i), when(-5), CRAWLED)
            self.inspected(page(i), when(at), later)

    def outcome(self, h="28", metric="index"):
        ledger.sync(self.db, NOW)
        ledger.measure(self.db, now=NOW)
        row = self.db.execute("SELECT outcomes FROM action_ledger WHERE id='link:a'").fetchone()
        return json.loads(row["outcomes"]).get(h, {}).get(metric)

    def test_the_first_look_after_the_horizon_decides_not_any_look(self):
        self.controls(6)
        self.inspected(page(1), when(20), INDEXED)                  # indexed in between...
        self.inspected(page(1), when(30), CRAWLED)                  # ...but not at the first look after t+28
        self.assertEqual(self.outcome(), {"y": 0, "c": 0.0, "n_c": 6, "match": "site+state"})

    def test_the_reverse_counts_as_indexed(self):
        self.controls(6)
        self.inspected(page(1), when(20), CRAWLED)
        self.inspected(page(1), when(30), INDEXED)
        self.assertEqual(self.outcome()["y"], 1)

    def test_a_control_with_its_own_change_is_dropped_and_too_few_is_a_skip(self):
        self.controls(6)
        self.inspected(page(1), when(30), INDEXED)
        self.cleanup("x", page(10), when(3), 1)                     # a change inside [t-30d, t+28]: no control
        self.assertEqual(self.outcome()["n_c"], 5)
        self.cleanup("y", page(11), when(-20), 1)
        self.db.execute("UPDATE action_ledger SET outcomes='{}', next_due=? WHERE id='link:a'", (when(1),))
        self.assertEqual(self.outcome(), {"skip": "too few comparable pages"})

    def test_due_dates_follow_googles_reinspection_interval(self):
        t = T0
        due = {s: [d for h, m, d in ledger._pending("link", t, {"google": {"state": s}}, {}) if (h, m) == (28, "index")][0]
               for s in ("unknown", "discovered", "crawled")}
        self.assertEqual(due["unknown"], t + dt.timedelta(days=37))
        self.assertEqual(due["discovered"], t + dt.timedelta(days=37))
        self.assertEqual(due["crawled"], t + dt.timedelta(days=44))
        self.controls(6)
        self.inspected(page(1), when(30), INDEXED)
        ledger.sync(self.db, NOW)
        outcomes = lambda: json.loads(self.db.execute("SELECT outcomes FROM action_ledger").fetchone()[0])  # noqa: E731
        ledger.measure(self.db, now=T0 + dt.timedelta(days=43, hours=23))
        self.assertNotIn("index", outcomes().get("28", {}))
        ledger.measure(self.db, now=T0 + dt.timedelta(days=44))
        self.assertEqual(outcomes()["28"]["index"]["y"], 1)

    def test_a_change_undone_before_the_horizon_is_skipped(self):
        self.controls(6)
        self.inspected(page(1), when(30), INDEXED)
        ledger.sync(self.db, T0 + dt.timedelta(days=2))
        self.db.execute("UPDATE link_ops SET status='undone'")
        ledger.sync(self.db, T0 + dt.timedelta(days=10))
        ledger.measure(self.db, now=NOW)
        out = json.loads(self.db.execute("SELECT outcomes FROM action_ledger").fetchone()[0])
        self.assertEqual(out["28"]["index"], {"skip": "undone before the horizon"})
        self.assertEqual(out["7"]["index"], {"skip": "undone before it was measured"})

    def test_googlebot_refetch_against_the_controls(self):
        self.controls(6)
        days = [(T0.date() + dt.timedelta(days=d)).isoformat() for d in range(-1, 9)]
        for d in days:
            self.db.execute("INSERT INTO crawl_days(site, day, read_at, rows, verified) VALUES(?,?,?,0,1)", (SITE, d, d))
        self.db.execute("INSERT INTO crawl_hits VALUES(?,?,?,?,?,?)", (SITE, days[3], "google", "/p1", 200, 1))
        self.db.execute("INSERT INTO crawl_hits VALUES(?,?,?,?,?,?)", (SITE, days[4], "google", "/p10/", 200, 1))
        self.db.execute("INSERT INTO crawl_hits VALUES(?,?,?,?,?,?)", (SITE, days[0], "google", "/p11/", 200, 1))  # before t
        self.assertEqual(self.outcome("7", "refetch"), {"y": 1, "c": round(1 / 6, 4), "n_c": 6, "match": "site+state"})


class TrafficTests(LedgerCase):
    def test_google_traffic_is_read_once_and_shares_the_cache(self):
        t = NOW - dt.timedelta(days=40)
        target = page(1)
        ctrl = {page(i): (10, 1000, 8.0) for i in range(10, 16)}
        gsc = FakeGSC(t.date(), {target: (10, 1000, 8.0), **ctrl}, {target: (30, 2000, 5.0), **ctrl})
        self.db.execute("INSERT INTO urls(url, site) VALUES(?,?)", (target, SITE))
        self.link("a", target, t.isoformat(timespec="seconds"))
        ledger.sync(self.db, NOW)
        cache = {}
        self.assertEqual(ledger.measure(self.db, gsc, {SITE: "sc-domain:plants.test"}, cache=cache, now=NOW), 1)
        self.assertEqual(gsc.calls, 2)                              # before and after: equal 28-day windows
        out = json.loads(self.db.execute("SELECT outcomes FROM action_ledger").fetchone()[0])["28"]["google"]
        self.assertGreater(out["impr_lift"], 0.9)
        self.assertEqual((out["before_impr"], out["site_swing"]), (1000, False))
        self.assertEqual(ledger.measure(self.db, gsc, {SITE: "sc-domain:plants.test"}, cache=cache, now=NOW), 0)
        self.assertEqual(gsc.calls, 2)                              # same day: nothing measured, no call made

    def test_few_impressions_before_is_a_skip(self):
        t = NOW - dt.timedelta(days=40)
        gsc = FakeGSC(t.date(), {page(1): (0, 3, 9.0)}, {page(1): (1, 30, 5.0)})
        self.link("a", page(1), t.isoformat(timespec="seconds"))
        ledger.sync(self.db, NOW)
        ledger.measure(self.db, gsc, {SITE: "p"}, now=NOW)
        out = json.loads(self.db.execute("SELECT outcomes FROM action_ledger").fetchone()[0])["28"]["google"]
        self.assertEqual(out["skip"], "too few Google impressions before the change")

    def test_results_measure_takes_a_shared_cache(self):
        from engine import results
        cache = {("p", dt.date(2026, 1, 1), dt.date(2026, 1, 28)): {"x": (1, 2, 3.0)}}
        self.assertEqual(results._pages(None, "p", dt.date(2026, 1, 1), dt.date(2026, 1, 28), cache), {"x": (1, 2, 3.0)})
        with patch.object(results, "due", return_value=[]):
            self.assertEqual(results.measure(self.db, None, {SITE: "p"}, cache=cache), 0)


class SummaryTests(LedgerCase):
    def lead(self, i, y, c, src="reconstructed", kind="link", h="28"):
        self.db.execute("INSERT INTO action_ledger(id, kind, site, url, executed_at, actor, status, lead_id, baseline, "
                        "baseline_src, outcomes) VALUES(?,?,?,?,?,'unknown','live',?,?,?,?)",
                        (f"{kind}:{i}", kind, SITE, page(i), when(i), f"{kind}:{i}", json.dumps({"google": {"state": "crawled"}}),
                         src, json.dumps({h: {"index": {"y": y, "c": c, "n_c": 9, "match": "site+state"}}})))

    def test_the_interval_is_reproducible_and_excludes_zero_for_a_clear_effect(self):
        for i in range(30):
            self.lead(i, 1, 0.1)
        a = ledger.summary(self.db)["kinds"]["link"]["28"]["index"]
        b = ledger.summary(self.db)["kinds"]["link"]["28"]["index"]
        self.assertEqual(a["ci"], b["ci"])
        self.assertGreater(a["ci"][0], 0)
        self.assertEqual((a["n"], a["treated"], a["control"], a["effect"], a["reconstructed"]), (30, 1.0, 0.1, 0.9, 30))
        self.assertEqual(ledger.boot_ci([0.1, -0.2, 0.3, 0.0, 0.5], "k"), ledger.boot_ci([0.1, -0.2, 0.3, 0.0, 0.5], "k"))

    def test_traffic_effects_average_the_log_changes_not_the_lifts(self):
        # ST1: half the pages lost 63%, half gained 172% (log -1 and +1): the typical page did not change. The mean of
        # the lifts would say +54%.
        for i in range(40):
            self.traffic(i, 1.0 if i % 2 else -1.0, stored_log=i < 30)   # the last 10: older cells with the lift only
        c = ledger.summary(self.db)["kinds"]["link"]["28"]
        imp = c["google_impr"]
        self.assertEqual(imp["n"], 40)
        self.assertAlmostEqual(imp["effect"], 0.0, places=3)
        self.assertLess(imp["ci"][0], 0)
        self.assertGreater(imp["ci"][1], 0)
        self.assertAlmostEqual(c["google_clicks"]["effect"], 0.0, places=3)
        self.assertEqual(c["google_pos"]["effect"], -1.0)               # a position change stays as it is

    def test_too_few_rows_have_no_interval(self):
        for i in range(4):
            self.lead(i, 1, 0.1)
        self.assertIsNone(ledger.summary(self.db)["kinds"]["link"]["28"]["index"]["ci"])

    def test_rows_carry_their_baseline_source_and_the_cache_has_no_rows(self):
        self.lead(1, 0, 0.2, src="captured")
        s = ledger.summary(self.db)
        self.assertEqual(s["rows"][0]["baseline_src"], "captured")
        cached = ledger.cached(self.db)
        self.assertNotIn("rows", cached)
        self.assertEqual(cached["kinds"]["link"]["28"]["index"]["n"], 1)

    def test_submissions_are_a_share_of_pages_without_a_comparison(self):
        for i in range(4):
            self.db.execute("INSERT OR IGNORE INTO urls(url, site) VALUES(?,?)", (page(i), SITE))
        for i, channel in ((0, "indexnow"), (0, "bing"), (1, "indexnow"), (9, "indexnow")):   # p9 is not a known page
            self.db.execute("INSERT INTO submissions(url, channel, submitted_at) VALUES(?,?,?)", (page(i), channel, when(i)))
        self.assertEqual(ledger.summary(self.db)["submissions"], {"sent": 2, "pages": 4, "share": 0.5})
        self.assertNotIn("submissions", ledger.summary(self.db)["kinds"])


class RecalibrationTests(LedgerCase):
    """The randomized experiment counts only when enough offered pages got the change; measured harm brakes cleanups."""

    def enrol(self, i, arm, since, indexed, state="crawled"):
        self.db.execute("INSERT INTO experiment VALUES(?,?,?,?,?,?)", ("link", SITE, page(i), arm, since.isoformat(), state))
        self.inspected(page(i), when(35, since), INDEXED if indexed else CRAWLED)   # Google's first look after 30 days

    def test_low_compliance_keeps_the_experiment_out_and_the_ledger_decides(self):
        t0 = NOW - dt.timedelta(days=60)
        for i in range(23):                                         # 23 offered, 2 got a link: 8.7%
            self.enrol(i, "treat", t0, indexed=i < 12)
        for i in range(2):
            self.link(f"l{i}", page(i), when(3, t0))
        for i in range(100, 120):
            self.enrol(i, "hold", t0, indexed=i < 104)
        exp = holdout.summary(self.db, now=NOW)["link"]
        self.assertEqual(exp["compliance"], {"treat": 0.087, "hold": 0.0})
        self.assertEqual((exp["treat"]["n"], exp["hold"]["n"]), (23, 20))
        self.assertIsNone(exp["cace"])
        self.assertEqual(exp["cace_reason"], "too few offered pages got the change")
        self.assertIsNotNone(exp["itt_ci"])
        self.assertFalse(exp["ready"])
        led = {"kinds": {"link": {"28": {"index": {"n": 20, "effect": 0.3, "ci": [0.2, 0.4]}}}}}
        got = results.calibration(None, exp={"link": exp}, led=led)
        self.assertEqual((got["source"]["index"], got["index"]), ("ledger", results._multiplier(0.2, 20)))

    def test_missing_outcomes_are_reported_by_arm_and_block_randomized_calibration(self):
        t0 = NOW - dt.timedelta(days=60)
        for i in range(20):
            self.enrol(i, "treat", t0, indexed=i < 15)
            self.link(f"m{i}", page(i), when(3, t0))
        for i in range(100, 120):
            self.enrol(i, "hold", t0, indexed=i < 105)
        for i in range(120, 130):
            self.db.execute("INSERT INTO experiment VALUES(?,?,?,?,?,?)",
                            ("link", SITE, page(i), "hold", t0.isoformat(), "crawled"))
        exp = holdout.summary(self.db, now=NOW)["link"]
        self.assertEqual(exp["observation"]["matured"], {"treat": 20, "hold": 30})
        self.assertEqual(exp["observation"]["unobserved"], {"treat": 0, "hold": 10})
        self.assertEqual(exp["observation"]["coverage"], {"treat": 1.0, "hold": 0.6667})
        self.assertFalse(exp["ready"])
        self.assertIsNotNone(exp["observation"]["itt_missing_bounds"])

    def test_a_page_changed_before_enrolment_is_in_neither_arm(self):
        t0 = NOW - dt.timedelta(days=60)
        self.enrol(1, "treat", t0, indexed=True)
        self.enrol(2, "hold", t0, indexed=True)
        self.enrol(3, "hold", t0, indexed=False)
        self.cleanup("x", page(2), when(-3, t0), 1)                  # a change three days before it was enrolled
        exp = holdout.summary(self.db, now=NOW)["link"]
        self.assertEqual(exp["excluded_pretreated"], 1)
        self.assertEqual((exp["treat"]["n"], exp["hold"]["n"], exp["hold"]["indexed"]), (1, 1, 0))
        self.assertEqual(exp["enrolled"], {"treat": 1, "hold": 2})

    def test_measured_harm_brakes_autonomous_cleanups_only(self):
        harm = {"kinds": {"cleanup": {"28": {"index": {"n": 16, "effect": -0.12, "ci": [-0.2, -0.04]}}}}}
        with patch.object(alerts, "log"):
            results.calibration(self.db, exp={}, led=harm)
        brake = store.get_meta(self.db, "__engine__")["cleanup_brake"]
        self.assertIn("On 16 cleaned pages", brake["why"])
        self.assertEqual(tuple(self.db.execute("SELECT kind, severity, site FROM alerts").fetchone()),
                         ("cleanup_effect_negative", "high", ""))
        self.assertEqual(len(store.get_meta(self.db, results.CAL_META)["history"]), 1)
        applied = []
        items = [{"id": "p1", "site": SITE, "url": page(1), "status": "proposed"},
                 {"id": "a1", "site": SITE, "url": page(2), "status": "approved"}]
        with patch.object(cleanup, "_apply_one", lambda db, it, wpc, auto: applied.append((it["id"], auto)) or (True, "ok")), \
                patch.object(cleanup, "_log_change"), patch.object(cleanup, "_verified_before", return_value=True):
            cleanup.apply(self.db, items, {"autonomous": True}, {SITE: object()}, lambda *a: None)
        self.assertEqual(applied, [("a1", False)])                  # the owner's approval still counts
        store.set_meta(self.db, "__engine__", cleanup_brake=None)
        applied.clear()
        with patch.object(cleanup, "_apply_one", lambda db, it, wpc, auto: applied.append((it["id"], auto)) or (True, "ok")), \
                patch.object(cleanup, "_log_change"), patch.object(cleanup, "_verified_before", return_value=True):
            with patch("engine.pacing.gate", return_value=(True, "")):    # the weekly budget is tested elsewhere
                cleanup.apply(self.db, items, {"autonomous": True, "strict_opt_out": [SITE]}, {SITE: object()},
                              lambda *a: None)
        self.assertEqual(applied, [("p1", True), ("a1", False)])

    def test_the_brake_sees_impressions_lost_on_the_typical_cleaned_page(self):
        # ST1: the typical cleaned page lost a quarter of its impressions (mean log change -0.3), but the mean of the
        # lifts is +6%: averaged as lifts, the brake could not see it.
        for i in range(40):
            self.traffic(i, 0.6 if i % 2 else -1.2, kind="cleanup")
        led = ledger.summary(self.db)
        cell = led["kinds"]["cleanup"]["28"]["google_impr"]
        self.assertLess(cell["ci"][1], 0)
        with patch.object(alerts, "log"):
            results.calibration(self.db, exp={}, led=led)
        brake = store.get_meta(self.db, "__engine__")["cleanup_brake"]
        self.assertEqual(brake["metric"], "google_impr")
        self.assertIn("the typical page's Google impressions", brake["why"])

    def test_the_brake_lifts_only_on_evidence(self):
        harm = {"kinds": {"cleanup": {"28": {"index": {"n": 16, "effect": -0.12, "ci": [-0.2, -0.04]}}}}}
        with patch.object(alerts, "log"):
            results.calibration(self.db, exp={}, led=harm)
        results.calibration(self.db, exp={}, led={})                # no ledger this run: the brake stays
        self.assertTrue(store.get_meta(self.db, "__engine__")["cleanup_brake"])
        fine = {"kinds": {"cleanup": {"28": {"index": {"n": 30, "effect": -0.02, "ci": [-0.08, 0.04]}}}}}
        results.calibration(self.db, exp={}, led=fine)
        self.assertIsNone(store.get_meta(self.db, "__engine__")["cleanup_brake"])


if __name__ == "__main__":
    unittest.main()
