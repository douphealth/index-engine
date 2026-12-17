"""portfolio-coord/1 (engine/portfolio_coord.py): this engine's claims in the format the sibling engines read
(douphealth/aeo-optimization aeo/coord.py parse_coord), and their claims read before spending inspection quota."""
import datetime as dt
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from engine import portfolio_coord as pc
from test_equity_v3 import S, U, new_db

UTC = dt.timezone.utc
NOW = dt.datetime(2026, 12, 11, 12, 0, tzinfo=UTC)


def at(days):
    return (NOW - dt.timedelta(days=days)).isoformat(timespec="seconds")


def seed(db):
    for p in ("a", "b", "c", "d"):
        db.execute("INSERT INTO urls(url, site, kind, in_sitemap) VALUES(?,?,?,1)", (U(p), S, "post"))
    db.executemany("INSERT INTO submissions(url, channel, submitted_at, lastmod, http_status) VALUES(?,?,?,?,?)", [
        (U("a"), "indexnow", at(2), None, 200), (U("a"), "indexnow", at(1), None, 202),
        (U("b"), "bing", at(3), None, 200), (U("c"), "bing", at(3), None, 429),       # refused: not a claim
        (U("d"), "indexnow", at(45), None, 200)])                                     # older than 30 days
    db.executemany("INSERT INTO gsc_history(url, inspected_at, coverage) VALUES(?,?,?)", [
        (U("a"), at(0), "Submitted and indexed"), (U("b"), at(5), "Crawled - currently not indexed")])
    db.execute("INSERT INTO link_ops(id, site, source, target, anchor, post_id, status, applied_at) "
               "VALUES('l1', ?, ?, ?, 'x', 42, 'applied', ?)", (S, U("c"), U("a"), at(1)))
    db.execute("INSERT INTO link_ops(id, site, source, target, anchor, post_id, status, applied_at) "
               "VALUES('l2', ?, ?, ?, 'x', 43, 'undone', ?)", (S, U("d"), U("a"), at(1)))


class Export(unittest.TestCase):
    def test_document_has_the_shape_the_siblings_parse(self):
        db = new_db()
        seed(db)
        doc = pc.build(db, S, today=NOW.date())
        self.assertEqual(doc["schema"], "portfolio-coord/1")
        self.assertEqual(doc["repo"], "douphealth/index-engine")
        self.assertEqual(doc["domain"], S)
        self.assertEqual(set(doc["covers"]), {"bing", "indexnow", "inspect", "edit"})
        got = {(c["kind"], c["url"], c["day"]) for c in doc["claims"]}
        self.assertEqual(got, {("indexnow", U("a"), at(1)[:10]), ("bing", U("b"), at(3)[:10]),
                               ("inspect", U("a"), at(0)[:10]), ("inspect", U("b"), at(5)[:10]),
                               ("edit", U("c"), at(1)[:10])})
        edit = next(c for c in doc["claims"] if c["kind"] == "edit")
        self.assertEqual(edit["post_id"], "42")
        self.assertEqual(doc["usage"]["indexnow"], {at(2)[:10]: 1, at(1)[:10]: 1})
        for c in doc["claims"]:
            self.assertTrue(set(c) <= {"kind", "url", "day", "detail", "post_id"})

    def test_dump_is_valid_json_one_claim_per_line_and_export_is_atomic(self):
        db = new_db()
        seed(db)
        with tempfile.TemporaryDirectory() as tmp:
            out = pc.export(db, [S], tmp, today=NOW.date())
            p = Path(tmp) / f"{S}.json"
            text = p.read_text(encoding="utf-8")
            self.assertEqual(json.loads(text), pc.build(db, S, today=NOW.date()))
            self.assertEqual(out, {S: 5})
            self.assertEqual(sum(1 for line in text.splitlines() if line.startswith('  {"')), 5)
            self.assertEqual(list(Path(tmp).glob("*.tmp")), [])

    def test_an_empty_site_still_publishes_a_file(self):
        doc = pc.build(new_db(), "empty.example", today=NOW.date())
        self.assertEqual(doc["claims"], [])
        self.assertEqual(json.loads(pc.dump(doc))["claims"], [])


