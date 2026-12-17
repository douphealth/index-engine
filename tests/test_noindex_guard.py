"""Noindex incident, 7-14 Dec 2026 (regression tests). The prune queue noindexed 197 pages on 5 sites, 90 in 8 minutes,
trust pages and Google-indexed pages among them; cleanup saves re-dated posts; the engine sent 31 of its own noindexed
pages to IndexNow; and the siblings could not see any of it. Each class fails on the code before this change."""
import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from engine import cleanup, config, indexnow, noindex_guard as ng, noindex_restore as nr, portfolio_coord as pc, prune
from engine import recovery as rc, submit, wp
from test_indexnow_shared_key_and_bing_allowance import BASE, SHARED, SITE, FakeIndexNow, KeysFile, Web, add_pages
from test_prune_evidence import evidence, iso, site_gates_pass
from test_recovery import S, U, add_page, new_db

TRUST_URLS = [  # the trust pages the incident noindexed (kind page), and two more kinds of the same
    "https://mysticaldigits.com/about-us/", "https://mysticaldigits.com/about-alexios-papaioannou/",
    "https://mysticaldigits.com/corrections-policy/", "https://mysticaldigits.com/terms-and-conditions/",
    "https://mysticaldigits.com/ai-assisted-content-policy/", "https://mysticaldigits.com/cookie-policy/",
    "https://gearuptogrow.com/review-methodology/", "https://gearuptogrow.com/privacy-policy/",
    "https://micegoneguide.com/editorial-policy-micegoneguide/", "https://micegoneguide.com/safety-disclaimer-micegoneguide/",
    "https://micegoneguide.com/affiliate-disclosure/", "https://frenchyfab.com/privacy-policy/",
    "https://frenchyfab.com/terms-and-conditions/", "https://example.com/author/alex/", "https://example.com/contact-us/",
]


class TrustGuard(unittest.TestCase):
    def test_every_trust_page_of_the_incident_is_recognised(self):
        for url in TRUST_URLS:
            self.assertIsNotNone(ng.trust_reason(url, "page"), url)
        self.assertEqual(ng.trust_reason("https://example.com/", "page"), "the home page")

    def test_a_post_that_merely_mentions_a_trust_word_is_not_a_trust_page(self):
        url = "https://mysticaldigits.com/the-numerology-of-twin-flames-what-your-numbers-reveal-about-your-soulmate/"
        self.assertIsNone(ng.trust_reason(url, "post"))
        self.assertIsNotNone(ng.trust_reason("https://example.com/about-the-author/", "post"))

    def setUp(self):
        self.db = new_db()
        site_gates_pass(self.db, nav=("menu-post",))

    def plan(self, urls):
        evidence(self.db)                                   # after the pages: it dates every stored search row
        b = {u: ("CRAWLED_NOT_INDEXED", ["THIN"]) for u in urls}
        return {x["url"]: x for x in rc.prune_plan(self.db, S, b, {}, rc.inbound_links(self.db, S))}

    def test_the_plan_keeps_trust_and_navigation_pages(self):
        trust = add_page(self.db, "privacy-policy", kind="page", words=300)
        about = add_page(self.db, "about-us", kind="page", words=300)
        menu = add_page(self.db, "menu-post", words=300)
        plain = add_page(self.db, "forgotten-post", words=300)
        plan = self.plan([trust, about, menu, plain])
        self.assertEqual(plan[plain]["decision"], "noindex")            # the guard does not stop a real candidate
        for u in (trust, about, menu):
            self.assertEqual(plan[u]["decision"], "keep", u)
            self.assertIn("Never pruned", plan[u]["why"])
        self.assertIn("navigation", plan[menu]["why"])

    def test_revalidate_stops_a_trust_page_approved_earlier(self):
        url = add_page(self.db, "editorial-policy", kind="page")
        self.db.execute("UPDATE audits SET checked_at=?, status=200, noindex=0, canonical_state='self', hops=0 WHERE url=?",
                        (iso(1), url))
        self.db.execute("INSERT INTO triage(url, site, bucket, flags) VALUES(?,?,?,?)", (url, S, "CRAWLED_NOT_INDEXED", ""))
        evidence(self.db)
        why = rc.revalidate(self.db, {"url": url, "site": S, "action": "noindex"})
        self.assertIn("trust", why)


