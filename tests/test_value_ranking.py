"""v3 R3: values per click from real revenue only, click intervals, effort and risk, and two lists that never mix
(engine/value.py).

The hard rule under test everywhere: money appears only for a site whose revenue is known, in its own currency."""
import copy
import unittest.mock
import datetime as dt
import shutil
import tempfile
import unittest
from pathlib import Path

from engine import brain, publish, store, util, value

G, M, P = "gearuptofit.com", "micegoneguide.com", "plantastichaven.com"
END = dt.date(2026, 12, 1)
START = END - dt.timedelta(days=89)
CURVE = [0.14314, 0.086, 0.04185, 0.03758, 0.02466, 0.01693, 0.01693, 0.0038, 0.00225, 0.00225] + [0.002] * 10
N = [1335] * 20                    # gearuptofit's Bing impressions behind position 3 on the audit copy (+ the prior)


def q(query, pos, impr, clicks):
    here = CURVE[min(20, max(1, int(round(pos)))) - 1]
    return {"query": query, "pos": pos, "impr": impr, "clicks": clicks, "ctr": round(clicks / impr, 4),
            "gain": round(impr * max(0.0, CURVE[2] - max(clicks / impr, here)), 1)}


def opp(site):
    """The shapes opportunities.analyze returns (after by_page), with F's curve_n."""
    top = q("nutrition for athletes", 9.0, 6141, 1)
    tail = [q("vegan protein", 7.0, 20, 0), q("best vegan protein", 8.0, 15, 0), q("vegan protein powder", 9.0, 12, 0)]
    low = {"query": "run shoes", "pos": 2.0, "impr": 400, "clicks": 4, "ctr": 0.01,
           "gain": round(400 * (CURVE[1] - 0.01), 1)}
    return {"curves": {"bing": list(CURVE)}, "curve_n": {"bing": list(N)}, "items": [
        {"kind": "close_to_top", "src": "bing", "url": f"https://{site}/nutrition/", "title": "Nutrition", "query": top["query"],
         "pos": 9.0, "impr": 6141, "clicks": 1, "gain": top["gain"], "impr_total": 6141, "queries": [top],
         "advice": f"Shown on Bing. In the top 3 it would get an estimated +{top['gain']:.0f} clicks per 4 weeks, judging by x."},
        {"kind": "long_tail", "src": "bing", "url": f"https://{site}/vegan/", "title": "Vegan", "query": "vegan protein",
         "pos": 7.8, "impr": 20, "clicks": 0, "gain": round(sum(x["gain"] for x in tail), 1), "impr_total": 47,
         "searches": 3, "queries": tail, "advice": "in the top 3 they would bring an estimated +2 clicks per 4 weeks"},
        {"kind": "low_ctr", "src": "bing", "url": f"https://{site}/shoes/", "title": "Shoes", "query": "run shoes", "pos": 2.0,
         "impr": 400, "clicks": 4, "gain": low["gain"], "impr_total": 400, "queries": [low],
         "advice": f"Estimated +{low['gain']:.0f} clicks per 4 weeks."},
        {"kind": "split", "src": "bing", "query": "protein", "impr": 300, "gain": None,
         "pages": [{"url": f"https://{site}/vegan/", "impr": 150}, {"url": f"https://{site}/nutrition/", "impr": 150}]},
        {"kind": "engine_gap", "src": "bing", "url": f"https://{site}/gap/", "query": "gap", "gain": None, "impr": 50},
    ]}


