"""What the diagnosis changes downstream, with reads only (v3 package X, task X2).

A page whose Google verdict is older than Google's other evidence (VERDICT_OUTDATED) is inspected again without the
freshness wait: an inspection is a read. A stale verdict verified Googlebot has already re-fetched with a normal answer
(FAILURE_FIXED_RECRAWLED), or an outdated one, stays off the request-indexing list. Nothing is submitted."""
import datetime as dt
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from engine import brain, config, crawl, diagnose, google, store, triage

NOW = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
S = "one.test"
UNKNOWN = "URL is unknown to Google"
GONE = "Not found (404)"


def ago(days):
    return (NOW - dt.timedelta(days=days)).isoformat()


def day(days):
    return (NOW - dt.timedelta(days=days)).date().isoformat()


class Followups(unittest.TestCase):
    def setUp(self):
        tmp = Path(tempfile.mkdtemp(prefix="diag-follow-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        self.db = store.connect(tmp / "ie.db")
        self.addCleanup(self.db.close)
        crawl._migrate(self.db)
        self.n = 0
        for k in range(1, 11):
            self.db.execute("INSERT INTO crawl_days(site, day, read_at, rows, truncated, verified) VALUES(?,?,?,1,0,1)",
                            (S, day(k), ago(0.5)))

    def page(self, coverage, inspected, last_crawl=None, recent=0, verdict=None):
        self.n += 1
        url = f"https://{S}/page-{self.n}/"
        self.db.execute("INSERT INTO urls(url, site, kind, in_sitemap, in_wp, first_seen, published) VALUES(?,?,'post',1,1,?,?)",
                        (url, S, ago(90), ago(90)))
        self.db.execute("""INSERT INTO audits(url, checked_at, status, final_url, hops, ctype, noindex, robots_google, robots_bing,
                               canonical_state, title, h1, words, sketch, out_links)
                           VALUES(?,?,200,?,0,'text/html',0,1,1,'self',?,?,900,?,0)""",
                        (url, ago(1), url, f"Distinct page {self.n}", f"Heading {self.n}",
                         json.dumps(list(range(1000 * self.n, 1000 * self.n + 40)))))
        self.db.execute("INSERT INTO gsc(url, inspected_at, verdict, coverage, last_crawl) VALUES(?,?,?,?,?)",
                        (url, ago(inspected), verdict, coverage, ago(last_crawl) if last_crawl else None))
        if recent:
            self.db.execute("INSERT INTO perf(url, site, gsc_impr, gsc_recent_impr, gsc_at) VALUES(?,?,?,?,?)",
                            (url, S, recent, recent, ago(0.5)))
        return url

    def googlebot(self, url, days_ago, status=200):
        self.db.execute("INSERT INTO crawl_hits(site, day, bot, path, status, hits) VALUES(?,?,'google',?,?,1)",
                        (S, day(days_ago), url.split(S, 1)[1], status))

    def diagnose(self):
        self.db.commit()
        results = triage.run(self.db, [S], with_manual=False)
        diagnose.run(self.db, results)
        return results

    def cause(self, url):
        return self.db.execute("SELECT cause FROM triage WHERE url=?", (url,)).fetchone()[0]

    # ---- inspections

    def test_an_outdated_verdict_is_inspected_again_without_the_freshness_wait(self):
        outdated, fresh = self.page(UNKNOWN, inspected=3), self.page(UNKNOWN, inspected=3)
        self.googlebot(outdated, 1)                          # verified Googlebot came by after Google's verdict
        self.googlebot(fresh, 5)                             # ... and before it, for the other page
        self.diagnose()
        self.assertEqual(self.cause(outdated), "VERDICT_OUTDATED")
        self.assertNotEqual(self.cause(fresh), "VERDICT_OUTDATED")
        got = google.inspection_candidates(self.db, S)
        self.assertIn(outdated, got)
        self.assertNotIn(fresh, got, "a 3-day-old 'unknown' verdict waits its 7 days as before")

    def test_the_cause_alone_decides_and_at_most_once_a_day(self):
        a, b, today = self.page(UNKNOWN, inspected=1.05), self.page(UNKNOWN, inspected=1.05), self.page(UNKNOWN, inspected=0.2)
        shown = self.page(UNKNOWN, inspected=2, recent=30)   # impressions, which alone keep a page off the list
        for u, cause in ((a, "VERDICT_OUTDATED"), (b, None), (today, "VERDICT_OUTDATED"), (shown, "VERDICT_OUTDATED")):
            self.db.execute("INSERT INTO triage(url, site, bucket, cause) VALUES(?,?,?,?)", (u, S, "UNKNOWN_TO_GOOGLE", cause))
        got = google.inspection_candidates(self.db, S)
        self.assertIn(a, got, "inspected a day ago, with the cause")
        self.assertNotIn(b, got, "inspected a day ago, without it")
        self.assertNotIn(today, got, "inspected hours ago: not again today")
        self.assertIn(shown, got, "impressions contradict Google's verdict: it is read again")
        self.db.execute("UPDATE triage SET cause=NULL WHERE url=?", (shown,))
        self.assertNotIn(shown, google.inspection_candidates(self.db, S))

    # ---- the request list

    def test_a_stale_verdict_googlebot_already_re_read_leaves_the_request_list(self):
        fixed = self.page(GONE, inspected=4, last_crawl=6, verdict="FAIL")
        waiting = self.page(GONE, inspected=4, last_crawl=6, verdict="FAIL")
        self.googlebot(fixed, 6, 404)
        self.googlebot(fixed, 2, 200)
        self.googlebot(waiting, 6, 404)
        results = self.diagnose()
        self.assertEqual((self.cause(fixed), self.cause(waiting)), ("FAILURE_FIXED_RECRAWLED", "FAILURE_FIXED_NOT_RECRAWLED"))
        res = results[S]
        listed = [u for *_, u in triage.manual_candidates(self.db, S, res["rows"], res["buckets"], res.get("owner"))]
        self.assertNotIn(fixed, listed)
        self.assertIn(waiting, listed)

    def test_an_outdated_verdict_is_re_read_before_any_request(self):
        outdated = self.page(UNKNOWN, inspected=3)
        self.googlebot(outdated, 1)
        res = self.diagnose()[S]
        self.assertEqual(self.cause(outdated), "VERDICT_OUTDATED")
        listed = [u for *_, u in triage.manual_candidates(self.db, S, res["rows"], res["buckets"], res.get("owner"))]
        self.assertNotIn(outdated, listed)

    def test_brain_diagnoses_before_it_builds_the_request_list_and_submits_nothing(self):
        fixed = self.page(GONE, inspected=4, last_crawl=6, verdict="FAIL")
        waiting = self.page(GONE, inspected=4, last_crawl=6, verdict="FAIL")
        self.googlebot(fixed, 2, 200)
        self.db.commit()
        with patch.object(brain, "_wp_sites", lambda sites: set()), patch.object(config, "MANUAL_QUEUE_PER_SITE", 10), \
                patch.object(config, "MANUAL_QUEUE_TOTAL", 10):
            results, _ = brain.analyze(self.db, [S])
        listed = [m["url"] for m in results[S]["manual"]]
        self.assertNotIn(fixed, listed)
        self.assertIn(waiting, listed)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM submissions").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
