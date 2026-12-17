"""Recovery safety (P0): a destructive prune decision needs complete, fresh evidence, and is checked again right before
it is applied. Unknown means investigate, never zero (regression tests)."""
import datetime as dt
import unittest
from unittest.mock import patch

from engine import prune, recovery as rc, store
from test_recovery import S, add_page, new_db

NOW = dt.datetime.now(dt.timezone.utc)


def iso(days=0):
    return (NOW - dt.timedelta(days=days)).isoformat(timespec="seconds")


def evidence(db, days=1, inbound=True, complete=True, equity=True):
    """A site whose search data was read `days` ago on both engines, with Bing's link report and the 16-month history.
    Pages with no known last edit get one 200 days ago (the noindex guard holds a page whose last edit is unknown)."""
    edits_known(db)
    db.execute("UPDATE perf SET gsc_at=?, bing_at=?", (iso(days), iso(days)))
    db.execute("INSERT OR REPLACE INTO perf(url, site, gsc_at, bing_at) VALUES(?,?,?,?)", (f"https://{S}/#pull", S, iso(days), iso(days)))
    db.execute("INSERT OR REPLACE INTO page_trend(url, site, at) VALUES(?,?,?)", (f"https://{S}/#pull", S, iso(days)))
    if inbound:
        db.execute("INSERT OR REPLACE INTO inbound_links(url, site, links, at) VALUES(?,?,0,?)", (f"https://{S}/#none", S, iso(days)))
        store.set_meta(db, S, inbound_complete=complete, inbound_at=iso(days))
    if equity:
        db.execute("INSERT INTO equity_snapshots(site, start, end, rows, impr, clicks, method, status, at) "
                   "VALUES(?,?,?,?,?,?,?,?,?)", (S, "2025-08-01", "2026-11-28", 1, 1, 0, "equity-v2", "current", iso(days)))


def edits_known(db, days=200):
    db.execute("UPDATE urls SET lastmod=? WHERE site=? AND lastmod IS NULL", (iso(days), S))


def ga4_read(db, days=1, state="ok", window=90):
    """GA4's landing-page report for the site, read `days` ago over `window` days."""
    end = (NOW - dt.timedelta(days=days + 2)).date()
    store.set_meta(db, S, ga4={"property": "properties/1", "state": state, "fetched_at": iso(days),
                               "window": {"start": (end - dt.timedelta(days=window - 1)).isoformat(),
                                          "end": end.isoformat()}})


def site_gates_pass(db, indexed=5, known=25, nav=()):
    """The site-level noindex guard passes (engine/noindex_guard.py): Google indexes under half of `known` pages with a
    verdict, GA4's 90-day report is fresh, and the home page was read recently with its links (`nav`: paths it links to
    outside the content)."""
    ga4_read(db)
    edits_known(db)
    for i in range(known):
        db.execute("INSERT OR REPLACE INTO triage(url, site, bucket, flags) VALUES(?,?,?,?)",
                   (f"https://{S}/verdict-{i}/", S, "INDEXED" if i < indexed else "CRAWLED_NOT_INDEXED", ""))
    home = f"https://{S}/"
    db.execute("INSERT OR IGNORE INTO urls(url, site, kind, first_seen) VALUES(?,?,?,?)", (home, S, "page", iso(400)))
    db.execute("INSERT OR IGNORE INTO audits(url) VALUES(?)", (home,))
    db.execute("UPDATE audits SET status=200, hops=0, checked_at=? WHERE url=?", (iso(1), home))
    db.execute("INSERT OR REPLACE INTO links(src, dst, in_content) VALUES(?,?,1)", (home, f"https://{S}/some-article/"))
    for p in nav:
        db.execute("INSERT OR REPLACE INTO links(src, dst, in_content) VALUES(?,?,0)", (home, f"https://{S}/{p}/"))


class PlanEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.db = new_db()
        self.dead = add_page(self.db, "forgotten-post")
        self.b = {self.dead: ("CRAWLED_NOT_INDEXED", [])}

    def plan(self, inbound=None):
        return {x["url"]: x for x in rc.prune_plan(self.db, S, self.b, {}, inbound)}[self.dead]

    def test_complete_fresh_evidence_still_allows_noindex(self):
        evidence(self.db)
        row = self.plan(rc.inbound_links(self.db, S))
        self.assertEqual(row["decision"], "noindex")
        self.assertTrue(row["evidence_complete"])
        self.assertEqual(prune.eligible(row)[0], "noindex")

    def test_search_data_never_read_is_investigate_not_zero(self):
        row = self.plan({})                                       # no performance pull ever stored for the site
        self.assertEqual(row["decision"], "review")
        self.assertIn("investigate", row["why"].lower())
        self.assertIsNone(prune.eligible(row))

    def test_stale_search_data_is_investigate(self):
        evidence(self.db, days=20)
        self.assertEqual(self.plan(rc.inbound_links(self.db, S))["decision"], "review")

    def test_a_partial_link_report_does_not_read_as_no_links(self):
        evidence(self.db, complete=False)
        row = self.plan(rc.inbound_links(self.db, S))
        self.assertEqual(row["evidence"]["inbound"], "partial")
        self.assertIsNone(prune.eligible(row))

    def test_an_empty_but_complete_link_report_is_known_zero(self):
        evidence(self.db)
        self.assertEqual(self.plan(rc.inbound_links(self.db, S))["evidence"]["inbound"], "known")

    def test_a_historical_winner_is_kept(self):
        evidence(self.db)
        self.db.execute("INSERT INTO page_equity(url, site, clicks, impr, pos) VALUES(?,?,?,?,?)", (self.dead, S, 140, 5000, 9.0))
        row = self.plan(rc.inbound_links(self.db, S))
        self.assertEqual(row["decision"], "keep")
        self.assertIn("16 months", row["why"])

    def test_no_history_snapshot_is_investigate(self):
        evidence(self.db, equity=False)
        self.assertEqual(self.plan(rc.inbound_links(self.db, S))["decision"], "review")

    def test_a_redirect_needs_a_semantically_close_target(self):
        evidence(self.db)
        linked = add_page(self.db, "linked-post", title="Running Shoes")
        add_page(self.db, "other", gc=5, gi=300, title="Running Gear Guide For Shoes")   # shares 2 words only
        self.b[linked] = ("CRAWLED_NOT_INDEXED", [])
        self.db.execute("UPDATE perf SET gsc_at=?, bing_at=?", (iso(1), iso(1)))
        plan = {x["url"]: x for x in rc.prune_plan(self.db, S, self.b, {}, {linked: 3})}
        self.assertEqual(plan[linked]["decision"], "review")


class ExecutionRevalidationTests(unittest.TestCase):
    """An approval can be days old: everything is checked again immediately before the rule is written."""

    def setUp(self):
        self.db = new_db()
        self.url = add_page(self.db, "forgotten-post")
        self.db.execute("UPDATE audits SET checked_at=?, status=200, noindex=0, canonical_state='self', hops=0 WHERE url=?",
                        (iso(1), self.url))
        self.db.execute("INSERT INTO triage(url, site, bucket, flags) VALUES(?,?,?,?)", (self.url, S, "CRAWLED_NOT_INDEXED", ""))
        evidence(self.db)
        site_gates_pass(self.db)
        self.item = {"id": "a" * 16, "site": S, "url": self.url, "action": "noindex", "status": "approved"}

    def test_clean_evidence_passes(self):
        self.assertIsNone(rc.revalidate(self.db, self.item))

    def test_clicks_since_approval_stop_it(self):
        self.db.execute("UPDATE perf SET gsc_clicks=3 WHERE url=?", (self.url,))
        self.assertIn("clicks", rc.revalidate(self.db, self.item))

    def test_stale_evidence_stops_it(self):
        self.db.execute("UPDATE perf SET gsc_at=?, bing_at=?", (iso(30), iso(30)))
        self.assertIn("search data", rc.revalidate(self.db, self.item))

    def test_a_link_from_another_site_since_approval_stops_a_noindex(self):
        self.db.execute("INSERT INTO inbound_links(url, site, links, at) VALUES(?,?,?,?)", (self.url, S, 2, iso(1)))
        self.assertIn("links", rc.revalidate(self.db, self.item))

    def test_a_canonical_conflict_or_noindex_already_stops_it(self):
        self.db.execute("UPDATE audits SET canonical_state='other' WHERE url=?", (self.url,))
        self.assertIn("canonical", rc.revalidate(self.db, self.item))

    def test_now_indexed_stops_it(self):
        self.db.execute("UPDATE triage SET bucket='INDEXED' WHERE url=?", (self.url,))
        self.assertIn("indexed", rc.revalidate(self.db, self.item))

    def test_apply_reports_the_reason_and_writes_nothing(self):
        self.db.execute("UPDATE perf SET gsc_clicks=3 WHERE url=?", (self.url,))
        reports, wpc = [], type("W", (), {"ok": True})()
        with patch.object(prune, "_apply_one") as one, patch.object(prune, "install_helper", return_value=(True, "")):
            prune.apply(self.db, [self.item], {}, {S: wpc}, lambda *a: reports.append(a))
        one.assert_not_called()
        self.assertEqual(reports[-1][1], "failed")
        self.assertIn("evidence changed", reports[-1][2])


class SiteJudgmentTests(unittest.TestCase):
    def test_a_traffic_collapse_alone_is_not_a_site_wide_judgment(self):
        from engine import brain
        res = {S: {"recovery": {"visibility": {"google": {"state": "collapsed"}}}, "diagnosis": []}}
        self.assertEqual(brain.demoted_sites(res), set())
        res[S]["diagnosis"] = [("site", "Google has made a judgment about the whole site: 80% crawled, not indexed")]
        self.assertEqual(brain.demoted_sites(res), {S})


if __name__ == "__main__":
    unittest.main()
