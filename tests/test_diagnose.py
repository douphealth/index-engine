"""engine/diagnose.py: one primary cause per URL, with class, confidence, a timestamped evidence chain and data
freshness (v3 package X).

Each fixture goes through store.connect on a temporary file, the tables the diagnosis reads (urls, audits, gsc,
gsc_history, perf, crawl_days, crawl_hits, alerts, prune_ops), then triage.run and diagnose.run, as brain.analyze does."""
import datetime as dt
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

from engine import actioncards, brain, crawl, diagnose, store, triage

NOW = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


def attest(*sites):
    """The owner's attestation (engine/incident.py) that every noindex on these sites is deliberate, dated today."""
    att = {s: [{"all": True, "urls": set(), "reason": "test", "attested_at": NOW.date().isoformat()}] for s in sites}
    return patch("engine.incident.attestations", return_value=att)


def ago(days):
    return (NOW - dt.timedelta(days=days)).isoformat()


def day(days):
    return (NOW - dt.timedelta(days=days)).date().isoformat()


class Fixture:
    """A temporary engine database with helpers to add pages and the evidence about them."""

    def __init__(self, test):
        tmp = Path(tempfile.mkdtemp(prefix="diag-"))
        test.addCleanup(shutil.rmtree, tmp, True)
        self.db = store.connect(tmp / "ie.db")
        test.addCleanup(self.db.close)
        crawl._migrate(self.db)
        self.n = 0

    def page(self, site, path=None, *, in_sitemap=1, status=200, hops=0, final_url=None, noindex=0, checked=1, words=900,
             first_seen=60, published=None, coverage=None, verdict=None, inspected=2, last_crawl=None, sketch=None,
             gsc_clicks=0, gsc_impr=0, recent=0, bing_clicks=0, bing_impr=0, canonical_state="self", kind="post"):
        self.n += 1
        path = path or f"/page-{self.n}/"
        url = f"https://{site}{path}"
        self.db.execute("INSERT INTO urls(url, site, kind, in_sitemap, in_wp, first_seen, published) VALUES(?,?,?,?,1,?,?)",
                        (url, site, kind, in_sitemap, ago(first_seen) if isinstance(first_seen, (int, float)) else first_seen,
                         ago(published) if published is not None else None))
        if checked is not None:
            self.db.execute("""INSERT INTO audits(url, checked_at, status, final_url, hops, ctype, noindex, noindex_src,
                                   robots_google, robots_bing, canonical_state, title, h1, words, sketch, out_links)
                               VALUES(?,?,?,?,?,'text/html',?,?,1,1,?,?,?,?,?,0)""",
                            (url, ago(checked), status, final_url or url, hops, noindex, "meta" if noindex else None,
                             canonical_state, f"Unique title number {self.n} about {site}", f"Heading {self.n}", words,
                             json.dumps(sketch or list(range(100000 * self.n, 100000 * self.n + 40)))))
        if coverage or verdict:
            self.db.execute("INSERT INTO gsc(url, inspected_at, verdict, coverage, last_crawl) VALUES(?,?,?,?,?)",
                            (url, ago(inspected), verdict, coverage, ago(last_crawl) if last_crawl is not None else None))
        if gsc_clicks or gsc_impr or recent or bing_clicks or bing_impr:
            self.db.execute("""INSERT INTO perf(url, site, gsc_clicks, gsc_impr, gsc_recent_impr, gsc_at, bing_clicks, bing_impr,
                                   bing_at) VALUES(?,?,?,?,?,?,?,?,?)""",
                            (url, site, gsc_clicks, gsc_impr, recent, ago(0.5), bing_clicks, bing_impr, ago(0.5)))
        return url

    def links_to(self, site, urls, first_seen=60):
        """A hub page that links to every given page from its article text (no ORPHAN / NO_BODY_LINKS flags)."""
        hub = self.page(site, "/hub/", coverage="Submitted and indexed", verdict="PASS", last_crawl=3, first_seen=first_seen)
        self.db.executemany("INSERT INTO links(src, dst, in_content) VALUES(?,?,1)", [(hub, u) for u in urls])
        return hub

    def telemetry(self, site, days=10, hits=()):
        """Crawler telemetry read for the last `days` complete days; hits: (url, days ago, status)."""
        for k in range(1, days + 1):
            self.db.execute("INSERT INTO crawl_days(site, day, read_at, rows, truncated, verified) VALUES(?,?,?,1,0,1)",
                            (site, day(k), ago(0.5)))
        for url, d, status in hits:
            path = url.split(site, 1)[1]
            self.db.execute("INSERT INTO crawl_hits(site, day, bot, path, status, hits) VALUES(?,?,'google',?,?,1)",
                            (site, day(d), path, status))

    def history(self, url, *verdicts):
        for days_ago, cov in verdicts:
            self.db.execute("INSERT INTO gsc_history(url, inspected_at, coverage) VALUES(?,?,?)", (url, ago(days_ago), cov))

    def run(self, *sites, now=None):
        self.db.commit()
        self.results = triage.run(self.db, list(sites), with_manual=False)
        self.tallies = diagnose.run(self.db, self.results, now=now)
        return self.tallies

    def row(self, url):
        r = self.db.execute("SELECT cls, cause, confidence, cause_action, evidence, fresh, bucket FROM triage WHERE url=?",
                            (url,)).fetchone()
        out = dict(r)
        out["evidence"], out["fresh"] = json.loads(r["evidence"]), json.loads(r["fresh"])
        return out


