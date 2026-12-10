"""The Plan and the request-indexing list never push a page the prune queue wants gone, nor ask for indexing on a site
Google has demoted as a whole.

On 30 Nov 2026 one of the 10 pages on the request list and 7 of the 80 Plan actions also had an open noindex proposal,
and the Plan offered 11 'Request indexing' actions on two sites whose Recovery page said requests cannot help there.
Pages Google crawled after they were listed stayed on the list, which nobody worked through (1,319 pages listed from
23 Oct to 27 Nov, none marked done)."""
import datetime as dt
import sqlite3
import unittest
from unittest.mock import patch

from engine import brain, config, model, store, triage, util

A, B = "a.test", "b.test"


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


def iso(days_ago=0.0):
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days_ago)).replace(microsecond=0).isoformat()


def add_page(db, site, path, title, age=200, coverage="URL is unknown to Google", kind="post"):
    url = f"https://{site}{path}"
    db.execute("INSERT INTO urls(url, site, kind, in_sitemap, in_wp, first_seen, published) VALUES(?,?,?,1,1,?,?)",
               (url, site, kind, iso(age), iso(age)))
    db.execute("""INSERT INTO audits(url, checked_at, status, hops, ctype, noindex, robots_google, robots_bing, canonical_state,
                                     title, h1, words, sketch, out_links) VALUES(?,?,200,0,'text/html',0,1,1,'self',?,?,900,'[]',0)""",
               (url, iso(1), title, title))
    db.execute("INSERT INTO gsc(url, inspected_at, coverage) VALUES(?,?,?)", (url, iso(2), coverage))
    return url


def collapsed_google(db, site):
    """300 days at 400 impressions a day, then 100 days at 3: Google has dropped the site."""
    end = dt.date.today() - dt.timedelta(days=2)
    for k in range(400):
        day = (end - dt.timedelta(days=399 - k)).isoformat()
        db.execute("INSERT INTO traffic_daily(site, day, src, clicks, impr) VALUES(?,?,?,?,?)",
                   (site, day, "google", 0, 400 if k < 300 else 3))


def fresh_evidence(db, site):
    """Search data, Bing's complete link report and the 16-month history all read for the site a day ago (a prune
    decision needs every one of them: engine/recovery.py site_evidence)."""
    db.execute("INSERT INTO perf(url, site, gsc_at, bing_at) VALUES(?,?,?,?)", (f"https://{site}/#pull", site, iso(1), iso(1)))
    db.execute("INSERT INTO page_trend(url, site, at) VALUES(?,?,?)", (f"https://{site}/#pull", site, iso(1)))
    store.set_meta(db, site, inbound_complete=True, inbound_at=iso(1))
    db.execute("INSERT INTO equity_snapshots(site, start, end, rows, impr, clicks, method, status, at) "
               "VALUES(?,?,?,1,1,0,'equity-v2','current',?)", (site, "2025-08-01", "2026-11-28", iso(1)))


