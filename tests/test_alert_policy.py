"""What is at stake decides an alert's severity, and routine one-page events are grouped.

In 2-30 Nov 2026 the engine raised 37 urgent alerts. 27 were single pages with no Google clicks at all; two were the
owner's own noindex of one page reported twice (became_blocked, then dropped_from_google); a cleanup whose 23 redirects
went to sibling posts counted as pages lost; one bad Googlebot day (5 of 27 fetches) was urgent although the next day was
clean. 22 newly indexed pages of one site made 22 alerts in one minute."""
import datetime as dt
import json
import sqlite3
import unittest
from unittest.mock import patch

from engine import alerts, audit, config, crawl, store, triage, util

SITE = "example.test"
BASE = "https://example.test"
DROPPED = "Google no longer indexes this page: Crawled - currently not indexed."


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


def page(db, path, bing=0, google=0, coverage=None):
    url = f"{BASE}{path}"
    db.execute("INSERT INTO urls(url, site, kind, in_sitemap) VALUES(?,?,'post',1)", (url, SITE))
    db.execute("INSERT INTO audits(url, checked_at, status, hops, noindex, robots_google, robots_bing, canonical_state, words) "
               "VALUES(?,?,200,0,0,1,1,'self',800)", (url, util.now_iso()))
    if bing or google:
        db.execute("INSERT INTO perf(url, site, bing_clicks, gsc_clicks) VALUES(?,?,?,?)", (url, SITE, bing, google))
    if coverage:
        db.execute("INSERT INTO gsc(url, coverage) VALUES(?,?)", (url, coverage))
    return url


def fetch(url, **kw):
    rec = {"url": url, "checked_at": util.now_iso(), "status": 200, "hops": 0, "noindex": 0, "noindex_src": None,
           "canonical_state": "self", "canonical": None, "robots_google": 1, "robots_bing": 1, "words": 800,
           "final_url": url, "error": None}
    rec.update(kw)
    if rec["noindex"]:
        rec["noindex_src"] = "meta"
    return rec


def rows(db, kind=None):
    return db.execute("SELECT * FROM alerts" + (" WHERE kind=?" if kind else "") + " ORDER BY id",
                      (kind,) if kind else ()).fetchall()


def highs(db):
    return [r["kind"] for r in db.execute("SELECT kind FROM alerts WHERE severity='high'")]


class PageStakes(unittest.TestCase):
    def setUp(self):
        self.db = memory_db()

    def test_stakes_count_google_and_bing_clicks_together(self):
        self.assertEqual(alerts.page_stakes(self.db, page(self.db, "/none/")), "low")
        self.assertEqual(alerts.page_stakes(self.db, page(self.db, "/one/", bing=1)), "low")
        self.assertEqual(alerts.page_stakes(self.db, page(self.db, "/both/", bing=4, google=6)), "high")
        self.assertEqual(alerts.page_stakes(self.db, f"{BASE}/unknown/"), "low")

    def test_one_bing_click_turning_noindex_is_a_warning_in_the_group(self):
        u = page(self.db, "/one-click/", bing=1)
        audit.save(self.db, fetch(u, noindex=1), None)
        self.assertEqual(highs(self.db), [])
        (g,) = rows(self.db, "pages_blocked")
        self.assertEqual((g["severity"], g["url"]), ("warn", None))

    def test_twenty_five_clicks_turning_noindex_is_urgent_and_says_how_many(self):
        u = page(self.db, "/earner/", bing=20, google=5)
        audit.save(self.db, fetch(u, noindex=1), None)
        (a,) = rows(self.db, "became_blocked")
        self.assertEqual(a["severity"], "high")
        self.assertEqual(a["message"], "Was indexable, now noindex (meta). It earned 5 Google clicks in 90 days and 20 Bing clicks. "
                                       "Engine-applied rules here: 0 (live rules not audited yet).")

    def test_a_page_noindexed_then_inspected_as_not_indexed_makes_one_alert(self):
        for path, clicks in (("/quiet/", 0), ("/earner/", 25)):
            db = memory_db()
            u = page(db, path, bing=clicks, coverage="Submitted and indexed")
            audit.save(db, fetch(u, noindex=1), None)
            alerts.add(db, SITE, u, "dropped_from_google", "high", DROPPED)      # what google.inspect_due raises next
            self.assertEqual(len(rows(db)), 1, path)

    def test_a_dropped_page_with_little_traffic_is_grouped(self):
        for i in range(3):
            alerts.add(self.db, SITE, page(self.db, f"/p{i}/"), "dropped_from_google", "high", DROPPED)
        (g,) = rows(self.db)
        self.assertEqual((g["kind"], g["severity"], json.loads(g["data"])["n"]), ("pages_dropped", "warn", 3))
        self.assertTrue(g["message"].startswith("3 pages with little search traffic left Google's index "
                                                "(3 Crawled - currently not indexed): /p0/, /p1/, /p2/."), g["message"])

    def test_a_dropped_page_with_real_traffic_stays_urgent(self):
        u = page(self.db, "/earner/", google=12)
        alerts.add(self.db, SITE, u, "dropped_from_google", "high", DROPPED)
        (a,) = rows(self.db)
        self.assertEqual((a["kind"], a["severity"], a["url"]), ("dropped_from_google", "high", u))
        self.assertIn("It earned 12 Google clicks in 90 days", a["message"])

    def test_a_dropped_page_whose_last_fetch_failed_is_still_reported(self):
        u = page(self.db, "/flaky/")
        self.db.execute("UPDATE audits SET status=503 WHERE url=?", (u,))
        alerts.add(self.db, SITE, u, "dropped_from_google", "high", DROPPED)
        self.assertEqual([r["kind"] for r in rows(self.db)], ["pages_dropped"], "a 503 says nothing about the page itself")


