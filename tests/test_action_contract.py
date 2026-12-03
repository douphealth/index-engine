"""engine/actioncards.py: the decision validator, the verification of the engine's changes, evidence times and the
revenue check (v3 shared contracts, sections 3 and 5)."""
import datetime as dt
import sqlite3
import unittest

from engine import actioncards, config, publish, store

SITE = config.SITES[0] if "gearuptofit.com" not in config.SITES[:1] else config.SITES[1]
OTHER = next(s for s in config.SITES if s not in (SITE, "gearuptofit.com"))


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


def day(n, hour=8):
    """ISO time n days after day 0 (ten days ago, so inside the 30-day window)."""
    base = dt.datetime.now(dt.timezone.utc).replace(hour=hour, minute=0, second=0, microsecond=0) - dt.timedelta(days=10)
    return (base + dt.timedelta(days=n)).isoformat()


def rows_by(ver, kind):
    cols = ver["cols"]
    return [dict(zip(cols, r)) for r in ver["rows"] if r[0] == kind]


class Verification(unittest.TestCase):
    def setUp(self):
        self.db = memory_db()

    def inspect(self, url, at, verdict, coverage, crawled=None):
        """An inspection at `at` that reports Google's last crawl at `crawled` (by default an hour before it)."""
        crawled = crawled or (dt.datetime.fromisoformat(at) - dt.timedelta(hours=1)).isoformat()
        self.db.execute("INSERT OR REPLACE INTO gsc(url, inspected_at, verdict, coverage, last_crawl) VALUES(?,?,?,?,?)",
                        (url, at, verdict, coverage, crawled))

    def test_a_link_inspected_before_it_went_in_has_no_inspection_after_it(self):
        target = f"https://{SITE}/t/"
        self.db.execute("INSERT INTO link_ops(id, site, source, target, status, applied_at, result) VALUES(?,?,?,?,?,?,?)",
                        ("a" * 16, SITE, f"https://{SITE}/s/", target, "applied", day(0), "applied; visible to visitors"))
        self.inspect(target, day(-1), "NEUTRAL", "Crawled - currently not indexed")
        row = rows_by(actioncards.verification(self.db), "link")[0]
        self.assertEqual((row["id"], row["site"], row["url"], row["status"], row["live"]), ("a" * 16, SITE, target, "applied", 1))
        self.assertEqual((row["inspected_at"], row["google"]), (None, None), "Google's verdict from before the change")
        self.inspect(target, day(3), "PASS", "Submitted and indexed")
        row = rows_by(actioncards.verification(self.db), "link")[0]
        self.assertEqual((row["inspected_at"], row["google"]), (day(3), "indexed"))

    def test_an_inspection_after_the_change_that_reports_an_older_crawl_says_nothing_about_it(self):
        """EC5: an inspection returns the state of Google's last crawl. A cleanup applied at 15:30 and inspected at
        15:32, whose last crawl was months before, read as 'not indexed in a later inspection' (and a link as verified)."""
        for cid, crawled in (("before", day(-150)), ("never", ""), ("none", None), ("after", day(1, 12))):
            url = f"https://{SITE}/{cid}/"
            self.db.execute("INSERT INTO cleanup_ops(id, site, url, status, applied_at, result) VALUES(?,?,?,?,?,?)",
                            (cid, SITE, url, "applied", day(1), "gone from the live page"))
            self.db.execute("INSERT INTO gsc(url, inspected_at, verdict, coverage, last_crawl) VALUES(?,?,?,?,?)",
                            (url, day(2), "PASS", "Submitted and indexed", crawled))
        self.db.execute("INSERT INTO owner_state(url, site, requested_at) VALUES(?,?,?)", (f"https://{SITE}/before/", SITE, day(1)))
        rows = {r["id"]: (r["inspected_at"], r["google"]) for r in rows_by(actioncards.verification(self.db), "cleanup")}
        self.assertEqual(rows, {"before": (None, None), "never": (None, None), "none": (None, None),
                                "after": (day(2), "indexed")})
        req = rows_by(actioncards.verification(self.db), "request")[0]
        self.assertEqual((req["inspected_at"], req["google"]), (None, None), "a request is judged the same way")

    def test_cleanup_results_map_to_live_seen_unknown_and_not_yet(self):
        for cid, result in (("c1", "cut 2 sections; gone from the live page"),
                            ("c2", "cut 1 section; the live page could not be checked"),
                            ("c3", "cut 1 section; the cached copy still shows it")):
            self.db.execute("INSERT INTO cleanup_ops(id, site, url, status, applied_at, result) VALUES(?,?,?,?,?,?)",
                            (cid, SITE, f"https://{SITE}/{cid}/", "applied", day(1), result))
        live = {r["id"]: r["live"] for r in rows_by(actioncards.verification(self.db), "cleanup")}
        self.assertEqual(live, {"c1": 1, "c2": None, "c3": 0})

    def test_prunes_carry_their_verified_flag_and_noindex_coverage_reads_noindex(self):
        for pid, verified in (("p1", 1), ("p2", 0)):
            url = f"https://{SITE}/{pid}/"
            self.db.execute("INSERT INTO prune_ops(id, site, url, action, status, applied_at, verified) VALUES(?,?,?,?,?,?,?)",
                            (pid, SITE, url, "noindex", "applied", day(0), verified))
        self.inspect(f"https://{SITE}/p1/", day(2), "FAIL", "Excluded by 'noindex' tag")
        rows = {r["id"]: r for r in rows_by(actioncards.verification(self.db), "prune")}
        self.assertEqual((rows["p1"]["live"], rows["p2"]["live"]), (1, 0))
        self.assertEqual((rows["p1"]["google"], rows["p2"]["google"]), ("noindex", None))

    def test_requests_old_changes_and_the_cap(self):
        self.db.execute("INSERT INTO owner_state(url, site, requested_at) VALUES(?,?,?)", (f"https://{SITE}/r/", SITE, day(2, 9)))
        self.db.execute("INSERT INTO owner_state(url, site, ignored) VALUES(?,?,1)", (f"https://{SITE}/i/", SITE))
        self.db.execute("INSERT INTO link_ops(id, site, target, status, applied_at) VALUES('old', ?, ?, 'applied', ?)",
                        (SITE, f"https://{SITE}/o/", day(-200)))
        for i in range(5):
            self.db.execute("INSERT INTO link_ops(id, site, target, status, applied_at) VALUES(?, ?, ?, 'applied', ?)",
                            (f"l{i}", SITE, f"https://{SITE}/l{i}/", day(i)))
        ver = actioncards.verification(self.db)
        self.assertEqual(ver["cols"], actioncards.VERIFICATION_COLS)
        self.assertEqual(rows_by(ver, "request")[0]["id"], None)
        self.assertEqual(rows_by(ver, "request")[0]["status"], "requested")
        self.assertNotIn("old", [r[1] for r in ver["rows"]])
        self.assertEqual(len(ver["rows"]), 6)
        capped = actioncards.verification(self.db, cap=3)
        self.assertEqual([r[1] for r in capped["rows"]], ["l4", "l3", None])     # newest first

    def test_the_summary_keeps_the_last_30_days_and_at_most_400_changes(self):
        """PF3: 120 days and 3,000 rows put 97 KB in every summary on 3 Dec 2026, growing ~25 rows a day to ~588 KB."""
        now = dt.datetime.now(dt.timezone.utc)
        for i, days in enumerate((29, 31, 60)):
            self.db.execute("INSERT INTO link_ops(id, site, target, status, applied_at) VALUES(?, ?, ?, 'applied', ?)",
                            (f"d{days}", SITE, f"https://{SITE}/d{i}/", (now - dt.timedelta(days=days)).isoformat()))
        self.assertEqual([r[1] for r in actioncards.verification(self.db)["rows"]], ["d29"])
        for i in range(450):
            self.db.execute("INSERT INTO cleanup_ops(id, site, url, status, applied_at) VALUES(?, ?, ?, 'applied', ?)",
                            (f"c{i:03d}", SITE, f"https://{SITE}/c{i}/", (now - dt.timedelta(minutes=i + 1)).isoformat()))
        rows = actioncards.verification(self.db)["rows"]
        self.assertEqual(len(rows), 400)
        self.assertEqual((rows[0][1], rows[-1][1]), ("c000", "c399"), "the newest 400")

    def test_a_change_google_judged_keeps_its_row_past_30_days_and_ahead_of_the_cap(self):
        """PF3 follow-up: a change's card reads 'verified' only from its row, so the rows Google judged after the change
        stay for 120 days and go in before the cap fills. The 30 days and the cap cut rows with no verdict yet, whose
        card reads the same without them (awaiting or overdue, from its own applied date). On the audit DB 463 changes
        fell in 30 days, so a plain newest-400 cut dropped judged ones, and 6 verified links were 30-40 days old."""
        now = dt.datetime.now(dt.timezone.utc)

        def ago(days=0, minutes=0):
            return (now - dt.timedelta(days=days, minutes=minutes)).isoformat()
        for lid, days in (("seen40", 40), ("seen130", 130), ("plain40", 40)):
            url = f"https://{SITE}/{lid}/"
            self.db.execute("INSERT INTO link_ops(id, site, target, status, applied_at) VALUES(?, ?, ?, 'applied', ?)",
                            (lid, SITE, url, ago(days)))
            if lid.startswith("seen"):
                self.inspect(url, ago(days - 5), "PASS", "Submitted and indexed")
        for i in range(5):
            self.db.execute("INSERT INTO cleanup_ops(id, site, url, status, applied_at) VALUES(?, ?, ?, 'applied', ?)",
                            (f"c{i}", SITE, f"https://{SITE}/c{i}/", ago(minutes=i + 1)))
        self.assertEqual([r[1] for r in actioncards.verification(self.db)["rows"]], ["c0", "c1", "c2", "c3", "c4", "seen40"])
        rows = actioncards.verification(self.db, cap=4)["rows"]
        self.assertEqual([r[1] for r in rows], ["c0", "c1", "c2", "seen40"], "newest first; the cap cut c3 and c4")
        self.assertEqual(dict(zip(actioncards.VERIFICATION_COLS, rows[-1]))["google"], "indexed")