class PipelineSkipsPrunedPages(unittest.TestCase):
    def setUp(self):
        self.db = memory_db()
        db = self.db
        add_page(db, A, "/", "Planter Guides", kind="page", coverage="Submitted and indexed")
        add_page(db, A, "/ceramic-planter-drainage-mistakes/", "Ceramic Planter Drainage Mistakes", coverage="Submitted and indexed")
        add_page(db, A, "/terracotta-planter-care/", "Terracotta Planter Care", coverage="Submitted and indexed")
        self.pruned = add_page(db, A, "/old-planter-roundup/", "Old Planter Roundup")       # 200 days, no traffic: noindex
        self.young = [add_page(db, A, f"/ceramic-planter-drainage-{i}/", f"Ceramic Planter Drainage Tip {i}", age=30)
                      for i in range(4)]
        db.execute("INSERT INTO inbound_links(url, site, links, at) VALUES(?,?,5,?)", (f"https://{A}/", A, iso(1)))
        fresh_evidence(db, A)
        self.demoted = [add_page(db, B, f"/b{i}/", f"Bird Feeder Guide {i}", age=30) for i in range(4)]
        collapsed_google(db, B)
        db.commit()

    def analyze(self):
        with patch.object(brain, "_wp_sites", lambda sites: {A, B}), patch.object(config, "MANUAL_QUEUE_TOTAL", 10), \
                patch.object(config, "MANUAL_QUEUE_PER_SITE", 10):
            return brain.analyze(self.db, [A, B])

    def test_a_page_with_an_open_prune_proposal_gets_no_action_and_no_request(self):
        results, intel = self.analyze()
        plan = {x["url"]: x["decision"] for x in results[A]["recovery"]["plan"]}
        self.assertEqual(plan[self.pruned], "noindex", "the fixture's page is a prune proposal")
        acted = {a["url"] for a in intel["actions"]}
        self.assertNotIn(self.pruned, acted)
        self.assertTrue(set(self.young) & acted, "the other pages still get actions")
        listed = {m["url"] for items in (r["manual"] for r in results.values()) for m in items}
        self.assertNotIn(self.pruned, listed)
        self.assertTrue(set(self.young) & listed)

    def test_a_traffic_collapse_alone_does_not_stop_requests(self):
        # Changed in the recovery-safety pass: impressions alone cannot prove Google judged the whole site (a lost
        # ranking or a tracking break look the same), so requests stay; with triage's whole-site judgment they stop
        # (Pieces.test_demoted_sites_need_googles_indexation_verdict_too).
        results, intel = self.analyze()
        self.assertEqual(results[B]["recovery"]["visibility"]["google"]["state"], "collapsed")
        self.assertTrue([a for a in intel["actions"] if a["site"] == B and a["action"] == "request"])

    def test_add_links_actions_carry_anchor_status_and_sources(self):
        _, intel = self.analyze()
        links = [a for a in intel["actions"] if a["action"] == "add_links"]
        self.assertTrue(links)
        for a in links:
            self.assertIn(a["anchor_status"], ("proposed", "applied", "no_anchor", "unknown"))
            self.assertIsInstance(a["sources"], list)
            self.assertLessEqual(len(a["sources"]), 3)
            self.assertTrue(all(set(s) == {"url", "title"} for s in a["sources"]))
        self.assertTrue(any(s["url"].endswith("/ceramic-planter-drainage-mistakes/") for a in links for s in a["sources"]),
                        "an indexed page on the same subject is named as a source")
        self.assertEqual({a.get("anchor_status") for a in intel["actions"] if a["action"] != "add_links"}, {None})


