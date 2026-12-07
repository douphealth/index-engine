"""The gradient-boosted candidate specs (gbdt-v1, gbdt-calib-v1): monotone constraints, batched explanations, the
shadow test's fit path, and what is stored."""
import random
import unittest

import numpy as np

from engine import model, modeleval

try:
    import sklearn  # noqa: F401
    HAVE = True
except ImportError:
    HAVE = False

RAW = {"site_rate": 0.3, "inl_all": 2, "inl_body": 1, "inl_indexed": 1, "words": 900, "near_dup": 0, "thin": 0, "trust": 0,
       "bing_impr": 3, "bing_click": 0, "age": 120, "depth": 2, "in_sitemap": 1, "is_post": 1, "pagerank": 1.0,
       "click_depth": 3}


def records(n=600, seed=5):
    rng = random.Random(seed)
    out = []
    for i in range(n):
        body = rng.choice([0, 0, 1, 3, 6, 20])
        dup = int(rng.random() < 0.2)
        p = 0.15 + 0.55 * (body >= 3) - 0.1 * dup
        out.append({"url": f"https://s{i % 3}.com/p{i}/", "site": f"s{i % 3}.com",
                    "bucket": "INDEXED" if rng.random() < p else "CRAWLED_NOT_INDEXED",
                    "raw": dict(RAW, inl_body=body, inl_all=body + 5, near_dup=dup, words=rng.randint(200, 2500),
                                pagerank=rng.choice([0.2, 1.0, 3.0]), click_depth=rng.randint(1, 6))})
    return out


@unittest.skipUnless(HAVE, "scikit-learn not installed")
class Gbdt(unittest.TestCase):
    def test_registered_with_monotone_directions(self):
        for name in ("gbdt-v1", "gbdt-calib-v1"):
            self.assertEqual(model.spec_of(name)["kind"], "gbdt")
        self.assertEqual(model.spec_of("base-v1")["kind"], "logistic")
        self.assertEqual((model.MONOTONE["inl_body"], model.MONOTONE["near_dup"], model.MONOTONE["click_depth"]), (1, -1, -1))
        self.assertTrue(set(model.MONOTONE) <= set(model.NAMES) | set(model.EXTRA))

    def test_learns_the_threshold_and_respects_monotonicity(self):
        m, meta = model.train(records(), "gbdt-v1")
        self.assertEqual(m["kind"], "gbdt")
        self.assertEqual(m["spec"]["kind"], "gbdt")
        self.assertIn(meta["quality"], ("good", "fair"))
        extra = ("log_pagerank", "click_depth")
        p = [float(model.predict(m, [model.vector(dict(RAW, inl_body=b, inl_all=b + 5), (), extra)])[0])
             for b in range(0, 30)]
        self.assertTrue(all(b >= a - 1e-12 for a, b in zip(p, p[1:])), "more body links never lowers the odds")
        self.assertGreater(p[3] - p[0], p[23] - p[20])
        dup = float(model.predict(m, [model.vector(dict(RAW, near_dup=1), (), extra)])[0])
        self.assertLessEqual(dup, float(model.predict(m, [model.vector(RAW, (), extra)])[0]))
        self.assertIn("inl_body", [d["feature"] for d in meta["drivers"]][:3])

    def test_explanations_are_batched_and_in_words(self):
        m, _ = model.train(records(), "gbdt-v1")
        X = np.array([model.vector(dict(RAW, inl_body=0, inl_all=0), (), ("log_pagerank", "click_depth")),
                      model.vector(dict(RAW, inl_body=20, inl_all=25), (), ("log_pagerank", "click_depth"))])
        whys = model.explain_many(m, X)
        self.assertEqual(len(whys), 2)
        self.assertIn("few links from article text", whys[0])
        self.assertEqual(model.explain(m, X[0]), whys[0])

    def test_shadow_test_fits_the_tree_spec(self):
        spec = modeleval.Spec.of("gbdt-v1", model.SPECS["gbdt-v1"])
        self.assertEqual((spec.kind, spec.raw().kind), ("gbdt", "gbdt"))
        recs = records(300)
        train = [(r, 1.0 if r["bucket"] == "INDEXED" else 0.0, "2026-11-01") for r in recs[:200]]
        test = [(r, 1.0 if r["bucket"] == "INDEXED" else 0.0, "2026-12-01", "new") for r in recs[200:]]
        p, m = modeleval.fit_and_score(spec, train, test)
        self.assertEqual((m["kind"], len(p)), ("gbdt", 100))
        self.assertTrue(((p > 0) & (p < 1)).all())

    def test_logistic_specs_are_unchanged(self):
        m, _ = model.train(records(), "agepost-v1")
        self.assertNotIn("kind", m)
        self.assertEqual(m["spec"], {"name": "agepost-v1", "inter": [["is_post", "log_age"]]})


if __name__ == "__main__":
    unittest.main()