def decision(**kw):
    d = {"id": f"diagnose:{SITE}:thin-pages", "producer": "diagnose", "kind": "content", "tier": 2, "site": SITE,
         "url": f"https://{SITE}/page/", "title": "Expand 12 thin pages", "why": "Google crawled them and left them out.",
         "evidence": [{"label": "Pages", "value": "12", "source": "gsc_inspection", "at": "2026-12-01T08:00:00+00:00",
                       "href": "#/pages"}],
         "impact": {"value": 4, "unit": "pages_indexed", "low": 2, "high": 6, "confidence": "medium",
                    "basis": "Share of expanded pages indexed within 28 days"},
         "revenue": None, "effort_minutes": 90, "risk": "low", "reversible": True, "execution": "manual",
         "queue_ids": [], "href": "#/pages", "owner_only": False}
    d.update(kw)
    return d


class Decisions(unittest.TestCase):
    def clean(self, *items, disabled=()):
        return actioncards.clean(list(items), config.SITES, disabled)

    def test_a_valid_decision_passes_with_only_contract_fields(self):
        out = self.clean(decision(extra="dropped"))
        self.assertEqual(len(out), 1)
        self.assertNotIn("extra", out[0])
        self.assertEqual(out[0]["impact"]["confidence"], "medium")

    def test_items_that_break_the_contract_are_left_out(self):
        bad = [decision(site=OTHER, id=f"diagnose:{OTHER}:x"),                        # a disabled site
               decision(url="https://elsewhere.example/page/"),                         # another site's page
               decision(impact={"value": 3, "unit": "dollars", "confidence": "low", "basis": "b"}),
               decision(evidence=[{"label": "x", "value": "y", "source": "rumour", "at": None, "href": None}]),
               decision(title="x" * 2048),
               decision(id="keywords:other:x"), decision(kind="magic"), decision(tier=0), decision(evidence=[]),
               decision(url="http://" + SITE + "/page/"), decision(execution="delete_everything"),
               decision(impact={"value": 3, "unit": "clicks_28d", "confidence": "low"})]     # no basis for a value
        self.assertEqual(len(self.clean(decision(), disabled=(OTHER,))), 1)
        self.assertEqual(len(self.clean(decision(site=OTHER, id=f"diagnose:{OTHER}:x", url=None))), 1)
        for d in bad:
            with self.subTest(d=d):
                self.assertEqual(self.clean(d, disabled=(OTHER,)), [])

    def test_high_confidence_needs_a_holdout_and_revenue_needs_owner_data(self):
        high = {"value": 9, "unit": "clicks_28d", "low": 5, "high": 12, "confidence": "high", "basis": "Holdout"}
        money = {"value": 120.0, "currency": "EUR", "period": "28d", "basis": "Owner's shop export"}
        plain = self.clean(decision(impact=high, revenue=money))[0]
        self.assertEqual(plain["impact"]["confidence"], "medium")
        self.assertIsNone(plain["revenue"])
        backed = decision(impact=high, revenue=money, evidence=[
            {"label": "Holdout", "value": "+9 clicks", "source": "holdout", "at": "2026-12-01T00:00:00+00:00", "href": None},
            {"label": "Shop", "value": "EUR 4,100", "source": "owner_revenue", "at": "2026-11-30T00:00:00+00:00", "href": None}])
        kept = self.clean(backed)[0]
        self.assertEqual(kept["impact"]["confidence"], "high")
        self.assertEqual(kept["revenue"], money)
        undated = decision(revenue=money, evidence=[
            {"label": "Shop", "value": "EUR 4,100", "source": "owner_revenue", "at": None, "href": None}])
        self.assertIsNone(self.clean(undated)[0]["revenue"])

    def test_gearuptofit_is_always_owner_only(self):
        d = decision(id="aeo:gearuptofit.com:faq", producer="aeo", site="gearuptofit.com",
                     url="https://gearuptofit.com/x/", owner_only=False)
        self.assertIs(self.clean(d)[0]["owner_only"], True)
        self.assertIs(self.clean(decision())[0]["owner_only"], False)

    def test_one_per_id_by_tier_then_impact_and_capped(self):
        items = [decision(id=f"diagnose:{SITE}:n{i}", tier=1 + i % 3,
                          impact={"value": i, "unit": "clicks_28d", "confidence": "low", "basis": "b"}) for i in range(320)]
        items.append(decision(id=f"diagnose:{SITE}:n0", title="a duplicate"))
        out = self.clean(*items)
        self.assertEqual(len(out), actioncards.MAX_DECISIONS)
        self.assertEqual(len({d["id"] for d in out}), len(out))
        self.assertEqual([d["tier"] for d in out[:3]], [1, 1, 1])
        self.assertEqual(out[0]["impact"]["value"], 318)
        self.assertNotEqual(next(d for d in out if d["id"].endswith(":n0"))["title"], "a duplicate")
        self.assertEqual(self.clean(None), [])