class Stats(unittest.TestCase):
    def test_wilson_on_the_copy_counts_at_position_3(self):
        lo, hi = value.wilson(0.04185, 1335)
        self.assertAlmostEqual(lo, 0.0337, places=4)
        self.assertAlmostEqual(hi, 0.0518, places=4)

    def test_garwood_bounds(self):
        lo, hi = value.garwood(20)
        self.assertAlmostEqual(lo / 20, 0.6625, delta=0.005)
        self.assertAlmostEqual(hi / 20, 1.453, delta=0.01)
        lo, hi = value.garwood(1)          # one order: about 0.05x to 4.7x exactly; Wilson-Hilferty is loose this low
        self.assertTrue(0.03 < lo < 0.06, lo)
        self.assertAlmostEqual(hi, 4.74, delta=0.1)
        self.assertEqual(value.garwood(0)[0], 0.0)

    def test_page_value_is_shrunk_toward_the_site(self):
        V = {"state": "ok", "per_click": 0.5, "lo": 0.4, "hi": 0.6, "currency": "USD", "sources": [{"source": "ga4"}],
             "_pages": {"a": (100.0, 50), "b": (100.0, 10)}}
        a, b = value.page_value(V, "a"), value.page_value(V, "b")
        self.assertEqual((a["per_click"], a["basis"], a["currency"]), (1.25, "page", "USD"))
        self.assertEqual(b["basis"], "site_avg")
        self.assertAlmostEqual(a["lo"], 1.0)
        self.assertEqual(value.page_value(V, "unknown")["per_click"], 0.5)
        self.assertIsNone(value.page_value(dict(V, state="unknown"), "a"))


