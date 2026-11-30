"""Alerts close by themselves when what they reported has cleared.

Until 30 Nov 2026 an alert stayed open and urgent until the owner clicked OK, whatever happened next: a 503 page that
answered 200 again (#29), pages back in Google's index (#273, #33), tenderatlas.shop down for an hour on 26 Nov and
answering every one of 2,500 fetches since (#279), one bad Googlebot day followed by a clean one (#358)."""
import datetime as dt
import json
import os
import shutil
import sqlite3
import tempfile
import unittest

from engine import alerts, audit, store, util

SITE = "example.test"
BASE = "https://example.test"
RESOLUTION_COLUMNS = ("ALTER TABLE alerts ADD COLUMN resolved_at TEXT", "ALTER TABLE alerts ADD COLUMN resolved_reason TEXT",
                      "ALTER TABLE alerts ADD COLUMN resolved_pushed INT DEFAULT 0")


def add_resolution_columns(db):
    """engine-lifecycle's store.py migration adds these; until it is merged the tests add them."""
    for sql in RESOLUTION_COLUMNS:
        try:
            db.execute(sql)
        except sqlite3.OperationalError:
            pass


def memory_db(resolution=True):
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript(store.SCHEMA)
    for migration in store.MIGRATIONS:
        if not resolution and "resolved_" in migration:
            continue                                   # an install from before the resolution columns
        try:
            db.execute(migration)
        except sqlite3.OperationalError:
            pass
    if resolution:
        add_resolution_columns(db)
    return db


def iso(days_ago=0.0):
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days_ago)).replace(microsecond=0).isoformat()


def page(db, path, clicks=0, in_sitemap=1, words=800):
    url = f"{BASE}{path}"
    db.execute("INSERT INTO urls(url, site, kind, in_sitemap, in_wp) VALUES(?,?,'post',?,0)", (url, SITE, in_sitemap))
    db.execute("INSERT INTO audits(url, checked_at, status, hops, noindex, robots_google, robots_bing, canonical_state, words) "
               "VALUES(?,?,200,0,0,1,1,'self',?)", (url, iso(3), words))
    if clicks:
        db.execute("INSERT INTO perf(url, site, bing_clicks) VALUES(?,?,?)", (url, SITE, clicks))
    return url


def fetch(url, **kw):
    rec = {"url": url, "checked_at": util.now_iso(), "status": 200, "hops": 0, "noindex": 0, "noindex_src": None,
           "canonical_state": "self", "canonical": None, "robots_google": 1, "robots_bing": 1, "words": 800,
           "final_url": url, "error": None}
    rec.update(kw)
    if rec["noindex"]:
        rec["noindex_src"] = "meta"
    return rec


def alert_rows(db, kind=None):
    q = "SELECT * FROM alerts" + (" WHERE kind=?" if kind else "") + " ORDER BY id"
    return db.execute(q, (kind,) if kind else ()).fetchall()


def age_alerts(db, days):
    db.execute("UPDATE alerts SET at=?", (iso(days),))


class Dash:
    """The dashboard client of the engine-reporting contract: alerts(items, resolved=None)."""

    def __init__(self):
        self.calls = []

    def alerts(self, items, resolved=None):
        self.calls.append((list(items), list(resolved or [])))
        return {"ok": True, "received": len(items), "resolved": len(resolved or [])}     # what the endpoint answers


class OldEndpoint(Dash):
    """The new client against the dashboard from before resolutions: it reads only {alerts} and answers {ok, received}."""

    def alerts(self, items, resolved=None):
        self.calls.append((list(items), list(resolved or [])))
        return {"ok": True, "received": len(items)}


class OldDash:
    def __init__(self):
        self.calls = []

    def alerts(self, items):
        self.calls.append(list(items))


