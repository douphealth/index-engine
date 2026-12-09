"""gbdt-crawl-v1: Googlebot fetches and Bing inbound links as model features, always read as of the cut (never a day
on or after it), NaN where the engine has no reading, and kept long enough for the shadow test (crawl.googlebot_days)."""
import datetime as dt
import random
import sqlite3
import unittest

import numpy as np

from engine import bing, crawl, model, modeleval, store

try:
    import sklearn  # noqa: F401
    HAVE = True
except ImportError:
    HAVE = False

S, OTHER = "a.example", "b.example"
URL = f"https://{S}/post/"


def new_db():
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


def day(n, base="2026-12-01"):
    return (dt.date.fromisoformat(base) + dt.timedelta(days=n)).isoformat()


def read_days(db, site, first, last):
    for n in range(first, last + 1):
        db.execute("INSERT OR REPLACE INTO googlebot_days VALUES(?, '', ?, 0)", (site, day(n)))


class SignalsAsOf(unittest.TestCase):
    def setUp(self):
        self.db = new_db()
        read_days(self.db, S, -30, 10)                         # a.example read every day
        read_days(self.db, OTHER, -5, 10)                      # b.example: too few days before the cut
        for n, hits in ((-20, 2), (-3, 1), (0, 50), (5, 50)):  # day 0 is the cut's own day: not known at the cut
            self.db.execute("INSERT INTO googlebot_days VALUES(?, '/post/', ?, ?)", (S, day(n), hits))

    def test_only_days_before_the_cut(self):
        got = model.signals_of(model.signals_asof(self.db, day(0)), S, URL)
        self.assertEqual(got["g30"], 3)
        self.assertEqual(got["g_days"], 3)

    def test_trailing_slash_and_unfetched_page(self):
        sig = model.signals_asof(self.db, day(0))
        self.assertEqual(model.signals_of(sig, S, URL.rstrip("/"))["g30"], 3)
        never = model.signals_of(sig, S, f"https://{S}/never-fetched/")
        self.assertEqual((never["g30"], never["g_days"]), (0, model.CRAWL_WINDOW + 1))

    def test_uncovered_site_is_unknown_not_zero(self):
        got = model.signals_of(model.signals_asof(self.db, day(0)), OTHER, f"https://{OTHER}/x/")
        self.assertEqual((got["g30"], got["g_days"]), (None, None))
        vec = model.vector(dict(RAW, **got), (), ("log_googlebot_30d", "days_since_googlebot", "log_inbound_links"))
        self.assertTrue(all(np.isnan(vec[-3:])))

    def test_window_is_thirty_days(self):
        got = model.signals_of(model.signals_asof(self.db, day(12)), S, URL)
        self.assertEqual(got["g30"], 1 + 50 + 50)                # day -20 has left the window


class InboundAsOf(unittest.TestCase):
    def test_last_read_before_the_cut(self):
        db = new_db()
        db.executemany("INSERT INTO inbound_links_hist VALUES(?,?,?,?)", [
            (S, "2026-11-20T10:00:00+00:00", URL, 2), (S, "2026-11-27T10:00:00+00:00", URL, 5),
            (S, "2026-12-04T10:00:00+00:00", URL, 40)])
        sig = model.signals_asof(db, "2026-12-01")
        self.assertEqual(model.signals_of(sig, S, URL)["inbound"], 5)
        self.assertEqual(model.signals_of(sig, S, f"https://{S}/unlinked/")["inbound"], 0)
        self.assertIsNone(model.signals_of(sig, OTHER, f"https://{OTHER}/x/")["inbound"])

    def test_read_before_the_history_table(self):
        db = new_db()
        db.execute("INSERT INTO inbound_links VALUES(?,?,?,?)", (URL, S, 4, "2026-11-28T00:00:00+00:00"))
        self.assertEqual(model.signals_of(model.signals_asof(db, "2026-12-01"), S, URL)["inbound"], 4)
        self.assertIsNone(model.signals_of(model.signals_asof(db, "2026-11-28"), S, URL)["inbound"])

    def test_bing_read_keeps_history(self):
        db = new_db()

        class Client:
            def link_counts(self, burl, page):
                return {"Links": [{"Url": URL, "Count": 3}], "TotalPages": 1}
        bing.pull_inbound_links(db, Client(), {S: f"https://{S}/"}, force=True)
        bing.pull_inbound_links(db, Client(), {S: f"https://{S}/"}, force=True)
        self.assertEqual(db.execute("SELECT links FROM inbound_links_hist WHERE url=?", (URL,)).fetchone()[0], 3)
        self.assertGreaterEqual(db.execute("SELECT COUNT(*) FROM inbound_links_hist").fetchone()[0], 1)


class GooglebotDaysKept(unittest.TestCase):
    def test_backfilled_from_crawl_hits(self):
        db = new_db()
        db.execute("INSERT INTO crawl_days(site, day, read_at, rows, verified) VALUES(?,?,?,?,1)", (S, day(-1), "x", 3))
        db.executemany("INSERT INTO crawl_hits VALUES(?,?,?,?,?,?)", [
            (S, day(-1), "google", "/post/", 200, 4), (S, day(-1), "google", "/post/", 304, 1),
            (S, day(-1), "bing", "/post/", 200, 9)])
        crawl._migrate(db)
        rows = {(r[0], r[1]): r[2] for r in db.execute("SELECT path, day, hits FROM googlebot_days")}
        self.assertEqual(rows, {("/post/", day(-1)): 5, ("", day(-1)): 5})


