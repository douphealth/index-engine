"""AI answer readiness, part 1: the evidence the audit keeps from each page's HTML (engine/aeo.py extract and save).

The audit already downloads every page every 7 days; aeo.extract reads the same HTML (no new request) and aeo.save keeps
the result in aeo_pages, rewriting a row only when the evidence changed."""
import json
import sqlite3
import unittest
import zlib
from unittest.mock import patch

from engine import aeo, audit, config, memo, store
from test_audit_transient_retry import FakeResp, Rp

URL = "https://site.example/mouse-droppings/"

LEAD = ("Finding small dark pellets along your kitchen walls usually means mice have moved in. This guide shows you how "
        "to identify droppings, judge how fresh they look, clean them up safely with gloves and disinfectant, and stop "
        "mice from getting inside your home this season.")
ARTICLE = f"""<!doctype html><html><head><title>Mouse droppings guide</title>
<meta name="author" content="Jane Smith">
<meta property="article:published_time" content="2026-01-05T10:00:00+00:00">
<script type="application/ld+json">{{"@context":"https://schema.org","@graph":[
 {{"@type":"Article","@id":"https://site.example/mouse-droppings/#article","headline":"Mouse droppings",
   "datePublished":"2099-01-01T00:00:00+00:00","dateModified":"2026-01-06T00:00:00+00:00",
   "author":{{"@id":"https://site.example/#/person/1"}},
   "publisher":{{"@type":"Organization","name":"Site Example","url":"https://site.example/"}}}},
 {{"@type":"Person","@id":"https://site.example/#/person/1","name":"Jane Smith"}}]}}</script>
</head><body>
<header><nav><a href="https://www.wikipedia.org/">Wiki</a> <a href="/">Home</a></nav>
<h1>Mouse droppings: what they look like</h1>
<p>By <a rel="author" href="/author/jane/">Jane Smith</a></p></header>
<article><div class="entry-content">
<p>{LEAD}</p>
<p>A mouse dropping is a small dark pellet about the size of a grain of rice.</p>
<img src="/wp-content/uploads/droppings.jpg" alt="Droppings">
<img src="https://cdn.other.example/b.jpg" alt="Elsewhere">
<h2>What do mouse droppings look like?</h2>
<p>Fresh droppings are dark, moist and soft, while old ones turn grey, dry and crumbly within a few days.</p>
<ul><li>Along walls</li><li>Inside cupboards</li><li>In the attic</li></ul>
<h2>How many droppings does one mouse leave?</h2>
<p>About 30% of homes see mice each winter, and a single mouse can leave dozens of droppings every night.</p>
<p>A 2019 study by <a href="https://nih.gov/rodents/">the NIH</a> counted 3,000 droppings in one attic.</p>
<table><tr><th>Age</th><th>Look</th></tr><tr><td>Fresh</td><td>Dark and soft</td></tr></table>
<h2>Are mouse droppings dangerous?</h2>
<p>Roughly 45 percent of infestations start in the kitchen, where food is easy for a mouse to reach. One survey found 12
entry points per house on average.</p>
<p>Wear gloves and follow the <a href="https://www.cdc.gov/rodents/cleaning/">cleaning steps</a> before you sweep.</p>
<p>Buy <a href="https://www.amazon.com/dp/B000TEST">snap traps</a> if you need them.</p>
<h2>Sources</h2>
<p>Health agencies and pest control services.</p>
</div></article>
<footer><a href="https://www.nih.gov/">NIH</a> <a href="https://britannica.com/">Britannica</a></footer>
</body></html>"""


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


def stems(terms):
    return set(zlib.decompress(terms).decode("utf-8").split())


