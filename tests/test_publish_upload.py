"""publish.push: one failed upload never stops the others, each run keeps its own log, unchanged site tables are not
sent again, and the summary says when the last real full run happened."""
import gzip
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

from engine import publish, store
from engine.dashboard import Dashboard, HTTPStatusError

from test_dashboard_client import FakeResp, FakeSession

SITES = ("a.com", "b.com", "c.com")


class FakeDash:
    """Records the keys it was given; raises for the keys in fail (an exception instance or class per key)."""

    def __init__(self, fail=None):
        self.keys, self.bodies, self.fail = [], {}, dict(fail or {})

    def put(self, key, body):
        self.keys.append(key)
        if key in self.fail:
            raise self.fail[key]
        self.bodies[key] = body
        return {"ok": True}

    def put_log(self, run_id, text):
        return self.put(f"log:{int(run_id)}", text)


def results_for(sites):
    return {s: {"meta": {"gsc_property": f"sc-domain:{s}", "bing_site": f"https://{s}/"},
                "snapshot": {"total": 2, "bing_earners": 0}, "counts": {"INDEXED": 1, "CRAWLED_NOT_INDEXED": 1},
                "diagnosis": [], "plan": [], "dups": {}, "manual": []} for s in sites}


def diagnose(db):
    """What engine/diagnose.py leaves in triage: one page per site not confirmed indexed, with its evidence."""
    db.execute("UPDATE triage SET cls='indexed_ok', cause='INDEXED_CONFIRMED', confidence='high' WHERE bucket='INDEXED'")
    db.execute("UPDATE triage SET cls='content', cause='THIN_CONTENT', confidence='medium', cause_action='Expand it', "
               "evidence=?, fresh=? WHERE bucket!='INDEXED'",
               (json.dumps([{"src": "audit", "at": "2026-11-29T08:00:00+00:00", "fact": "120 words", "dir": "-"}]),
                json.dumps({"audit": 1})))
    db.commit()


class PushTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = store.connect(Path(self.tmp.name) / "state.db")
        for s in SITES:
            for path, bucket in (("/one/", "INDEXED"), ("/two/", "CRAWLED_NOT_INDEXED")):
                url = f"https://{s}{path}"
                self.db.execute("INSERT INTO urls(url,site,kind,in_sitemap) VALUES(?,?,?,?)", (url, s, "post", 1))
                self.db.execute("INSERT INTO triage(url,site,bucket,value) VALUES(?,?,?,?)", (url, s, bucket, 1))
        self.db.commit()
        self.results = results_for(SITES)

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def push(self, dash, at="2026-11-30T10:00:00+00:00", **kw):
        kw.setdefault("submitted", {})
        submitted = kw.pop("submitted")
        disabled = kw.pop("disabled", ())
        return publish.push(dash, self.db, self.results, at, submitted, "the log", disabled, None, **kw)

    def test_one_failed_site_table_does_not_stop_the_others_or_the_summary(self):
        dash = FakeDash(fail={"site:b.com": RuntimeError("SSLEOFError")})
        run_summary, failed = self.push(dash)
        self.assertEqual(failed, ["site:b.com"])
        self.assertIn("site:c.com", dash.keys)
        self.assertEqual([k for k in dash.keys if k in ("summary",)], ["summary"])
        self.assertGreater(dash.keys.index("summary"), dash.keys.index("site:c.com"))
        self.assertEqual(run_summary["totals"]["urls"], 6)
        self.assertNotIn("site:b.com:prune", dash.keys)       # a failed table's parts wait with it

    def test_a_failed_summary_is_reported_too(self):
        dash = FakeDash(fail={"summary": RuntimeError("HTTP 500")})
        _, failed = self.push(dash)
        self.assertEqual(failed, ["summary"])

    def test_a_fresh_upload_puts_its_own_log_and_never_the_daily_one(self):
        dash = FakeDash()
        self.push(dash, run_id=123, full=False)
        self.assertIn("log:123", dash.keys)
        self.assertNotIn("log", dash.keys)
        dash = FakeDash()
        self.push(dash, run_id=124, full=True)
        self.assertIn("log:124", dash.keys)
        self.assertIn("log", dash.keys)
        self.assertGreater(dash.keys.index("log:124"), dash.keys.index("summary"))

    def test_no_run_id_no_run_log(self):
        dash = FakeDash()
        self.push(dash, full=True)
        self.assertNotIn("log:", " ".join(k for k in dash.keys if k.startswith("log:")))
        self.assertIn("log", dash.keys)

    def test_full_run_at_is_carried_forward_across_a_quick_upload(self):
        self.db.execute("INSERT INTO local_runs(started_at, status, trigger) VALUES(?, 'running', 'schedule')",
                        ("2026-11-30T08:30:00+00:00",))
        dash = FakeDash()
        self.push(dash, at="2026-11-30T09:00:00+00:00", full=True, run_id=1)
        self.assertEqual(dash.bodies["summary"]["full_run_at"], "2026-11-30T09:00:00+00:00")
        self.assertEqual(dash.bodies["summary"]["full_run_trigger"], "schedule")
        self.push(dash, at="2026-11-30T13:01:00+00:00", full=False, run_id=2)
        summary = dash.bodies["summary"]
        self.assertEqual(summary["generated_at"], "2026-11-30T13:01:00+00:00")
        self.assertEqual(summary["full_run_at"], "2026-11-30T09:00:00+00:00")
        self.assertEqual(store.get_meta(self.db, "__engine__")["full_run_at"], "2026-11-30T09:00:00+00:00")

    def test_a_publish_reupload_is_not_a_full_run(self):
        dash = FakeDash()
        self.push(dash, at="2026-11-30T09:00:00+00:00", full=True, trigger="schedule")
        self.push(dash, at="2026-11-30T15:00:00+00:00", full=True, trigger="publish")
        self.assertEqual(dash.bodies["summary"]["full_run_at"], "2026-11-30T09:00:00+00:00")

    def test_without_a_stored_value_the_last_ok_full_run_is_used(self):
        self.db.executemany("INSERT INTO local_runs(started_at, finished_at, status, trigger) VALUES(?,?,?,?)",
                            [("2026-11-29T08:30:00+00:00", "2026-11-29T09:10:00+00:00", "ok", "schedule"),
                             ("2026-11-29T13:00:00+00:00", "2026-11-29T13:02:00+00:00", "ok", "fresh"),
                             ("2026-11-30T08:30:00+00:00", None, "running", "schedule")])
        dash = FakeDash()
        self.push(dash, full=False)
        self.assertEqual(dash.bodies["summary"]["full_run_at"], "2026-11-29T09:10:00+00:00")

    def test_submitted_by_site_matches_the_input(self):
        submitted = {"a.com": {"indexnow": 4, "bing": 2}, "c.com": {"google_sitemap": 1}}
        run_summary, _ = self.push(FakeDash(), submitted=submitted)
        self.assertEqual(run_summary["submitted_by_site"], submitted)
        self.assertEqual(run_summary["totals"]["submitted"], 7)
        self.assertEqual(run_summary["sites"]["a.com"]["indexed"], 1)

    def test_run_totals_leave_out_a_disabled_site(self):
        run_summary, _ = self.push(FakeDash(), disabled=("b.com",))
        totals = run_summary["totals"]
        self.assertEqual((totals["urls"], totals["indexed"], totals["known"]), (4, 2, 4))
        self.assertEqual(totals["excluded_sites"], [{"site": "b.com", "urls": 2}])
        self.assertTrue(run_summary["sites"]["b.com"]["disabled"])

    def test_each_site_also_gets_its_parts(self):
        dash = FakeDash()
        self.push(dash)
        for part in publish.BASE_PARTS:
            self.assertIn(f"site:a.com:{part}", dash.keys)
        self.assertNotIn("site:a.com:diagnosis", dash.keys)        # nothing diagnosed yet
        self.assertNotIn("site:a.com:aeo", dash.keys)
        crawl_part = dash.bodies["site:a.com:crawl"]
        self.assertEqual(crawl_part["cols"], publish.CRAWL_PART_COLS)
        self.assertEqual(len(crawl_part["rows"]), 2)
        self.assertEqual(crawl_part["generated_at"], dash.bodies["site:a.com"]["generated_at"])
        self.assertIn("traffic_series", dash.bodies["site:a.com:revival"])
        self.assertIn("prune", dash.bodies["site:a.com:prune"])

    def test_an_older_dashboard_that_refuses_parts_and_run_logs_is_not_a_failure(self):
        refused = HTTPStatusError("PUT -> HTTP 400: invalid key", 400)
        fail = {"site:a.com:prune": refused, "log:9": refused}
        dash = FakeDash(fail=fail)
        _, failed = self.push(dash, run_id=9, full=True)
        self.assertEqual(failed, [])
        self.assertEqual([k for k in dash.keys if k.count(":") == 2], ["site:a.com:prune"])   # tried once, then not
        self.assertIn("summary", dash.keys)
        self.assertIn("log", dash.keys)

    def test_a_dashboard_that_refuses_a_newer_part_still_gets_the_others(self):
        diagnose(self.db)
        for s in SITES:
            self.results[s]["aeo"] = {"version": "aeo-1", "summary": {"version": "aeo-1"}}
        refused = HTTPStatusError("PUT -> HTTP 400: invalid key", 400)
        dash = FakeDash(fail={"site:a.com:diagnosis": refused})
        _, failed = self.push(dash)
        self.assertEqual(failed, [])
        parts = [k for k in dash.keys if k.count(":") == 2]
        self.assertEqual([k for k in parts if k.endswith(":diagnosis")], ["site:a.com:diagnosis"])   # tried once, then not
        for s in SITES:
            for part in publish.BASE_PARTS + ("aeo",):
                self.assertIn(f"site:{s}:{part}", parts)
        self.assertNotIn("_diagnosis", dash.bodies["site:b.com"])

    def test_a_dashboard_that_is_down_costs_three_tries_and_the_summary(self):
        down = requests.ConnectionError("down")
        dash = FakeDash(fail={k: down for k in ("site:a.com", "site:b.com", "site:c.com", "summary", "log", "log:5")})
        with patch.object(publish, "BREAK_AFTER", 2):
            _, failed = self.push(dash, run_id=5, full=True)
        self.assertEqual(dash.keys, ["site:a.com", "site:b.com", "summary"])
        self.assertEqual(failed, ["site:a.com", "site:b.com", "site:c.com", "summary", "log"])