class PageAlerts(unittest.TestCase):
    def setUp(self):
        self.db = memory_db()

    def test_a_blocked_page_that_is_indexable_again_is_resolved(self):
        u = page(self.db, "/earner/", clicks=25)
        audit.save(self.db, fetch(u, noindex=1), None)
        (a,) = alert_rows(self.db, "became_blocked")
        self.assertEqual(alerts.resolve_cleared(self.db), 0, "still noindex: still open")
        audit.save(self.db, fetch(u), None)
        self.assertEqual(alerts.resolve_cleared(self.db), 1)
        a = alert_rows(self.db, "became_blocked")[0]
        self.assertIsNotNone(a["resolved_at"])
        self.assertEqual(a["resolved_reason"], "The page is indexable again.")
        self.assertEqual(a["resolved_pushed"], 0)

    def test_a_blocked_page_that_left_the_sitemap_is_resolved(self):
        u = page(self.db, "/earner/", clicks=25)
        audit.save(self.db, fetch(u, status=404), None)
        self.db.execute("UPDATE urls SET in_sitemap=0 WHERE url=?", (u,))
        alerts.resolve_cleared(self.db)
        self.assertEqual(alert_rows(self.db, "became_blocked")[0]["resolved_reason"], "The page is no longer listed.")

    def test_a_group_closes_only_when_every_page_is_back(self):
        urls = [page(self.db, f"/p{i}/") for i in range(3)]
        for u in urls:
            audit.save(self.db, fetch(u, noindex=1), None)
        (g,) = alert_rows(self.db, "pages_blocked")
        audit.save(self.db, fetch(urls[0]), None)
        audit.save(self.db, fetch(urls[1]), None)
        self.assertEqual(alerts.resolve_cleared(self.db), 0, "one page is still noindex")
        self.db.execute("UPDATE urls SET in_sitemap=0 WHERE url=?", (urls[2],))
        self.assertEqual(alerts.resolve_cleared(self.db), 1)
        self.assertEqual(alert_rows(self.db, "pages_blocked")[0]["resolved_reason"],
                         "All 3 pages are fine again (2 indexable again, 1 no longer listed).")

    def test_a_group_holding_more_pages_than_it_remembers_stays_open(self):
        u = page(self.db, "/p/")
        self.db.execute("INSERT INTO alerts(at, site, url, kind, severity, message, data) VALUES(?,?,NULL,'pages_blocked','warn','x',?)",
                        (iso(1), SITE, json.dumps({"n": 250, "items": [{"url": u, "detail": "noindex"}]})))
        self.assertEqual(alerts.resolve_cleared(self.db), 0)

    def test_dropped_from_google_resolves_once_triage_has_the_page_indexed_again(self):
        u = page(self.db, "/earner/", clicks=25)
        alerts.add(self.db, SITE, u, "dropped_from_google", "high", "Google no longer indexes this page: Crawled - currently not indexed.")
        (a,) = alert_rows(self.db, "dropped_from_google")
        self.db.execute("INSERT INTO triage(url, site, bucket) VALUES(?,?,'CRAWLED_NOT_INDEXED')", (u, SITE))
        self.assertEqual(alerts.resolve_cleared(self.db), 0)
        self.db.execute("UPDATE triage SET bucket='INDEXED' WHERE url=?", (u,))
        self.assertEqual(alerts.resolve_cleared(self.db), 1)
        self.assertEqual(alert_rows(self.db, "dropped_from_google")[0]["resolved_reason"], "The page is back in Google's index.")

    def test_a_later_inspection_that_still_says_not_indexed_keeps_the_alert_open(self):
        """SIG-1 (#273): triage read the page as INDEXED from older impressions while the inspection after the alert still
        said 'Crawled - currently not indexed'; the alert must not close as 'back in Google's index'."""
        u = page(self.db, "/earner/", clicks=25)
        alerts.add(self.db, SITE, u, "dropped_from_google", "high", "Google no longer indexes this page: Crawled - currently not indexed.")
        self.db.execute("UPDATE alerts SET at=?", (iso(5),))
        self.db.execute("INSERT INTO triage(url, site, bucket) VALUES(?,?,'INDEXED')", (u, SITE))
        self.db.execute("INSERT INTO gsc(url, inspected_at, coverage, verdict) VALUES(?,?,?,?)",
                        (u, iso(2), "Crawled - currently not indexed", "NEUTRAL"))
        self.assertEqual(alerts.resolve_cleared(self.db), 0)
        self.db.execute("UPDATE gsc SET coverage='Submitted and indexed', verdict='PASS' WHERE url=?", (u,))
        self.assertEqual(alerts.resolve_cleared(self.db), 1)

    def test_urgent_alerts_from_before_the_stakes_policy_are_regrouped_once(self):
        """SIG-5: open high single-page alerts raised before page_stakes kept Today red with low-stakes pages."""
        quiet, earner, dropped = page(self.db, "/quiet/"), page(self.db, "/earner/", clicks=34), page(self.db, "/gone/")
        for u in (quiet, earner):
            self.db.execute("UPDATE audits SET noindex=1, noindex_src='meta' WHERE url=?", (u,))
        for u, kind in ((quiet, "became_blocked"), (earner, "became_blocked"), (dropped, "dropped_from_google")):
            self.db.execute("INSERT INTO alerts(at, site, url, kind, severity, message, pushed) VALUES(?,?,?,?,'high',?,1)",
                            (iso(10), SITE, u, kind, "Google no longer indexes this page: Crawled - currently not indexed."))
        self.assertEqual(alerts.resolve_cleared(self.db), 2)
        rows = {r["url"]: r for r in alert_rows(self.db) if r["url"]}
        self.assertIsNone(rows[earner]["resolved_at"], "a page with real traffic keeps its urgent alert")
        for u in (quiet, dropped):
            self.assertTrue(rows[u]["resolved_reason"].startswith("Regrouped under the new alert policy"), u)
        groups = {r["kind"]: r for r in alert_rows(self.db) if r["url"] is None}
        self.assertEqual({k: g["severity"] for k, g in groups.items()}, {"pages_blocked": "warn", "pages_dropped": "warn"})
        self.assertIn(json.dumps(quiet), groups["pages_blocked"]["data"])
        self.assertIn(json.dumps(dropped), groups["pages_dropped"]["data"])
        self.db.execute("INSERT INTO alerts(at, site, url, kind, severity, message) VALUES(?,?,?,'dropped_from_google','high','x')",
                        (iso(0), SITE, page(self.db, "/later/")))
        self.assertEqual(alerts.resolve_cleared(self.db), 0, "once per database: later alerts follow the policy they were raised under")

    def test_a_dropped_group_resolves_the_same_way(self):
        u = page(self.db, "/quiet/")
        alerts.add(self.db, SITE, u, "dropped_from_google", "high", "Google no longer indexes this page: Crawled - currently not indexed.")
        (g,) = alert_rows(self.db, "pages_dropped")
        self.db.execute("INSERT INTO triage(url, site, bucket) VALUES(?,?,'INDEXED')", (u, SITE))
        self.assertEqual(alerts.resolve_cleared(self.db), 1)

    def test_content_shrank_resolves_when_the_words_are_back(self):
        u = page(self.db, "/long/", words=2000)
        audit.save(self.db, fetch(u, words=300), None)
        self.assertEqual(alerts.resolve_cleared(self.db), 0)
        audit.save(self.db, fetch(u, words=1300), None)            # 65%: not yet
        self.assertEqual(alerts.resolve_cleared(self.db), 0)
        audit.save(self.db, fetch(u, words=1500), None)            # 75%
        self.assertEqual(alerts.resolve_cleared(self.db), 1)

    def test_a_single_page_shrank_alert_from_before_grouping_resolves_too(self):
        u = page(self.db, "/long/", words=1900)
        self.db.execute("INSERT INTO alerts(at, site, url, kind, severity, message) VALUES(?,?,?,'content_shrank','warn',?)",
                        (iso(2), SITE, u, "Main content dropped from 2000 to 300 words. Check for a broken template or a bad save."))
        self.assertEqual(alerts.resolve_cleared(self.db), 1)


