"""Phase 3: link-graph features as a registered candidate spec (judged by modeleval like any other), and a donor-aware
simulate(): predicted lift from links comes from the related pages that could actually link to the page."""
import random
import sqlite3
import unittest
from unittest.mock import patch

import numpy as np

from engine import model, modeleval, related, store

RAW = {"site_rate": 0.3, "inl_all": 2, "inl_body": 1, "inl_indexed": 1, "words": 900, "near_dup": 0, "thin": 0, "trust": 0,
       "bing_impr": 3, "bing_click": 0, "age": 120, "depth": 2, "in_sitemap": 1, "is_post": 1, "pagerank": 0.5,
       "click_depth": 4}


class Features(unittest.TestCase):
    def test_extra_features_come_after_the_interactions(self):
        v = model.vector(RAW, (("is_post", "log_age"),), ("log_pagerank", "click_depth"))
        self.assertEqual(len(v), len(model.NAMES) + 3)
        self.assertAlmostEqual(v[-2], np.log(0.5))
        self.assertEqual(v[-1], 4.0)
        self.assertEqual(model.vector(RAW), model.vector(RAW, (), ()))

    def test_missing_graph_values_are_neutral_and_capped(self):
        raw = {k: v for k, v in RAW.items() if k not in ("pagerank", "click_depth")}
        v = model.vector(raw, (), ("log_pagerank", "click_depth"))
        self.assertEqual((v[-2], v[-1]), (0.0, float(model.NEUTRAL_DEPTH)))
        v = model.vector(dict(RAW, pagerank=0.0, click_depth=99), (), ("log_pagerank", "click_depth"))
        self.assertAlmostEqual(v[-2], np.log(model.PR_FLOOR))
        self.assertEqual(v[-1], float(model.UNREACHABLE))

    def test_the_graph_spec_is_registered_for_the_shadow_test(self):
        s = model.spec_of("agepost-graph-v1")
        self.assertEqual(s["extra"], ("log_pagerank", "click_depth"))
        self.assertEqual(model.spec_of("base-v1")["extra"], ())
        e = modeleval.Spec.of("agepost-graph-v1", model.SPECS["agepost-graph-v1"])
        self.assertEqual(e.extra, ("log_pagerank", "click_depth"))
        self.assertEqual(e.raw().extra, e.extra)
        rows = [({"url": "u", "raw": RAW}, 1.0, "2026-12-01")]
        self.assertEqual(e.X(rows, None).shape, (1, len(model.NAMES) + 3))

    def test_train_and_explain_with_graph_features(self):
        rng = random.Random(3)
        recs = []
        for i in range(200):
            pr = rng.choice([0.1, 0.2, 2.0, 4.0])
            idx = rng.random() < (0.85 if pr > 1 else 0.15)
            recs.append({"url": f"https://s{i % 2}.com/p{i}/", "site": f"s{i % 2}.com",
                         "bucket": "INDEXED" if idx else "CRAWLED_NOT_INDEXED",
                         "raw": dict(RAW, pagerank=pr, click_depth=rng.randint(1, 5), words=rng.randint(300, 2000))})
        m, meta = model.train(recs, "agepost-graph-v1")
        self.assertEqual(m["names"][-2:], ["log_pagerank", "click_depth"])
        self.assertEqual(m["spec"]["extra"], ["log_pagerank", "click_depth"])
        self.assertIn("log_pagerank", [d["feature"] for d in meta["drivers"]][:3])
        x = model.vector(dict(RAW, pagerank=0.1), (("is_post", "log_age"),), ("log_pagerank", "click_depth"))
        self.assertIn("little internal link equity", model.explain(m, x))


class Simulate(unittest.TestCase):
    def test_unknown_sources_keep_the_old_three_links(self):
        r = model.simulate(RAW, "add_links")
        self.assertEqual((r["inl_indexed"], r["inl_body"], r["inl_all"]), (4, 4, 5))
        self.assertEqual(r["pagerank"], RAW["pagerank"])

    def test_no_related_source_changes_nothing(self):
        self.assertEqual(model.simulate(RAW, "add_links", []), RAW)

    def test_real_sources_add_their_links_and_equity(self):
        r = model.simulate(RAW, "add_links", [0.4, 0.2])
        self.assertEqual(r["inl_body"], 3)
        self.assertAlmostEqual(r["pagerank"], 0.5 + model.DAMPING * 0.6)
        r = model.simulate(RAW, "add_links", [1.0, 1.0, 1.0, 1.0, 1.0])
        self.assertEqual(r["inl_body"], 1 + model.DONORS_MAX)


def counts(*words):
    return {w: 3 for w in words}


class Donors(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.executescript(store.SCHEMA)

    def index(self):
        c = {f"https://s.com/{k}/": counts(*v) for k, v in {
            "target": ("basil", "pesto", "garden", "harvest"), "donor": ("basil", "pesto", "garden", "sauce"),
            "weak": ("basil", "pesto", "harvest", "jar"), "far": ("engine", "piston", "oil", "torque"),
            "lonely": ("violin", "bow", "rosin", "string"), "f1": ("engine", "oil", "garden", "jar"),
            "f2": ("piston", "torque", "sauce", "string"), "f3": ("bow", "rosin", "oil", "harvest")}.items()}
        return related.Index(c)

    def test_related_among_matches_cosine_and_skips_self(self):
        idx = self.index()
        t, d = "https://s.com/target/", "https://s.com/donor/"
        got = idx.related_among([t], {t, d, "https://s.com/far/"}, 0.1)
        self.assertEqual([u for _, u in got[t]], [d])
        self.assertAlmostEqual(got[t][0][0], idx.cosine(t, d), places=5)

    def test_link_donors_ranks_related_trusted_pages_by_equity(self):
        u = lambda k: f"https://s.com/{k}/"
        self.db.executemany("INSERT INTO page_graph(url, site, pagerank, out_links) VALUES(?,?,?,?)",
                            [(u("donor"), "s.com", 3.0, 2), (u("weak"), "s.com", 0.5, 4), (u("far"), "s.com", 9.0, 0)])
        recs = [{"url": u(k), "site": "s.com", "bucket": b, "flags": set(), "ignored": False}
                for k, b in (("target", "CRAWLED_NOT_INDEXED"), ("lonely", "DISCOVERED_NOT_INDEXED"),
                             ("donor", "INDEXED"), ("weak", "INDEXED"), ("far", "INDEXED"))]
        with patch.object(related, "site_index", return_value=self.index()):
            got = model.link_donors(self.db, recs)
        self.assertEqual(got[u("target")], [1.0, 0.1])          # 3.0/(1+2), 0.5/(1+4); 'far' is off-subject
        self.assertEqual(got[u("lonely")], [])                   # nothing on its subject: links predicted to do nothing

    def test_sites_without_stored_text_stay_unknown(self):
        recs = [{"url": "https://x.com/a/", "site": "x.com", "bucket": "CRAWLED_NOT_INDEXED", "flags": set(), "ignored": False}]
        with patch.object(related, "site_index", return_value=None):
            self.assertEqual(model.link_donors(self.db, recs), {})


if __name__ == "__main__":
    unittest.main()
