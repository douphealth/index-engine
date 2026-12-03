"""Page-level click-through test and the honest 'not enough clicks' state.

On 3 Dec 2026 only 13 page/search pairs in the portfolio had the impressions the pair-level low_ctr test needs (80 at
position 5.5 or better). A page's searches at position 10 or better, judged together, often have the power: 57 Bing
pages and 3 Google pages could be tested that way. Most Google-only sites had under 20 Google clicks in 4 weeks, which
cannot show a click-through problem at all: the dashboard says so instead of guessing."""
import math
import sqlite3
import unittest

from engine import opportunities as op, store

SITE = "site.example"
URL = f"https://{SITE}/mice-climb/"
CURVE = [0.30, 0.15, 0.10, 0.10, 0.05, 0.05] + [0.02] * 4 + [0.01] * 10
CURVES = {"bing": CURVE, "google": CURVE}


def row(query, impr, pos, clicks=0, url=URL, src="bing", title="Can Mice Climb Walls?"):
    return {"src": src, "url": url, "query": query, "clicks": clicks, "impr": impr, "pos": pos, "title": title, "h1": title,
            "description": ""}


# Six searches at positions 3-6: the site's own click-through there expects 2+2+2+2+1+1 = 10 clicks.
SIX = [row("can mice climb walls", 20, 3.0), row("can mice climb", 20, 4.0), row("mice climbing walls", 40, 5.0),
       row("can a mouse climb a wall", 40, 6.0), row("do mice climb", 10, 3.0), row("mice climb", 10, 4.0)]


def with_clicks(rows, clicks):
    out = [dict(r) for r in rows]
    for i in range(clicks):
        out[i % len(out)]["clicks"] += 1
    return out


class Poisson(unittest.TestCase):
    def test_exact_lower_tail(self):
        self.assertAlmostEqual(op.p_pois_at_most(1, 10.0), 11 * math.exp(-10), places=12)
        self.assertAlmostEqual(op.p_pois_at_most(0, 3.0), math.exp(-3), places=12)
        self.assertEqual(op.p_pois_at_most(0, 0.0), 1.0)
        self.assertEqual(op.p_pois_at_most(-1, 2.0), 0.0)
        self.assertAlmostEqual(op.p_pois_at_most(400, 400.0), 0.5133, places=3)     # large counts stay finite
        self.assertLessEqual(op.p_pois_at_most(5000, 10.0), 1.0)


class PageCtr(unittest.TestCase):
    def test_ten_expected_clicks_and_one_click_is_flagged(self):
        items, testable = op.page_ctr(with_clicks(SIX, 1), CURVES, set())
        self.assertEqual(dict(testable), {"bing": 1})
        self.assertEqual(len(items), 1)
        x = items[0]
        self.assertEqual((x["kind"], x["scope"], x["src"], x["url"]), ("low_ctr", "page", "bing", URL))
        self.assertAlmostEqual(x["expected_clicks"], 10.0, places=1)
        self.assertEqual(x["clicks_total"], 1)
        self.assertAlmostEqual(x["gain"], 9.0, places=1)
        self.assertLess(x["chance"], op.P_CHANCE)
        self.assertEqual(len(x["queries"]), 6)
        self.assertIn("about 10", x["advice"])

    def test_too_few_expected_clicks_is_not_testable(self):
        small = [row("can mice climb walls", 10, 3.0), row("can mice climb", 10, 4.0), row("mice climb", 10, 5.0)]   # 2.5
        items, testable = op.page_ctr(small, CURVES, set())
        self.assertEqual((items, dict(testable)), ([], {}))

    def test_six_tenths_of_the_expected_clicks_is_not_flagged(self):
        items, testable = op.page_ctr(with_clicks(SIX, 6), CURVES, set())
        self.assertEqual((items, dict(testable)), ([], {"bing": 1}))

    def test_only_searches_at_position_10_or_better_and_no_brand_searches(self):
        far = [dict(r, pos=r["pos"] + 8) for r in SIX]
        self.assertEqual(op.page_ctr(far, CURVES, set())[0], [])
        brand = [dict(r, query="micegone " + r["query"]) for r in SIX]
        self.assertEqual(op.page_ctr(brand, CURVES, {"micegone"}), ([], {}))
        self.assertEqual(op.page_ctr(SIX, {"google": CURVE}, set()), ([], {}), "no curve for the engine: no test")


def memory_db():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript(store.SCHEMA)
    for migration in store.MIGRATIONS:
        try:
            db.execute(migration)
        except sqlite3.OperationalError:
            pass
    return db