class Grouping(unittest.TestCase):
    def setUp(self):
        self.db = memory_db()

    def test_22_newly_indexed_pages_in_one_run_are_one_alert(self):
        for i in range(22):
            alerts.add(self.db, SITE, page(self.db, f"/new-{i}/"), "newly_indexed", "good",
                       "Google indexed this page (was: Discovered - currently not indexed).")
        (g,) = rows(self.db)
        data = json.loads(g["data"])
        self.assertEqual((g["kind"], g["severity"], g["url"], data["n"]), ("newly_indexed", "good", None, 22))
        self.assertEqual(g["message"], "22 pages entered Google's index: /new-0/, /new-1/, /new-2/ and 19 more.")

    def test_shrunken_pages_are_grouped_per_site(self):
        for i in range(3):
            alerts.add(self.db, SITE, page(self.db, f"/s{i}/"), "content_shrank", "warn",
                       "Main content dropped from 2026 to 306 words. Check for a broken template or a bad save.")
        (g,) = rows(self.db)
        self.assertEqual(g["message"], "3 pages lost most of their main content: /s0/ (2,026 to 306 words), "
                                       "/s1/ (2,026 to 306 words), /s2/ (2,026 to 306 words). Check for a broken template or a bad save.")
        self.assertEqual(json.loads(g["data"])["items"][0]["was"], 2026)

    def test_a_redirect_into_another_live_page_is_a_merge_never_urgent(self):
        u = page(self.db, "/how-to-create-a-strategy/", bing=40)
        audit.save(self.db, fetch(u, hops=1, final_url=f"{BASE}/strategies/"), None)
        self.assertEqual(highs(self.db), [])
        (g,) = rows(self.db, "pages_redirected")
        self.assertEqual(g["severity"], "warn")
        self.assertIn("/how-to-create-a-strategy/ (to /strategies/)", g["message"])

    def test_a_redirect_to_the_home_page_or_another_site_is_not_a_merge(self):
        home = page(self.db, "/old-a/", bing=40)
        away = page(self.db, "/old-b/")
        audit.save(self.db, fetch(home, hops=1, final_url=f"{BASE}/"), None)
        audit.save(self.db, fetch(away, hops=1, final_url="https://other.test/x/"), None)
        self.assertEqual(rows(self.db, "pages_redirected"), [])
        self.assertEqual(highs(self.db), ["became_blocked"])
        self.assertEqual(len(rows(self.db, "pages_blocked")), 1)

    def test_a_page_the_prune_queue_changed_raises_nothing_however_long_ago(self):
        u = page(self.db, "/pruned/", bing=40)
        self.db.execute("INSERT INTO prune_ops(id, site, url, action, status, applied_at) VALUES('p1', ?, ?, 'noindex', 'applied', "
                        "'2026-09-01T00:00:00+00:00')", (SITE, u))
        audit.save(self.db, fetch(u, noindex=1), None)
        self.assertEqual(rows(self.db), [])

    def test_a_worse_severity_within_the_week_is_news(self):
        alerts.add(self.db, SITE, None, "googlebot_errors", "warn", "one day")
        self.assertFalse(alerts.add(self.db, SITE, None, "googlebot_errors", "warn", "same"))
        self.assertTrue(alerts.add(self.db, SITE, None, "googlebot_errors", "high", "two days"))
        self.assertEqual([(r["severity"], r["message"]) for r in rows(self.db)], [("high", "two days")], "not sent yet: upgraded")
        self.db.execute("UPDATE alerts SET pushed=1, severity='warn'")
        self.assertTrue(alerts.add(self.db, SITE, None, "googlebot_errors", "high", "two days"))
        self.assertEqual([r["severity"] for r in rows(self.db)], ["warn", "high"], "already sent: a new alert")