CRAWLED = "Crawled - currently not indexed"
UNKNOWN = "URL is unknown to Google"
INDEXED = "Submitted and indexed"


class Diagnose(unittest.TestCase):
    def setUp(self):
        self.f = Fixture(self)

    def test_indexed_is_google_s_word_never_a_submission(self):
        f, s = self.f, "one.test"
        passed = f.page(s, coverage=INDEXED, verdict="PASS", inspected=1, last_crawl=3)
        shown = f.page(s, recent=12, gsc_impr=30)                       # no inspection: impressions only
        sent = f.page(s)                                                 # only submitted
        f.db.execute("INSERT INTO submissions(url, channel, submitted_at, http_status) VALUES(?,?,?,200)", (sent, "indexnow", ago(1)))
        f.run(s)
        self.assertEqual(tuple(f.row(passed)[k] for k in ("cls", "cause", "confidence")), ("indexed_ok", "INDEXED_CONFIRMED", "high"))
        self.assertEqual(tuple(f.row(shown)[k] for k in ("cls", "cause")), ("indexed_ok", "INDEXED_BY_IMPRESSIONS"))
        got = f.row(sent)
        self.assertNotEqual(got["cls"], "indexed_ok")
        self.assertEqual(got["cause"], "NO_GOOGLE_VERDICT")

    def test_noindex_in_a_sitemap_is_technical(self):
        f, s = self.f, "one.test"
        u = f.page(s, noindex=1)
        f.run(s)
        self.assertEqual(tuple(f.row(u)[k] for k in ("cls", "cause", "confidence")), ("technical", "NOINDEX_IN_SITEMAP", "high"))

    def test_an_old_unexplained_noindex_is_never_intentional(self):
        """P0 (16 Dec 2026): age alone used to turn an unexplained noindex into 'intentional, needs no action'."""
        f, s = self.f, "one.test"
        old = f.page(s, noindex=1, in_sitemap=0)
        f.db.execute("INSERT INTO alerts(at, site, url, kind, severity, message) VALUES(?,?,?,?,?,?)",
                     (ago(45), s, old, "became_blocked", "high", "Was indexable, now noindex"))
        f.run(s)
        got = f.row(old)
        self.assertEqual((got["cls"], got["cause"]), ("technical", "NOINDEX_UNATTESTED"))
        self.assertIn("attest", got["cause_action"])
        self.assertIn(f"diagnose:{s}:NOINDEX_UNATTESTED", [d["id"] for d in diagnose.decisions(s, f.tallies[s])])

    def test_a_standing_noindex_is_intentional_only_when_attested_and_not_earning(self):
        f, s = self.f, "one.test"
        quiet = f.page(s, noindex=1, in_sitemap=0)
        earner = f.page(s, noindex=1, in_sitemap=0, bing_clicks=3, bing_impr=40)
        with attest(s):
            f.run(s)
        got = f.row(quiet)
        self.assertEqual((got["cls"], got["cause"], got["confidence"], got["cause_action"]),
                         ("intentional", "STANDING_NOINDEX", "high", "none: intentional"))
        got = f.row(earner)
        self.assertEqual((got["cls"], got["cause"], got["confidence"]), ("intentional", "STANDING_NOINDEX", "low"))
        self.assertTrue(got["cause_action"].startswith("Confirm it should stay out"))
        self.assertNotIn("sitemap", got["cause_action"].lower(), "a page in no sitemap is not told to edit one")
        self.assertTrue(any(e["dir"] == "-" and "clicks" in e["fact"] for e in got["evidence"]))

    def test_a_recent_noindex_goes_to_the_owner_unless_a_prune_was_approved(self):
        f, s = self.f, "one.test"
        single = f.page(s, noindex=1, in_sitemap=0)
        grouped = f.page(s, noindex=1, in_sitemap=0)
        pruned = f.page(s, noindex=1, in_sitemap=0)
        f.db.execute("INSERT INTO alerts(at, site, url, kind, severity, message) VALUES(?,?,?,?,?,?)",
                     (ago(5), s, single, "became_blocked", "high", "Was indexable, now noindex"))
        f.db.execute("INSERT INTO alerts(at, site, url, kind, severity, message, data) VALUES(?,?,NULL,?,?,?,?)",
                     (ago(5), s, "pages_blocked", "warn", "2 pages", json.dumps({"items": [{"url": grouped}, {"url": pruned}], "n": 2})))
        f.db.execute("INSERT INTO prune_ops(id, site, url, action, status, applied_at) VALUES(?,?,?,?,?,?)",
                     ("p1", s, pruned, "noindex", "applied", ago(6)))
        f.run(s)
        for u in (single, grouped):
            got = f.row(u)
            self.assertEqual((got["cls"], got["cause"], got["confidence"]), ("technical", "NOINDEX_RECENT_CHANGE", "medium"))
            self.assertTrue(got["cause_action"].startswith("Confirm the noindex was set on purpose"))
            self.assertNotIn("sitemap", got["cause_action"].lower())
        got = f.row(pruned)
        self.assertEqual((got["cls"], got["cause"], got["cause_action"]), ("intentional", "PRUNED_WITH_APPROVAL", "none: intentional"))
        self.assertTrue(any(e["src"] == "owner" for e in got["evidence"]))

    def test_the_owner_s_own_prune_on_gearuptofit_needs_an_attestation(self):
        f, s = self.f, "gearuptofit.com"
        u = f.page(s, noindex=1, in_sitemap=0)
        f.run(s)
        got = f.row(u)
        self.assertEqual((got["cls"], got["cause"]), ("technical", "NOINDEX_UNATTESTED"))
        with attest(s):
            f.run(s)
        got = f.row(u)
        self.assertEqual((got["cls"], got["cause"], got["confidence"], got["cause_action"]),
                         ("intentional", "OWNER_NOINDEX", "high", "none: intentional"))
        owner = [e for e in got["evidence"] if e["src"] == "owner"]
        self.assertEqual(len(owner), 1)
        self.assertIn("attestation", owner[0]["fact"])

    def test_a_recent_noindex_with_clicks_on_gearuptofit_is_put_to_the_owner(self):
        """GR8: on gearuptofit every noindex outside the sitemap read as the owner's own prune, before the recent-change
        rule, so a page noindexed days ago that still earned clicks never got the 'confirm it was on purpose' prompt."""
        f, s = self.f, "gearuptofit.com"
        recent_clicks = f.page(s, noindex=1, in_sitemap=0, gsc_clicks=3, gsc_impr=50)
        recent_none = f.page(s, noindex=1, in_sitemap=0)
        old_clicks = f.page(s, noindex=1, in_sitemap=0, gsc_clicks=3, gsc_impr=50)
        for u, days in ((recent_clicks, 5), (recent_none, 5), (old_clicks, 45)):
            f.db.execute("INSERT INTO alerts(at, site, url, kind, severity, message) VALUES(?,?,?,?,?,?)",
                         (ago(days), s, u, "became_blocked", "high", "Was indexable, now noindex"))
        with attest(s):
            f.run(s)
        got = f.row(recent_clicks)
        self.assertEqual((got["cls"], got["cause"]), ("technical", "NOINDEX_RECENT_CHANGE"))
        self.assertTrue(got["cause_action"].startswith("Confirm the noindex was set on purpose"))
        self.assertEqual(tuple(f.row(recent_none)[k] for k in ("cls", "cause", "confidence")), ("intentional", "OWNER_NOINDEX", "high"))
        got = f.row(old_clicks)
        self.assertEqual((got["cls"], got["cause"], got["confidence"]), ("intentional", "OWNER_NOINDEX", "low"))
        self.assertEqual(got["cause_action"], "Confirm it should stay out: it still earns 3 clicks.")
        self.assertEqual(diagnose.decisions(s, f.tallies[s]), [], "one page: a prompt on the page, no decision card")

    def test_redirects(self):
        f = self.f
        documented = f.page("gearuptofit.com", hops=1, final_url="https://gearuptofit.com/new/", in_sitemap=0)
        listed = f.page("one.test", hops=1, final_url="https://one.test/new/")
        home = f.page("one.test", hops=1, final_url="https://one.test/", in_sitemap=0)
        merged = f.page("one.test", hops=1, final_url="https://one.test/bigger/", in_sitemap=0)
        f.run("gearuptofit.com", "one.test")
        self.assertEqual(tuple(f.row(documented)[k] for k in ("cls", "cause", "cause_action")),
                         ("intentional", "DOCUMENTED_REDIRECT", "none: intentional"))
        self.assertEqual(tuple(f.row(listed)[k] for k in ("cls", "cause", "confidence")), ("technical", "SITEMAP_LISTS_REDIRECT", "high"))
        self.assertEqual(tuple(f.row(home)[k] for k in ("cls", "cause")), ("technical", "REDIRECT_TO_HOME"))
        got = f.row(merged)
        self.assertEqual((got["cls"], got["cause"], got["confidence"]), ("intentional", "MERGED_BY_REDIRECT", "low"))
        self.assertIn("WordPress", got["cause_action"], "still published: the owner decides")

    def test_a_failure_on_a_passing_outage_day_is_transient_and_a_persistent_one_is_not(self):
        f = self.f
        # Site one: two listed pages answered 404 three days ago, the 20 read since answered normally.
        failed = [f.page("one.test", status=404, checked=3) for _ in range(2)]
        for _ in range(20):
            f.page("one.test", checked=1, coverage=INDEXED, verdict="PASS")
        broken = f.page("two.test", status=404, checked=1, gsc_clicks=4, gsc_impr=90)
        f.run("one.test", "two.test")
        for u in failed:
            self.assertEqual(tuple(f.row(u)[k] for k in ("cls", "cause")), ("technical", "TRANSIENT_FAILURE"))
        got = f.row(broken)
        self.assertEqual((got["cls"], got["cause"]), ("technical", "PAGE_FAILS"))
        self.assertTrue(any(e["dir"] == "-" and "Earned 4 clicks" in e["fact"] for e in got["evidence"]))
        self.assertEqual(got["confidence"], "medium", "high, less one for the clicks at stake")

    def test_a_stale_google_verdict_and_what_verified_googlebot_saw_since(self):
        f, s = self.f, "one.test"
        fixed = f.page(s, coverage="Not found (404)", verdict="FAIL", inspected=4, last_crawl=6)
        still = f.page(s, coverage="Not found (404)", verdict="FAIL", inspected=4, last_crawl=6)
        f.telemetry(s, days=10, hits=[(fixed, 6, 404), (fixed, 3, 200), (still, 6, 404)])
        f.run(s)
        got = f.row(fixed)
        self.assertEqual((got["cls"], got["cause"], got["confidence"]), ("technical", "FAILURE_FIXED_RECRAWLED", "high"))
        self.assertNotIn("request indexing", got["cause_action"].lower())
        got = f.row(still)
        self.assertEqual((got["cause"], got["confidence"]), ("FAILURE_FIXED_NOT_RECRAWLED", "high"))
        self.assertIn("Request indexing", got["cause_action"])
        crawler = [e for e in got["evidence"] if e["src"] == "crawler"]
        self.assertIn(f"{day(6)} (404)", crawler[0]["fact"])

    def test_an_unknown_verdict_older_than_other_google_evidence_is_outdated(self):
        f, s = self.f, "one.test"
        fetched = f.page(s, coverage=UNKNOWN, inspected=5)
        shown = f.page(s, coverage=UNKNOWN, inspected=5, gsc_impr=40, recent=10)
        self.trend(shown, 1)                                                     # impressions up to yesterday's data
        plain = f.page(s, coverage=UNKNOWN, inspected=5, published=5)
        f.telemetry(s, days=10, hits=[(fetched, 2, 200), (plain, 7, 200)])
        f.run(s)
        for u in (fetched, shown):
            got = f.row(u)
            self.assertEqual((got["cls"], got["cause"], got["confidence"]), ("insufficient", "VERDICT_OUTDATED", "medium"))
            self.assertIn("no submission", got["cause_action"])
        self.assertNotEqual(f.row(plain)["cause"], "VERDICT_OUTDATED", "fetched before the inspection: no contradiction")

    def trend(self, url, end_days_ago, impr=10):
        self.f.db.execute("INSERT INTO page_trend(url, site, gi_now, g_end) VALUES(?,?,?,?)",
                          (url, url.split("/")[2], impr, day(end_days_ago)))

    def test_only_impressions_after_the_inspection_contradict_it(self):
        """GR5: any impression in 90 days made an 'unknown'/'discovered' verdict outdated, even when every impression
        predated the inspection, which kept the page off the request list and re-inspected it every day."""
        f, s = self.f, "one.test"
        DISCOVERED = "Discovered - currently not indexed"
        before = f.page(s, coverage=DISCOVERED, inspected=1, gsc_impr=60, gsc_clicks=4)     # none in the last 14 days
        self.trend(before, 59)                                                             # the last ones by 5 Oct
        inside = f.page(s, coverage=UNKNOWN, inspected=5, gsc_impr=40, recent=10)          # 10 in the 14 days before
        self.trend(inside, 1)
        newer = f.page(s, coverage=UNKNOWN, inspected=1, gsc_impr=40, recent=10)           # inspected after the data end
        self.trend(newer, 2)
        f.run(s)
        self.assertNotEqual(f.row(before)["cause"], "VERDICT_OUTDATED", "all its impressions predate the inspection")
        self.assertNotIn("no submission", f.row(before)["cause_action"])
        self.assertNotEqual(f.row(newer)["cause"], "VERDICT_OUTDATED", "the Search data ends before the inspection")
        got = f.row(inside)
        self.assertEqual(got["cause"], "VERDICT_OUTDATED", "impressions up to yesterday's data can be after it")
        # The fixture's Search data was pulled half a day ago (ago(0.5)), and a pull covers up to the day before it,
        # so before 12:00 UTC the data ends two days back: expect whichever of the two ends comes first.
        end = min(day(1), ((NOW - dt.timedelta(days=0.5)).date() - dt.timedelta(days=1)).isoformat())
        self.assertTrue(any(e["src"] == "google_search" and e["dir"] == "+" and f"up to {end}" in e["fact"]
                            for e in got["evidence"]), got["evidence"])

    def test_a_reinspection_that_repeats_the_verdict_ends_the_contradiction(self):
        """GR5: re-inspected because of its impressions, a page Google still calls unknown is judged on that verdict, no
        longer held off the request list and re-read every day (gearuptofit /watch-match/ read 'unknown' 4 times)."""
        f, s = self.f, "one.test"
        DISCOVERED = "Discovered - currently not indexed"
        again, changed = (f.page(s, coverage=UNKNOWN, inspected=5, gsc_impr=40, recent=10) for _ in range(2))
        for u in (again, changed):
            self.trend(u, 1)
        f.history(again, (12, UNKNOWN), (5, UNKNOWN))
        f.history(changed, (12, DISCOVERED), (5, UNKNOWN))
        f.run(s)
        self.assertNotEqual(f.row(again)["cause"], "VERDICT_OUTDATED")
        self.assertEqual(f.row(changed)["cause"], "VERDICT_OUTDATED", "a different earlier verdict is no repeat")

    def test_age_newness_needs_positive_evidence(self):
        f = self.f
        new = f.page("young.test", coverage=UNKNOWN, published=5, first_seen=8)
        old_listing = f.page("young.test", coverage=UNKNOWN, first_seen=8)        # first seen on the onboarding day
        judged = f.page("old.test", coverage=UNKNOWN, first_seen=41)
        f.links_to("young.test", [new, old_listing], first_seen=8)             # the engine began watching 8 days ago
        f.links_to("old.test", [judged], first_seen=41)
        f.run("young.test", "old.test")
        self.assertEqual(tuple(f.row(new)[k] for k in ("cls", "cause")), ("insufficient", "TOO_NEW"))
        self.assertEqual(tuple(f.row(old_listing)[k] for k in ("cls", "cause", "confidence")), ("insufficient", "AGE_UNKNOWN", "low"))
        got = f.row(judged)
        self.assertNotEqual(got["cls"], "insufficient")
        self.assertEqual(got["cause"], "SITEMAP_NOT_READ", "no sitemap read on record")

    def test_a_flag_as_common_among_indexed_pages_is_context_not_the_cause(self):
        f, s = self.f, "one.test"
        sketch = lambda k: list(range(7000 + 100 * k, 7040 + 100 * k))       # noqa: E731
        indexed = []
        for k in range(7):                                  # 14 indexed near-copies in pairs ...
            indexed += [f.page(s, coverage=INDEXED, verdict="PASS", sketch=sketch(k)) for _ in range(2)]
        partner = f.page(s, coverage=INDEXED, verdict="PASS", sketch=sketch(9))
        indexed += [partner] + [f.page(s, coverage=INDEXED, verdict="PASS") for _ in range(5)]
        declined = f.page(s, coverage=CRAWLED, last_crawl=10, sketch=sketch(9))   # ... and this one, a copy of `partner`
        f.links_to(s, [declined])
        f.run(s)
        flags = dict(f.db.execute("SELECT url, flags FROM triage WHERE site=?", (s,)).fetchall())
        self.assertIn("NEAR_DUPLICATE", flags[declined])
        share = sum("NEAR_DUPLICATE" in flags[u] for u in indexed) / len(indexed)
        self.assertGreaterEqual(share, 0.7)
        got = f.row(declined)
        self.assertFalse(got["cause"].startswith("QUALITY_"), got["cause"])
        self.assertEqual(got["cause"], "GOOGLE_DECLINED")
        context = [e for e in got["evidence"] if e["dir"] == "0" and e["src"] == "content"]
        self.assertTrue(context and "near-copy" in context[0]["fact"])

    def _judged_site(self, s, bing_clicks):
        f = self.f
        for _ in range(20):
            f.page(s, coverage=CRAWLED, last_crawl=30)
        for _ in range(3):
            f.page(s, coverage=INDEXED, verdict="PASS")
        u = f.page(s, coverage=CRAWLED, last_crawl=4, inspected=2, bing_clicks=bing_clicks, bing_impr=50 if bing_clicks else 0)
        f.history(u, (22, CRAWLED), (2, CRAWLED))
        return u

    def test_a_settled_crawled_verdict_on_a_judged_site(self):
        quiet, earner = self._judged_site("one.test", 0), self._judged_site("two.test", 6)
        self.f.run("one.test", "two.test")
        got = self.f.row(quiet)
        self.assertEqual((got["cls"], got["cause"], got["confidence"]), ("content", "SITE_WIDE_JUDGMENT", "medium"))
        got = self.f.row(earner)
        self.assertEqual((got["cause"], got["confidence"]), ("SITE_WIDE_JUDGMENT", "low"))
        self.assertTrue(any(e["dir"] == "-" and e["src"] == "bing_search" for e in got["evidence"]))

    def test_indexed_then_crawled_is_dropped(self):
        f, s = self.f, "one.test"
        u = f.page(s, coverage=CRAWLED, last_crawl=5, inspected=3)
        f.history(u, (40, INDEXED), (3, CRAWLED))
        f.run(s)
        got = f.row(u)
        self.assertEqual((got["cls"], got["cause"], got["confidence"]), ("content", "DROPPED_FROM_INDEX", "high"))
        self.assertTrue(any(e["src"] == "google_history" for e in got["evidence"]))

    def test_an_old_audit_lowers_the_confidence_and_says_so(self):
        f, s = self.f, "one.test"
        fresh, old = f.page(s, noindex=1, checked=1), f.page(s, noindex=1, checked=10)
        f.run(s)
        self.assertEqual(f.row(fresh)["confidence"], "high")
        got = f.row(old)
        self.assertEqual((got["cause"], got["confidence"]), ("NOINDEX_IN_SITEMAP", "medium"))
        stale = [e for e in got["evidence"] if e["fact"].startswith("Stale")]
        self.assertEqual(len(stale), 1)
        self.assertEqual((stale[0]["src"], stale[0]["dir"]), ("audit", "-"))
        self.assertEqual(stale[0]["fact"], f"Stale: over {diagnose.STALE['audit']} days old", "its limit, not its age")
        self.assertEqual(got["fresh"]["audit"], (NOW - dt.timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                         "when the audit read it, not how old that is")

    def test_freshness_is_when_each_source_was_read(self):
        """GR2/PF2: triage.fresh holds the sources' own times (the dashboard computes the ages), never an age."""
        f, s = self.f, "one.test"
        u = f.page(s, coverage=CRAWLED, inspected=3, last_crawl=5, gsc_impr=4, bing_impr=2)
        f.telemetry(s, days=4)
        f.run(s)
        stamp = lambda days: (NOW - dt.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")     # noqa: E731
        self.assertEqual(f.row(u)["fresh"], {"audit": stamp(1), "inspection": stamp(3), "google_search": stamp(0.5),
                                             "bing_search": stamp(0.5), "crawler": day(1), "bing_crawl": None})

    def test_unchanged_data_gives_the_same_row_all_day(self):
        """GR2/PF2: a diagnosis stored ages to 0.1 day, so the same data diagnosed 10 minutes or an hour later changed
        16 to 22 of 22 diagnosis parts. Now only the UTC date can change it."""
        f, s = self.f, "one.test"
        noon = dt.datetime.combine(NOW.date(), dt.time(12, tzinfo=dt.timezone.utc))
        stamp = lambda days: (noon - dt.timedelta(days=days)).isoformat()                       # noqa: E731
        urls = [f.page(s, coverage=CRAWLED, inspected=3, last_crawl=5), f.page(s, noindex=1, checked=10),
                f.page(s, coverage=UNKNOWN, published=5), f.page(s, coverage=INDEXED, verdict="PASS")]
        limit = diagnose.STALE["audit"]
        f.db.execute("UPDATE audits SET checked_at=? WHERE url=?", (stamp(1.25), urls[0]))
        f.db.execute("UPDATE audits SET checked_at=? WHERE url=?", (stamp(limit - 0.02), urls[1]))   # over the limit at 12:29
        rows = []
        for later in (dt.timedelta(0), dt.timedelta(minutes=10), dt.timedelta(hours=1), dt.timedelta(hours=11, minutes=59)):
            f.run(s, now=noon + later)
            rows.append([tuple(f.db.execute("SELECT cls, cause, confidence, cause_action, evidence, fresh FROM triage "
                                            "WHERE url=?", (u,)).fetchone()) for u in urls])
        for later in rows[1:]:
            self.assertEqual(later, rows[0])
        self.assertEqual(rows[0][1][1:3], ("NOINDEX_IN_SITEMAP", "high"))
        f.run(s, now=noon + dt.timedelta(hours=12))                          # the next UTC day
        self.assertEqual(f.row(urls[1])["confidence"], "medium", f"the audit is now over {limit} days old")

    def test_without_telemetry_the_crawler_rules_are_skipped(self):
        f, s = self.f, "one.test"
        u = f.page(s, coverage="Not found (404)", verdict="FAIL", inspected=4, last_crawl=6)
        f.db.execute("INSERT INTO crawl_hits(site, day, bot, path, status, hits) VALUES(?,?,'google',?,200,1)",
                     (s, day(2), u.split(s, 1)[1]))                 # a hit, but no day recorded as read
        f.run(s)
        got = f.row(u)
        self.assertEqual(got["cause"], "FAILURE_FIXED_NOT_RECRAWLED")
        self.assertIsNone(got["fresh"]["crawler"])
        none = [e for e in got["evidence"] if e["src"] == "crawler"]
        self.assertEqual([(e["dir"], e["at"]) for e in none], [("0", None)], "no data, so no date: never the run's time")
        self.assertIn("No crawler telemetry", none[0]["fact"])

    def test_every_row_is_complete_and_the_run_needs_no_network(self):
        f, s = self.f, "one.test"
        for kw in ({"coverage": INDEXED, "verdict": "PASS"}, {"noindex": 1}, {"coverage": UNKNOWN}, {"checked": None},
                   {"coverage": CRAWLED, "last_crawl": 9}, {"status": 500}):
            f.page(s, **kw)

        def no_network(*a, **k):
            raise AssertionError("diagnose went to the network")
        with patch.object(requests, "get", no_network), patch.object(requests, "post", no_network), \
                patch.object(requests.Session, "request", no_network), patch.object(diagnose, "log") as log:
            tallies = f.run(s)
        self.assertEqual(sum(tallies[s].values()), 6)
        self.assertRegex(log.call_args_list[-1][0][0],
                         r"^\[diagnose\] one\.test: technical \d+, intentional \d+, insufficient \d+, content \d+, indexed_ok \d+$")
        for r in f.db.execute("SELECT * FROM triage WHERE site=?", (s,)):
            self.assertIn(r["cls"], diagnose.CLASSES)
            self.assertIn(r["confidence"], diagnose.LEVELS)
            self.assertTrue(r["cause"] and r["cause_action"])
            items = json.loads(r["evidence"])
            self.assertTrue(items)
            for e in items:
                self.assertIn(e["src"], ("audit", "google_inspection", "google_history", "crawler", "google_search",
                                         "bing_search", "bing_crawl", "content", "owner"))
                self.assertTrue(e["at"] or e["fact"].startswith("No crawler telemetry"), e)    # dated unless no data
                self.assertIn(e["dir"], ("+", "-", "0"))
            self.assertEqual(set(json.loads(r["fresh"])), {"audit", "inspection", "google_search", "bing_search", "crawler", "bing_crawl"})


class CrawlReadOnce(unittest.TestCase):
    """PF6: the sites' telemetry spans come from one query in one schema check, and publish.build uses the per-URL crawl
    read diagnose made in the same run instead of reading it again."""

    def test_one_schema_check_and_one_crawl_read_per_site_for_diagnose_and_publish(self):
        from engine import publish
        f = Fixture(self)
        for s in ("one.test", "two.test", "none.test"):
            urls = [f.page(s, coverage=INDEXED, verdict="PASS") for _ in range(3)]
            if s != "none.test":
                f.telemetry(s, days=3, hits=[(u, 2, 200) for u in urls[:2]])
        f.db.commit()
        results = triage.run(f.db, ["one.test", "two.test", "none.test"], with_manual=False)
        with patch.object(crawl, "_migrate", side_effect=crawl._migrate) as migrate, \
                patch.object(crawl, "pages", side_effect=crawl.pages) as pages:
            diagnose.run(f.db, results, now=NOW)
            self.assertEqual(migrate.call_count, 1, "one schema check (an executescript commit) per run, not per site")
            reads = pages.call_count
            _, tables, _ = publish.build(f.db, results, "2026-12-03T12:00:00+00:00")
        self.assertEqual(reads, 2, "the sites with telemetry; none.test has nothing to read")
        self.assertEqual(pages.call_count, 2, "publish reads none of them again")
        idx = [publish.COLS.index(c) for c in publish.CRAWL_COLS]
        for s in results:
            fresh = crawl.pages(f.db, s)                       # what publish read on its own before
            want = [[(fresh.get(r[0]) or {}).get(publish.CRAWL_COLS[publish.COLS[i]]) or "" for i in idx]
                    for r in tables[s]["rows"]]
            self.assertEqual([[r[i] for i in idx] for r in tables[s]["rows"]], want, s)
        self.assertEqual(sum(1 for r in tables["one.test"]["rows"] if r[idx[2]] == 1), 2, "the crawl cells are filled")


class DecidePure(unittest.TestCase):
    """decide() reads nothing but its arguments: the same inputs, the same answer, whenever it runs."""

    def test_same_inputs_same_answer(self):
        f = Fixture(self)
        u = f.page("one.test", coverage=UNKNOWN, published=5)
        f.db.commit()
        res = triage.run(f.db, ["one.test"], with_manual=False)["one.test"]
        ctx = diagnose.site_context(f.db, "one.test", res, now=NOW)
        row = dict(next(r for r in res["rows"] if r["url"] == u), bucket=res["buckets"][u][0], action="")
        f.db.close()                                        # nothing left to read
        a = diagnose.decide(row, res["buckets"][u][1], ctx["extra"][u], ctx)
        b = diagnose.decide(row, res["buckets"][u][1], ctx["extra"][u], ctx)
        self.assertEqual(a, b)
        self.assertEqual(a["cause"], "TOO_NEW")
        later = dict(ctx, now=NOW + dt.timedelta(days=40))
        self.assertNotEqual(diagnose.decide(row, res["buckets"][u][1], ctx["extra"][u], later)["cause"], "TOO_NEW",
                            "the age comes from ctx['now'], not the clock")



class SiteRollupAndDecisions(unittest.TestCase):
    """X3: the site diagnosis gains what the per-URL causes add up to, and the owner decisions they call for."""

    def setUp(self):
        self.f = Fixture(self)

    def covered(self, s, fetched, listed=100):
        f = self.f
        urls = [f.page(s, coverage=INDEXED, verdict="PASS") for _ in range(listed)]
        f.telemetry(s, days=12, hits=[(u, 2, 200) for u in urls[:fetched]])
        for k in range(3):                                       # missing plugin files answer most of the errors
            f.db.execute("INSERT INTO crawl_hits(site, day, bot, path, status, hits) VALUES(?,?,'google',?,404,5)",
                         (s, day(2 + k), f"/wp-content/plugins/old/x{k}.js"))
        f.db.execute("INSERT INTO crawl_hits(site, day, bot, path, status, hits) VALUES(?,?,'google','/gone/',410,1)", (s, day(3)))

    def test_googlebot_coverage_of_the_listed_pages(self):
        self.covered("few.test", 10)
        self.covered("most.test", 90)
        self.f.run("few.test", "most.test")
        out = diagnose.site_rollup(self.f.db, self.f.results, self.f.tallies)
        few = [m for k, m in out["few.test"] if m.startswith("Verified Googlebot")]
        self.assertEqual(len(few), 1)
        self.assertTrue(few[0].startswith("Verified Googlebot fetched 10 of 100 listed pages in 12 days; "
                                          "62% of its fetches answered errors (mostly plugin or theme files)"), few[0])
        self.assertEqual([m for k, m in out["most.test"] if m.startswith("Verified Googlebot")], [])
        self.assertEqual(set(out), {"few.test", "most.test"}, "every diagnosed site has an entry")

    def test_coverage_is_over_the_last_30_days_read(self):
        f, s = self.f, "long.test"
        urls = [f.page(s, coverage=INDEXED, verdict="PASS") for _ in range(100)]
        f.telemetry(s, days=35, hits=[(u, 33, 200) for u in urls[:50]] + [(u, 2, 200) for u in urls[50:60]] + [(urls[0], 34, 404)])
        f.run(s)
        got = [m for k, m in diagnose.site_rollup(f.db, f.results, f.tallies)[s] if m.startswith("Verified Googlebot")]
        self.assertEqual(len(got), 1)
        self.assertTrue(got[0].startswith("Verified Googlebot fetched 10 of 100 listed pages in 30 days; 0% of its fetches "
                                          "answered errors. "), got[0])

    def recent_noindex(self, s, n):
        for _ in range(n):
            u = self.f.page(s, noindex=1, in_sitemap=0, coverage=INDEXED, verdict="PASS", inspected=12)
            self.f.db.execute("INSERT INTO alerts(at, site, url, kind, severity, message) VALUES(?,?,?,?,?,?)",
                              (ago(5), s, u, "became_blocked", "high", "Was indexable, now noindex"))

    def test_a_burst_of_unexplained_noindexes_is_a_message_and_a_decision(self):
        self.recent_noindex("six.test", 6)
        self.recent_noindex("four.test", 4)
        self.f.run("six.test", "four.test")
        out = diagnose.site_rollup(self.f.db, self.f.results, self.f.tallies)
        self.assertEqual([k for k, m in out["six.test"] if "became noindex" in m], ["fix"])
        self.assertTrue(any(m.startswith("6 pages became noindex in the last 30 days with nothing on record saying it was "
                                         "deliberate") for k, m in out["six.test"]))
        self.assertFalse(any("became noindex" in m for k, m in out["four.test"]))
        six = diagnose.decisions("six.test", self.f.tallies["six.test"])
        self.assertEqual([d["id"] for d in six], ["diagnose:six.test:NOINDEX_RECENT_CHANGE"])
        self.assertEqual(diagnose.decisions("four.test", self.f.tallies["four.test"]), [])
        d = six[0]
        self.assertEqual((d["kind"], d["tier"], d["risk"], d["reversible"], d["execution"], d["queue_ids"], d["href"]),
                         ("technical", 2, "medium", True, "manual", [], "#/site/six.test"))
        self.assertEqual((d["impact"]["value"], d["impact"]["basis"]), (None, "not estimated: confirm intent first"))
        self.assertEqual([(e["source"], e["at"]) for e in d["evidence"]],
                         [("audit", ago(5)[:19]), ("gsc_inspection", ago(12)[:19])])
        clean = actioncards.clean(six, ["six.test", "four.test"])
        self.assertEqual([c["id"] for c in clean], [d["id"]])
        self.assertFalse(clean[0]["owner_only"])

    def test_listed_noindex_redirect_and_failing_pages_each_ask_the_owner_never_queue(self):
        f, s = self.f, "one.test"
        f.page(s, noindex=1)
        f.page(s, hops=1, final_url=f"https://{s}/new/")
        broken = f.page(s, status=404)
        f.run(s)
        got = {d["id"]: d for d in diagnose.decisions(s, f.tallies[s])}
        self.assertEqual(sorted(got), [f"diagnose:{s}:NOINDEX_IN_SITEMAP", f"diagnose:{s}:PAGE_FAILS",
                                       f"diagnose:{s}:SITEMAP_LISTS_REDIRECT"])
        self.assertEqual([got[f"diagnose:{s}:{c}"]["tier"] for c in ("PAGE_FAILS", "NOINDEX_IN_SITEMAP", "SITEMAP_LISTS_REDIRECT")],
                         [1, 2, 3])
        self.assertEqual(got[f"diagnose:{s}:PAGE_FAILS"]["url"], broken, "one page: the decision names it")
        self.assertEqual(got[f"diagnose:{s}:SITEMAP_LISTS_REDIRECT"]["impact"]["basis"], "not estimated")
        for d in got.values():
            self.assertEqual((d["execution"], d["queue_ids"]), ("manual", []))
        self.assertEqual(len(actioncards.clean(list(got.values()), [s])), 3)

    def test_a_gearuptofit_decision_is_the_owner_s_alone(self):
        f, s = self.f, "gearuptofit.com"
        f.page(s, noindex=1)
        quiet = f.page(s, noindex=1, in_sitemap=0)
        with attest(s):
            f.run(s)
        clean = actioncards.clean(diagnose.decisions(s, f.tallies[s]), [s])
        self.assertEqual([(c["id"], c["owner_only"]) for c in clean], [(f"diagnose:{s}:NOINDEX_IN_SITEMAP", True)])
        out = diagnose.site_rollup(f.db, f.results, f.tallies)[s]
        self.assertIn(("info", "1 page excluded on purpose (1 noindexed by your own prune) needs no action."), out)
        self.assertEqual(f.row(quiet)["cause"], "OWNER_NOINDEX")

    def test_brain_puts_the_messages_in_the_site_diagnosis_and_the_decisions_in_the_intel(self):
        self.recent_noindex("six.test", 6)
        self.f.db.commit()
        with patch.object(brain, "_wp_sites", lambda sites: set()):
            results, intel = brain.analyze(self.f.db, ["six.test"])
        self.assertTrue(any(k == "fix" and "6 pages became noindex" in m for k, m in results["six.test"]["diagnosis"]))
        self.assertIn("diagnose:six.test:NOINDEX_RECENT_CHANGE", [d["id"] for d in intel["decisions"]])


if __name__ == "__main__":
    unittest.main()