def sibling_file(domain, claims, usage=None, schema="portfolio-coord/1", updated=None, **kw):
    d = {"schema": schema, "repo": "douphealth/aeo-optimization", "domain": domain, "updated": updated or NOW.date().isoformat(),
         "covers": ["inspect"], "usage": usage or {}, "claims": claims}
    d.update(kw)
    return json.dumps({k: v for k, v in d.items() if v is not None})


class Import(unittest.TestCase):
    def setUp(self):
        pc.reset_cache()
        self.addCleanup(pc.reset_cache)
        p = mock.patch.object(pc, "log")
        p.start()
        self.addCleanup(p.stop)

    def fetcher(self, files):
        def fetch(url):
            for repo, text in files.items():
                if f"/{repo}/" in url:
                    return (200, text) if isinstance(text, str) else text
            return 404, ""
        return fetch

    def test_skip_only_what_a_sibling_inspected_this_week_while_our_own_reading_is_fresh(self):
        db = new_db()
        db.executemany("INSERT INTO gsc_history(url, inspected_at, coverage) VALUES(?,?,?)",
                       [(U("a"), at(3), "x"), (U("b"), at(30), "x")])
        fetch = self.fetcher({"douphealth/aeo-optimization": sibling_file(S, [
            {"kind": "inspect", "url": U("a"), "day": at(2)[:10]},          # recent, our own reading fresh: skipped
            {"kind": "inspect", "url": U("b"), "day": at(2)[:10]},          # recent, our own reading stale: kept
            {"kind": "inspect", "url": U("c"), "day": at(9)[:10]},          # too old: kept
            {"kind": "inspect", "url": "https://other.example/a/", "day": at(1)[:10]},
        ], usage={"inspect": {NOW.date().isoformat(): 120}})})
        kept, used = pc.filter_inspections(db, S, [U("a"), U("b"), U("c")], fetch=fetch, now=NOW)
        self.assertEqual(kept, [U("b"), U("c")])
        self.assertEqual(used, 120)

    def test_unknown_or_foreign_files_skip_nothing(self):
        db = new_db()
        db.execute("INSERT INTO gsc_history(url, inspected_at, coverage) VALUES(?,?,?)", (U("a"), at(1), "x"))
        claim = [{"kind": "inspect", "url": U("a"), "day": at(1)[:10]}]
        for files in ({"douphealth/aeo-optimization": (500, "")},
                      {"douphealth/aeo-optimization": "{not json"},
                      {"douphealth/aeo-optimization": sibling_file(S, claim, schema="other/2")},
                      {"douphealth/aeo-optimization": sibling_file("other.example", claim)}):
            pc.reset_cache()
            kept, used = pc.filter_inspections(db, S, [U("a")], fetch=self.fetcher(files), now=NOW)
            self.assertEqual(kept, [U("a")], files)
            self.assertEqual(used, pc.UNKNOWN_HOLDBACK, "an unknown spend is held back, not read as zero")

    def test_a_file_naming_another_engine_or_too_old_is_unknown(self):
        claim = [{"kind": "inspect", "url": U("a"), "day": at(1)[:10]}]
        foreign = json.loads(sibling_file(S, claim))
        foreign["repo"] = "douphealth/amazon-optimization"
        stale = json.loads(sibling_file(S, claim))
        stale["updated"] = (dt.datetime.now(UTC) - dt.timedelta(days=pc.MAX_FILE_AGE_DAYS + 1)).date().isoformat()
        for doc in (foreign, stale):
            self.assertIsNone(pc.parse(json.dumps(doc), "douphealth/aeo-optimization", S))
        fresh = json.loads(sibling_file(S, claim))
        fresh["updated"] = dt.datetime.now(UTC).date().isoformat()
        self.assertIsNotNone(pc.parse(json.dumps(fresh), "douphealth/aeo-optimization", S))

    def test_fresh_pages_are_never_skipped_but_sibling_spend_still_counts(self):
        fetch = self.fetcher({"douphealth/aeo-optimization": sibling_file(S, [], usage={"inspect": {NOW.date().isoformat(): 40}}),
                              "douphealth/amazon-optimization": (500, "")})
        self.assertEqual(pc.sibling_spend(S, fetch=fetch, now=NOW), 40 + pc.UNKNOWN_HOLDBACK)

    def test_coordination_off_reads_nothing(self):
        with mock.patch.dict("os.environ", {"INDEX_ENGINE_COORDINATION": "off"}), \
                mock.patch.object(pc, "_http_get", side_effect=AssertionError("no network in tests")):
            self.assertEqual(pc.filter_inspections(new_db(), S, [U("a")]), ([U("a")], 0))

    def test_prefetch_reads_every_site_once_in_parallel_and_the_filters_then_read_nothing(self):
        import threading
        import time as _t
        seen, live, peak, lk = [], [0], [0], threading.Lock()

        def fetch(url):
            with lk:
                seen.append(url)
                live[0] += 1
                peak[0] = max(peak[0], live[0])
            _t.sleep(0.05)
            with lk:
                live[0] -= 1
            return 404, ""
        sites = [S, "b.example", "c.example"]
        t0 = _t.monotonic()
        self.assertEqual(pc.prefetch(sites, fetch=fetch, now=NOW), 3)
        self.assertLess(_t.monotonic() - t0, 0.05 * 9)              # less than 9 reads in turn (a busy PC adds latency)
        self.assertGreater(peak[0], 1)
        self.assertEqual(len(seen), 9)                              # 3 siblings x 3 sites, each once
        self.assertEqual(len(set(seen)), 9)
        with mock.patch.object(pc, "_http_get", side_effect=AssertionError("served from the cache")), \
                mock.patch.dict("os.environ", {"INDEX_ENGINE_COORDINATION": "enforce"}):
            self.assertEqual(pc.filter_inspections(new_db(), S, [U("a")], now=NOW), ([U("a")], 0))
            self.assertEqual(pc.prefetch(sites, now=NOW), 0)        # all cached: nothing read again

    def test_prefetch_with_a_real_publisher_does_not_deadlock(self):
        fetch = self.fetcher({"douphealth/aeo-optimization": sibling_file(S, [], usage={
            "inspect": {NOW.date().isoformat(): 57}})})
        original = pc._view

        def check_lock(dom, got, today):
            self.assertFalse(pc._lock.locked(), "_view re-enters the cache lock")
            return original(dom, got, today)

        with mock.patch.object(pc, "_view", side_effect=check_lock):
            self.assertEqual(pc.prefetch([S], fetch=fetch, now=NOW), 1)
        with mock.patch.object(pc, "_http_get", side_effect=AssertionError("use cache")), \
                mock.patch.dict("os.environ", {"INDEX_ENGINE_COORDINATION": "enforce"}):
            self.assertEqual(pc.sibling_spend(S, now=NOW), 57)

    def test_yesterdays_claims_reserve_todays_unknown_spend(self):
        fetch = self.fetcher({"douphealth/aeo-optimization": sibling_file(S, [
            {"kind": "inspect", "url": U("a"), "day": at(1)[:10]}], updated=at(1)[:10],
            usage={"inspect": {at(1)[:10]: 200}})})
        view = pc.sibling_view(S, fetch=fetch, now=NOW)
        self.assertEqual(view["inspected"], {U("a"): at(1)[:10]})
        self.assertEqual(pc._spend(view), pc.UNKNOWN_HOLDBACK)

    def test_bad_usage_shape_is_unknown_and_does_not_crash_prefetch(self):
        for usage in ({"inspect": 1}, {"inspect": {NOW.date().isoformat(): True}},
                      {"inspect": {NOW.date().isoformat(): -1}},
                      {"inspect": {"invalid": 5}}):
            raw = sibling_file(S, [], usage=usage)
            self.assertIsNone(pc.parse(raw, "douphealth/aeo-optimization", S, now=NOW))
            fetch = self.fetcher({"douphealth/aeo-optimization": raw})
            self.assertEqual(pc.sibling_spend(S, fetch=fetch, now=NOW), pc.UNKNOWN_HOLDBACK)

    def test_cache_never_carries_quota_across_utc_midnight(self):
        doc = sibling_file(S, [], usage={"inspect": {NOW.date().isoformat(): 57}})
        fetch = self.fetcher({"douphealth/aeo-optimization": doc})
        pc.prefetch([S], fetch=fetch, now=NOW)
        with mock.patch.object(pc, "_http_get", side_effect=fetch) as get, \
                mock.patch.dict("os.environ", {"INDEX_ENGINE_COORDINATION": "enforce"}):
            self.assertEqual(pc.sibling_spend(S, now=NOW), 57)
            self.assertEqual(pc.sibling_spend(S, now=NOW + dt.timedelta(days=1)), pc.UNKNOWN_HOLDBACK)
            self.assertEqual(get.call_count, len(pc.SIBLINGS))

    def test_spent_budget_leaves_siblings_unknown_and_skips_nothing(self):
        claim = [{"kind": "inspect", "url": U("a"), "day": at(1)[:10]}]
        fetch = self.fetcher({"douphealth/aeo-optimization": sibling_file(S, claim)})
        with mock.patch.object(pc, "BUDGET_S", 0.0):
            view = pc.sibling_view(S, fetch=fetch, now=NOW)
        self.assertEqual(view["inspected"], {})
        self.assertEqual(sorted(view["unknown"]), sorted(pc.SIBLINGS))

    def test_coordination_off_prefetches_nothing(self):
        with mock.patch.dict("os.environ", {"INDEX_ENGINE_COORDINATION": "off"}), \
                mock.patch.object(pc, "_http_get", side_effect=AssertionError("no network in tests")):
            self.assertEqual(pc.prefetch([S]), 0)

    def test_exact_key_matches_the_siblings(self):
        self.assertEqual(pc.exact_key("HTTPS://WWW.A.example/p/?x=1#f"), "https://www.a.example/p/?x=1")
        self.assertNotEqual(pc.exact_key("https://a.example/p"), pc.exact_key("https://a.example/p/"))