class GooglebotErrors(unittest.TestCase):
    def setUp(self):
        self.db = memory_db()
        crawl._migrate(self.db)

    def day(self, day, n, bad):
        self.db.execute("INSERT INTO crawl_hits VALUES(?,?,'google','/a/',200,?)", (SITE, day, n - bad))
        if bad:
            self.db.execute("INSERT INTO crawl_hits VALUES(?,?,'google','/b/',503,?)", (SITE, day, bad))
        self.db.execute("INSERT INTO crawl_days(site, day, read_at, rows, truncated, verified) VALUES(?,?,'t',1,0,1)", (SITE, day))

    def severities(self):
        return [r["severity"] for r in rows(self.db, "googlebot_errors")]

    def test_one_bad_day_of_27_fetches_is_a_warning(self):
        self.day("2026-11-27", 30, 0)
        self.day("2026-11-28", 27, 5)
        crawl.raise_alerts(self.db, [SITE])
        self.assertEqual(self.severities(), ["warn"])

    def test_two_bad_days_in_a_row_are_urgent(self):
        self.day("2026-11-27", 27, 5)
        crawl.raise_alerts(self.db, [SITE])
        self.day("2026-11-28", 27, 5)
        crawl.raise_alerts(self.db, [SITE])
        self.assertEqual(self.severities(), ["high"])
        self.assertIn("the second day in a row", rows(self.db, "googlebot_errors")[0]["message"])

    def test_a_bad_day_of_a_hundred_fetches_is_urgent(self):
        self.day("2026-11-28", 120, 20)
        crawl.raise_alerts(self.db, [SITE])
        self.assertEqual(self.severities(), ["high"])


