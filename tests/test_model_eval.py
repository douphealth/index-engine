import datetime as dt
import math
import sqlite3
import unittest
from unittest.mock import patch

import numpy as np

from engine import model, modeleval as me, store


def rec(url, site, bucket="UNKNOWN_TO_GOOGLE", age=30.0, inl_indexed=0, is_post=1):
    raw = {"site_rate": 0.2, "inl_all": 1, "inl_body": 1, "inl_indexed": inl_indexed, "words": 800, "near_dup": 0,
           "thin": 0, "trust": 0, "bing_impr": 0, "bing_click": 0, "age": age, "depth": 1, "in_sitemap": 1,
           "is_post": is_post}
    return {"url": url, "site": site, "bucket": bucket, "raw": raw}


class MetricTests(unittest.TestCase):
    def test_brier_and_ece_known_values(self):
        y, p = [1, 0, 1, 0], [0.9, 0.1, 0.6, 0.4]
        self.assertAlmostEqual(me.brier(y, p), (0.01 + 0.01 + 0.16 + 0.16) / 4)
        e, table = me.ece(y, p)
        # bins: 0.1 -> rate 0 (|0.1-0|), 0.4 -> 0 (0.4), 0.6 -> 1 (0.4), 0.9 -> 1 (0.1); each a quarter of the rows
        self.assertAlmostEqual(e, (0.1 + 0.4 + 0.4 + 0.1) / 4)
        self.assertEqual(sum(row[2] for row in table), 4)
        self.assertAlmostEqual(me.ece([1, 0], [1.0, 0.0])[0], 0.0)       # p = 1.0 falls in the last bin

    def test_isotonic_is_monotone_and_pools_violators(self):
        x, f = me.isotonic_fit(np.array([0.1, 0.2, 0.3, 0.4]), np.array([0, 1, 0, 1]))
        out = me.isotonic_apply((x, f), np.array([0.1, 0.2, 0.3, 0.4]))
        self.assertTrue(np.all(np.diff(out) >= 0))
        self.assertAlmostEqual(out[1], out[2])                            # the 1,0 violation pooled to 0.5

    def test_platt_recovers_a_known_miscalibration(self):
        rng = np.random.default_rng(1)
        true = rng.uniform(0.02, 0.98, 20000)
        y = (rng.uniform(size=true.size) < true).astype(float)
        shown = 1 / (1 + np.exp(-2.0 * np.log(true / (1 - true))))      # an over-confident model: logit doubled
        a, b = me.platt_fit(shown, y)
        self.assertAlmostEqual(a, 0.5, delta=0.05)
        self.assertAlmostEqual(b, 0.0, delta=0.05)

    def test_cluster_bootstrap_separates_better_from_equal(self):
        rng = np.random.default_rng(2)
        y = (rng.uniform(size=3000) < 0.3).astype(float)
        live = np.full(3000, 0.5)
        better = np.where(y == 1, 0.6, 0.2)
        clusters = np.repeat(np.arange(60), 50)
        b = me.cluster_bootstrap(y, live, better, clusters, B=500)
        self.assertLess(b["hi"], 0)
        self.assertEqual(b["clusters"], 60)
        same = me.cluster_bootstrap(y, live, live, clusters, B=500)
        self.assertEqual((same["lo"], same["hi"]), (0.0, 0.0))


class RuleTests(unittest.TestCase):
    live = {"n": 5000, "indexed": 800, "brier": 0.14, "ece": 0.10, "auc": 0.60, "auc_within_site": 0.55}

    def cand(self, **kw):
        return dict(self.live, **kw)

    def test_promotes_only_when_every_condition_holds(self):
        ok, why = me.decide(self.live, self.cand(brier=0.13, ece=0.05), {"diff": -0.01, "lo": -0.02, "hi": -0.002, "clusters": 60})
        self.assertTrue(ok, why)

    def test_each_condition_blocks(self):
        good = {"diff": -0.01, "lo": -0.02, "hi": -0.002, "clusters": 60}
        cases = [
            (self.cand(brier=0.13), {"diff": -0.01, "lo": -0.02, "hi": 0.001, "clusters": 60}, "beyond noise"),
            (self.cand(brier=0.1395), {"diff": -0.0005, "lo": -0.0007, "hi": -0.0003, "clusters": 60}, "beyond noise"),
            (self.cand(ece=0.11), good, "ECE worse"),
            (self.cand(auc=0.585), good, "auc worse"),
            (self.cand(auc_within_site=0.53), good, "auc_within_site worse"),
            (self.cand(n=900), good, "not enough"),
            (self.cand(indexed=40), good, "not enough"),
            (self.cand(), dict(good, clusters=10), "not enough"),
            (self.cand(), dict(good, effective=12.5), "independent site-days so far"),
        ]
        for cand, boot, text in cases:
            ok, why = me.decide(self.live, cand, boot)
            self.assertFalse(ok, cand)
            self.assertIn(text, why)


