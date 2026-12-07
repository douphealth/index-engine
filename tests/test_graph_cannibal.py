"""Phase 2: click depth and internal PageRank (engine/graph.py), cannibalization routing (engine/cannibal.py) and donor
authority in link proposals (links.donor_equities)."""
import math
import sqlite3
import unittest

from engine import cannibal, diagnose, graph, links, related, store

H = "https://s.com/"


def u(slug):
    return f"https://s.com/{slug}/"


class Graph(unittest.TestCase):
    def test_depth_is_clicks_from_home_not_slashes(self):
        deep_slug = "2026/05/deep-slug"
        urls = [H, u("a"), u(deep_slug), u("lonely")]
        out_of = {H: {u("a").rstrip("/"), u(deep_slug).rstrip("/")}, u("a"): {H.rstrip("/")}}
        g = graph.build(urls, out_of)
        self.assertEqual(g[H]["depth"], 0)
        self.assertEqual(g[u(deep_slug)]["depth"], 1)
        self.assertIsNone(g[u("lonely")]["depth"])

    def test_pagerank_mean_is_one_and_hubs_collect_more(self):
        urls = [H] + [u(f"p{i}") for i in range(10)]
        hub = u("p0").rstrip("/")
        out_of = {x: {hub} for x in urls if x != u("p0")}
        out_of[u("p0")] = {H.rstrip("/")}
        g = graph.build(urls, out_of)
        self.assertAlmostEqual(sum(n["pagerank"] for n in g.values()) / len(g), 1.0, places=3)
        self.assertEqual(max(g, key=lambda k: g[k]["pagerank"]), u("p0"))
        self.assertEqual((g[u("p0")]["in"], g[H]["out"]), (10, 1))

    def test_no_home_no_depth_and_empty_site(self):
        g = graph.build([u("a"), u("b")], {u("a"): {u("b").rstrip("/")}})
        self.assertIsNone(g[u("b")]["depth"])
        self.assertEqual(graph.build([], {}), {})

    def test_equity_splits_over_links(self):
        self.assertEqual(graph.donor_equity({"pagerank": 3.0, "out": 2}), 1.0)
        self.assertEqual(graph.donor_equity(None), 0.0)

    def test_stored_per_page(self):
        db = sqlite3.connect(":memory:")
        db.executescript(store.SCHEMA)
        graph.store(db, "s.com", graph.build([H, u("a")], {H: {u("a").rstrip("/")}}), "2026-12-07")
        self.assertEqual(db.execute("SELECT depth FROM page_graph WHERE url=?", (u("a"),)).fetchone()[0], 1)


class FakeText:
    def __init__(self, sims):
        self.sims = sims                         # {(a, b): cosine}

    def __contains__(self, url):
        return any(url in k for k in self.sims)

    def cosine(self, a, b):
        return self.sims.get((a, b), self.sims.get((b, a), 0.0))

    def nearest(self, a, among=None, k=20):
        found = [(c, y if x == a else x) for (x, y), c in self.sims.items() if a in (x, y)]
        return sorted([(c, v) for c, v in found if among is None or v in among], reverse=True)[:k]


def row(url, kind="post", clicks=0, impr=0):
    return {"url": url, "kind": kind, "gsc_clicks": clicks, "bing_clicks": 0, "gsc_impr": impr, "bing_impr": 0}


class Cannibal(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.executescript(store.SCHEMA)

    def test_same_subject_as_a_stronger_indexed_page(self):
        rows = [row(u("new")), row(u("old"), clicks=40)]
        buckets = {u("new"): ("CRAWLED_NOT_INDEXED", []), u("old"): ("INDEXED", [])}
        found = cannibal.find(self.db, "s.com", rows, buckets, FakeText({(u("new"), u("old")): 0.62}))
        self.assertEqual(found[u("new")]["peer"], u("old"))
        self.assertIn("redirect", cannibal.action(found[u("new")]))

    def test_never_toward_a_weaker_page_or_below_the_bar(self):
        rows = [row(u("new"), clicks=5), row(u("old"))]
        buckets = {u("new"): ("CRAWLED_NOT_INDEXED", []), u("old"): ("INDEXED", [])}
        self.assertEqual(cannibal.find(self.db, "s.com", rows, buckets, FakeText({(u("new"), u("old")): 0.9})), {})
        rows = [row(u("new")), row(u("old"), clicks=5)]
        self.assertEqual(cannibal.find(self.db, "s.com", rows, buckets, FakeText({(u("new"), u("old")): 0.4})), {})

    def test_shared_searches_are_enough_when_text_is_unknown(self):
        q = [("bing", u("new"), "s.com", f"q{i}", 0, 10, 8.0, "2026-12-01") for i in range(4)]
        q += [("google", u("old"), "s.com", f"q{i}", 1, 50, 4.0, "2026-12-01") for i in range(3)]
        self.db.executemany("INSERT INTO page_queries VALUES(?,?,?,?,?,?,?,?)", q)
        rows = [row(u("new"), impr=40), row(u("old"), clicks=3, impr=150)]
        buckets = {u("new"): ("DISCOVERED_NOT_INDEXED", []), u("old"): ("INDEXED", [])}
        found = cannibal.find(self.db, "s.com", rows, buckets, FakeText({}))
        self.assertEqual((found[u("new")]["shared"], found[u("new")]["query_share"]), (3, 0.75))

    def test_ignored_and_taxonomy_pages_are_left_alone(self):
        rows = [row(u("new")), row(u("old"), clicks=40), row(u("cat"), kind="taxonomy")]
        buckets = {u("new"): ("CRAWLED_NOT_INDEXED", ["IGNORED"]), u("old"): ("INDEXED", []),
                   u("cat"): ("CRAWLED_NOT_INDEXED", [])}
        sims = {(u("new"), u("old")): 0.9, (u("cat"), u("old")): 0.9}
        self.assertEqual(cannibal.find(self.db, "s.com", rows, buckets, FakeText(sims)), {})

    def test_thresholds_agree_with_related(self):
        self.assertEqual(cannibal.SAME_SUBJECT, related.SAME_SUBJECT)
        self.assertGreater(cannibal.TEXT_MIN, related.SAME_SUBJECT)

    def test_diagnosis_puts_the_merge_first(self):
        self.assertEqual(diagnose.QUALITY[0], "CANNIBAL")
        self.assertEqual(diagnose._quality(["THIN", "CANNIBAL"]), ["CANNIBAL", "THIN"])


class Donors(unittest.TestCase):
    def test_bonus_is_relative_to_the_median_source_and_bounded(self):
        g = {u("a"): {"pagerank": 1.0, "out": 9}, u("b"): {"pagerank": 10.0, "out": 9},
             u("c"): {"pagerank": 0.01, "out": 99}, u("d"): {"pagerank": 1.0, "out": 9}}
        buckets = {k: ("INDEXED", []) for k in g}
        bonus = links.donor_equities(g, buckets, set(g))
        self.assertEqual(bonus[u("a")], 0.0)
        self.assertAlmostEqual(bonus[u("b")], links.DONOR_WEIGHT * math.log(10), places=6)
        self.assertEqual(bonus[u("c")], links.DONOR_RANGE[0])

    def test_no_graph_changes_nothing(self):
        self.assertEqual(links.donor_equities({}, {u("a"): ("INDEXED", [])}, {u("a")}), {})


if __name__ == "__main__":
    unittest.main()