class Revenue(unittest.TestCase):
    def test_an_ok_value_without_sources_or_currency_is_unknown_and_has_no_money(self):
        ok = {"state": "ok", "currency": "EUR", "per_click": 0.42, "lo": 0.3, "hi": 0.55, "revenue": 840.0, "orders": 21,
              "clicks": 2000, "window": {"start": "2026-09-01", "end": "2026-11-30"},
              "sources": [{"source": "shop_csv", "import_id": "imp1"}], "rho": 0.4, "why": None}
        out = actioncards.clean_revenue({"imports": [{"id": "imp1"}], "ga4": {}, "sites": {
            "a.com": ok, "b.com": dict(ok, sources=[]), "c.com": dict(ok, currency=None),
            "d.com": dict(ok, per_click=float("nan")), "e.com": dict(ok, state="made_up"),
            "f.com": {"state": "too_little_traffic", "per_click": 1.0, "clicks": 12}}})
        self.assertEqual(out["folder"], "Index-Engine-Revenue")
        self.assertEqual(out["sites"]["a.com"], ok)
        for site in ("b.com", "c.com", "d.com", "e.com", "f.com"):
            v = out["sites"][site]
            self.assertIn(v["state"], ("unknown", "too_little_traffic"), site)
            self.assertEqual([v.get(k) for k in ("per_click", "lo", "hi", "revenue")], [None] * 4, site)
        self.assertEqual(out["sites"]["b.com"]["state"], "unknown")
        self.assertIsNone(actioncards.clean_revenue(None))


