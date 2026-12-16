"""Anchor diversity: the engine never piles one wording onto one page.

On 3 Dec 2026, 129 of the 357 links the engine had applied were the 3rd or later use of one wording for one target; 18
pages linked /pythagorean-numerology-calculator-guide/ as "Pythagorean numerology" (18 of its 22 in-text links). New
links are capped at 2 per (target, wording), and a wording may not make up more than half of a target's in-text inbound
anchors. Existing links are never undone; owner-approved links are applied as the owner decided."""
import sqlite3
import unittest
from unittest.mock import patch

from engine import links, store

SITE = "plants.test"
TARGET = "https://plants.test/philodendron-watering-tips/"
QUERY = "how often to water philodendron"
OTHER = "philodendron watering schedule"


def sentence(phrase):
    return (f"<p>Readers who keep both plants often ask about {phrase} for vines compared with monstera, and the answer "
            "depends on light, pot size and the season.</p>")


class FakeWP:
    ok = True

    def __init__(self, texts):
        self.texts = texts

    def corpus(self, after=None):
        for i, (url, raw) in enumerate(self.texts.items()):
            yield {"url": url, "raw": raw, "modified": "2026-11-01T00:00:00", "id": i + 1, "type": "posts"}


def source(n):
    return f"https://plants.test/monstera-care-guide-{n}/"


class ProposeTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript(store.SCHEMA)
        for m in store.MIGRATIONS:
            try:
                self.db.execute(m)
            except sqlite3.OperationalError:
                pass
        self.texts = {TARGET: "<p>Target body text without any link back to the source page here.</p>"}
        self.titles = {TARGET: "10 Essential Philodendron Watering Tips for Lush Growth"}
        self.opps = {"items": [{"kind": "close_to_top", "src": "google", "url": TARGET, "gain": 61.0,
                                "queries": [{"query": QUERY, "pos": 5.7, "impr": 1972, "clicks": 0, "gain": 61.0},
                                            {"query": OTHER, "pos": 6.2, "impr": 900, "clicks": 0, "gain": 20.0}]}]}
        for q, pos in ((QUERY, 5.7), (OTHER, 6.2)):
            self.db.execute("INSERT INTO page_queries(src, url, site, query, clicks, impr, pos, win_end) "
                            "VALUES('google',?,?,?,0,500,?,'2026-11-01')", (TARGET, SITE, q, pos))
        self.logs = []
        p = patch.object(links, "log", side_effect=lambda m, *a, **k: self.logs.append(m))
        p.start()
        self.addCleanup(p.stop)

    def page(self, url, title, raw):
        self.titles[url], self.texts[url] = title, raw

    def applied(self, n, anchor=QUERY):
        for i in range(n):
            self.db.execute("INSERT INTO link_ops(id, site, source, target, anchor, status, applied_at) "
                            "VALUES(?,?,?,?,?,'applied','2026-11-20T00:00:00+00:00')",
                            (f"old{i}{anchor[:4]}", SITE, f"https://plants.test/old-{i}/", TARGET, anchor))

    def propose(self):
        for url, title in self.titles.items():
            self.db.execute("INSERT OR REPLACE INTO audits(url, title) VALUES(?, ?)", (url, title))
        buckets = {u: ("INDEXED", set()) for u in self.texts}
        rows = [{"url": u, "kind": "post", "gsc_clicks": 5, "bing_clicks": 2} for u in self.texts]
        results = {SITE: {"buckets": buckets, "rows": rows, "opportunities": self.opps}}
        return links.propose(self.db, results, {}, {SITE: FakeWP(self.texts)})

    def wordings(self, out):
        return [links.anchor_key(p["anchor"]) for p in out if p["target"] == TARGET]

    def test_two_applied_links_with_a_wording_close_it_for_the_target(self):
        self.page(source(1), "Monstera Care Guide for Beginners", sentence(QUERY))
        self.page(source(2), "Monstera Light Needs Explained", sentence(OTHER))
        self.applied(2)
        out = self.propose()
        self.assertNotIn(links.anchor_key(QUERY), self.wordings(out))
        self.assertEqual(self.wordings(out), [links.anchor_key(OTHER)], "another wording of the same target is offered")
        self.assertTrue(any("1 repeated wording" in m for m in self.logs if m.startswith(f"[links] {SITE}: ")), self.logs)

    def test_one_applied_link_still_allows_the_wording(self):
        self.page(source(1), "Monstera Care Guide for Beginners", sentence(QUERY))
        self.applied(1)
        self.assertEqual(self.wordings(self.propose()), [links.anchor_key(QUERY)])

    def test_a_wording_that_already_dominates_the_inbound_links_is_refused(self):
        # 3 of the 4 in-text links to the target already say QUERY.
        for i, anchor in enumerate((QUERY, QUERY, QUERY.title(), "philodendron care")):
            self.page(f"https://plants.test/linked-{i}/", f"Linked Page {i} Pothos", f'<p>See <a href="{TARGET}">{anchor}</a> for more.</p>')
        self.page(source(1), "Monstera Care Guide for Beginners", sentence(QUERY))
        self.page(source(2), "Monstera Light Needs Explained", sentence(OTHER))
        self.assertEqual(self.wordings(self.propose()), [links.anchor_key(OTHER)])

    def test_one_run_gives_at_most_two_links_with_one_wording(self):
        for n, title in enumerate(("Monstera Care Guide", "Pothos Basics Explained", "Calathea Humidity Notes")):
            self.page(source(n), title, sentence(QUERY))
        out = self.propose()
        self.assertEqual(self.wordings(out), [links.anchor_key(QUERY)] * 2)
        self.assertEqual(links.MAX_PER_TARGET, 3, "the per-target cap itself is unchanged")

    def test_out_anchors(self):
        raw = (f'<p>Read <a class="x" href="{TARGET}#top">How Often to <b>Water</b> Philodendron</a> and '
               '<a href="https://plants.test/other">Other</a> and <a name="n">no href</a> and '
               '<a href="mailto:x@plants.test">mail</a>.</p>')
        self.assertEqual(links.out_anchors(raw), [[TARGET.rstrip("/"), "how often to water philodendron"],
                                                  ["https://plants.test/other", "other"]])
        self.assertEqual(links.anchor_key("Pythagorean Numerology"), ("pythagorean", "numerology"))
        self.assertEqual(links.anchor_key("Running Shoes"), links.anchor_key("running shoe"))

    def test_worn(self):
        from collections import Counter
        k = links.anchor_key(QUERY)
        self.assertTrue(links.worn(Counter({k: 2}), Counter(), Counter(), k))
        self.assertTrue(links.worn(Counter({k: 1}), Counter(), Counter({k: 1}), k))
        self.assertFalse(links.worn(Counter({k: 1}), Counter(), Counter(), k))
        self.assertFalse(links.worn(Counter(), Counter({k: 2, ("a", "b"): 1}), Counter(), k), "3 inbound links: too few to judge")
        self.assertTrue(links.worn(Counter(), Counter({k: 3, ("a", "b"): 1}), Counter(), k))
        self.assertTrue(links.worn(Counter(), Counter({k: 2, ("a", "b"): 2}), Counter(), k), "3 of 5 would be over half")
        self.assertFalse(links.worn(Counter(), Counter({k: 2, ("a", "b"): 3}), Counter(), k), "3 of 6 is not over half")