class SiteAndEvidenceGates(unittest.TestCase):
    """Only on sites under 50% indexed; a missing source blocks the site; no click, <20 impressions, no Bing click,
    no inbound link, never indexed with clicks."""

    def setUp(self):
        self.db = new_db()
        self.url = add_page(self.db, "forgotten-post")
        evidence(self.db)
        self.db.execute("UPDATE audits SET checked_at=?, status=200, noindex=0, canonical_state='self', hops=0 WHERE url=?",
                        (iso(1), self.url))
        self.db.execute("INSERT INTO triage(url, site, bucket, flags) VALUES(?,?,?,?)", (self.url, S, "CRAWLED_NOT_INDEXED", ""))
        self.item = {"id": "b" * 16, "site": S, "url": self.url, "action": "noindex", "status": "approved"}

    def test_a_site_at_or_over_half_indexed_is_never_pruned(self):
        site_gates_pass(self.db, indexed=13, known=25)
        self.assertIn("indexed", rc.revalidate(self.db, self.item))
        self.assertIn("pruning runs only on sites under 50%", " ".join(ng.site_reasons(self.db, S)))

    def test_unknown_index_coverage_blocks_the_site(self):
        site_gates_pass(self.db, known=10, indexed=1)
        self.assertIn("index coverage is unknown", rc.revalidate(self.db, self.item))

    def test_unknown_navigation_blocks_the_site(self):
        site_gates_pass(self.db)
        self.db.execute("UPDATE audits SET checked_at=? WHERE url=?", (iso(40), f"https://{S}/"))
        self.assertIn("navigation is unknown", rc.revalidate(self.db, self.item))

    def test_a_page_in_the_navigation_is_never_pruned(self):
        site_gates_pass(self.db, nav=("forgotten-post",))
        self.assertIn("navigation", rc.revalidate(self.db, self.item))

    def test_clean_evidence_on_a_failing_site_passes_only_when_the_site_passes(self):
        site_gates_pass(self.db)
        self.assertIsNone(rc.revalidate(self.db, self.item))
        self.assertEqual(ng.check(self.db, S, self.url), [])

    def test_page_gates(self):
        site_gates_pass(self.db)
        cases = [("UPDATE perf SET bing_impr=12, gsc_impr=8 WHERE url=?", "impressions"),
                 ("INSERT INTO page_equity(url, site, clicks, impr) VALUES(?, 'site.example', 1, 3)", "Google clicks"),
                 ("UPDATE perf SET bing_clicks=1 WHERE url=?", "Bing clicks")]
        for sql, want in cases:
            db = self.db
            db.execute("SAVEPOINT s")
            db.execute(sql, (self.url,))
            self.assertTrue(any(want in r for r in ng.page_reasons(db, S, self.url)), want)
            db.execute("ROLLBACK TO s")
            db.execute("RELEASE s")

    def test_google_indexed_with_clicks_is_named(self):
        site_gates_pass(self.db)
        self.db.execute("INSERT INTO gsc(url, coverage, verdict) VALUES(?, 'Submitted and indexed', 'PASS')", (self.url,))
        self.db.execute("UPDATE perf SET bing_clicks=2 WHERE url=?", (self.url,))
        self.assertIn("Google reports it indexed and it has clicks", ng.page_reasons(self.db, S, self.url))

    def test_propose_holds_every_row_of_a_site_that_fails_the_gates(self):
        site_gates_pass(self.db, indexed=20, known=25)
        row = {"url": self.url, "decision": "noindex", "evidence_complete": True, "hist_clicks": 0, "google_clicks_90d": 0,
               "bing_clicks": 0, "google_impr_90d": 0, "bing_impr": 0, "age_days": 400, "inbound_links": 0}
        self.assertIsNotNone(prune.eligible(row))
        with patch.object(prune, "log", lambda *a: None):
            got = prune.propose(self.db, {S: {"recovery": {"plan": [row]}}}, [S])
        self.assertEqual(got, [])


