"""AI answer readiness, part 2: the offline estimate per page and per site (engine/aeo.py analyze, decisions).

Scored only for indexable pages, with evidence per signal, labelled an estimate and kept apart from observed AI activity,
which reads 'not measured' because nothing the engine reads says when an AI answer quoted a page."""
import copy
import json
import re
import sqlite3
import unittest
import zlib
from unittest.mock import patch

from engine import actioncards, aeo, brain, config, store

SITE = "site.example"


def memory_db():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript(store.SCHEMA)
    for sql in store.MIGRATIONS:
        try:
            db.execute(sql)
        except sqlite3.OperationalError:
            pass
    return db


GOOD = {   # every signal passes
    "words": 1200,
    "lead": {"first_para_words": 45, "before_h2": True, "text": "Mouse droppings are small dark pellets."},
    "definition": "A mouse dropping is a small dark pellet.",
    "questions": {"headings": 3, "answered": 3, "examples": ["What do they look like?"]},
    "faq": {"schema": True, "details": 0},
    "lists": 2, "tables": 1,
    "headings": {"h2": 5, "h3": 2, "h1_total": 1, "skipped": 0},
    "sources": {"ext_domains": 3, "auth_domains": ["cdc.gov", "nih.gov"], "commerce_links": 0, "refs_heading": True},
    "stats": {"sentences": 4, "attributed": 3, "unattributed_examples": ["About 30% of homes see mice."]},
    "schema": {"types": ["Article", "Person"], "author_names": ["Jane Smith"],
               "dates": {"published": "2025-01-05T10:00:00+00:00", "modified": None},
               "date_future": False, "foreign_site": False, "team_author": False},
    "author": {"meta": "Jane Smith", "rel_author": None, "person": "Jane Smith"},
    "dates": {"published": "2025-01-05T10:00:00+00:00", "modified": None},
    "images": {"total": 3, "own": 2},
}


def feats(**over):
    f = copy.deepcopy(GOOD)
    for key, value in over.items():
        if isinstance(value, dict) and isinstance(f.get(key), dict):
            f[key].update(value)
        else:
            f[key] = value
    return f


def add_page(db, path, f=None, *, status=200, noindex=0, canonical="self", trust=None, impr=0, clicks=0, title=None,
             jsonld=2, jsonld_errors=0, terms=None, site=SITE):
    url = f"https://{site}{path}"
    db.execute("INSERT INTO urls(url, site, in_sitemap) VALUES(?,?,1)", (url, site))
    db.execute("INSERT INTO audits(url, checked_at, status, hops, ctype, noindex, robots_google, robots_bing, canonical_state, "
               "title, h1, words, sketch, out_links, trust, jsonld, jsonld_errors) "
               "VALUES(?,?,?,0,'text/html',?,1,1,?,?,?,900,'[]',0,?,?,?)",
               (url, "2026-12-01T00:00:00+00:00", status, noindex, canonical, title or path, title or path, trust, jsonld,
                jsonld_errors))
    if impr or clicks:
        db.execute("INSERT INTO perf(url, site, gsc_clicks, gsc_impr, bing_clicks, bing_impr) VALUES(?,?,?,?,0,0)",
                   (url, site, clicks, impr))
    if f is not None:
        aeo.save(db, url, f, zlib.compress(" ".join(sorted(terms)).encode(), 6) if terms else None)
    return url


def add_queries(db, url, queries, src="google", site=SITE):
    for q, impr in queries.items():
        db.execute("INSERT INTO page_queries(src, url, site, query, clicks, impr, pos, win_end) VALUES(?,?,?,?,0,?,5.0,"
                   "'2026-12-01')", (src, url, site, q, impr))