WORDS = ["Shoes", "shoes", "SHOES", "berries", "Ies", "lies", "glass", "boxes", "watches", "dishes", "churches", "bus",
         "this", "is", "s", "", "succulents", "2026s", "x", "Philodendrons", "mice", "news", "species", "analysis"]


class CacheTest(unittest.TestCase):
    """links.stem, anchor_key and _target_key are kept for recently seen arguments, with a bound: a long-running engine
    does not grow with every new word, and a cached answer is the function's own answer."""

    def test_stem_is_cached_with_a_bound_and_answers_as_before(self):
        info = links.stem.cache_info()
        self.assertIsInstance(info.maxsize, int)
        self.assertGreater(info.maxsize, 1000)
        for w in WORDS * 2:
            self.assertEqual(links.stem(w), links.stem.__wrapped__(w), w)
        self.assertEqual([t for t, _, _ in links.tokens("Women&#8217;s Running Shoes")], ["women", "running", "shoe"])
        for i in range(info.maxsize + 50):
            links.stem(f"w{i}s")
        self.assertLessEqual(links.stem.cache_info().currsize, info.maxsize)

    def test_anchor_and_address_keys_are_cached_with_a_bound_and_answer_as_before(self):
        for f in (links.anchor_key, links._target_key):
            self.assertIsInstance(f.cache_info().maxsize, int)
        for text in ["Pythagorean Numerology", "pythagorean numerology", None, "", "How Often to  Water", "Women&#8217;s Shoes"] * 2:
            self.assertEqual(links.anchor_key(text), links.anchor_key.__wrapped__(text), text)
        for url in [TARGET, TARGET + "#top", "HTTPS://Plants.Test:443/a/", "mailto:x@plants.test", "", None, "/relative/"] * 2:
            self.assertEqual(links._target_key(url), links._target_key.__wrapped__(url), url)
        raw = "".join(f'<p>See <a href="{u}">{t}</a>.</p>' for u, t in [(TARGET, "How Often to Water"), (TARGET + "#x", "how often to water"),
                                                                     ("https://Plants.test/b", "B&amp;Q <b>Shoes</b>"), ("/rel", "Rel")] * 3)
        with patch.object(links, "anchor_key", links.anchor_key.__wrapped__), \
                patch.object(links, "_target_key", links._target_key.__wrapped__), patch.object(links, "stem", links.stem.__wrapped__):
            uncached = links.out_anchors(raw)
        self.assertEqual(links.out_anchors(raw), uncached)
        self.assertEqual(links.out_anchors(raw), uncached)
        size = links.anchor_key.cache_info().maxsize
        for i in range(size + 50):
            links.anchor_key(f"wording {i}")
        self.assertLessEqual(links.anchor_key.cache_info().currsize, size)