class DailyCap(unittest.TestCase):
    def test_at_most_five_a_site_a_day_and_an_undo_never_frees_a_slot(self):
        db = new_db()
        now = dt.datetime.now(dt.timezone.utc)
        for i in range(5):
            db.execute("INSERT INTO prune_ops(id, site, url, action, post_id, status, applied_at) VALUES(?,?,?,?,?,?,?)",
                       (f"op{i}", S, U(f"old{i}"), "noindex", i, "undone",
                        (now - dt.timedelta(hours=2)).isoformat(timespec="seconds")))
        item = {"id": "c" * 16, "site": S, "url": U("next"), "action": "noindex", "status": "approved"}
        wpc = type("W", (), {"ok": True})()
        allow = type("G", (), {"__init__": lambda self, *a: None, "allow": lambda self, s: True, "note": lambda self, s: None})
        with patch.object(prune.pacing, "Gate", allow), patch("engine.recovery.revalidate", return_value=None), \
                patch("engine.incident.open_incident", return_value=None), \
                patch.object(prune, "install_helper", return_value=(True, "")), \
                patch.object(prune, "_apply_one", return_value=(True, "ok")) as one:
            prune.apply(db, [item], {"prunes_per_site_per_day": 25}, {S: wpc}, lambda *a: None)
        one.assert_not_called()
        self.assertEqual(prune.MAX_PER_DAY, 5)


class SubmissionFilter(KeysFile):
    def test_the_engines_own_noindex_never_goes_to_indexnow(self):
        add_pages(self.db, 3)
        mine = f"{BASE}/p0001/"
        self.db.execute("INSERT INTO prune_ops(id, site, url, action, post_id, status, applied_at) "
                        "VALUES('x', ?, ?, 'noindex', 9, 'applied', ?)", (SITE, mine, iso(1)))
        self.write({"*": {"key": SHARED}})
        inow = FakeIndexNow()
        with patch.object(indexnow, "get", Web({f"{BASE}/{SHARED}.txt": SHARED})), \
                patch.object(indexnow.time, "sleep", lambda s: None):
            submit.run(self.db, [SITE], indexnow_client=inow)
        sent = {u for call in inow.calls for u in call[3]}
        self.assertEqual(sent, {f"{BASE}/p0000/", f"{BASE}/p0002/"})

    def test_unsendable_names_each_reason(self):
        add_pages(self.db, 3)
        self.db.execute("UPDATE audits SET status=404 WHERE url=?", (f"{BASE}/p0000/",))
        self.db.execute("INSERT INTO gsc(url, indexing_state, inspected_at) VALUES(?, 'BLOCKED_BY_HTTP_HEADER', '2999-01-01')",
                        (f"{BASE}/p0001/",))
        got = submit.unsendable(self.db, [f"{BASE}/p0000/", f"{BASE}/p0001/", f"{BASE}/p0002/", f"{BASE}/never/"])
        self.assertIn("404", got[f"{BASE}/p0000/"])
        self.assertIn("noindex", got[f"{BASE}/p0001/"])
        self.assertNotIn(f"{BASE}/p0002/", got)
        self.assertEqual(got[f"{BASE}/never/"], "never read")


class CleanupKeepsTheDate(unittest.TestCase):
    RAW = ("<p>Intro.</p><h2>Visual Examples From the WordPress Media Library</h2><p>x</p>"
           "<h2>Real section</h2><p>Body.</p>")
    ITEM = {"id": "e" * 16, "site": S, "url": U("post"), "status": "approved",
            "sections": '[{"heading": "Visual Examples From the WordPress Media Library", "kind": "leftover"}]'}

    def run_one(self, w):
        with tempfile.TemporaryDirectory() as tmp, patch.object(config, "OUT", Path(tmp)), \
                patch.object(cleanup, "locate", lambda db, wpc, url: (7, "posts")), \
                patch.object(cleanup, "purge", lambda *a: "no token"), \
                patch.object(cleanup, "live_counts", lambda url, gone: {}):
            return cleanup._apply_one(new_db(), dict(self.ITEM), w)

    def test_a_cleanup_save_asks_to_keep_the_modified_date(self):
        saves = []

        class W:
            post = self.RAW

            def raw(self, pid, typ):
                return self.post, "2026-12-01T00:00:00"

            def helper_features(self):
                return frozenset({"keep_modified"})

            def update(self, pid, typ, raw, expect=None, keep_modified=False, url=None):
                saves.append(keep_modified)
                self.post = raw
        ok, msg = self.run_one(W())
        self.assertTrue(ok, msg)
        self.assertEqual(saves, [True])

    def test_a_site_whose_helper_cannot_keep_the_date_gets_no_cleanup(self):
        c = wp.WPClient.__new__(wp.WPClient)
        c.site, c.base, c.ok, c._helper = S, f"https://{S}", True, frozenset()
        c.raw = lambda pid, typ: (self.RAW, "2026-12-01T00:00:00")
        with patch("engine.runner.writes_blocked", return_value=None):
            ok, msg = self.run_one(c)
        self.assertFalse(ok)
        self.assertIn("keeps the post's modified date", msg)