class Eligibility(unittest.TestCase):
    def setUp(self):
        self.db = memory_db()
        self.addCleanup(self.db.close)

    def test_noindex_and_canonical_elsewhere_are_never_scored(self):
        ok = add_page(self.db, "/ok/", feats())
        add_page(self.db, "/hidden/", feats(), noindex=1)
        add_page(self.db, "/copy/", feats(), canonical="other")
        add_page(self.db, "/gone/", feats(), status=404)
        add_page(self.db, "/waiting/")                     # indexable, not read since aeo started
        a = aeo.analyze(self.db, SITE)
        self.assertEqual((a["pages_scored"], a["pages_without_features"]), (1, 1))
        self.assertEqual([p["url"] for p in a["pages"]], [ok])
        self.assertTrue(a["estimate"])
        self.assertEqual(a["label"], aeo.LABEL)

    def test_an_old_version_of_the_features_counts_as_not_read_yet(self):
        url = add_page(self.db, "/ok/", feats())
        self.db.execute("UPDATE aeo_pages SET version='aeo-0' WHERE url=?", (url,))
        a = aeo.analyze(self.db, SITE)
        self.assertEqual((a["pages_scored"], a["pages_without_features"], a["median"]), (0, 1, None))
        self.assertEqual(a["summary"]["median"], None)

    def test_a_site_with_nothing_read_yet_is_reported_honestly(self):
        for k in range(3):
            add_page(self.db, f"/p{k}/")
        a = aeo.analyze(self.db, SITE)
        self.assertEqual((a["pages_scored"], a["pages_without_features"]), (0, 3))
        self.assertEqual(a["worth_a_look"], [])
        self.assertEqual(a["summary"]["bands"], {"weak": 0, "partial": 0, "strong": 0})


class PageScore(unittest.TestCase):
    def test_without_search_queries_the_entity_part_is_left_out_and_the_score_normalised(self):
        s = aeo.score_page(feats(), {"trust": None, "jsonld": 2, "jsonld_errors": 0}, None)
        self.assertEqual(s["score"], 100)
        self.assertIsNone(s["got"]["C"], "no data")
        self.assertIn("not scored", s["evidence"]["C"])
        s = aeo.score_page(feats(lead={"first_para_words": 8}), {"trust": None, "jsonld": 2, "jsonld_errors": 0}, None)
        self.assertEqual(s["score"], round(100 * (85 - 12) / 85))
        self.assertEqual(s["failed"], ["A1"])
        self.assertIn("8 words", s["evidence"]["A1"])

    def test_a_trust_hit_caps_sourcing_at_half_and_is_listed(self):
        trust = json.dumps([{"kind": "own clients/patients", "excerpt": "our clients love it"}])
        s = aeo.score_page(feats(), {"trust": trust, "jsonld": 2, "jsonld_errors": 0}, None)
        self.assertEqual(s["score"], round(100 * (85 - 12.5) / 85))
        self.assertIn("claims", s["failed"])
        self.assertIn("own clients/patients", s["evidence"]["claims"])
        s = aeo.score_page(feats(schema={"date_future": True}), {"trust": None, "jsonld": 2, "jsonld_errors": 0}, None)
        self.assertEqual(s["score"], round(100 * (85 - 12.5) / 85), "a future date in structured data caps it too")
        self.assertIn("future", s["evidence"]["claims"])

    def test_each_signal_has_evidence_and_partial_points(self):
        f = feats(questions={"answered": 1}, sources={"auth_domains": ["cdc.gov"]}, stats={"sentences": 10, "attributed": 2},
                  author={"meta": "Site Example Team", "person": None}, images={"own": 0},
                  headings={"h1_total": 2}, schema={"types": ["WebPage"]})
        s = aeo.score_page(f, {"trust": None, "jsonld": 2, "jsonld_errors": 1}, None)
        self.assertEqual({k: v for k, v in s["got"].items() if v is not None},
                         {"A1": 12, "A2": 6, "A3": 4, "A4": 4, "B1": 8, "B2": 4, "B3": 5, "D1": 0, "D2": 5, "D3": 0,
                          "E1": 0, "E2": 0, "E3": 0})
        self.assertEqual(set(s["evidence"]), set(aeo.SIGNALS))
        self.assertTrue(all(isinstance(v, str) and 0 < len(v) <= 160 for v in s["evidence"].values()))
        self.assertIn("team or a website", s["evidence"]["D1"])
        f = feats(stats={"sentences": 2, "attributed": 0})
        self.assertIsNone(aeo.score_page(f, {"trust": None, "jsonld": 2, "jsonld_errors": 0}, None)["got"]["B2"],
                          "fewer than 3 statistics: not scored")

    def test_a_future_page_date_and_first_person_claims_earn_nothing(self):
        f = feats(dates={"published": "2099-01-01T00:00:00+00:00"})
        s = aeo.score_page(f, {"trust": None, "jsonld": 2, "jsonld_errors": 0}, None)
        self.assertEqual(s["got"]["D2"], 0)
        self.assertIn("future", s["evidence"]["D2"])