class ArticleFeatures(unittest.TestCase):
    def test_every_field_of_an_article(self):
        f, terms = aeo.extract(ARTICLE, URL)
        self.assertIsNone(terms, "terms only when asked for")
        self.assertEqual(f["words"], 194, "the same count as the audit's own main-content words")
        self.assertEqual(f["lead"], {"first_para_words": 45, "before_h2": True, "text": LEAD})
        self.assertEqual(f["definition"], "A mouse dropping is a small dark pellet about the size of a grain of rice.")
        self.assertEqual(f["questions"], {"headings": 3, "answered": 3, "examples": [
            "What do mouse droppings look like?", "How many droppings does one mouse leave?", "Are mouse droppings dangerous?"]})
        self.assertEqual(f["faq"], {"schema": False, "details": 0})
        self.assertEqual((f["lists"], f["tables"]), (1, 1))
        self.assertEqual(f["headings"], {"h2": 4, "h3": 0, "h1_total": 1, "skipped": 0},
                         "the title in the page header counts as the page's one H1")
        self.assertEqual(f["sources"], {"ext_domains": 2, "auth_domains": ["cdc.gov", "nih.gov"], "commerce_links": 1,
                                        "refs_heading": True}, "nav/footer links and the shop link are not sources")
        self.assertEqual(f["stats"]["sentences"], 4)
        self.assertEqual(f["stats"]["attributed"], 1, "only the statistic with a link in its paragraph is sourced")
        self.assertEqual(f["stats"]["unattributed_examples"], [
            "About 30% of homes see mice each winter, and a single mouse can leave dozens of droppings every night.",
            "Roughly 45 percent of infestations start in the kitchen, where food is easy for a mouse to reach.",
            "One survey found 12 entry points per house on average."])
        self.assertEqual(f["schema"], {"types": ["Article", "Organization", "Person"], "author_names": ["Jane Smith"],
                                       "dates": {"published": "2099-01-01T00:00:00+00:00", "modified": "2026-01-06T00:00:00+00:00"},
                                       "date_future": True, "foreign_site": False, "team_author": False})
        self.assertEqual(f["author"], {"meta": "Jane Smith", "rel_author": "Jane Smith", "person": "Jane Smith"})
        self.assertEqual(f["dates"], {"published": "2026-01-05T10:00:00+00:00", "modified": "2026-01-06T00:00:00+00:00"},
                         "the page's own meta date first, then structured data")
        self.assertEqual(f["images"], {"total": 2, "own": 1})
        self.assertEqual(sorted(f), sorted(["words", "lead", "definition", "questions", "faq", "lists", "tables", "headings",
                                            "sources", "stats", "schema", "author", "dates", "images"]))

    def test_links_only_in_navigation_and_footer_are_not_sources(self):
        body = " ".join(["Plain words about traps and mice in a small house."] * 8)
        html = (f'<html><body><nav><a href="https://www.cdc.gov/">CDC</a></nav><article><p>{body}</p></article>'
                f'<footer><a href="https://nih.gov/">NIH</a> <a href="https://www.amazon.com/x">shop</a></footer></body></html>')
        f, _ = aeo.extract(html, URL)
        self.assertEqual(f["sources"], {"ext_domains": 0, "auth_domains": [], "commerce_links": 0, "refs_heading": False})

    def test_broken_structured_data_and_unclosed_tags_do_not_raise(self):
        html = ('<html><head><script type="application/ld+json">{"@type": "Article", "author": </script>'
                '<script type="application/ld+json"><!-- {"@type":"FAQPage"} --></script></head>'
                '<body><div><p>Unclosed <b>bold <table><tr><td>cell <li>item <h2>What now?')
        f, terms = aeo.extract(html, URL, keep_terms=True)
        self.assertEqual(f["schema"]["types"], ["FAQPage"], "a block wrapped in an HTML comment is still read")
        self.assertTrue(f["faq"]["schema"])
        self.assertIsNotNone(terms)
        f, _ = aeo.extract("", URL)
        self.assertEqual((f["words"], f["author"]["meta"], f["dates"]["published"]), (0, None, None))

    def test_other_site_named_in_structured_data_and_a_team_author_are_flagged(self):
        html = ('<html><head><script type="application/ld+json">{"@type":"BlogPosting","author":{"@type":"Organization",'
                '"name":"Mystical Digits Team"},"publisher":{"@type":"Organization","name":"X","url":"https://gearuptofit.com/"},'
                '"citation":{"@type":"CreativeWork","url":"https://micegoneguide.com/a/"}}</script></head><body></body></html>')
        with patch.object(config, "SITES", ["mysticaldigits.com", "gearuptofit.com", "micegoneguide.com"]):
            f, _ = aeo.extract(html, "https://mysticaldigits.com/p/")
        self.assertTrue(f["schema"]["foreign_site"] and f["schema"]["team_author"])
        self.assertIsNone(f["author"]["person"], "an Organization author is not a person")
        html = html.replace("https://gearuptofit.com/", "https://mysticaldigits.com/")
        with patch.object(config, "SITES", ["mysticaldigits.com", "gearuptofit.com", "micegoneguide.com"]):
            f, _ = aeo.extract(html, "https://mysticaldigits.com/p/")
        self.assertFalse(f["schema"]["foreign_site"], "the site itself, and another site it only cites, are fine")

    def test_an_affiliate_disclosure_is_not_the_opening_answer_and_a_quick_answer_box_is(self):
        lead = " ".join(["Mice breed fast, so a few droppings today can mean a nest next month."] * 2)
        html = (f'<html><body><article><p>As an Amazon Associate, Example earns from qualifying purchases made here.</p>'
                f'<h2>Quick answer</h2><p>{lead}</p><h2>Details</h2><p>{lead} {lead}</p></article></body></html>')
        f, _ = aeo.extract(html, URL)
        self.assertEqual((f["lead"]["first_para_words"], f["lead"]["before_h2"]), (28, True))

    def test_lazy_loaded_images_use_their_real_address(self):
        html = ('<html><body><article><p>' + "word " * 60 + '</p><img src="data:image/svg+xml,%3Csvg%3E" '
                'data-lzl-src="https://site.example/wp-content/uploads/a.webp"><img src="data:image/gif;base64,R0lGOD">'
                '</article></body></html>')
        f, _ = aeo.extract(html, URL)
        self.assertEqual(f["images"], {"total": 2, "own": 1})