RAW = {"site_rate": 0.3, "inl_all": 2, "inl_body": 1, "inl_indexed": 1, "words": 900, "near_dup": 0, "thin": 0, "trust": 0,
       "bing_impr": 3, "bing_click": 0, "age": 120, "depth": 2, "in_sitemap": 1, "is_post": 1, "pagerank": 1.0,
       "click_depth": 3, "g30": None, "g_days": None, "inbound": None}


@unittest.skipUnless(HAVE, "scikit-learn not installed")
class Spec(unittest.TestCase):
    def test_registered(self):
        s = model.SPECS["gbdt-crawl-v1"]
        self.assertEqual(s["kind"], "gbdt")
        self.assertEqual(s["calib"], "")
        self.assertTrue(set(s["extra"]) >= model.ASOF_EXTRAS)
        self.assertEqual([model.MONOTONE[e] for e in ("log_googlebot_30d", "days_since_googlebot", "log_inbound_links")],
                         [1, -1, 1])
        self.assertTrue(modeleval.Spec.of("gbdt-crawl-v1", s).asof())
        self.assertFalse(modeleval.Spec.of("gbdt-v1", model.SPECS["gbdt-v1"]).asof())

    def test_no_logistic_spec_uses_a_nan_feature(self):
        for name, s in model.SPECS.items():
            if s.get("kind", "logistic") == "logistic":
                self.assertFalse(model.ASOF_EXTRAS & set(s.get("extra") or ()), name)

    def rows(self, n, seed, leak=False):
        """Pages whose odds rise with Googlebot fetches known at the cut; `leak`: today's frame says the opposite."""
        rng = random.Random(seed)
        out, sig = [], {"google": {S: {}}, "covered": {S}, "day": "2026-12-01", "inbound": {}}
        for i in range(n):
            hits = rng.choice([0, 0, 1, 4, 12])
            url = f"https://{S}/p{i}/"
            sig["google"][S][f"/p{i}"] = [hits, "2026-11-28"] if hits else [0, None]
            y = 1.0 if rng.random() < 0.1 + 0.7 * (hits >= 4) else 0.0
            frame_raw = dict(RAW, g30=(0 if hits >= 4 else 12) if leak else hits, g_days=1, inbound=0)
            out.append(({"url": url, "site": S, "raw": frame_raw}, y))
        return out, sig

    def test_shadow_test_reads_the_cut_not_today(self):
        spec = modeleval.Spec.of("gbdt-crawl-v1", model.SPECS["gbdt-crawl-v1"])
        rows, sig = self.rows(900, 3, leak=True)
        train = [(r, y, "2026-11-20") for r, y in rows[:600]]
        test = [(r, y, "2026-12-03", "new") for r, y in rows[600:]]
        y = np.array([t[1] for t in test])
        p_cut, _ = modeleval.fit_and_score(spec, train, test, None, sig)
        X = spec.X(test, None, sig)
        col = spec.names().index("log_googlebot_30d")
        self.assertTrue(np.allclose(X[:, col], [np.log1p(sig["google"][S][f"/p{int(t[0]['url'].split('/p')[1].rstrip('/'))}"][0])
                                                 for t in test]))
        self.assertGreater(model.auc(y, p_cut), 0.7)

    def test_unknown_crawl_data_fits(self):
        m, _ = model.train([{"url": f"https://{S}/p{i}/", "site": S, "bucket": "INDEXED" if i % 3 else "CRAWLED_NOT_INDEXED",
                             "raw": dict(RAW, words=200 + 7 * i)} for i in range(300)], "gbdt-crawl-v1")
        self.assertEqual(m["kind"], "gbdt")
        p = model.predict(m, [model.vector(RAW, (), model.SPECS["gbdt-crawl-v1"]["extra"])])
        self.assertTrue(0 < float(p[0]) < 1)


@unittest.skipUnless(HAVE, "scikit-learn not installed")
class ShadowTestEndToEnd(unittest.TestCase):
    """daily() with the crawl spec on a synthetic portfolio: it runs, and fetches on or after the cut change nothing."""
    def build(self, after_cut_noise):
        from tests.test_model_eval import at, portfolio
        db, lab = portfolio(n=3000)
        db.executescript(crawl.SCHEMA)
        cut = "2026-11-15"
        sites = {r["site"] for r in lab}
        for site in sites:
            for n in range(-50, 20):
                db.execute("INSERT OR REPLACE INTO googlebot_days VALUES(?, '', ?, 0)", (site, day(n, "2026-11-10")))
        rng = random.Random(1)
        for r in lab:
            path = "/" + r["url"].split("/", 3)[3]
            if r["bucket"] == "INDEXED" and rng.random() < 0.6:          # crawl demand known before the cut
                db.execute("INSERT INTO googlebot_days VALUES(?,?,?,?)", (r["site"], path, "2026-11-02", 3))
            if after_cut_noise and r["bucket"] != "INDEXED":              # after the cut: must never be read
                db.execute("INSERT INTO googlebot_days VALUES(?,?,?,?)", (r["site"], path, cut, 40))
        specs = {"base-v1": model.SPECS["base-v1"], "gbdt-crawl-v1": dict(model.SPECS["gbdt-crawl-v1"],
                                                                         registered_at="2026-11-14")}
        return modeleval.daily(db, lab, "base-v1", specs, now=at(29), B=200)

    def test_runs_and_ignores_fetches_from_the_cut_on(self):
        clean, noisy = self.build(False), self.build(True)
        c = next(x for x in clean["candidates"] if x["name"] == "gbdt-crawl-v1")
        n = next(x for x in noisy["candidates"] if x["name"] == "gbdt-crawl-v1")
        self.assertGreater(c["n"], 0)
        self.assertIsNotNone(c["brier"])
        self.assertEqual((c["brier"], c["auc"]), (n["brier"], n["auc"]))


if __name__ == "__main__":
    unittest.main()