class InTheSiteAnalysis(unittest.TestCase):
    def setUp(self):
        self.db = memory_db()
        self.addCleanup(self.db.close)
        self.db.execute("INSERT INTO urls(url, site) VALUES (?, ?)", (URL, SITE))
        self.db.execute("INSERT INTO audits(url, status, title, h1) VALUES (?, 200, ?, ?)", (URL, "Can Mice Climb Walls?", "Can mice climb walls?"))

    def put(self, rows):
        for r in rows:
            self.db.execute("INSERT INTO page_queries(src, url, site, query, clicks, impr, pos) VALUES (?,?,?,?,?,?,?)",
                            (r["src"], r["url"], SITE, r["query"], r["clicks"], r["impr"], r["pos"]))

    def test_a_page_flagged_by_both_rules_is_listed_once(self):
        # 200 impressions at position 2 and no click: the pair rule flags the search, the page rule flags the page.
        self.put([row("can mice climb walls", 200, 2.0), row("can mice climb", 20, 4.0), row("mice climbing", 20, 5.0)])
        res = op.analyze(self.db, SITE, {URL: ("INDEXED", set())}, prior=CURVES)
        low = [x for x in res["items"] if x["kind"] == "low_ctr"]
        self.assertEqual(len(low), 1)
        self.assertNotIn("scope", low[0], "the search-level item names the search and stays as it was")
        self.assertEqual(low[0]["query"], "can mice climb walls")
        self.assertEqual(res["totals"]["low_ctr"], 1)
        self.assertEqual(res["totals"]["ctr_testable"], {"bing": 1, "google": 0})

    def test_a_page_only_the_page_rule_sees_is_listed_with_its_scope(self):
        # Four searches at position 3, each too small for the search-level rules (under 30 and under 80 impressions).
        self.put([row(q, 25, 3.0) for q in ("can mice climb walls", "can mice climb", "do mice climb walls", "mice climb up walls")])
        res = op.analyze(self.db, SITE, {URL: ("INDEXED", set())}, prior=CURVES)
        low = [x for x in res["items"] if x["kind"] == "low_ctr"]
        self.assertEqual([x.get("scope") for x in low], ["page"])
        self.assertEqual([x["kind"] for x in res["items"] if x["gain"] is not None], ["low_ctr"])
        self.assertAlmostEqual(res["totals"]["gain"], sum(x["gain"] for x in res["items"] if x["gain"] is not None), places=1)

    def test_a_close_to_top_page_stays_one_item(self):
        # 900 impressions at position 6 and no click: close_to_top lists the page; the page rule adds no second item.
        self.put([row(q, 300, 6.0) for q in ("water ferns", "how to water ferns", "fern watering")])
        res = op.analyze(self.db, SITE, {URL: ("INDEXED", set())}, prior=CURVES)
        self.assertEqual([x["kind"] for x in res["items"] if x.get("url") == URL], ["close_to_top"])

    def test_a_page_level_finding_stands_next_to_a_topic_of_small_searches(self):
        self.put([row(q, 29, 5.0) for q in ("can mice climb walls", "can mice climb", "can mice climb a wall", "mice climb walls")])
        res = op.analyze(self.db, SITE, {URL: ("INDEXED", set())}, prior=CURVES)
        self.assertEqual(sorted((x["kind"], x.get("scope")) for x in res["items"] if x.get("url") == URL),
                         [("long_tail", None), ("low_ctr", "page")])

    def test_a_site_with_12_google_clicks_cannot_judge_click_through_on_google(self):
        self.put([row("can mice climb walls", 300, 3.0, clicks=8, src="google"), row("can mice climb", 100, 5.0, clicks=4, src="google"),
                  row("can mice climb walls", 900, 3.0, clicks=60, src="bing")])
        res = op.analyze(self.db, SITE, {URL: ("INDEXED", set())}, prior=CURVES)
        t = res["totals"]
        self.assertEqual(t["ctr_insufficient"], ["google"])
        self.assertEqual(t["ctr_clicks"], {"bing": 60, "google": 12})
        self.assertEqual(op.site_summary(res)["ctr_insufficient"], ["google"])

    def test_an_engine_without_rows_is_not_called_insufficient(self):
        self.put([row("can mice climb walls", 900, 3.0, clicks=60, src="bing")])
        t = op.analyze(self.db, SITE, {URL: ("INDEXED", set())}, prior=CURVES)["totals"]
        self.assertEqual((t["ctr_insufficient"], t["ctr_clicks"]), ([], {"bing": 60}))


if __name__ == "__main__":
    unittest.main()