class Pieces(unittest.TestCase):
    def setUp(self):
        self.db = memory_db()

    def test_prune_targets_follow_the_prune_queue_rules(self):
        plan = [{"url": "https://a.test/x/", "decision": "noindex", "google_clicks_90d": 0, "bing_clicks": 0,
                 "google_impr_90d": 2, "bing_impr": 0, "age_days": 300, "inbound_links": 0, "evidence_complete": True},
                {"url": "https://a.test/y/", "decision": "noindex", "google_clicks_90d": 0, "bing_clicks": 0,
                 "google_impr_90d": 2, "bing_impr": 0, "age_days": 300, "inbound_links": None, "evidence_complete": True},     # links unknown: no proposal
                {"url": "https://a.test/z/", "decision": "keep"}]
        results = {A: {"recovery": {"plan": plan}}, "gearuptofit.com": {"recovery": {"plan": [dict(plan[0], url="https://gearuptofit.com/x/")]}}}
        self.db.execute("INSERT INTO prune_ops(id, site, url, action, status, applied_at) VALUES('p', ?, 'https://a.test/done/', "
                        "'noindex', 'applied', ?)", (A, iso(40)))
        with patch.object(brain, "_wp_sites", lambda sites: set(sites)):
            got = brain.prune_targets(self.db, results)
        self.assertEqual(got, {"https://a.test/x/", "https://a.test/done/"}, "gearuptofit.com has no prune queue")

    def test_demoted_sites_need_googles_indexation_verdict_too(self):
        judged = [("site", "Google has made a judgment about the whole site: most pages crawled, not indexed")]
        vis = lambda g, b, d=judged: {"recovery": {"visibility": {"google": {"state": g}, "bing": {"state": b}}},  # noqa: E731
                                      "diagnosis": d}
        results = {"g": vis("collapsed", "stable"), "s": vis("severe_drop", "growing"), "both": vis("collapsed", "collapsed"),
                   "bing-only": vis("stable", "collapsed"), "none": {}, "traffic-only": vis("collapsed", "stable", [])}
        self.assertEqual(brain.demoted_sites(results), {"g", "s", "both"})

    def rows(self, n, site=A, last_crawl=None):
        rows = [{"url": f"https://{site}/p{i}/", "kind": "post", "lastmod": None, "last_crawl": last_crawl, "gsc_clicks": 0,
                 "gsc_impr": 0, "bing_clicks": 0, "bing_impr": 0} for i in range(n)]
        return {"rows": rows, "buckets": {r["url"]: ("DISCOVERED_NOT_INDEXED", []) for r in rows}, "owner": {}}

    def test_manual_list_skips_prune_targets_and_applied_prunes(self):
        res = self.rows(4)
        u0, u1, u2, u3 = (r["url"] for r in res["rows"])
        self.db.execute("INSERT INTO prune_ops(id, site, url, action, status, applied_at) VALUES('p', ?, ?, 'noindex', 'applied', ?)",
                        (A, u1, iso(40)))
        picked = triage.manual_portfolio(self.db, {A: res}, {}, skip_urls={u0})
        self.assertEqual([m["url"] for m in picked[A]], [u2, u3])

    def test_a_page_crawled_after_it_was_listed_drops_off_the_next_list(self):
        res = self.rows(3)
        first = [m["url"] for m in triage.manual_portfolio(self.db, {A: res}, {})[A]]
        self.assertEqual(len(first), 3)
        crawled = first[0]
        for r in res["rows"]:
            if r["url"] == crawled:
                r["last_crawl"] = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=5)).isoformat()   # after queued_at
        again = [m["url"] for m in triage.manual_portfolio(self.db, {A: res}, {})[A]]
        self.assertNotIn(crawled, again)
        self.assertEqual(len(again), 2)
        self.db.execute("UPDATE gsc SET last_crawl=NULL")
        self.db.execute("INSERT INTO gsc(url, last_crawl) VALUES(?,?)", (crawled, util.now_iso()))
        self.db.execute("UPDATE manual_queue SET queued_at=? WHERE url=?", (iso(0.5), crawled))
        self.assertEqual(triage.listing_outcomes(self.db), {"days": 30, "listed": 3, "crawled_after_listing": 1})

    def test_a_crawled_page_that_changed_again_is_not_retired(self):
        r = {"last_crawl": iso(1), "lastmod": iso(0.5)}
        self.assertFalse(triage.crawled_after_listing(r, iso(2)))
        self.assertTrue(triage.crawled_after_listing({"last_crawl": iso(1), "lastmod": iso(3)}, iso(2)))
        self.assertFalse(triage.crawled_after_listing({"last_crawl": iso(3), "lastmod": None}, iso(2)))


class AnchorStatus(unittest.TestCase):
    def setUp(self):
        self.db = memory_db()

    def test_this_runs_link_proposals_set_the_status(self):
        acts = [{"site": A, "url": f"https://{A}/{k}/", "action": "add_links"} for k in ("proposed", "found", "none", "linked")]
        acts += [{"site": B, "url": f"https://{B}/x/", "action": "add_links"}, {"site": A, "url": f"https://{A}/r/", "action": "request"}]
        self.db.execute("INSERT INTO experiment(kind, site, url, arm, since) VALUES('link', ?, ?, 'hold', ?)", (A, f"https://{A}/found/", iso(1)))
        self.db.execute("INSERT INTO link_ops(id, site, source, target, status, applied_at) VALUES('l', ?, 's', ?, 'applied', ?)",
                        (A, f"https://{A}/linked/", iso(3)))
        model.mark_anchors(self.db, acts, [{"site": A, "target": f"https://{A}/proposed/"}], scanned=[A])
        self.assertEqual([a.get("anchor_status") for a in acts], ["proposed", "unknown", "no_anchor", "applied", "unknown", None])
        search = model._last_search(self.db)
        self.assertEqual((search["sites"], search["proposed"]), ({A}, {f"https://{A}/proposed/"}), "kept for the fresh ticks")
        self.assertEqual(model.anchor_status(f"https://{A}/none/", A, set(), search, set()), "no_anchor")

    def test_an_old_search_says_nothing(self):
        store.set_meta(self.db, model.ANCHORS, at=iso(10), sites=[A], proposed=[])
        self.assertEqual(model._last_search(self.db), {})


if __name__ == "__main__":
    unittest.main()