class SiteAlerts(unittest.TestCase):
    def setUp(self):
        self.db = memory_db()
        self.urls = [page(self.db, f"/p{i}/") for i in range(30)]

    def raise_(self, kind, message="x", site=SITE, days=1):
        self.db.execute("INSERT INTO alerts(at, site, url, kind, severity, message) VALUES(?,?,NULL,?,'high',?)",
                        (iso(days), site, kind, message))

    def test_a_site_that_answers_again_closes_its_outage_alerts(self):
        for kind in ("site_unavailable", "site_failing", "fetch_errors"):
            self.raise_(kind)
        self.assertEqual(alerts.resolve_cleared(self.db), 0, "nothing fetched since")
        for u in self.urls[:5]:
            self.db.execute("UPDATE audits SET checked_at=? WHERE url=?", (util.now_iso(), u))
        self.assertEqual(alerts.resolve_cleared(self.db), 0, "5 pages are not a batch")
        for u in self.urls[5:20]:
            self.db.execute("UPDATE audits SET checked_at=?, status=503 WHERE url=?", (util.now_iso(), u))
        self.assertEqual(alerts.resolve_cleared(self.db), 0, "still failing")
        for u in self.urls:
            self.db.execute("UPDATE audits SET checked_at=?, status=200 WHERE url=?", (util.now_iso(), u))
        self.assertEqual(alerts.resolve_cleared(self.db), 2, "site_failing also waits for an audit the breaker did not stop")
        store.set_meta(self.db, SITE, last_clean_audit_at=util.now_iso())
        self.assertEqual(alerts.resolve_cleared(self.db), 1)
        self.assertEqual(alert_rows(self.db, "site_unavailable")[0]["resolved_reason"],
                         "30 of 30 pages fetched since answered normally.")

    def test_a_site_that_still_answers_404_keeps_its_failing_alert(self):
        """SIG-2: the breaker trips on a 404 streak (tenderatlas.shop's D1 read cap makes real pages answer 404); pages
        that still answer 404 are the outage, not the site answering normally, and the alert must not alternate."""
        self.raise_("site_failing")
        self.raise_("site_unavailable")
        for u in self.urls:
            self.db.execute("UPDATE audits SET checked_at=?, status=404 WHERE url=?", (util.now_iso(), u))
        store.set_meta(self.db, SITE, last_clean_audit_at=util.now_iso())   # a 404-only site never trips the breaker
        self.assertEqual(alerts.resolve_cleared(self.db), 0)
        for u in self.urls:
            self.db.execute("UPDATE audits SET checked_at=?, status=200 WHERE url=?", (util.now_iso(), u))
        self.assertEqual(alerts.resolve_cleared(self.db), 2)

    def crawl_day(self, day, n, bad):
        self.db.execute("CREATE TABLE IF NOT EXISTS crawl_hits(site TEXT, day TEXT, bot TEXT, path TEXT, status INT, hits INT)")
        self.db.execute("CREATE TABLE IF NOT EXISTS crawl_days(site TEXT, day TEXT, read_at TEXT, rows INT, truncated INT, verified INT)")
        self.db.execute("INSERT INTO crawl_hits VALUES(?,?,'google','/a/',200,?)", (SITE, day, n - bad))
        if bad:
            self.db.execute("INSERT INTO crawl_hits VALUES(?,?,'google','/b/',503,?)", (SITE, day, bad))
        self.db.execute("INSERT INTO crawl_days(site, day, read_at, rows, truncated, verified) VALUES(?,?,'t',1,0,1)", (SITE, day))

    def test_googlebot_errors_close_after_a_clean_day(self):
        self.crawl_day("2026-11-28", 27, 5)
        self.raise_("googlebot_errors", "Googlebot got a server error or 'too many requests' on 5 of 27 fetches (19%) on "
                                        "2026-11-28 (UTC), from Cloudflare's analytics.")
        self.assertEqual(alerts.resolve_cleared(self.db), 0, "no later day read yet")
        self.crawl_day("2026-11-29", 30, 6)
        self.assertEqual(alerts.resolve_cleared(self.db), 0, "the next day was bad too")
        self.crawl_day("2026-11-30", 26, 0)
        self.assertEqual(alerts.resolve_cleared(self.db), 1)

    def test_a_traffic_drop_closes_when_the_verdict_is_no_longer_declining(self):
        end = dt.date.today()
        for k in range(56):
            day = (end - dt.timedelta(days=k)).isoformat()
            self.db.execute("INSERT INTO traffic_daily VALUES(?,?,'bing',?,?)", (SITE, day, 20 if k < 28 else 40, 100))
        self.raise_("traffic_drop_bing")
        self.assertEqual(alerts.resolve_cleared(self.db), 0, "560 to 1,120 is still a clear drop")
        self.db.execute("UPDATE traffic_daily SET clicks=40")
        self.assertEqual(alerts.resolve_cleared(self.db), 1)
        self.assertIn("Bing clicks are back near their earlier level", alert_rows(self.db, "traffic_drop_bing")[0]["resolved_reason"])

    def test_an_unchanged_traffic_drop_is_not_cleared_and_raised_again(self):
        """SIG-3: frenchyfab.com's Bing clicks hovered around z = -3 at a ~32% fall (declining, stable, declining...):
        one alert, not a raise and a false 'stable again' every few days."""
        from engine import revival, traffic

        def load(end, prev, now):
            self.db.execute("DELETE FROM traffic_daily")
            e = dt.date.fromisoformat(end)
            for k in range(56):
                n = now if k < 28 else prev
                self.db.execute("INSERT INTO traffic_daily(site, day, src, clicks, impr) VALUES(?,?,?,?,?)",
                                (SITE, (e - dt.timedelta(days=k)).isoformat(), "bing", n // 28 + (1 if k % 28 < n % 28 else 0), 100))
        for end, prev, now in (("2026-11-23", 151, 103), ("2026-11-24", 147, 103), ("2026-11-26", 147, 98),
                               ("2026-11-27", 147, 100)):
            load(end, prev, now)
            alerts.resolve_cleared(self.db)
            revival.raise_alerts(self.db, {SITE: {"traffic": traffic.site_traffic(self.db, SITE)}})
        rows = alert_rows(self.db, "traffic_drop_bing")
        self.assertEqual(len(rows), 1, [r["resolved_reason"] for r in rows])
        self.assertIsNone(rows[0]["resolved_at"], "a 32% fall is not 'stable again'")
        load("2026-11-28", 147, 140)                     # clearly back
        self.assertEqual(alerts.resolve_cleared(self.db), 1)
        load("2026-11-29", 147, 100)                     # the same drop again within the week: not news
        revival.raise_alerts(self.db, {SITE: {"traffic": traffic.site_traffic(self.db, SITE)}})
        self.assertEqual(len(alert_rows(self.db, "traffic_drop_bing")), 1)

    def test_a_sitemap_that_recovered_or_settled_closes(self):
        self.raise_("sitemap_shrank", "Sitemaps now list 600 URLs, down from 1,000. Check for a plugin, Worker or setting change.")
        store.set_meta(self.db, SITE, sitemap_count=600)
        self.assertEqual(alerts.resolve_cleared(self.db), 0)
        store.set_meta(self.db, SITE, sitemap_count=950)
        self.assertEqual(alerts.resolve_cleared(self.db), 1)
        self.raise_("sitemap_shrank", "Sitemaps now list 600 URLs, down from 1,000.", days=15)
        store.set_meta(self.db, SITE, sitemap_count=600)
        gone = self.urls[0]
        self.db.execute("UPDATE urls SET in_sitemap=0, sitemap='https://example.test/sitemap.xml' WHERE url=?", (gone,))
        self.db.execute("UPDATE audits SET checked_at=? WHERE url=?", (util.now_iso(), gone))
        self.assertEqual(alerts.resolve_cleared(self.db), 0, "a page that left the sitemap is still live: not settled")
        self.db.execute("UPDATE audits SET noindex=1 WHERE url=?", (gone,))
        self.assertEqual(alerts.resolve_cleared(self.db), 1, "14 days on, nothing live was left out")

    def test_engine_and_access_kinds(self):
        self.raise_("inspection_errors", site="")
        self.raise_("engine_run_killed", site="")
        self.raise_("access_google", site="")
        self.raise_("access_bing", site="")
        self.raise_("upload_incomplete", site="")
        self.raise_("access_wordpress")
        self.raise_("autonomous_blocked_no_login")
        self.raise_("fresh_site_unreachable")
        self.raise_("autonomous_paused")
        self.raise_("engine_task_reverted", site="")
        self.raise_("some_new_kind")
        store.set_meta(self.db, SITE, cleanup_breaker={"at": util.now_iso(), "why": "x"}, fresh_failures=3,
                       wp_login={"ok": False, "at": util.now_iso()})
        store.set_meta(self.db, "__engine__", last_inspection={"at": util.now_iso(), "attempted": 100, "left": 20},
                       google_auth={"ok": False, "at": util.now_iso()}, bing_auth={"ok": True, "at": iso(3)},
                       last_upload_ok_at=iso(3))
        self.db.execute("INSERT INTO local_runs(started_at, status, trigger) VALUES(?, 'ok', 'fresh')", (util.now_iso(),))
        self.assertEqual(alerts.resolve_cleared(self.db), 0)
        store.set_meta(self.db, SITE, cleanup_breaker={"at": iso(2), "why": "x"}, fresh_failures=0,
                       wp_login={"ok": True, "at": util.now_iso()})
        store.set_meta(self.db, "__engine__", last_inspection={"at": util.now_iso(), "attempted": 100, "left": 2},
                       google_auth={"ok": True, "at": util.now_iso()}, bing_auth={"ok": True, "at": util.now_iso()},
                       last_upload_ok_at=util.now_iso())
        self.db.execute("INSERT INTO local_runs(started_at, status, trigger) VALUES(?, 'ok', 'schedule')", (util.now_iso(),))
        self.assertEqual(alerts.resolve_cleared(self.db), 9)
        still = {r["kind"] for r in self.db.execute("SELECT kind FROM alerts WHERE resolved_at IS NULL")}
        self.assertEqual(still, {"engine_task_reverted", "some_new_kind"}, "never closed by themselves")

    def killed_case(self):
        """30 Nov 2026 (UTC): the daily run of 08:30 died after two log lines; its retry ran 12:30-12:50 and finished
        ok; the new reaper found the dead row at 20:20 and raised alert 394 then."""
        day = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
        at = lambda h, m: (day + dt.timedelta(hours=h, minutes=m)).isoformat()      # noqa: E731
        self.db.execute("INSERT INTO local_runs(started_at, finished_at, status, trigger) VALUES(?,?,?,?)",
                        (at(8, 30), at(20, 20), "killed", "schedule"))
        self.db.execute("INSERT INTO alerts(at, site, url, kind, severity, message) VALUES(?, '', NULL, 'engine_run_killed', "
                        "'warn', 'The daily run started 30 Nov 10:30 stopped before finishing')", (at(20, 20),))
        return at

    def test_a_killed_run_alert_closes_once_a_later_run_finished_ok_even_before_the_alert(self):
        at = self.killed_case()
        self.db.execute("INSERT INTO local_runs(started_at, finished_at, status, trigger) VALUES(?,?, 'ok', 'fresh')",
                        (at(9, 0), at(9, 2)))
        self.assertEqual(alerts.resolve_cleared(self.db), 0, "a fresh tick is not a full run")
        self.db.execute("INSERT INTO local_runs(started_at, finished_at, status, trigger) VALUES(?,?, 'ok', 'schedule')",
                        (at(12, 30), at(12, 50)))
        self.assertEqual(alerts.resolve_cleared(self.db), 1)
        (reason,) = [r[0] for r in self.db.execute("SELECT resolved_reason FROM alerts WHERE kind='engine_run_killed'")]
        self.assertEqual(reason, f"The daily run started {at(12, 30)[:16].replace('T', ' ')} UTC, after the run of "
                                 f"{at(8, 30)[:16].replace('T', ' ')} UTC that stopped, finished normally.")

    def test_a_run_that_started_before_the_killed_one_does_not_close_it(self):
        at = self.killed_case()
        self.db.execute("INSERT INTO local_runs(started_at, finished_at, status, trigger, full) VALUES(?,?, 'ok', 'manual', 1)",
                        (at(8, 0), at(8, 25)))
        self.assertEqual(alerts.resolve_cleared(self.db), 0)
        self.db.execute("INSERT INTO local_runs(started_at, finished_at, status, trigger, full) VALUES(?,?, 'ok', 'dashboard', 1)",
                        (at(9, 0), at(9, 20)))
        self.assertEqual(alerts.resolve_cleared(self.db), 1)

    def test_a_scoped_run_does_not_close_a_dead_daily_runs_alert(self):
        """Review of 30 Nov 2026: a one-site, measuring-only manual run closed it, although the daily run never finished."""
        at = self.killed_case()
        for trigger, full in (("manual", 0), ("dashboard", 0), ("manual", None), ("dashboard", None)):
            self.db.execute("INSERT INTO local_runs(started_at, finished_at, status, trigger, full) VALUES(?,?, 'ok', ?, ?)",
                            (at(9, 0), at(9, 20), trigger, full))
        self.assertEqual(alerts.resolve_cleared(self.db), 0, "scoped runs, and manual or dashboard rows of unknown scope")
        self.db.execute("INSERT INTO local_runs(started_at, finished_at, status, trigger, full) VALUES(?,?, 'ok', 'manual', 1)",
                        (at(10, 0), at(10, 40)))
        self.assertEqual(alerts.resolve_cleared(self.db), 1)
        (reason,) = [r[0] for r in self.db.execute("SELECT resolved_reason FROM alerts WHERE kind='engine_run_killed'")]
        self.assertTrue(reason.startswith(f"The manual run started {at(10, 0)[:16].replace('T', ' ')} UTC"), reason)

    def test_a_problem_that_comes_back_after_clearing_is_news_again(self):
        alerts.add(self.db, SITE, None, "site_unavailable", "high", "down")
        self.assertFalse(alerts.add(self.db, SITE, None, "site_unavailable", "high", "down"), "once a week while open")
        self.db.execute("UPDATE alerts SET resolved_at=?", (util.now_iso(),))
        self.assertTrue(alerts.add(self.db, SITE, None, "site_unavailable", "high", "down again"))


class Push(unittest.TestCase):
    def setUp(self):
        self.db = memory_db()

    def test_each_resolution_is_sent_exactly_once(self):
        u = page(self.db, "/earner/", clicks=25)
        audit.save(self.db, fetch(u, noindex=1), None)
        d = Dash()
        self.assertEqual(alerts.push(d, self.db), 1)
        self.assertEqual((len(d.calls[0][0]), d.calls[0][1]), (1, []))
        audit.save(self.db, fetch(u), None)
        alerts.resolve_cleared(self.db)
        self.assertEqual(alerts.push(d, self.db), 2)
        items, resolved = d.calls[1]
        a = alert_rows(self.db, "became_blocked")[0]
        self.assertEqual([i["kind"] for i in items], ["pages_unblocked"], "the good news goes with it")
        self.assertEqual(resolved, [{"engine_id": a["id"], "at": a["at"], "resolved_at": a["resolved_at"],
                                     "reason": "The page is indexable again."}])
        self.assertEqual(alerts.push(d, self.db), 0)
        self.assertEqual(len(d.calls), 2, "nothing left to send")
        self.assertEqual(alerts.resolve_cleared(self.db), 0, "a resolved alert is not resolved twice")

    def test_new_alerts_and_resolutions_go_together(self):
        self.db.execute("INSERT INTO alerts(at, site, url, kind, severity, message, pushed, resolved_at, resolved_reason) "
                        "VALUES(?,?,NULL,'site_unavailable','high','down',1,?,'up')", (iso(2), SITE, iso(1)))
        alerts.add(self.db, SITE, None, "fetch_errors", "high", "slow")
        d = Dash()
        self.assertEqual(alerts.push(d, self.db), 2)
        self.assertEqual(len(d.calls), 1)
        self.assertEqual(([i["kind"] for i in d.calls[0][0]], [r["reason"] for r in d.calls[0][1]]), (["fetch_errors"], ["up"]))

    def test_an_alert_that_cleared_before_it_was_sent_is_sent_then_closed(self):
        self.db.execute("INSERT INTO alerts(at, site, url, kind, severity, message, resolved_at, resolved_reason) "
                        "VALUES(?,?,NULL,'site_unavailable','high','down',?,'up')", (iso(2), SITE, iso(1)))
        d = Dash()
        alerts.push(d, self.db)
        self.assertEqual([(len(i), len(r)) for i, r in d.calls], [(1, 0), (0, 1)], "the dashboard must know it before closing it")
        alerts.push(d, self.db)
        self.assertEqual(len(d.calls), 2)

    def test_an_older_dashboard_client_still_gets_the_alerts(self):
        self.db.execute("INSERT INTO alerts(at, site, url, kind, severity, message, pushed, resolved_at, resolved_reason) "
                        "VALUES(?,?,NULL,'site_unavailable','high','down',1,?,'up')", (iso(2), SITE, iso(1)))
        alerts.add(self.db, SITE, None, "fetch_errors", "high", "slow")
        d = OldDash()
        alerts.push(d, self.db)
        self.assertEqual([i["kind"] for i in d.calls[0]], ["fetch_errors"])
        self.assertEqual(self.db.execute("SELECT resolved_pushed FROM alerts WHERE kind='site_unavailable'").fetchone()[0], 0,
                         "kept for a client that can send it")


    def test_resolutions_an_older_dashboard_ignored_are_sent_again(self):
        """SIG-6: the engine updates itself from main even when the dashboard deploy failed or lags; the old endpoint
        drops 'resolved' and answers {ok, received}. Those resolutions must not be marked sent."""
        self.db.execute("INSERT INTO alerts(at, site, url, kind, severity, message, pushed, resolved_at, resolved_reason) "
                        "VALUES(?,?,NULL,'site_unavailable','high','down',1,?,'up')", (iso(2), SITE, iso(1)))
        old = OldEndpoint()
        alerts.push(old, self.db)
        self.assertEqual(len(old.calls[0][1]), 1)
        self.assertEqual(self.db.execute("SELECT resolved_pushed FROM alerts").fetchone()[0], 0)
        new = Dash()
        self.assertEqual(alerts.push(new, self.db), 1, "the next push, to a dashboard that takes them, sends it again")
        self.assertEqual(self.db.execute("SELECT resolved_pushed FROM alerts").fetchone()[0], 1)


class WithoutTheColumns(unittest.TestCase):
    def test_a_database_without_resolution_columns_is_left_alone(self):
        db = memory_db(resolution=False)
        u = page(db, "/earner/", clicks=25)
        audit.save(db, fetch(u, noindex=1), None)
        audit.save(db, fetch(u), None)
        self.assertEqual(alerts.resolve_cleared(db), 0)
        d = Dash()
        self.assertEqual(alerts.push(d, db), 2)                   # became_blocked and the good-news group
        self.assertEqual(d.calls[0][1], [])


@unittest.skipUnless(os.environ.get("INDEX_ENGINE_DB_COPY"), "set INDEX_ENGINE_DB_COPY to an out/index_engine.db to check it")
class LiveDatabaseCopy(unittest.TestCase):
    """Against a temporary copy of a real database (never the file itself): the alerts the 30 Nov 2026 audit found
    cleared are resolved."""

    def test_the_cleared_alerts_of_november_are_resolved(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "copy.db")
            shutil.copyfile(os.environ["INDEX_ENGINE_DB_COPY"], path)
            db = sqlite3.connect(path)
            db.row_factory = sqlite3.Row
            add_resolution_columns(db)
            alerts.resolve_cleared(db)
            reasons = {r[0]: r[1] for r in db.execute("SELECT id, resolved_reason FROM alerts WHERE resolved_at IS NOT NULL")}
            db.close()
        self.assertLessEqual({29, 42, 262, 279, 358}, set(reasons))
        # SIG-1: #273 and #33 were inspected after they were raised and still read 'Crawled - currently not indexed':
        # older impressions do not make them 'back in Google's index' (a low-stakes one may be regrouped, SIG-5).
        for i in (273, 33):
            self.assertNotIn("back in Google's index", reasons.get(i) or "", i)


if __name__ == "__main__":
    unittest.main()