class EntityCoverage(unittest.TestCase):
    def test_operator_queries_typos_longer_words_and_missing_terms(self):
        e = aeo.entity({"site:example.com mice": 400, "pinterst boards": 50}, {"pinterest", "board"})
        self.assertEqual((e["coverage"], e["queries"], e["impr"]), (1.0, 1, 50), "the site: query is ignored")
        e = aeo.entity({"house care": 40}, {"houseplant", "care"})
        self.assertEqual(e["coverage"], 1.0, "'house' is covered by 'houseplant'")
        e = aeo.entity({"mouse care": 40}, {"house", "care"})
        self.assertEqual(e["coverage"], 0.0, "'mouse' is neither in 'house' nor a typo of it")
        queries = {"mouse droppings": 500, "mouse poop": 200, "mouse poop identification": 131, "mice in attic": 100,
                   "small black droppings": 92}
        e = aeo.entity(queries, {"mouse", "dropping", "identification"})
        self.assertEqual(e["impr"], 1023)
        self.assertEqual(e["missing_terms"], [["poop", 331]])
        self.assertAlmostEqual(e["coverage"], 500 / 831)
        self.assertIsNone(aeo.entity({"mouse": 19}, {"mouse"}), "below 20 impressions: no data")

    def test_the_typo_test_gives_difflibs_answer(self):
        import difflib
        have = {"pinterest", "board", "café", "mouse", "dropping", "identification", "a1", "x-ray", "houseplant"}
        v = aeo.Vocab(have)
        for t in ("pinterst", "bord", "cafe", "caféé", "mous", "droping", "identifcation", "a", "a2", "xray", "zzzz",
                  "houseplnt", "plant", "identificationss"):
            want = bool(difflib.get_close_matches(t, sorted(have), n=1, cutoff=aeo.TYPO_RATIO))
            self.assertEqual(v._typo(t), want, t)

    def test_bing_and_google_rows_of_one_query_are_merged(self):
        db = memory_db()
        self.addCleanup(db.close)
        url = add_page(db, "/mouse-droppings/", feats(), impr=900, terms={"mouse", "dropping"})
        add_queries(db, url, {"mouse poop": 30, "mouse droppings": 30})
        add_queries(db, url, {"Mouse Poop ": 25}, src="bing")
        e = aeo.entity_for(db, SITE, url, {"mouse", "dropping"})
        self.assertEqual((e["queries"], e["impr"]), (2, 85))
        self.assertEqual(e["missing_terms"], [["poop", 55]], "30 + 25 in one query reach the 50-impression bar")
        a = aeo.analyze(db, SITE)
        self.assertEqual(a["pages"][0]["failed"], ["C"], "the page's stored words are used")