class StaleFailures(unittest.TestCase):
    """tenderatlas.shop answered 404 to 1,229 pages on 25 Nov 2026 and 503 to 67 on 26 Nov (its database read cap), and
    answered every fetch from 27 Nov on; the failed pages waited behind newer re-reads and stayed 'blocked' for days."""

    def setUp(self):
        self.db = memory_db()

    def listed(self, name, days, status, lastmod_moved=False):
        url = f"{BASE}/{name}/"
        checked = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).replace(microsecond=0).isoformat()
        self.db.execute("INSERT INTO urls(url, site, in_sitemap, lastmod) VALUES(?,?,1,?)", (url, SITE, "new" if lastmod_moved else None))
        self.db.execute("INSERT INTO audits(url, checked_at, status, lastmod_at_check) VALUES(?,?,?,?)",
                        (url, checked, status, "old" if lastmod_moved else None))
        return url

    def test_failed_answers_are_read_again_before_ordinary_re_reads(self):
        changed = [self.listed(f"changed-{i}", 3, 200, lastmod_moved=True) for i in range(600)]
        broken = [self.listed(f"broken-{i}", 2, 404) for i in range(100)]
        failed = [self.listed(f"down-{i}", 1.5, 503) for i in range(10)]
        with patch.object(config, "AUDIT_SITE_MAX", {SITE: 500}):
            got = audit.due_rows(self.db, [SITE])[SITE]
        urls = [u for _, u, _, _ in got]
        self.assertEqual(len(urls), 500)
        self.assertLessEqual(set(broken) | set(failed), set(urls), "every failed page is read again in this run")
        self.assertEqual({p for p, *_ in got[:110]}, {audit.FAILED})
        self.assertEqual(len(set(urls) & set(changed)), 390)

    def test_failed_pages_come_before_never_fetched_ones(self):
        self.db.execute("INSERT INTO urls(url, site, in_sitemap) VALUES(?,?,1)", (f"{BASE}/new/", SITE))
        broken = self.listed("broken", 2, 404)
        with patch.object(config, "AUDIT_SITE_MAX", {SITE: 500}):
            got = audit.due_rows(self.db, [SITE])[SITE]
        self.assertEqual([(p, u) for p, u, _, _ in got], [(audit.FAILED, broken), (audit.NEW, f"{BASE}/new/")])

    def test_failed_pages_fill_a_capped_run_before_new_pages(self):
        # The next daily run of tenderatlas.shop: its discover adds ~300 new pages while 1,296 failed answers wait.
        new = []
        for i in range(30):
            new.append(f"{BASE}/new-{i:02d}/")
            self.db.execute("INSERT INTO urls(url, site, in_sitemap) VALUES(?,?,1)", (new[-1], SITE))
        broken = [self.listed(f"broken-{i}", 5, 404) for i in range(120)]
        down = [self.listed(f"down-{i}", 4, 503) for i in range(10)]
        with patch.object(config, "AUDIT_SITE_MAX", {SITE: 50}):
            held = {}
            got = [u for _, u, _, _ in audit.due_rows(self.db, [SITE], held=held)[SITE]]
        self.assertEqual(len(got), 50)
        # The oldest failed answers come first, but since 1 Dec 2026 never in the third of the run that never-fetched
        # pages need: listed pages that answer 404 for good had filled every run and kept new pages from ever being read.
        self.assertLessEqual(set(got[:34]), set(broken), "the oldest failed answers first")
        self.assertEqual(got[34:], new[:16])
        self.assertEqual(held, {SITE: 110})
        with patch.object(config, "AUDIT_SITE_MAX", {SITE: 200}):
            got = [u for _, u, _, _ in audit.due_rows(self.db, [SITE])[SITE]]
        self.assertEqual(set(got[:130]), set(broken) | set(down))
        self.assertEqual(got[130:], new)

    def test_a_server_failure_is_read_again_after_an_hour_not_at_once(self):
        just_now = [self.listed(f"now-{s}", 10 / 1440, s) for s in (503, 429, None)]
        hour_ago = [self.listed(f"hour-{s}", 70 / 1440, s) for s in (503, 429, None)]
        challenged = self.listed("challenged", 10 / 1440, 403)
        self.db.execute("UPDATE audits SET error='bot challenge' WHERE url=?", (challenged,))
        got = [u for _, u, _, _ in audit.due_rows(self.db, [SITE])[SITE]]
        self.assertEqual(sorted(got), sorted(hour_ago))
        self.assertTrue(set(just_now) <= {u for _, u, _, _ in audit.due_rows(self.db, [SITE], force=True)[SITE]})

    def test_a_stored_retry_after_holds_the_failed_pages_until_then(self):
        down = self.listed("down", 2 / 24, 503)
        broken = self.listed("broken", 2, 404)
        later = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(minutes=40)).replace(microsecond=0).isoformat()
        store.set_meta(self.db, SITE, audit_back_at=later)
        self.assertEqual([u for _, u, _, _ in audit.due_rows(self.db, [SITE])[SITE]], [broken])
        audit.note_come_back(self.db, SITE, 0)                          # the time has come
        self.assertEqual([u for _, u, _, _ in audit.due_rows(self.db, [SITE])[SITE]], [broken, down])

    def outage_rows(self, n_fail=90, n_other=10, later=40, later_bad=0):
        rows, buckets = [], {}
        for i in range(n_fail + n_other + later):
            url = f"{BASE}/p{i}/"
            if i < n_fail:
                r, b = {"status": 404, "checked_at": "2026-11-25T08:00:00+00:00"}, "BROKEN"
            elif i < n_fail + n_other:
                r, b = {"status": 200, "checked_at": "2026-11-25T08:00:00+00:00"}, "NOINDEX"
            else:
                bad = i - n_fail - n_other < later_bad
                r, b = {"status": 503 if bad else 200, "checked_at": "2026-11-28T08:00:00+00:00"}, "SERVER_ERROR" if bad else "INDEXED"
            r.update(url=url, in_sitemap=1)
            rows.append(r)
            buckets[url] = (b, [])
        return rows, buckets

    def test_a_one_day_burst_of_errors_reads_as_a_passing_outage(self):
        rows, buckets = self.outage_rows()
        out = triage.passing_outage(rows, buckets)
        self.assertEqual(out, {"day": "2026-11-25", "n": 90, "codes": {"HTTP 404": 90}, "later": 40})
        msgs = triage.site_diagnosis({"INDEXED": 40, "BROKEN": 90, "NOINDEX": 10}, {}, conflicts=100, outage=out)
        text = " ".join(m for _, m in msgs)
        self.assertIn("90 URLs listed in a sitemap answered an error on 2026-11-25 (90 HTTP 404), and the 40 pages fetched "
                      "since answered normally: probably a passing outage on 2026-11-25; the pages are being checked again.", text)
        self.assertIn("10 URLs listed in a sitemap but blocked", text, "the other conflicts are still reported")
        self.assertEqual(text.count("drop it from the sitemap"), 1)

    def test_no_outage_when_later_fetches_fail_too_or_errors_are_spread(self):
        self.assertIsNone(triage.passing_outage(*self.outage_rows(later_bad=5)), "5 of 40 later fetches failed")
        self.assertIsNone(triage.passing_outage(*self.outage_rows(later=10)), "too few later fetches to tell")
        self.assertIsNone(triage.passing_outage(*self.outage_rows(n_fail=70, n_other=30)), "under 80% from that day")
        msgs = triage.site_diagnosis({"BROKEN": 90}, {}, conflicts=90)
        self.assertIn("fix each page or drop it from the sitemap", " ".join(m for _, m in msgs))


if __name__ == "__main__":
    unittest.main()