def link(status="proposed", n=1, site="plantastichaven.com", anchor="how often to water philodendron"):
    return {"id": f"{n:016x}", "site": site, "source": f"https://{site}/s{n}/", "target": f"https://{site}/t/",
            "anchor": anchor, "status": status}


class ApplyTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript(store.SCHEMA)
        for m in store.MIGRATIONS:
            try:
                self.db.execute(m)
            except sqlite3.OperationalError:
                pass
        self.applied, self.reports, self.logs = [], [], []
        for target, fake in (("_apply_one", self.fake_apply), ("_log_change", lambda *a: None),
                             ("_site_guard_check", lambda: "CLEAN"), ("log", lambda m, *a, **k: self.logs.append(m))):
            p = patch.object(links, target, side_effect=fake)
            p.start()
            self.addCleanup(p.stop)

    def fake_apply(self, db, lk, wpc, auto=False):
        self.applied.append(lk["id"])
        db.execute("INSERT INTO link_ops(id, site, source, target, anchor, status, applied_at) VALUES(?,?,?,?,?,?,?)",
                   (lk["id"], lk["site"], lk["source"], lk["target"], lk["anchor"], "applied", "2026-12-03T00:00:00+00:00"))
        db.execute("INSERT INTO link_auto(id, auto) VALUES(?,?)", (lk["id"], int(auto)))
        return True, "ok"

    def old(self, n, site="plantastichaven.com", anchor="How Often to Water Philodendron", target=None):
        for i in range(n):
            self.db.execute("INSERT INTO link_ops(id, site, source, target, anchor, status, applied_at) VALUES(?,?,?,?,?,?,?)",
                            (f"old{i}", site, f"https://{site}/o{i}/", target or f"https://{site}/t/", anchor, "applied",
                             "2026-11-01T00:00:00+00:00"))

    def apply(self, items, settings=None):
        """The autopilot on and plantastichaven opted out of strict treatment; the weekly budget lifted (tested in
        test_link_autopilot_default) so the wording cap is exercised alone."""
        clients = {lk["site"]: object() for lk in items}
        settings = settings or {"link_autopilot": True, "strict_opt_out": ["plantastichaven.com"]}
        with patch("engine.pacing.gate", return_value=(True, "")):
            return links.apply(self.db, items, settings, clients, lambda *a: self.reports.append(a))

    def test_an_auto_link_over_the_cap_is_left_for_the_owner(self):
        self.old(2)
        self.apply([link()])
        self.assertEqual((self.applied, self.reports), ([], []))
        self.assertIn("[links] left for the owner: this wording already links to https://plantastichaven.com/t/ 2 times", self.logs)

    def test_the_owner_approved_link_is_applied_as_decided(self):
        self.old(2)
        self.apply([link("approved")])
        self.assertEqual(self.applied, [f"{1:016x}"])
        self.assertEqual(len(self.reports), 1)

    def test_below_the_cap_and_within_one_batch(self):
        self.old(1, target="https://plantastichaven.com/t")        # stored without the trailing slash: the same page
        self.apply([link(n=1), link(n=2), link(n=3, anchor="philodendron watering")])
        self.assertEqual(self.applied, [f"{1:016x}", f"{3:016x}"], "the second one in the batch would be the 3rd use")

    def test_existing_links_are_never_touched(self):
        self.old(3)
        before = [tuple(r) for r in self.db.execute("SELECT * FROM link_ops ORDER BY id")]
        self.apply([link()])
        self.assertEqual([tuple(r) for r in self.db.execute("SELECT * FROM link_ops ORDER BY id")], before)

    def test_strict_sites_still_never_auto_apply(self):
        self.apply([link(site="gearuptofit.com", anchor="unique words here")])
        self.assertEqual(self.applied, [])


if __name__ == "__main__":
    unittest.main()