class SiteAnalysis(unittest.TestCase):
    def setUp(self):
        self.db = memory_db()
        self.addCleanup(self.db.close)

    def weak(self):
        return feats(lead={"first_para_words": 0, "before_h2": False}, definition=None, questions={"answered": 0},
                     sources={"auth_domains": [], "refs_heading": False}, lists=0, tables=0,
                     author={"meta": None, "person": None}, images={"own": 0})

    def test_worth_a_look_needs_100_impressions_and_a_low_score(self):
        low = add_page(self.db, "/low/", self.weak(), impr=150, title="Low page")
        add_page(self.db, "/quiet/", self.weak(), impr=99)
        add_page(self.db, "/good/", feats(), impr=5000)
        a = aeo.analyze(self.db, SITE)
        self.assertEqual([(w["url"], w["impr"], w["title"]) for w in a["worth_a_look"]], [(low, 150, "Low page")])
        w = a["worth_a_look"][0]
        self.assertLess(w["score"], 50)
        self.assertIn("A1", w["failed"])
        self.assertEqual(w["missing_terms"], [])
        self.assertEqual(a["summary"]["worth_a_look_n"], 1)
        self.assertEqual(a["bands"], {"weak": 2, "partial": 0, "strong": 1})
        self.assertEqual(a["signal_pass_rates"]["A1"], round(1 / 3, 3))

    def test_worth_a_look_is_capped_at_50_by_impressions(self):
        for k in range(60):
            add_page(self.db, f"/p{k:02d}/", self.weak(), impr=100 + k)
        a = aeo.analyze(self.db, SITE)
        self.assertEqual(len(a["worth_a_look"]), 50)
        self.assertEqual(a["worth_a_look"][0]["impr"], 159)
        self.assertEqual(a["summary"]["worth_a_look_n"], 60, "the count says how many there are in all")

    def test_observed_activity_is_not_measured_and_has_no_numbers(self):
        add_page(self.db, "/ok/", feats())
        a = aeo.analyze(self.db, SITE)
        self.assertEqual(a["observed"], {"measured": False, "why": "No AI crawler or referral data is read yet"})
        self.assertFalse(re.search(r"\d", json.dumps(a["observed"])))
        self.assertEqual(a["summary"]["observed"], a["observed"])

    def test_the_estimate_of_unchanged_pages_does_not_change_with_the_clock(self):
        """GR2/PR3: a run-time stamp in the result made every site's aeo part and table differ on every run, so the
        dashboard's unchanged-upload skip never fired. The part is dated by its table's generated_at."""
        from engine import dashboard
        add_page(self.db, "/a/", feats(), impr=150)
        add_page(self.db, "/b/", self.weak(), impr=150)
        got = []
        for clock in ("2026-12-03T10:00:00+00:00", "2026-12-03T11:00:00+00:00"):
            with patch("engine.aeo.now_iso", return_value=clock):
                got.append(aeo.analyze(self.db, SITE))
        self.assertNotIn("at", got[0])
        self.assertEqual(dashboard.content_hash(got[0]), dashboard.content_hash(got[1]))

    def test_summary_shape_and_flags(self):
        add_page(self.db, "/a/", feats(schema={"date_future": True}, stats={"sentences": 5, "attributed": 0}))
        add_page(self.db, "/b/", feats(schema={"foreign_site": True, "team_author": True}),
                 trust=json.dumps([{"kind": "x", "excerpt": "y"}]))
        a = aeo.analyze(self.db, SITE)
        self.assertEqual(a["flags"], {"unsourced_stats": 1, "future_schema_dates": 1, "foreign_site_schema": 1,
                                      "team_author": 1, "trust_claims": 1})
        s = a["summary"]
        self.assertEqual(set(s), {"version", "estimate", "pages_scored", "pages_without_features", "median", "bands",
                                  "worth_a_look_n", "flags", "llms", "observed"})
        self.assertTrue(s["estimate"])
        self.assertNotIn("pages", s)
        self.assertEqual(set(a["signal_pass_rates"]), set(aeo.SIGNALS))

    def test_crawler_access_sits_beside_the_score(self):
        add_page(self.db, "/ok/", feats())
        add_page(self.db, "/private/x/", feats())
        store.set_meta(self.db, SITE, robots="User-agent: PerplexityBot\nDisallow: /private/\n\nUser-agent: *\nAllow: /\n")
        self.db.execute("INSERT INTO ai_access(site, bot, role, robots_ok, http, state, checked_at) "
                        "VALUES(?, 'PerplexityBot', 'search', 1, 200, 'allowed', '2026-12-03T08:00:00+00:00')", (SITE,))
        a = aeo.analyze(self.db, SITE)
        self.assertEqual(a["access"]["pages_blocked"], {"PerplexityBot": 1})
        self.assertEqual(a["access"]["pages_checked"], 2)
        self.assertEqual(a["access"]["search_blocked"], [])
        self.assertEqual(a["pages_scored"], 2, "access never changes the score")

    def test_the_quick_robots_count_matches_robotparser(self):
        from engine import audit
        urls = [f"https://{SITE}/{p}" for p in ("ok/", "search?q=1", "search/x", "café/", "caf%C3%A9/y", "tag/keep", "tag/z",
                                        "a b/", "a%20b/c", "private/1", "")]
        texts = ["User-agent: Bingbot\nDisallow: /search?\nDisallow: /caf%C3%A9/\nDisallow: /tag/\nAllow: /tag/keep\n"
                 "Disallow: /a b\n\nUser-agent: *\nAllow: /\n",
                 "User-agent: Bingbot\nDisallow: /\n", "User-agent: Bingbot\nDisallow: *\n",
                 "User-agent: DuckDuckBot\nDisallow:\n\nUser-agent: Bingbot\nDisallow: /private/\n", ""]
        compared = blocked = 0
        for text in texts:
            rp = audit.robots_parser(text)
            for names, entry in aeo._search_bot_groups(rp):
                for name in names:
                    full = sum(1 for u in urls if not rp.can_fetch(name, u))
                    self.assertEqual(aeo._blocked(rp, name, entry, urls), full, (text, name))
                    compared, blocked = compared + 1, blocked + full
        self.assertGreaterEqual(compared, 4)
        self.assertGreater(blocked, 0)