class BuildCarriesTheContract(unittest.TestCase):
    def setUp(self):
        self.db = memory_db()
        self.url = f"https://{SITE}/page/"
        self.db.execute("INSERT INTO urls(url, site, kind, in_sitemap) VALUES(?,?,?,?)", (self.url, SITE, "post", 1))
        self.db.execute("INSERT INTO triage(url, site, bucket, value) VALUES(?,?,?,?)", (self.url, SITE, "CRAWLED_NOT_INDEXED", 5))
        self.db.execute("INSERT INTO audits(url, checked_at, status) VALUES(?,?,200)", (self.url, "2026-11-20T08:00:00+00:00"))
        self.db.execute("INSERT INTO gsc(url, inspected_at, verdict, coverage) VALUES(?,?,?,?)",
                        (self.url, "2026-11-01T08:00:00+00:00", "NEUTRAL", "Crawled - currently not indexed"))
        self.db.execute("INSERT INTO perf(url, site, gsc_clicks, gsc_at) VALUES(?,?,?,?)", (self.url, SITE, 3, "2026-11-29"))
        self.results = {SITE: {"meta": {}, "snapshot": {"total": 1, "bing_earners": 0}, "counts": {},
                               "diagnosis": [], "plan": [], "dups": {}, "manual": [
                                   {"url": self.url, "bucket": "CRAWLED_NOT_INDEXED", "value": 5}]}}

    def test_actions_requests_sites_decisions_and_verification(self):
        intel = {"actions": [{"url": self.url, "action": "request_index", "site": SITE},
                             {"url": f"https://{SITE}/unknown/", "action": "add_links", "site": SITE}],
                 "decisions": [decision(), decision(title="")]}
        summary, _, _ = publish.build(self.db, self.results, "2026-12-03T12:00:00+00:00", {}, (), intel)
        want = {"inspection": "2026-11-01T08:00:00+00:00", "audit": "2026-11-20T08:00:00+00:00", "gsc": "2026-11-29",
                "bing": None}
        self.assertEqual(summary["actions"][0]["evidence_at"], want)
        self.assertEqual(summary["actions"][1]["evidence_at"], {"inspection": None, "audit": None, "gsc": None, "bing": None})
        self.assertEqual(summary["requests"][0]["evidence_at"], want)
        fresh = summary["sites"][0]["freshness"]
        self.assertEqual(fresh, {"gsc_at": "2026-11-29", "bing_at": None, "audit_at": "2026-11-20T08:00:00+00:00",
                                 "inspection_none": 0, "inspection_over_14d": 1})
        self.assertEqual(summary["decisions_schema"], 1)
        self.assertEqual([d["id"] for d in summary["decisions"]], [f"diagnose:{SITE}:thin-pages"])
        self.assertEqual(summary["verification"]["cols"], ["kind", "id", "site", "url", "applied_at", "status", "live",
                                                           "inspected_at", "google"])
        self.assertIsNone(summary["ranked"])
        self.assertIsNone(summary["revenue"])


if __name__ == "__main__":
    unittest.main()