class Resp:
    def __init__(self, code=200, text="", headers=None):
        self.status_code, self.text, self.headers = code, text, headers or {}


def incident_db():
    """Two engine noindex rules on one site: a trust page and a page that passes every gate."""
    db = new_db()
    site_gates_pass(db)
    trust = add_page(db, "corrections-policy", kind="page")
    plain = add_page(db, "forgotten-post")
    evidence(db)
    for i, u in enumerate((trust, plain)):
        db.execute("INSERT INTO prune_ops(id, site, url, action, post_id, status, applied_at, result, verified) "
                   "VALUES(?,?,?,?,?,?,?,?,1)", (f"op{i}", S, u, "noindex", 100 + i, "applied", iso(10), "served noindex"))
    db.execute("INSERT INTO gsc_history(url, inspected_at, coverage) VALUES(?,?,?)", (trust, iso(20), "Submitted and indexed"))
    return db, trust, plain


class RestoreList(unittest.TestCase):
    def test_trust_pages_first_with_their_evidence_and_live_layers(self):
        db, trust, plain = incident_db()
        rows = nr.build(db)
        self.assertEqual([r["url"] for r in rows], [trust, plain])
        self.assertEqual([r["verdict"] for r in rows], ["restore", "keep"])
        self.assertEqual(rows[0]["google_coverage_before"], "Submitted and indexed")
        fetched = []

        def fetch(url):
            fetched.append(url)
            return Resp(200, '<meta name="robots" content="index, follow">', {"X-Robots-Tag": "noindex, follow"})
        n = nr.live(rows, max_gets=1, fetch=fetch, pause=0)
        self.assertEqual((n, fetched), (1, [trust]))                   # the cap holds, trust pages first
        self.assertEqual(rows[0]["live_noindex_by"], "header")          # the header alone carries it
        self.assertEqual(rows[0]["live_meta_robots"], "index, follow")
        with tempfile.TemporaryDirectory() as tmp:
            paths = nr.write(rows, tmp, n)
            self.assertIn("corrections-policy", paths["md"].read_text(encoding="utf-8"))
            self.assertEqual(len(json.loads(paths["json"].read_text(encoding="utf-8"))["rows"]), 2)

    def test_a_missing_source_is_unconfirmed_not_restore(self):
        db, trust, plain = incident_db()
        db.execute("DELETE FROM equity_snapshots")
        rows = {r["url"]: r for r in nr.build(db)}
        self.assertEqual(rows[plain]["verdict"], "unconfirmed")
        self.assertEqual(rows[trust]["verdict"], "restore")


class FakeHelper:
    ok, site, base = True, S, f"https://{S}"

    def __init__(self, ids):
        self.rules = {"noindex": {str(i): "2026-12-07" for i in ids}, "redirects": {}}
        self.calls = []


class NoLock:
    def __init__(self, *a, **k):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def check(self):
        pass