class SiteValues(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ie-val-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.db = store.connect(self.tmp / "t.db")
        self.addCleanup(self.db.close)

    def clicks(self, site, total, days=10):
        for i in range(days):
            day = (END - dt.timedelta(days=i)).isoformat()
            self.db.execute("INSERT OR REPLACE INTO traffic_daily(site, day, src, clicks, impr) VALUES(?,?,?,?,?)",
                            (site, day, "bing", total // days + (1 if i < total % days else 0), 100))
        self.db.execute("INSERT INTO traffic_daily(site, day, src, clicks, impr) VALUES(?,?,'google',500,900)",
                        (site, (START - dt.timedelta(days=1)).isoformat()))          # outside the window
        self.db.commit()

    def ga4(self, site, revenue=500.0, transactions=20, s_org=800, s_all=1600, purchases=None, tracked=True,
            currency="USD", state="ok"):
        rows = [(site, "", "organic", s_org, transactions, revenue, revenue),
                (site, "", "all", s_all, transactions, revenue if purchases is None else purchases, revenue)]
        self.db.executemany('INSERT INTO ga4_pages(site, url, channel, "start", "end", sessions, transactions, '
                            'purchase_revenue, total_revenue, fetched_at) VALUES(?,?,?,?,?,?,?,?,?,?)',
                            [(s, u, ch, START.isoformat(), END.isoformat(), se, t, pr, tr, "2026-12-03") for s, u, ch, se, t, pr, tr in rows])
        store.set_meta(self.db, site, ga4={"state": state, "property": "properties/1", "currency": currency,
                                           "revenue_tracked": tracked, "why": "", "at": "2026-12-03T00:00:00+00:00"})

    def imp(self, site, amount, currency="USD", kind="commission", orders=None, start="2026-11-01", end="2026-11-30",
            source="amazon"):
        self.db.execute("INSERT INTO revenue(import_id, source, kind, site, url, day_start, day_end, amount, orders, "
                        "currency) VALUES('i1',?,?,?,'',?,?,?,?,?)", (source, kind, site, start, end, amount, orders, currency))
        self.db.commit()

    def values(self, *sites):
        return value.site_values(self.db, list(sites), end=END)

    def test_no_revenue_anywhere_is_unknown_with_a_why(self):
        self.clicks(G, 2000)
        V = self.values(G)[G]
        self.assertEqual(V["state"], "unknown")
        self.assertIn("no revenue file was imported", V["why"])
        for k in ("per_click", "lo", "hi", "revenue", "currency"):
            self.assertIsNone(V[k], k)
        self.assertEqual(V["clicks"], 2000)

    def test_ga4_revenue_gives_a_value_per_click_with_a_garwood_interval(self):
        self.clicks(G, 1000)
        self.ga4(G)
        V = self.values(G)[G]
        self.assertEqual((V["state"], V["currency"], V["per_click"], V["orders"], V["revenue"]), ("ok", "USD", 0.5, 20, 500.0))
        self.assertAlmostEqual(V["lo"], 0.331, delta=0.331 * 0.02)
        self.assertAlmostEqual(V["hi"], 0.727, delta=0.727 * 0.02)
        self.assertEqual(V["sources"], [{"source": "ga4", "property": "properties/1"}])
        self.assertEqual(V["rho"], 0.8)
        self.assertEqual(V["window"], {"start": "2026-09-03", "end": "2026-12-01", "days": 90})

    def test_mixed_currency_is_unknown(self):
        self.clicks(G, 1000)
        self.ga4(G)
        self.imp(G, 100.0, currency="EUR")
        V = self.values(G)[G]
        self.assertEqual(V["state"], "unknown")
        self.assertIn("more than one currency", V["why"])
        self.assertIsNone(V["per_click"])

    def test_a_sale_import_is_ignored_when_ga4_records_purchases(self):
        self.clicks(G, 1000)
        self.ga4(G, revenue=300.0, transactions=10, s_org=800, s_all=1600)
        self.imp(G, 1000.0, kind="sale", orders=40)
        V = self.values(G)[G]
        self.assertEqual((V["state"], V["revenue"], V["orders"], V["ignored_sales"]), ("ok", 300.0, 10, 1))
        self.assertEqual([s["source"] for s in V["sources"]], ["ga4"])

    def test_an_import_is_prorated_and_apportioned_by_the_organic_share(self):
        self.clicks(G, 1000)
        self.ga4(G, revenue=0.0, transactions=0, s_org=500, s_all=2000, tracked=False)
        self.imp(G, 300.0, orders=30, start="2026-10-17", end="2026-12-15")        # 46 of its 60 days fall in the window
        V = self.values(G)[G]
        self.assertEqual(V["state"], "ok")
        self.assertAlmostEqual(V["revenue"], 300.0 * 46 / 60 * 0.25, places=2)
        self.assertAlmostEqual(V["orders"], 30 * 46 / 60 * 0.25, places=1)
        self.assertEqual(V["sources"], [{"source": "amazon", "import_id": "i1"}])
        self.assertEqual(V["search_share"], 0.25)

    def test_imported_revenue_is_divided_by_the_clicks_of_the_days_it_covers(self):
        self.clicks(G, 900, days=90)                         # 10 a day over the whole window
        self.ga4(G, revenue=0.0, transactions=0, s_org=500, s_all=1000, tracked=False)
        self.imp(G, 300.0, orders=30)                        # November only: 30 of the 90 days, 300 clicks
        V = self.values(G)[G]
        self.assertEqual((V["state"], V["clicks"], V["revenue"]), ("ok", 900, 150.0))
        self.assertAlmostEqual(V["per_click"], 150 / 300, places=4, msg="not 150 / 900: days without data are not zero")
        lo, hi = value.garwood(15)
        self.assertAlmostEqual(V["lo"], 0.5 * lo / 15, places=4)
        self.assertAlmostEqual(V["hi"], 0.5 * hi / 15, places=4)
        self.assertEqual(V["coverage"], {"amazon": 30})
        self.assertIn("30 of the 90 days", V["why"])

    def test_ga4_and_an_import_each_count_over_their_own_days(self):
        self.clicks(G, 900, days=90)
        self.ga4(G, revenue=90.0, transactions=9, s_org=500, s_all=1000)    # all 90 days: 0.10 a click
        self.imp(G, 300.0, orders=30)                                       # 150 from search over 300 clicks: 0.50
        self.db.execute("INSERT INTO perf(url, site, gsc_clicks) VALUES(?,?,?)", (f"https://{G}/a/", G, 60))
        self.db.execute("INSERT INTO revenue(import_id, source, kind, site, url, day_start, day_end, amount, orders, "
                        "currency) VALUES('i1','amazon','commission',?,?,'2026-11-01','2026-11-30',40,4,'USD')",
                        (G, f"https://{G}/a/"))
        self.db.commit()
        V = self.values(G)[G]
        self.assertEqual(V["state"], "ok")
        self.assertAlmostEqual(V["per_click"], 0.1 + 170 / 300, places=4)
        self.assertAlmostEqual(V["revenue"], 90 + 170, places=2)
        r_p, c_p = V["_pages"][f"https://{G}/a/"]
        self.assertAlmostEqual(r_p, 20 * 900 / 300, places=4, msg="the page's imported revenue over the clicks it covers")
        self.assertEqual(c_p, 60)

    def test_an_import_covering_too_few_days_is_unknown_with_the_reason(self):
        self.clicks(G, 900, days=90)
        self.ga4(G, revenue=0.0, transactions=0, s_org=500, s_all=1000, tracked=False)
        self.imp(G, 300.0, orders=30, start="2026-11-16", end="2026-11-30")
        V = self.values(G)[G]
        self.assertEqual((V["state"], V["per_click"], V["revenue"]), ("unknown", None, None))
        self.assertIn("amazon", V["why"])
        self.assertIn("only 15 of the last 90 days", V["why"])
        self.imp(G, 30.0, start="2026-11-30", end="2026-11-30", source="stripe")    # a payout dated on one day
        self.db.execute("DELETE FROM revenue WHERE source='amazon'")
        self.assertIn("only 1 of the last 90 days", self.values(G)[G]["why"])

    def test_too_few_clicks_on_the_days_an_import_covers_is_too_little_traffic(self):
        self.clicks(G, 180, days=90)                         # 2 a day: 180 in 90 days, 60 in November
        self.ga4(G, revenue=0.0, transactions=0, s_org=500, s_all=1000, tracked=False)
        self.imp(G, 300.0, orders=30)
        V = self.values(G)[G]
        self.assertEqual((V["state"], V["per_click"], V["currency"]), ("too_little_traffic", None, "USD"))
        self.assertIn("60 search clicks", V["why"])

    def test_imported_ad_revenue_is_never_counted_twice_with_ga4_total_revenue(self):
        # GA4's total revenue includes AdSense when the two are linked: with ad revenue imported, GA4's purchase revenue
        # is used instead, so the ad money comes from the import only.
        self.clicks(G, 900, days=90)
        rows = [(G, "", "organic", 400, 4, 40.0, 140.0), (G, f"https://{G}/a/", "organic", 100, 1, 10.0, 60.0),
                (G, "", "all", 1000, 10, 100.0, 400.0)]
        self.db.executemany('INSERT INTO ga4_pages(site, url, channel, "start", "end", sessions, transactions, '
                            'purchase_revenue, total_revenue, fetched_at) VALUES(?,?,?,?,?,?,?,?,?,?)',
                            [(s, u, ch, START.isoformat(), END.isoformat(), se, t, pr, tr, "2026-12-03")
                             for s, u, ch, se, t, pr, tr in rows])
        store.set_meta(self.db, G, ga4={"state": "ok", "property": "properties/1", "currency": "USD",
                                        "revenue_tracked": True, "why": "", "at": "2026-12-03T00:00:00+00:00"})
        self.db.commit()
        self.assertAlmostEqual(self.values(G)[G]["per_click"], round(200 / 900, 4), msg="no ad import: total revenue")
        self.imp(G, 300.0, kind="ad", start=START.isoformat(), end=END.isoformat(), source="adsense")
        self.imp(G, 500.0, kind="sale", orders=5, start=START.isoformat(), end=END.isoformat(), source="adsense")
        self.db.execute("UPDATE revenue SET url=? WHERE kind='sale'", (f"https://{G}/b/",))
        self.db.commit()
        V = self.values(G)[G]
        self.assertEqual((V["state"], V["ignored_sales"]), ("ok", 1))
        self.assertAlmostEqual(V["per_click"], round((50 + 150) / 900, 4), places=4)
        self.assertAlmostEqual(V["revenue"], 200.0, places=2)
        self.assertIn("purchase revenue", V["why"])
        self.assertAlmostEqual(V["_pages"][f"https://{G}/a/"][0], 10.0, msg="the page's GA4 purchase revenue, not its total")
        self.assertNotIn(f"https://{G}/b/", V["_pages"], "an ignored sale adds nothing to a page either")

    def test_imports_without_ga4_visits_cannot_be_apportioned(self):
        self.clicks(G, 1000)
        self.imp(G, 300.0)
        V = self.values(G)[G]
        self.assertEqual(V["state"], "unknown")
        self.assertIn("without Google Analytics visit counts", V["why"])

    def test_too_little_traffic(self):
        self.clicks(G, 99)
        self.ga4(G)
        V = self.values(G)[G]
        self.assertEqual((V["state"], V["per_click"], V["currency"]), ("too_little_traffic", None, "USD"))
        self.clicks(M, 100)
        self.ga4(M)
        self.assertEqual(self.values(M)[M]["state"], "ok")

    def test_not_tracked_and_no_import_is_unknown_not_zero(self):
        self.clicks(G, 1000)
        self.ga4(G, revenue=0.0, transactions=0, tracked=False)
        V = self.values(G)[G]
        self.assertEqual(V["state"], "unknown")
        self.assertIn("records no revenue", V["why"])
        self.ga4(M, revenue=0.0, transactions=0, tracked=True)
        self.clicks(M, 1000)
        self.assertEqual(self.values(M)[M]["state"], "zero", "tracked and nothing earned is zero")

    def test_ga4_in_another_state_says_why(self):
        self.clicks(G, 1000)
        store.set_meta(self.db, G, ga4={"state": "api_disabled", "property": "properties/1", "why": "off"})
        self.assertIn("switched off", self.values(G)[G]["why"])

    def test_an_n_of_one_site_mean_is_shrunk_toward_the_portfolio(self):
        rows = [("https://a.test/p/", "a.test", 4)] + [(f"https://b.test/{i}/", "b.test", 1) for i in range(100)]
        for url, site, g in rows:
            self.db.execute("INSERT INTO triage(url, site, bucket) VALUES(?,?,'INDEXED')", (url, site))
            self.db.execute("INSERT INTO page_trend(url, site, g_now) VALUES(?,?,?)", (url, site, g))
        self.db.commit()
        vals = self.values("a.test", "b.test")
        m_a, se_a, n_a = vals["a.test"]["_index"]
        self.assertEqual(n_a, 1)
        self.assertLess(m_a, 1.2, "4 clicks on one page does not make the site worth 4 per page")
        self.assertGreater(m_a, 1.0)
        self.assertAlmostEqual(vals["b.test"]["_index"][0], (100 + 30 * 104 / 101) / 130, places=6)
        item = value.index_item({"site": "a.test", "url": "https://a.test/x/", "action": "request", "p_now": 0.2,
                                 "p_after": 0.3, "title": "X"}, vals["a.test"])
        self.assertEqual(item["kind"], "index_request")
        self.assertAlmostEqual(item["gain"], round(0.1 * m_a, 2))
        self.assertLessEqual(item["clicks_lo"], item["gain"])
        self.assertGreaterEqual(item["clicks_hi"], item["gain"])
        self.assertEqual((item["effort_min"], item["p_now"], item["p_after"]), (1, 0.2, 0.3))
        self.assertIsNone(item["money"])

    def test_the_published_summary_has_no_working_data(self):
        self.clicks(G, 1000)
        self.ga4(G)
        vals = self.values(G, P)
        out = value.revenue_summary(self.db, vals)
        self.assertEqual(out["folder"], "Index-Engine-Revenue")
        self.assertEqual(out["imports"], [])
        self.assertEqual(set(out["ga4"]), {G})
        self.assertEqual(set(out["ga4"][G]), {"state", "name", "currency", "revenue_tracked", "why", "at"})
        for V in out["sites"].values():
            self.assertFalse([k for k in V if k.startswith("_")])
        from engine import actioncards
        cleaned = actioncards.clean_revenue(out)
        self.assertEqual(cleaned["sites"][G]["state"], "ok", "F's revenue contract accepts it")
        self.assertEqual(cleaned["sites"][P]["state"], "unknown")


class Ranking(unittest.TestCase):
    def results(self, *sites):
        return {s: {"opportunities": opp(s), "buckets": {}} for s in sites}

    def annotated(self, values, *sites):
        res = self.results(*sites)
        for s in sites:
            value.annotate(None, s, res[s]["opportunities"], values.get(s), {})
        return res

    @staticmethod
    def unknown():
        return {"state": "unknown", "currency": None, "per_click": None, "lo": None, "hi": None, "why": "x",
                "_p28": {}, "_index": (0.5, 0.1, 100)}

    def test_no_revenue_means_no_money_anywhere(self):
        vals = {M: self.unknown(), P: self.unknown()}
        res = self.annotated(vals, M, P)
        ranked = value.rank(res, [], vals)
        self.assertEqual(ranked["money"], {})
        self.assertEqual(ranked["no_estimate"], 4, "split and engine_gap of both sites")
        self.assertEqual(len(ranked["clicks"]), 6)
        for x in ranked["clicks"]:
            self.assertEqual(x["list"], "clicks")
            self.assertIsNone(x["value"])
            for k in ("money", "money_lo", "money_hi"):
                self.assertIsNone(x[k])
            self.assertNotIn("currency", x)
            self.assertLessEqual(x["clicks_lo"], x["gain"])
            self.assertGreaterEqual(x["clicks_hi"], x["gain"])
            self.assertIn(x["risk"], ("low", "medium", "high"))
            self.assertIsNone(x["p_reach"])
            self.assertFalse(x["calibrated"])
        for s in (M, P):
            for x in res[s]["opportunities"]["items"]:
                self.assertIsNone(x["money"])
                self.assertIn(x["list"], ("clicks", "none"))
        self.assertEqual(ranked["method"]["z"], 1.645)
        self.assertEqual(ranked["method"]["effort_min"]["request"], 1)

    def test_the_nutrition_interval(self):
        res = self.annotated({M: self.unknown()}, M)
        x = res[M]["opportunities"]["items"][0]
        self.assertEqual(x["gain"], 243.2, "the audit's point value with this curve")
        self.assertAlmostEqual(x["clicks_lo"], 193, delta=3)
        self.assertAlmostEqual(x["clicks_hi"], 304, delta=3)
        self.assertEqual((x["effort_min"], x["risk"], x["strict"]), (30, "low", False))
        self.assertIn("If it reaches the top 3", x["advice"])
        self.assertIn("Likely range: 193 to", x["advice"])
        self.assertEqual(res[M]["opportunities"]["items"][3]["risk"], "high", "a split is always high risk")

    def test_items_hidden_beyond_the_listed_searches_keep_their_bounds(self):
        o = opp(M)
        x = o["items"][0]
        x["impr_total"], x["gain"] = 6141 + 1000, round(x["gain"] + 1000 * (CURVE[2] - 0.003), 1)
        value.annotate(None, M, o, self.unknown(), {})
        self.assertLessEqual(x["clicks_lo"], x["gain"])
        self.assertGreater(x["clicks_hi"], x["gain"])
        self.assertAlmostEqual(x["clicks_hi"] - x["gain"], 7141 * (0.05178 - CURVE[2]), delta=1.0)

    def test_risk_comes_from_the_clicks_the_page_already_gets(self):
        V = dict(self.unknown(), _p28={f"https://{M}/nutrition/": 30, f"https://{M}/vegan/": 10, f"https://{M}/shoes/": 9})
        res = self.annotated({M: V}, M)
        items = res[M]["opportunities"]["items"]
        self.assertEqual([x["risk"] for x in items[:3]], ["high", "medium", "low"])
        self.assertEqual(items[0]["at_stake"], {"clicks": 30, "money": None})
        self.assertEqual(items[3]["at_stake"]["clicks"], 40, "a split puts both pages' clicks at stake")

    def test_ordering_is_lower_bound_per_effort_hour_then_risk(self):
        def item(url, lo, effort, risk, gain=None):
            return {"kind": "close_to_top", "src": "bing", "url": url, "gain": gain or lo + 1, "clicks_lo": lo,
                    "clicks_hi": lo + 2, "effort_min": effort, "risk": risk, "money": None}
        res = {M: {"opportunities": {"items": [item("a", 10, 30, "low"), item("b", 5, 10, "low"),
                                               item("c", 10, 30, "high", gain=50), item("d", 10, 30, "medium")]}}}
        ranked = value.rank(res, [], {M: self.unknown()})
        self.assertEqual([x["url"] for x in ranked["clicks"]], ["b", "a", "d", "c"])
        self.assertEqual([x["rank"] for x in ranked["clicks"]], [1, 2, 3, 4])
        self.assertEqual(res[M]["opportunities"]["items"][2]["rank"], 4, "the published item knows its place")

    def test_gearuptofit_items_are_owner_click_only(self):
        vals = {G: self.unknown(), M: self.unknown()}
        res = self.annotated(vals, G, M)
        self.assertTrue(all(x["strict"] for x in res[G]["opportunities"]["items"]))
        self.assertFalse(any(x["strict"] for x in res[M]["opportunities"]["items"]))
        ranked = value.rank(res, [{"site": G, "url": f"https://{G}/new/", "action": "add_links", "p_now": 0.1,
                                   "p_after": 0.4}], vals)
        self.assertTrue(all(x["strict"] == (x["site"] == G) for x in ranked["clicks"]))
        self.assertIn("index_links", [x["kind"] for x in ranked["clicks"]])

    def test_a_pruned_url_is_left_out(self):
        vals = {M: self.unknown()}
        res = self.annotated(vals, M)
        gone = f"https://{M}/nutrition/"
        ranked = value.rank(res, [{"site": M, "url": gone, "action": "request", "p_now": 0.1, "p_after": 0.2}], vals,
                            skip_urls={gone})
        self.assertNotIn(gone, [x["url"] for x in ranked["clicks"]])
        self.assertEqual(ranked["no_estimate"], 2)
        self.assertEqual(res[M]["opportunities"]["items"][0]["list"], "none")

    def test_money_only_for_the_site_with_a_known_value_in_its_currency(self):
        V = {"state": "ok", "currency": "USD", "per_click": 0.5, "lo": 0.331, "hi": 0.727, "sources": [{"source": "ga4",
             "property": "properties/1"}], "_p28": {}, "_index": (0.5, 0.1, 100),
             "_pages": {f"https://{G}/nutrition/": (100.0, 50)}}
        vals = {G: V, M: self.unknown()}
        res = self.annotated(vals, G, M)
        actions = [{"site": G, "url": f"https://{G}/new/", "action": "request", "p_now": 0.1, "p_after": 0.5},
                   {"site": M, "url": f"https://{M}/new/", "action": "request", "p_now": 0.1, "p_after": 0.5}]
        ranked = value.rank(res, actions, vals)
        self.assertEqual(list(ranked["money"]), ["USD"])
        money, clicks = ranked["money"]["USD"], ranked["clicks"]
        self.assertTrue(money)
        self.assertEqual({x["site"] for x in money}, {G})
        self.assertEqual({x["site"] for x in clicks}, {M})
        self.assertFalse({x["id"] for x in money} & {x["id"] for x in clicks}, "no item in both lists")
        top = next(x for x in money if x["kind"] == "close_to_top")
        self.assertEqual(top["value"]["basis"], "page")
        self.assertEqual(top["value"]["per_click"], 1.25)
        self.assertAlmostEqual(top["money"], round(243.2 * 1.25, 2))
        self.assertLessEqual(top["money_lo"], top["money"])
        self.assertGreaterEqual(top["money_hi"], top["money"])
        self.assertEqual(top["currency"], "USD")
        self.assertTrue(any(x["kind"] == "index_request" and x["money"] is not None for x in money))
        lo_per_hour = [x["money_lo"] / (x["effort_min"] / 60) for x in money]
        self.assertEqual(lo_per_hour, sorted(lo_per_hour, reverse=True))
        self.assertTrue(all(x["money"] is None and x["value"] is None for x in clicks))
        self.assertEqual(ranked["listed"], {"clicks": len(clicks), "money": {"USD": len(money)}})

    def test_an_item_carrying_money_without_a_known_value_loses_it(self):
        vals = {M: self.unknown()}
        res = self.annotated(vals, M)
        forged = res[M]["opportunities"]["items"][0]
        forged.update(money=99.0, money_lo=50.0, money_hi=150.0, currency="USD",
                      value={"per_click": 1.0, "currency": "USD"})
        ranked = value.rank(res, [], vals)
        self.assertEqual(ranked["money"], {})
        self.assertIsNone(forged["money"])
        self.assertNotIn("currency", forged)
        self.assertTrue(all(x["money"] is None and "currency" not in x for x in ranked["clicks"]))

    def test_each_list_is_capped_at_30(self):
        o = opp(M)
        base = o["items"][0]
        o["items"] = [dict(copy.deepcopy(base), url=f"https://{M}/p{i}/") for i in range(40)]
        res = {M: {"opportunities": o}}
        value.annotate(None, M, o, self.unknown(), {})
        ranked = value.rank(res, [], {M: self.unknown()})
        self.assertEqual(len(ranked["clicks"]), 30)
        self.assertEqual(ranked["listed"]["clicks"], 40)
        self.assertEqual(sorted(x["rank"] for x in o["items"]), list(range(1, 41)), "every item knows its place")


class Hook(unittest.TestCase):
    """brain.analyze fills intel['ranked'] and intel['revenue'] through the '# hook:value' block, and publish carries
    them into the summary: on data without revenue, money is empty and every site says why."""

    def test_analysis_publishes_ranked_work_and_revenue(self):
        tmp = Path(tempfile.mkdtemp(prefix="ie-hook-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        db = store.connect(tmp / "t.db")
        self.addCleanup(db.close)
        site = "a.test"
        now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        for k, path in enumerate(("/", "/tents/", "/stoves/")):
            url, at = f"https://{site}{path}", (now - dt.timedelta(days=2 + k)).isoformat()
            db.execute("INSERT INTO urls(url, site, kind, in_sitemap, in_wp, first_seen) VALUES(?,?,'post',1,1,?)", (url, site, at))
            db.execute("INSERT INTO audits(url, checked_at, status, hops, ctype, noindex, robots_google, robots_bing, "
                       "canonical_state, title, h1, words, sketch, out_links) "
                       "VALUES(?,?,200,0,'text/html',0,1,1,'self',?,?,900,'[]',0)", (url, at, path, path))
        db.commit()
        logs = []
        with unittest.mock.patch.object(brain, "_wp_sites", lambda sites: set()),                 unittest.mock.patch("engine.brain.log", logs.append):
            results, intel = brain.analyze(db, [site])
        self.assertFalse([line for line in logs if line.startswith("[value]")], logs)
        self.assertEqual(intel["ranked"]["money"], {})
        self.assertEqual(intel["revenue"]["sites"][site]["state"], "unknown")
        with unittest.mock.patch("engine.config.SITES", [site]):
            summary = publish.build(db, results, util.now_iso(), {}, (), intel)[0]
        self.assertEqual(summary["ranked"]["money"], {})
        self.assertEqual(summary["revenue"]["folder"], "Index-Engine-Revenue")
        self.assertTrue(summary["revenue"]["sites"][site]["why"])


if __name__ == "__main__":
    unittest.main()