class Hardening(unittest.TestCase):
    """Missing, malformed or future timestamps, incomplete coverage and absent expected publishers make a sibling
    unknown (its spend held back, nothing skipped for it) instead of silently "nothing spent"."""

    def setUp(self):
        pc.reset_cache()
        self.addCleanup(pc.reset_cache)
        p = mock.patch.object(pc, "log")
        p.start()
        self.addCleanup(p.stop)

    def parse(self, **kw):
        return pc.parse(sibling_file(S, [{"kind": "inspect", "url": U("a"), "day": NOW.date().isoformat()}], **kw),
                        "douphealth/aeo-optimization", S, now=NOW)

    def test_timestamps(self):
        self.assertIsNotNone(self.parse())
        self.assertIsNone(self.parse(updated="garbage-date"))
        self.assertIsNone(self.parse(updated="2099-01-01"))
        self.assertIsNone(pc.parse(json.dumps({"schema": "portfolio-coord/1", "domain": S, "claims": []}),
                                   "douphealth/aeo-optimization", S, now=NOW))          # no `updated` at all

    def test_a_future_claim_is_ignored(self):
        got = pc.parse(sibling_file(S, [{"kind": "inspect", "url": U("a"), "day": "2099-01-01"},
                                        {"kind": "inspect", "url": U("b"), "day": "20xx-01-01"}]),
                       "douphealth/aeo-optimization", S, now=NOW)
        self.assertEqual(got["inspect"], {})

    def test_incomplete_coverage_is_unknown(self):
        self.assertIsNone(self.parse(acts=["inspect", "edit"], covers=["edit"]))
        self.assertIsNotNone(self.parse(acts=["edit"], covers=["edit"]))     # it does not inspect: nothing missing

    def test_an_expected_publisher_whose_file_disappears_is_unknown(self):
        db = new_db()
        ok = sibling_file(S, [], usage={"inspect": {NOW.date().isoformat(): 5}})
        files = {"douphealth/aeo-optimization": ok}

        def fetch(url):
            for repo, text in files.items():
                if f"/{repo}/" in url:
                    return 200, text
            return 404, ""
        self.assertEqual(pc.filter_inspections(db, S, [U("a")], fetch=fetch, now=NOW)[1], 5)
        pc.reset_cache()                                    # a new process: the memory comes from the database
        files.clear()
        self.assertEqual(pc.filter_inspections(db, S, [U("a")], fetch=fetch, now=NOW)[1], pc.UNKNOWN_HOLDBACK)
        pc.reset_cache()
        new = new_db()                                      # never seen publishing: a 404 is "nothing to coordinate"
        self.assertEqual(pc.filter_inspections(new, S, [U("a")], fetch=fetch, now=NOW)[1], 0)


if __name__ == "__main__":
    unittest.main()