class ConcentrationTests(unittest.TestCase):
    """ST2: site-days count as independent only as far as their sizes allow."""

    def test_effective_clusters_follow_the_sizes(self):
        self.assertAlmostEqual(me.effective_clusters(np.repeat(np.arange(20), 50)), 20.0)
        # one site with 70% of a week's verdicts, 19 others sharing 30%: 140 site-days worth about 14
        week = np.concatenate([np.repeat([f"big|{d}" for d in range(7)], 100)] +
                              [np.repeat([f"s{k}|{d}" for d in range(7)], 2) for k in range(19)])
        self.assertEqual(len(set(week.tolist())), 140)
        self.assertLess(me.effective_clusters(week), 15)
        b = me.cluster_bootstrap(np.zeros(len(week)), np.full(len(week), 0.2), np.full(len(week), 0.1), week, B=50)
        self.assertEqual(b["clusters"], 140)
        self.assertAlmostEqual(b["effective"], me.effective_clusters(week))

    def test_a_site_concentrated_test_waits_with_a_plain_reason(self):
        live = {"n": 5000, "indexed": 800, "brier": 0.14, "ece": 0.10, "auc": 0.60, "auc_within_site": 0.55}
        cand = dict(live, brier=0.13, ece=0.05)
        ok, why = me.decide(live, cand, {"diff": -0.01, "lo": -0.02, "hi": -0.002, "clusters": 140, "effective": 14.2})
        self.assertFalse(ok)
        self.assertIn("waiting for more days of verdicts (14.2 independent site-days so far, needs 20)", why)
        why = me.too_small(5000, 800, 140, 14.2, ("tenderatlas.shop", 0.7))
        self.assertTrue(why.startswith(me.ONE_SITE + " (tenderatlas.shop: 70%)"), why)
        self.assertNotIn(me.ONE_SITE, me.too_small(5000, 800, 30, 18.0, ("a.test", 0.26)), "26% is not 'most'")
        self.assertIsNone(me.too_small(5000, 800, 140, 20.0, ("tenderatlas.shop", 0.7)))