class ContentAddressedUploadTests(unittest.TestCase):
    """The real client with a fake HTTP session: two identical uploads send each site table once."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = store.connect(Path(self.tmp.name) / "state.db")
        for s in SITES:
            url = f"https://{s}/one/"
            self.db.execute("INSERT INTO urls(url,site,kind,in_sitemap) VALUES(?,?,?,?)", (url, s, "post", 1))
            self.db.execute("INSERT INTO triage(url,site,bucket,value) VALUES(?,?,?,?)", (url, s, "INDEXED", 1))
        self.db.commit()
        self.dash = Dashboard("https://dash.example.workers.dev", "test-token-abcdef")
        self.dash.s = FakeSession()

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def summaries(self):
        return [json.loads(gzip.decompress(kw["data"])) for m, u, kw in self.dash.s.calls if u.endswith("/summary")]

    def test_identical_tables_are_put_once_and_the_summary_twice(self):
        results = results_for(SITES)
        publish.push(self.dash, self.db, results, "2026-11-30T13:00:00+00:00", {}, "log one", run_id=1)
        publish.push(self.dash, self.db, results, "2026-11-30T13:10:00+00:00", {}, "log two", run_id=2)
        keys = self.dash.s.keys()
        for s in SITES:
            self.assertEqual(keys.count(f"site:{s}"), 1, s)
            for part in publish.BASE_PARTS:
                self.assertEqual(keys.count(f"site:{s}:{part}"), 1)
        self.assertEqual(keys.count("summary"), 2)
        self.assertEqual((keys.count("log:1"), keys.count("log:2")), (1, 1))
        second = self.summaries()[1]
        self.assertEqual(second["generated_at"], "2026-11-30T13:10:00+00:00")
        self.assertEqual({s["table_at"] for s in second["sites"]}, {"2026-11-30T13:00:00+00:00"})

    def test_the_diagnosis_and_aeo_parts_are_sent_once_while_unchanged(self):
        for s in SITES:
            url = f"https://{s}/two/"
            self.db.execute("INSERT INTO urls(url,site,kind,in_sitemap) VALUES(?,?,?,?)", (url, s, "post", 1))
            self.db.execute("INSERT INTO triage(url,site,bucket,value) VALUES(?,?,?,?)", (url, s, "CRAWLED_NOT_INDEXED", 1))
        diagnose(self.db)
        results = results_for(SITES)
        for s in SITES:
            results[s]["aeo"] = {"version": "aeo-1", "summary": {"version": "aeo-1", "median": 40}}
        publish.push(self.dash, self.db, results, "2026-11-30T13:00:00+00:00", {}, "")
        publish.push(self.dash, self.db, results, "2026-11-30T13:10:00+00:00", {}, "")
        keys = self.dash.s.keys()
        for s in SITES:
            self.assertEqual((keys.count(f"site:{s}:diagnosis"), keys.count(f"site:{s}:aeo")), (1, 1), s)
        self.db.execute("UPDATE triage SET evidence='[]' WHERE site='b.com'")
        publish.push(self.dash, self.db, results, "2026-11-30T13:20:00+00:00", {}, "")
        keys = self.dash.s.keys()
        self.assertEqual([keys.count(f"site:{s}:diagnosis") for s in SITES], [1, 2, 1])

    def test_a_site_whose_diagnosis_part_went_away_gets_an_empty_one(self):
        """WD-P1: a part was only sent when non-empty and never removed, so a site whose pages are now all confirmed
        indexed (or whose diagnosis failed this run) kept showing the evidence of an older upload."""
        results = results_for(SITES)
        publish.push(self.dash, self.db, results, "2026-11-30T12:50:00+00:00", {}, "")
        self.assertFalse([k for k in self.dash.s.keys() if k.endswith(":diagnosis")], "never sent: nothing to empty")
        for s in SITES:
            url = f"https://{s}/two/"
            self.db.execute("INSERT INTO urls(url,site,kind,in_sitemap) VALUES(?,?,?,?)", (url, s, "post", 1))
            self.db.execute("INSERT INTO triage(url,site,bucket,value) VALUES(?,?,?,?)", (url, s, "CRAWLED_NOT_INDEXED", 1))
        diagnose(self.db)
        publish.push(self.dash, self.db, results, "2026-11-30T13:00:00+00:00", {}, "")
        self.db.execute("UPDATE triage SET cls='indexed_ok', cause='INDEXED_CONFIRMED' WHERE site='b.com'")
        publish.push(self.dash, self.db, results, "2026-11-30T13:10:00+00:00", {}, "")
        sent = [(u.rsplit("/", 1)[-1], json.loads(gzip.decompress(kw["data"]))) for m, u, kw in self.dash.s.calls
                if u.endswith(":diagnosis")]
        self.assertEqual([k for k, _ in sent], ["site:a.com:diagnosis", "site:b.com:diagnosis", "site:c.com:diagnosis",
                                                "site:b.com:diagnosis"])
        self.assertEqual(sent[-1][1], {"site": "b.com", "generated_at": "2026-11-30T13:10:00+00:00", "schema_version": 2,
                                       "part": "diagnosis", "rows": {}})
        publish.push(self.dash, self.db, results, "2026-11-30T13:20:00+00:00", {}, "")
        self.assertEqual(self.dash.s.keys().count("site:b.com:diagnosis"), 2, "the empty part is not sent again unchanged")

    def test_a_changed_site_is_the_only_table_sent_again(self):
        results = results_for(SITES)
        publish.push(self.dash, self.db, results, "2026-11-30T13:00:00+00:00", {}, "")
        self.db.execute("UPDATE triage SET bucket='CRAWLED_NOT_INDEXED' WHERE site='b.com'")
        publish.push(self.dash, self.db, results, "2026-11-30T13:10:00+00:00", {}, "")
        keys = self.dash.s.keys()
        self.assertEqual([k for k in keys if k.startswith("site:") and k.count(":") == 1],
                         ["site:a.com", "site:b.com", "site:c.com", "site:b.com"])
        table_at = {s["site"]: s["table_at"] for s in self.summaries()[1]["sites"]}
        self.assertEqual(table_at, {"a.com": "2026-11-30T13:00:00+00:00", "b.com": "2026-11-30T13:10:00+00:00",
                                    "c.com": "2026-11-30T13:00:00+00:00"})

    def test_a_failed_table_reports_the_version_the_dashboard_still_holds(self):
        results = results_for(SITES)
        publish.push(self.dash, self.db, results, "2026-11-30T13:00:00+00:00", {}, "")
        self.db.execute("UPDATE triage SET bucket='CRAWLED_NOT_INDEXED'")
        self.dash.s.script = [FakeResp(413, {"error": "too large"})]
        _, failed = publish.push(self.dash, self.db, results, "2026-11-30T13:10:00+00:00", {}, "")
        self.assertEqual(failed, ["site:a.com"])
        table_at = {s["site"]: s["table_at"] for s in self.summaries()[1]["sites"]}
        self.assertEqual(table_at["a.com"], "2026-11-30T13:00:00+00:00")
        self.assertEqual(table_at["b.com"], "2026-11-30T13:10:00+00:00")


if __name__ == "__main__":
    unittest.main()