class Restore(unittest.TestCase):
    def setUp(self):
        p = patch.object(nr.sharedlocks, "guard", NoLock)            # no lock store, no network
        p.start()
        self.addCleanup(p.stop)

    def test_restore_removes_exactly_the_engines_rule_with_backup_and_recheck(self):
        db, trust, plain = incident_db()
        rows = nr.build(db)
        h = FakeHelper([100, 999])                                    # 999: someone else's rule, never touched

        def call(wpc, body, safety=False):
            h.calls.append(body)
            for i in body.get("remove_noindex", []):
                h.rules["noindex"].pop(str(i), None)
            self.assertNotIn("add_noindex", body)
            return h.rules
        reports = []
        with tempfile.TemporaryDirectory() as tmp, patch.object(prune, "helper_rules", lambda w: json.loads(json.dumps(h.rules))), \
                patch.object(prune, "_rules_call", call), patch("engine.links.purge", lambda *a: "ok"), \
                patch("engine.links._log_change", lambda *a: None):
            out = nr.restore(db, rows, {S: h}, lambda *a: reports.append(a), out_dir=tmp, pause=0,
                             fetch_state=lambda url: [Resp(200, '<meta name="robots" content="index, follow">')] * 2)
            backups = list(Path(tmp).glob("*.json"))
        self.assertEqual(h.calls, [{"remove_noindex": [100]}])
        self.assertEqual(out, [(trust, "restored", out[0][2])])
        self.assertIn("served indexable", out[0][2])
        self.assertEqual(len(backups), 1)
        self.assertIn("999", h.rules["noindex"])
        st = dict(db.execute("SELECT url, status FROM prune_ops").fetchall())
        self.assertEqual((st[trust], st[plain]), ("undone", "applied"))
        self.assertEqual(reports[0][1], "undone")

    def test_a_page_still_noindex_from_another_source_is_reported_not_readded(self):
        db, trust, _ = incident_db()
        rows = [r for r in nr.build(db) if r["url"] == trust]
        h = FakeHelper([100])
        with tempfile.TemporaryDirectory() as tmp, patch.object(prune, "helper_rules", lambda w: dict(h.rules)), \
                patch.object(prune, "_rules_call", lambda w, b, safety=False: {"noindex": {}}), \
                patch("engine.links.purge", lambda *a: "ok"), patch("engine.links._log_change", lambda *a: None):
            out = nr.restore(db, rows, {S: h}, out_dir=tmp, pause=0,
                             fetch_state=lambda url: [Resp(200, '<meta name="robots" content="noindex">')] * 2)
        self.assertEqual(out[0][1], "still_noindex")

    def test_no_live_engine_rule_means_no_write(self):
        db, trust, _ = incident_db()
        rows = [r for r in nr.build(db) if r["url"] == trust]
        with tempfile.TemporaryDirectory() as tmp, patch.object(prune, "helper_rules", lambda w: {"noindex": {}}), \
                patch.object(prune, "_rules_call") as call:
            out = nr.restore(db, rows, {S: FakeHelper([])}, out_dir=tmp, pause=0)
        call.assert_not_called()
        self.assertEqual(out[0][1], "skipped")


class CoordinationPublishesNoindex(unittest.TestCase):
    def test_live_engine_noindex_rules_are_published_whatever_their_age(self):
        db, trust, plain = incident_db()
        db.execute("UPDATE prune_ops SET applied_at='2026-09-01T10:00:00+00:00' WHERE url=?", (plain,))  # > 30 days old
        doc = pc.build(db, S)
        got = {n["url"]: n for n in doc["noindex"]}
        self.assertEqual(set(got), {trust, plain})
        self.assertEqual(got[trust]["guard"], "restore")
        self.assertEqual(got[plain]["status"], "live")
        self.assertEqual(json.loads(pc.dump(doc))["noindex"], doc["noindex"])

    def test_the_publisher_rejects_a_bad_noindex_entry(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("coord_publish", Path(__file__).parent.parent / "tools" / "coord_publish.py")
        cp = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cp)
        db, _, _ = incident_db()
        doc = pc.build(db, S)
        self.assertIsNone(cp.valid(doc, S))
        doc["noindex"].append({"url": "https://other.example/x/", "day": "2026-12-01", "status": "live"})
        self.assertIn("another host", cp.valid(doc, S))