class StoredFeatures(unittest.TestCase):
    def setUp(self):
        self.db = memory_db()
        self.addCleanup(self.db.close)

    def row(self, url=URL):
        return self.db.execute("SELECT * FROM aeo_pages WHERE url=?", (url,)).fetchone()

    def test_fetch_page_adds_the_features_and_save_keeps_them_out_of_audits(self):
        resp = FakeResp(200, ARTICLE.encode("utf-8"))
        resp.url = URL
        with patch.object(audit, "get", return_value=resp):
            rec = audit.fetch_page(URL, Rp())
        self.assertEqual(set(rec) - {"aeo"}, {
            "url", "checked_at", "status", "final_url", "hops", "ctype", "ms", "noindex", "noindex_src", "canonical",
            "canonical_state", "title", "h1", "words", "sketch", "out_links", "error", "trust", "links", "bytes",
            "inline_b64", "description", "jsonld", "jsonld_errors", "robots_google", "robots_bing", "retried",
            "etag", "last_modified", "body_at"})
        feats, terms = rec["aeo"]
        self.assertEqual(feats["lead"]["first_para_words"], 45)
        self.assertIsNone(terms)
        self.assertEqual((rec["status"], rec["title"], rec["jsonld"]), (200, "Mouse droppings guide", 1),
                         "the audit's own fields are read as before")
        audit.save(self.db, rec, None)
        cols = {r["name"] for r in self.db.execute("PRAGMA table_info(audits)")}
        self.assertNotIn("aeo", cols)
        self.assertEqual(self.db.execute("SELECT status, title FROM audits WHERE url=?", (URL,)).fetchone()[:],
                         (200, "Mouse droppings guide"))
        row = self.row()
        self.assertEqual((row["version"], row["terms"]), (aeo.VERSION, None))
        self.assertEqual(memo._unpack(row["data"]), feats)

    def test_a_page_that_fails_extraction_is_still_audited(self):
        resp = FakeResp(200, ARTICLE.encode("utf-8"))
        resp.url = URL
        with patch.object(audit, "get", return_value=resp), patch.object(aeo, "extract", side_effect=ValueError("boom")):
            rec = audit.fetch_page(URL, Rp())
        self.assertIsNone(rec["aeo"])
        audit.save(self.db, rec, None)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM audits").fetchone()[0], 1)
        self.assertIsNone(self.row())

    def test_a_failed_extraction_is_logged_once_per_site_and_day(self):
        """EC9: the failure was swallowed without a trace, so a systematic extraction fault would only have shown as
        pages without features."""
        audit._AEO_LOGGED.clear()
        self.addCleanup(audit._AEO_LOGGED.clear)
        logged = []
        for url in (URL, "https://www.site.example/other/", "https://other.example/a/"):
            resp = FakeResp(200, ARTICLE.encode("utf-8"))
            resp.url = url
            with patch.object(audit, "get", return_value=resp), patch.object(aeo, "extract", side_effect=ValueError("boom")),                     patch.object(audit, "log", side_effect=logged.append):
                self.assertIsNone(audit.fetch_page(url, Rp())["aeo"])
        self.assertEqual(len(logged), 2, logged)
        self.assertTrue(logged[0].startswith(f"[aeo] site.example: answer-readiness evidence not read from {URL} "
                                             "(ValueError: boom)"), logged[0])
        self.assertTrue(logged[1].startswith("[aeo] other.example:"), logged[1])

    def test_a_lone_surrogate_in_structured_data_does_not_cost_the_page_its_features(self):
        """EC9: an escaped half pair in JSON-LD ("Jo \ud83d") passed extract, then digest() raised UnicodeEncodeError in
        save, so the page was never stored or scored."""
        html = ('<html><head><script type="application/ld+json">{"@type": "Article", "author": {"@type": "Person", '
                '"name": "Jo \ud83d"}}</script></head><body><article><p>' + "word " * 60 + "</p></article></body></html>")
        feats, terms = aeo.extract(html, URL)
        aeo.digest(feats, terms)                                    # no UnicodeEncodeError
        self.db.execute("INSERT INTO urls(url, site) VALUES(?, 'site.example')", (URL,))
        self.assertTrue(aeo.save(self.db, URL, feats, terms))
        stored = memo._unpack(self.row()["data"])
        self.assertIn("Jo ?", json.dumps(stored, ensure_ascii=False))
        self.assertFalse(aeo.save(self.db, URL, feats, terms), "the same page again is unchanged")

    def test_non_html_and_failed_pages_carry_no_features(self):
        resp = FakeResp(200, b"%PDF-1.4", {"Content-Type": "application/pdf"})
        with patch.object(audit, "get", return_value=resp):
            rec = audit.fetch_page(URL, Rp())
        self.assertNotIn("aeo", rec)

    def test_identical_features_only_move_extracted_at(self):
        feats, _ = aeo.extract(ARTICLE, URL)
        with patch.object(aeo, "now_iso", return_value="2026-12-01T00:00:00+00:00"):
            self.assertTrue(aeo.save(self.db, URL, feats, None))
        with patch.object(aeo, "now_iso", return_value="2026-12-08T00:00:00+00:00"):
            self.assertFalse(aeo.save(self.db, URL, dict(feats), None))
        row = self.row()
        self.assertEqual((row["changed_at"], row["extracted_at"]), ("2026-12-01T00:00:00+00:00", "2026-12-08T00:00:00+00:00"))
        changed = dict(feats, words=feats["words"] + 1)
        with patch.object(aeo, "now_iso", return_value="2026-12-15T00:00:00+00:00"):
            self.assertTrue(aeo.save(self.db, URL, changed, None))
        self.assertEqual(self.row()["changed_at"], "2026-12-15T00:00:00+00:00")

    def test_terms_only_for_pages_with_search_queries(self):
        f, terms = aeo.extract(ARTICLE, URL, keep_terms=False)
        self.assertIsNone(terms)
        f, terms = aeo.extract(ARTICLE, URL, keep_terms=True)
        words = stems(terms)
        self.assertIn("dropping", words, "'droppings' is kept as its stem")
        self.assertIn("guide", words, "the page title's words count too")
        self.assertNotIn("wiki", words, "navigation is not the page's text")
        aeo.save(self.db, URL, f, terms)
        self.assertEqual(stems(self.row()["terms"]), words)

    def test_audit_run_keeps_terms_only_for_pages_people_search_for(self):
        site = "site.example"
        for p in ("a", "b"):
            self.db.execute("INSERT INTO urls(url, site, in_sitemap, in_wp) VALUES (?,?,1,0)", (f"https://{site}/{p}/", site))
        self.db.execute("INSERT INTO page_queries(src, url, site, query, clicks, impr, pos, win_end) "
                        "VALUES('google', 'https://site.example/a/', ?, 'mice', 1, 30, 4.0, '2026-12-01')", (site,))
        seen = {}

        def fetch_page(url, rp, keep_terms=False):
            seen[url] = keep_terms
            resp = FakeResp(200, ARTICLE.encode("utf-8"))
            resp.url = url
            with patch.object(audit, "get", return_value=resp):
                return real(url, rp, keep_terms)
        real = audit.fetch_page
        with patch.object(audit, "fetch_page", side_effect=fetch_page):
            audit.run(self.db, [site])
        self.assertEqual(seen, {f"https://{site}/a/": True, f"https://{site}/b/": False})
        got = {r["url"]: r["terms"] is not None for r in self.db.execute("SELECT url, terms FROM aeo_pages")}
        self.assertEqual(got, {f"https://{site}/a/": True, f"https://{site}/b/": False})


if __name__ == "__main__":
    unittest.main()