class SplitTests(unittest.TestCase):
    def test_training_labels_are_as_of_the_cut_and_test_is_later_verdicts(self):
        recs = [rec("a", "s", "INDEXED"), rec("b", "s", "INDEXED"), rec("c", "s"), rec("d", "s", "INDEXED"),
                rec("e", "s", "INDEXED")]
        hist = {"a": [("2026-11-01", "unknown"), ("2026-11-20", "indexed")],      # indexed only after the cut
                "b": [("2026-11-01", "indexed")],                                 # indexed before, never re-judged
                "c": [("2026-11-01", "discovered"), ("2026-11-12", "unknown")],   # not indexed, re-judged after
                "d": [("2026-11-15", "indexed")],                                 # first judged after the cut
                "e": []}                                                          # impressions only: no date
        train, test = me.forecast_split(recs, hist, "2026-11-10")
        self.assertEqual({r["url"]: y for r, y, _ in train}, {"a": 0.0, "b": 1.0, "c": 0.0})
        self.assertEqual({r["url"]: (y, kind) for r, y, _, kind in test},
                         {"a": (1.0, "transition"), "c": (0.0, "transition"), "d": (1.0, "new")})

    def test_search_impressions_stand_in_for_the_look_google_skipped(self):
        # ST3: the engine never inspects a page with Search impressions again, so a page not indexed at the cut that
        # got impressions has no later verdict: it counts as indexed on the day Google would have looked again.
        recs = [rec(u, "s") for u in "fghijk"]
        hist = {"f": [("2026-11-05T10:00:00+00:00", "discovered")],        # due 12 Nov (7 days): inside the window
                "g": [("2026-11-01T10:00:00+00:00", "discovered")],        # due 8 Nov: before the cut, not a transition
                "h": [("2026-11-05T10:00:00+00:00", "crawled")],           # due 19 Nov, but impressions read on 7 Dec
                "i": [("2026-11-05T10:00:00+00:00", "discovered"), ("2026-11-13T10:00:00+00:00", "crawled")],
                "j": [("2026-11-05T10:00:00+00:00", "discovered")],        # no impressions: nothing to go on
                "k": [("2026-11-05T10:00:00+00:00", "indexed")]}           # indexed at the cut: never a test row
        impr = {"f": "2026-11-20T08:00:00+00:00", "g": "2026-11-20T08:00:00+00:00", "h": "2026-12-07T08:00:00+00:00",
                "i": "2026-11-20T08:00:00+00:00", "k": "2026-11-20T08:00:00+00:00"}
        train, test = me.forecast_split(recs, hist, "2026-11-10", impr=impr)
        self.assertEqual({r["url"]: (y, at, kind) for r, y, at, kind in test},
                         {"f": (1.0, "2026-11-12T10:00:00+00:00", "transition"),
                          "i": (0.0, "2026-11-13T10:00:00+00:00", "transition")})     # a later verdict decides
        self.assertEqual(me.forecast_split(recs, hist, "2026-11-10", end="2026-11-12", impr=impr)[1], [],
                         "a look due at the window's end is outside it")
        self.assertEqual(len(train), 6)
        self.assertEqual(me.forecast_split(recs, hist, "2026-11-10")[1], [t for t in test if t[0]["url"] == "i"])

    def test_impressions_come_from_the_latest_search_read(self):
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        db.executescript(store.SCHEMA)
        db.executemany("INSERT INTO perf(url, site, gsc_recent_impr, gsc_at) VALUES(?,?,?,?)",
                       [("a", "s", 3, "2026-11-20T08:00:00+00:00"), ("b", "s", 0, "2026-11-20T08:00:00+00:00"),
                        ("c", "s", 5, None)])
        self.assertEqual(me.impressions(db), {"a": "2026-11-20T08:00:00+00:00"})
        self.assertEqual(me.impressions(sqlite3.connect(":memory:")), {}, "an older database without the table")

    def test_links_count_only_sources_indexed_before_the_cut(self):
        hist = {"x": [("2026-11-01", "indexed")], "y": [("2026-11-01", "unknown"), ("2026-11-20", "indexed")]}
        self.assertEqual(me.indexed_as_of(hist, "2026-11-10"), {"x"})

    def test_cut_date_leaves_the_newest_share_after_it(self):
        stamps = [f"2026-11-{d:02d}T10:00:00+00:00" for d in range(1, 11)]
        self.assertEqual(me.cut_date(stamps, 0.4), "2026-11-07")

    def test_interaction_columns_follow_the_spec(self):
        r = rec("a", "s", age=np.e - 1, is_post=1)
        X = me.Spec("x", [("is_post", "log_age")]).X([(r, 0.0, "2026-11-01")], None)
        self.assertEqual(X.shape, (1, len(model.NAMES) + 1))
        self.assertAlmostEqual(X[0, -1], 1.0)                            # is_post 1 x log1p(e - 1) = 1

    def test_products_follow_a_rebuilt_site_rate(self):
        X = np.array([model.vector(rec("a", "s")["raw"], [("site_rate", "is_post")])])
        X[:, 0] = 0.7
        self.assertAlmostEqual(model.refresh_inter(X, [("site_rate", "is_post")])[0, -1], 0.7)


# ---------------------------------------------------------------- the daily shadow test on a synthetic portfolio
SPECS = {"base-v1": {"inter": (), "calib": "", "registered_at": None},
         "agepost-v1": {"inter": (("is_post", "log_age"),), "calib": "", "registered_at": "2026-11-14"},
         "agepost-calib-v1": {"inter": (("is_post", "log_age"),), "calib": "temporal_platt", "registered_at": "2026-11-14"}}