class ReviewGates(unittest.TestCase):
    """Review of PR #43: trust pages named by their ending or in another language, a menu link that is also in the text,
    GA4 visits, and the AEO engine's age gates (published 180+ days, unedited 90+), the restore list judging age as of
    the rule."""

    def setUp(self):
        self.db = new_db()
        self.url = add_page(self.db, "forgotten-post")
        evidence(self.db)
        site_gates_pass(self.db)

    def test_trust_posts_by_ending_or_our_prefix_and_pages_in_other_languages(self):
        for slug in ("earnings-disclaimer", "amazon-affiliate-disclosure", "our-team", "our-editorial-policy",
                     "website-privacy-policy"):
            self.assertIsNotNone(ng.trust_reason(f"https://x.example/{slug}/", "post"), slug)
        for slug in ("mentions-legales", "datenschutz", "a-propos", "chi-siamo", "aviso-legal"):
            self.assertIsNotNone(ng.trust_reason(f"https://x.example/{slug}/", "page"), slug)
        self.assertIsNotNone(ng.trust_reason("https://x.example/privacidad/", None))     # unknown kind: fail closed
        self.assertIsNone(ng.trust_reason("https://x.example/what-your-numbers-reveal-about-you/", "post"))

    def test_a_menu_link_that_is_also_in_the_text_is_navigation(self):
        from engine import audit
        from test_aeo_extract import FakeResp, Rp
        home = f"https://{S}/"
        html = (f'<html><head><title>Home</title></head><body><header><nav><a href="{self.url}">Menu</a></nav></header>'
                f'<main><article><p>{"word " * 80}<a href="{self.url}">in the text</a></p></article></main></body></html>')
        resp = FakeResp(200, html.encode("utf-8"))
        resp.url = home
        with patch.object(audit, "get", return_value=resp):
            rec = audit.fetch_page(home, Rp())
        self.assertIn((self.url, True, True), rec["links"])                 # both flags kept, not merged into one
        self.db.execute("DELETE FROM links WHERE src=?", (home,))
        audit.save(self.db, rec, None)
        self.db.execute("UPDATE audits SET checked_at=?, status=200, hops=0 WHERE url=?", (iso(1), home))
        self.assertIn(ng._bare(self.url), ng.nav_urls(self.db, S))
        self.assertIn("navigation", " ".join(ng.check(self.db, S, self.url)))

    def test_a_navigation_link_written_with_www_or_http_is_the_same_page(self):
        self.db.execute("INSERT INTO links(src, dst, in_content) VALUES(?,?,0)",
                        (f"https://{S}/", self.url.replace("https://", "http://www.")))
        self.assertIn("navigation", " ".join(ng.check(self.db, S, self.url)))

    def test_ga4_is_a_source_and_a_visit_blocks_the_page(self):
        self.assertEqual(ng.check(self.db, S, self.url), [])
        self.db.execute("INSERT INTO ga4_pages(site, url, channel, sessions, fetched_at) VALUES(?,?,?,?,?)",
                        (S, self.url, "all", 3, iso(1)))
        self.assertIn("3 GA4 sessions in 90 days", ng.check(self.db, S, self.url))
        for state, days, window, want in (("no_property", 1, 90, "GA4 is unknown"), ("ok", 20, 90, "GA4 is stale"),
                                          ("ok", 1, 30, "less than 90 days")):
            from test_prune_evidence import ga4_read
            ga4_read(self.db, days=days, state=state, window=window)
            self.assertTrue(any(want in r for r in ng.site_reasons(self.db, S)), want)

    def test_young_recently_edited_or_undated_pages_are_held(self):
        cases = [("UPDATE urls SET first_seen=? WHERE url=?", iso(100), "published 100 days ago"),
                 ("UPDATE urls SET lastmod=? WHERE url=?", iso(30), "edited 30 days ago"),
                 ("UPDATE urls SET lastmod=? WHERE url=?", None, "last edit date is unknown")]
        for sql, value, want in cases:
            self.db.execute("SAVEPOINT s")
            self.db.execute(sql, (value, self.url))
            self.assertTrue(any(want in r for r in ng.check(self.db, S, self.url)), want)
            self.db.execute("ROLLBACK TO s")
            self.db.execute("RELEASE s")
        self.assertEqual(ng.check(self.db, S, self.url), [])

    def test_the_restore_list_judges_age_and_edits_as_of_the_rule(self):
        db, trust, plain = incident_db()                                    # rules set 10 days ago
        db.execute("UPDATE urls SET lastmod=? WHERE url=?", (iso(2), plain))   # an edit after the rule ...
        db.execute("INSERT INTO post_saves(url, site, modified) VALUES(?,?,?)", (plain, S, iso(200)[:19]))
        self.assertEqual({r["url"]: r["verdict"] for r in nr.build(db)}[plain], "keep")   # ... is not held against it
        db.execute("DELETE FROM post_saves")
        db.execute("INSERT INTO post_saves(url, site, modified) VALUES(?,?,?)", (plain, S, iso(40)[:19]))
        row = {r["url"]: r for r in nr.build(db)}[plain]
        self.assertEqual(row["verdict"], "restore")                         # edited 30 days before the rule
        self.assertTrue(any("before the rule" in r for r in row["reasons"]))


if __name__ == "__main__":
    unittest.main()