class Decisions(unittest.TestCase):
    def analysis(self, **flags):
        base = {"unsourced_stats": 0, "future_schema_dates": 0, "foreign_site_schema": 0, "team_author": 0, "trust_claims": 0}
        base.update(flags)
        return {"flags": base, "features_at": "2026-12-02T00:00:00+00:00",
                "flag_pages": {"future_schema_dates": ["https://gearuptofit.com/a/"],
                               "unsourced_stats": [f"https://gearuptofit.com/s{k}/" for k in range(5)]}, "llms": None}

    def test_schema_dates_and_unsourced_statistics_become_owner_decisions(self):
        out = aeo.decisions("gearuptofit.com", self.analysis(future_schema_dates=37, unsourced_stats=12))
        self.assertEqual([d["id"] for d in out], ["aeo:gearuptofit.com:schema_dates", "aeo:gearuptofit.com:unsourced_stats"])
        for d in out:
            self.assertEqual((d["kind"], d["tier"], d["execution"], d["producer"]), ("aeo", 3, "manual", "aeo"))
            self.assertIsNone(d["impact"]["value"])
            self.assertEqual(d["impact"]["basis"], "estimate only; no AI citation data")
            self.assertEqual(d["evidence"][0]["source"], "audit")
        clean = actioncards.clean(out, ["gearuptofit.com"])
        self.assertEqual(len(clean), 2)
        self.assertTrue(all(d["owner_only"] for d in clean), "gearuptofit.com is always the owner's call")

    def test_below_the_bars_there_is_no_decision(self):
        self.assertEqual(aeo.decisions(SITE, self.analysis(unsourced_stats=9)), [])
        self.assertEqual(aeo.decisions(SITE, None), [])


class BrainHook(unittest.TestCase):
    def setUp(self):
        self.db = memory_db()
        self.addCleanup(self.db.close)
        add_page(self.db, "/ok/", feats(schema={"date_future": True}))
        self.db.commit()

    def analyze(self):
        with patch.object(brain, "_wp_sites", lambda sites: set()), patch.object(config, "SITES", [SITE]):
            return brain.analyze(self.db, [SITE])

    def test_the_analysis_carries_the_estimate_and_its_decisions(self):
        results, intel = self.analyze()
        self.assertEqual(results[SITE]["aeo"]["pages_scored"], 1)
        self.assertIn(f"aeo:{SITE}:schema_dates", [d["id"] for d in intel["decisions"]])

    def test_a_failure_inside_aeo_is_logged_and_the_analysis_goes_on(self):
        logged = []
        with patch.object(aeo, "analyze", side_effect=RuntimeError("boom")), \
                patch.object(brain, "log", side_effect=logged.append):
            results, intel = self.analyze()
        self.assertNotIn("aeo", results[SITE])
        self.assertIn("link_gaps", results[SITE], "the rest of the site's analysis ran")
        self.assertTrue(any(m.startswith(f"[aeo] {SITE}: ") and "boom" in m for m in logged), logged)


if __name__ == "__main__":
    unittest.main()