DAY0 = dt.date(2026, 11, 1)


def portfolio(n=6000, days=28, seed=3):
    """Four sites, one Google verdict per page on a random day of November at 10:00 UTC. Indexing follows age the
    opposite way on posts and on other pages, which only a model with the is_post x log_age product can capture."""
    rng = np.random.default_rng(seed)
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript(store.SCHEMA)
    lab = []
    for i in range(n):
        site, post = f"s{i % 4}.test", int(rng.uniform() < 0.5)
        age = float(rng.uniform(1, 400))
        z = 2.5 * (1 if post else -1) * (math.log1p(age) - 4.2)
        y = rng.uniform() < 1 / (1 + math.exp(-z))
        url = f"https://{site}/p{i}/"
        r = rec(url, site, "INDEXED" if y else "CRAWLED_NOT_INDEXED", age=age, is_post=post)
        r["raw"]["site_rate"] = 0.4
        lab.append(r)
        day = DAY0 + dt.timedelta(days=int(rng.integers(0, days)))
        db.execute("INSERT INTO gsc_history(url, inspected_at, coverage) VALUES(?,?,?)",
                   (url, f"{day.isoformat()}T10:00:00+00:00", "Submitted and indexed" if y else "Crawled - currently not indexed"))
    return db, lab


def at(day, hour=12):
    return dt.datetime(2026, 11, day, hour, tzinfo=dt.timezone.utc)


def migrate(db):
    for sql in store.MIGRATIONS:
        try:
            db.execute(sql)
        except sqlite3.OperationalError:
            pass
    return db


def add_links(db, n=6000, step=3):
    """Links between the pages of portfolio(), from pages that serve their own content (and one that redirects)."""
    migrate(db)
    srcs = [f"https://s{i % 4}.test/p{i}/" for i in range(0, n, step)]
    db.executemany("INSERT INTO audits(url, status, hops) VALUES(?, 200, 0)", [(s,) for s in srcs[1:]])
    db.execute("INSERT INTO audits(url, status, hops) VALUES(?, 301, 1)", (srcs[0],))
    db.executemany("INSERT OR IGNORE INTO links(src, dst, in_content) VALUES(?,?,1)",
                   [(s, f"https://s{j % 4}.test/p{j}" + ("/" if j % 2 else ""))
                    for k, s in enumerate(srcs) for j in ((k * 7 + 1) % n, (k * 13 + 2) % n)])


def trace_links(db):
    seen = []
    db.set_trace_callback(lambda s: seen.append(s) if "FROM links" in s else None)
    return seen


class LinkSourceTests(unittest.TestCase):
    """PF5: the shadow test counts the links from pages indexed at a cut out of what model.frame already read."""
    def test_frame_passes_on_the_link_sources_it_read_and_the_counts_are_the_same(self):
        db = sqlite3.connect(":memory:")
        db.row_factory = sqlite3.Row
        db.executescript(store.SCHEMA)
        migrate(db)
        db.executemany("INSERT INTO audits(url, status, hops) VALUES(?,?,?)",
                       [("https://a.test/x/", 200, 0), ("https://a.test/y/", 200, 0), ("https://a.test/old/", 301, 1)])
        db.executemany("INSERT INTO links(src, dst, in_content) VALUES(?,?,?)",
                       [("https://a.test/x/", "https://a.test/p/", 1), ("https://a.test/y/", "https://a.test/p", 0),
                        ("https://a.test/old/", "https://a.test/p/", 1), ("https://a.test/x/", "https://a.test/q/", 0),
                        ("https://a.test/z/", "https://a.test/q/", 1)])          # z was never fetched: not counted
        src = {}
        model.frame(db, link_sources=src)
        self.assertEqual(src, {"https://a.test/p": {"https://a.test/x/", "https://a.test/y/"},
                               "https://a.test/q": {"https://a.test/x/"}})
        for idx in (set(), {"https://a.test/x/"}, {"https://a.test/y/", "https://a.test/old/", "https://a.test/z/"},
                    {"https://a.test/x/", "https://a.test/y/"}):
            self.assertEqual(me.inl_indexed_as_of(db, idx, sources=src), me.inl_indexed_as_of(db, idx))
        seen = trace_links(db)
        self.assertEqual(me.inl_indexed_as_of(db, {"https://a.test/x/"}, sources=src),
                         {"https://a.test/p": 1, "https://a.test/q": 1})
        self.assertEqual(seen, [], "no second read of the links table")


class TemporalPlattTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.db, cls.lab = portfolio()
        cls.hist = me.history(cls.db)

    def test_fits_on_the_week_before_the_end(self):
        c = me.temporal_platt(self.db, self.lab, self.hist, me.Spec("base"), "2026-11-22")
        self.assertEqual((c["from"], c["to"]), ("2026-11-15", "2026-11-22"))
        self.assertGreaterEqual(c["n"], 500)
        self.assertGreater(c["a"], 0)

    def test_none_below_500_rows(self):
        self.assertIsNone(me.temporal_platt(self.db, self.lab, self.hist, me.Spec("base"), "2026-11-03"))

    def test_none_when_the_slope_would_invert_the_ranking(self):
        with patch.object(me, "platt_fit", return_value=(-0.4, 0.1)):
            self.assertIsNone(me.temporal_platt(self.db, self.lab, self.hist, me.Spec("base"), "2026-11-22"))
        with patch.object(me, "platt_fit", return_value=(0.0, 0.1)):
            self.assertIsNone(me.temporal_platt(self.db, self.lab, self.hist, me.Spec("base"), "2026-11-22"))


class DailyTests(unittest.TestCase):
    def rows(self, db):
        return db.execute("SELECT COUNT(*) FROM model_eval").fetchone()[0]

    def test_promotes_the_better_candidate_only_on_a_second_pass_on_later_verdicts(self):
        db, lab = portfolio(n=9000)
        early = me.daily(db, lab, "base-v1", SPECS, now=at(16), B=500)
        cand = {c["name"]: c for c in early["candidates"]}
        self.assertEqual(cand["agepost-v1"]["decision"], "waiting")
        self.assertIn("not enough later verdicts yet", cand["agepost-v1"]["reason"])
        self.assertEqual(cand["agepost-v1"]["cut"], "2026-11-15")          # the day after its registration
        self.assertIsNone(early["promote"])
        first = me.daily(db, lab, "base-v1", SPECS, now=at(22), B=500)
        cand = {c["name"]: c for c in first["candidates"]}
        self.assertEqual(cand["agepost-v1"]["decision"], "confirming", cand["agepost-v1"]["reason"])
        self.assertEqual(cand["agepost-v1"]["cut"], "2026-11-15")          # the stretch grew from the 15th
        self.assertIn("must pass again", cand["agepost-v1"]["reason"])
        self.assertIsNone(first["promote"], "one pass never promotes")
        ev = me.daily(db, lab, "base-v1", SPECS, now=at(29), B=500)
        cand = {c["name"]: c for c in ev["candidates"]}
        self.assertEqual(ev["promote"], "agepost-v1", cand["agepost-v1"]["reason"])
        self.assertEqual(cand["agepost-v1"]["decision"], "promoted")
        self.assertLess(cand["agepost-v1"]["hi"], 0)
        self.assertEqual(cand["agepost-v1"]["cut"], first["evaluated_at"])  # only verdicts after the first pass
        got = {r["spec"]: r for r in db.execute("SELECT * FROM model_eval WHERE evaluated_at=?", (ev["evaluated_at"],))}
        self.assertEqual({k: got[k]["role"] for k in got},
                         {"base-v1": "live", "agepost-v1": "candidate", "agepost-calib-v1": "candidate", "baseline": "baseline",
                          f"baseline@{first['evaluated_at']}": "baseline"})
        self.assertEqual(got["agepost-v1"]["decision"], "promoted")
        self.assertIsNotNone(ev["live"]["skill"])
        self.assertIsNone(ev["calibrator"], "the promoted spec has no calibrator")

    def test_a_calibrated_spec_that_passes_waits_for_the_owner(self):
        db, lab = portfolio()
        with patch.object(me, "decide", return_value=(True, "fine")), patch.object(model, "AUTO_PROMOTE_CALIBRATED", False):
            first = me.daily(db, lab, "base-v1", SPECS, now=at(22), B=200)
            ev = me.daily(db, lab, "base-v1", SPECS, now=at(29), B=200)
        self.assertEqual({c["decision"] for c in first["candidates"]}, {"confirming"})
        cand = {c["name"]: c for c in ev["candidates"]}
        self.assertEqual(cand["agepost-calib-v1"]["decision"], "passed_needs_owner")
        self.assertIsNotNone(cand["agepost-calib-v1"]["calibrator"])
        self.assertEqual(ev["promote"], "agepost-v1")
        db, lab = portfolio()
        with patch.object(me, "decide", return_value=(True, "fine")), patch.object(model, "AUTO_PROMOTE_CALIBRATED", True):
            me.daily(db, lab, "base-v1", SPECS, now=at(22), B=200)
            ev = me.daily(db, lab, "base-v1", SPECS, now=at(29), B=200)
        cand = {c["name"]: c for c in ev["candidates"]}
        best = min(("agepost-v1", "agepost-calib-v1"), key=lambda k: cand[k]["brier"])
        self.assertEqual(ev["promote"], best, "of several that may be promoted, the lowest Brier")
        self.assertEqual(sorted(c["decision"] for c in cand.values()), ["promoted", "rejected"])
        if best == "agepost-calib-v1":
            self.assertIsNotNone(ev["calibrator"], "the live calibrator is fitted for the spec that is live now")

    def test_given_the_link_sources_of_frame_daily_reads_no_links_and_gives_the_same_result(self):
        got = []
        for share in (False, True):
            db, lab = portfolio()
            add_links(db)
            src = {}
            if share:
                model.frame(db, link_sources=src)
            seen = trace_links(db)
            ev = me.daily(db, lab, "base-v1", SPECS, now=at(22), B=200, **({"link_sources": src} if share else {}))
            db.set_trace_callback(None)
            got.append((ev, [tuple(r) for r in db.execute("SELECT * FROM model_eval ORDER BY spec")], len(seen)))
        self.assertEqual(got[1][:2], got[0][:2], "exactly the same test and rows")
        self.assertEqual((got[0][2], got[1][2]), (1, 0))

    def test_a_failed_check_starts_the_count_again_and_each_check_uses_new_verdicts(self):
        db, lab = portfolio()
        specs = {k: SPECS[k] for k in ("base-v1", "agepost-v1")}
        got = []
        with patch.object(me, "too_small", return_value=None),                 patch.object(me, "decide", side_effect=[(True, "a"), (False, "b"), (True, "c"), (True, "d")]):
            for d in (18, 20, 22, 24):
                ev = me.daily(db, lab, "base-v1", specs, now=at(d), B=100)
                got.append((ev["candidates"][0]["decision"], ev["candidates"][0]["cut"], ev["evaluated_at"], ev["promote"]))
        self.assertEqual([g[0] for g in got], ["confirming", "rejected", "confirming", "promoted"])
        self.assertEqual(got[0][1], "2026-11-15")
        for prev, cur in zip(got, got[1:]):
            self.assertEqual(cur[1], prev[2], "each check starts where the last one ended")
        self.assertEqual([g[3] for g in got], [None, None, None, "agepost-v1"])

    def test_a_pass_against_an_earlier_live_model_does_not_count(self):
        db, lab = portfolio()
        specs = {k: SPECS[k] for k in ("base-v1", "agepost-v1")}
        db.execute("INSERT INTO model_eval(evaluated_at, spec, role, registered_at, decision) VALUES(?,?,?,?,?)",
                   (at(20).isoformat(), "agepost-v1", "candidate", "2026-11-14", "confirming"))
        since = at(21).isoformat()
        with patch.object(me, "too_small", return_value=None), patch.object(me, "decide", return_value=(True, "fine")):
            ev = me.daily(db, lab, "base-v1", specs, now=at(24), B=100, since=since)
        c = ev["candidates"][0]
        self.assertEqual((c["decision"], c["cut"]), ("confirming", since))
        self.assertIsNone(ev["promote"])
        db.execute("UPDATE model_eval SET registered_at='2026-11-01' WHERE evaluated_at=?", (at(20).isoformat(),))
        db.execute("DELETE FROM model_eval WHERE evaluated_at=?", (ev["evaluated_at"],))
        with patch.object(me, "too_small", return_value=None), patch.object(me, "decide", return_value=(True, "fine")):
            ev = me.daily(db, lab, "base-v1", specs, now=at(24), B=100)
        self.assertEqual(ev["candidates"][0]["decision"], "confirming", "a pass under an older registration does not count")

    def test_verdicts_before_registration_never_judge_a_candidate(self):
        db, lab = portfolio()
        specs = dict(SPECS, **{"agepost-v1": dict(SPECS["agepost-v1"], registered_at="2026-11-24")})
        ev = me.daily(db, lab, "base-v1", specs, now=at(29), B=200)
        cand = {c["name"]: c for c in ev["candidates"]}
        later = db.execute("SELECT COUNT(*) FROM gsc_history WHERE inspected_at >= '2026-11-25'").fetchone()[0]
        self.assertEqual((cand["agepost-v1"]["cut"], cand["agepost-v1"]["n"]), ("2026-11-25", later))
        week = db.execute("SELECT COUNT(*) FROM gsc_history WHERE inspected_at >= '2026-11-22'").fetchone()[0]
        self.assertEqual(ev["live"]["n"], week)

    def test_the_daily_check_counts_pages_google_stopped_looking_at_for_their_impressions(self):
        db, lab = portfolio()
        base = me.daily(db, lab, "base-v1", SPECS, now=at(29), B=100)["live"]
        db, lab = portfolio()
        quiet = [r["url"] for r in db.execute(
            "SELECT url FROM gsc_history WHERE coverage LIKE 'Crawled%' AND inspected_at >= '2026-11-08' "
            "AND inspected_at < '2026-11-15' ORDER BY url LIMIT 5")]                  # due again 22-29 Nov
        db.executemany("INSERT INTO perf(url, site, gsc_recent_impr, gsc_at) VALUES(?, 's', 4, ?)",
                       [(u, at(28).isoformat()) for u in quiet])
        live = me.daily(db, lab, "base-v1", SPECS, now=at(29), B=100)["live"]
        self.assertEqual(len(quiet), 5)
        self.assertEqual((live["n"], live["indexed"]), (base["n"] + 5, base["indexed"] + 5))

    def test_runs_once_per_utc_day(self):
        db, lab = portfolio()
        self.assertIsNotNone(me.daily(db, lab, "base-v1", SPECS, now=at(29, 1), B=200))
        n = self.rows(db)
        self.assertIsNone(me.daily(db, lab, "base-v1", SPECS, now=at(29, 23), B=200))
        self.assertEqual(self.rows(db), n)
        self.assertIsNotNone(me.daily(db, lab, "base-v1", SPECS, now=at(30, 0), B=200), "a new UTC day runs again")

    def test_live_and_candidate_are_scored_on_the_same_pages(self):
        db, lab = portfolio()
        seen = []
        real = me.fit_and_score

        def spy(spec, train, test, inl=None, asof=None, pit=None):
            if test and min(r[2] for r in test)[:10] == "2026-11-15":         # the candidates' stretch from 15 Nov
                seen.append((spec.inter, tuple(r[0]["url"] for r in test)))
            return real(spec, train, test, inl, asof, pit)
        with patch.object(me, "fit_and_score", side_effect=spy):
            ev = me.daily(db, lab, "base-v1", SPECS, now=at(29), B=200)
        by_inter = dict(seen)
        self.assertEqual(set(by_inter), {(), (("is_post", "log_age"),)})
        self.assertTrue(by_inter[()] == by_inter[(("is_post", "log_age"),)], "identical pages, in the same order")
        self.assertEqual(len(by_inter[()]), {c["name"]: c for c in ev["candidates"]}["agepost-v1"]["n"])

    def test_old_rows_are_deleted(self):
        db, lab = portfolio()
        db.execute("INSERT INTO model_eval(evaluated_at, spec, role) VALUES('2026-05-01T00:00:00+00:00', 'base-v1', 'live')")
        me.daily(db, lab, "base-v1", SPECS, now=at(29), B=200)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM model_eval WHERE evaluated_at < '2026-06-01'").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
