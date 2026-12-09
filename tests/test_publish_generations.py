"""Index Engine 3.0 item 8: a site's table and parts are committed together, as one generation (regression tests)."""
import json
import unittest
from unittest.mock import patch
from urllib.parse import unquote

from engine import publish
from engine.dashboard import Dashboard

from test_dashboard_client import FakeResp
import test_publish_upload as pu


class WorkerSession:
    """A dashboard with generations: versioned uploads answer with their ref, commits are recorded."""

    def __init__(self, fail=(), commit_fails=False):
        self.headers, self.calls, self.commits, self.fail, self.commit_fails = {}, [], [], set(fail), commit_fails

    def request(self, method, url, **kw):
        self.calls.append((method, url, kw))
        if method == "PUT":
            key = unquote(url.rsplit("/api/engine/ingest/", 1)[1])
            if key in self.fail:
                _raise(key)
            gen = (kw.get("headers") or {}).get("X-Generation")
            return FakeResp(200, {"ok": True, "key": key, **({"ref": f"v:{gen}:{key}"} if gen else {})})
        if url.endswith("/api/engine/commit"):
            if self.commit_fails:
                return FakeResp(404, {"error": "not found"})
            self.commits.append(json.loads(kw["data"]))
            return FakeResp(200, {"ok": True})
        return FakeResp()

    def puts(self):
        return [unquote(u.rsplit("/api/engine/ingest/", 1)[1]) for m, u, _ in self.calls if m == "PUT"]


def _raise(key):
    import requests
    raise requests.ConnectionError(f"dropped while sending {key}")


class GenerationTests(unittest.TestCase):
    setUp, tearDown, push = pu.PushTests.setUp, pu.PushTests.tearDown, pu.PushTests.push

    def change(self, site):
        url = f"https://{site}/three/"
        self.db.execute("INSERT INTO urls(url,site,kind,in_sitemap) VALUES(?,?,?,?)", (url, site, "post", 1))
        self.db.execute("INSERT INTO triage(url,site,bucket,value) VALUES(?,?,?,?)", (url, site, "INDEXED", 1))
        self.db.commit()

    def dash(self, **kw):
        d = Dashboard("https://dash.example.workers.dev", "tok-gen")
        d.s = WorkerSession(**kw)
        return d

    def test_every_complete_site_is_committed_before_the_summary(self):
        d = self.dash()
        run_summary, failed = self.push(d)
        self.assertEqual(failed, [])
        commit = d.s.commits[0]
        self.assertEqual(sorted(commit["sites"]), ["site:a.com", "site:b.com", "site:c.com"])
        group = commit["sites"]["site:a.com"]
        self.assertEqual(set(group["keys"]), {"site:a.com"} | {f"site:a.com:{p}" for p in publish.BASE_PARTS})
        self.assertTrue(all(r.startswith(f"v:{commit['generation']}:") for r in group["keys"].values()))
        order = [u.rsplit("/", 1)[1] for m, u, _ in d.s.calls if m in ("PUT", "POST")]
        self.assertLess(order.index("commit"), order.index("summary"))

    @patch("engine.dashboard.time.sleep")
    def test_a_site_whose_part_failed_is_not_committed_and_keeps_its_previous_version(self, _sleep):
        d = self.dash()
        self.push(d, at="2026-11-30T10:00:00+00:00")
        self.change("a.com")
        d.s = WorkerSession(fail={"site:a.com:crawl"})   # the crawl part changes with the new page
        self.push(d, at="2026-11-30T11:00:00+00:00")
        self.assertNotIn("site:a.com", d.s.commits[0]["sites"])
        summary = json.loads(__import__("gzip").decompress(
            next(kw["data"] for m, u, kw in d.s.calls if u.endswith("/summary"))))
        at = {s["site"]: s["table_at"] for s in summary["sites"]}
        self.assertEqual(at["a.com"], "2026-11-30T10:00:00+00:00")
        d.s = WorkerSession()
        self.push(d, at="2026-11-30T12:00:00+00:00")             # what was sent but not committed goes again
        self.assertIn("site:a.com", d.s.puts())
        self.assertIn("site:a.com", d.s.commits[0]["sites"])

    def test_unchanged_values_are_not_sent_again_but_their_refs_are_committed(self):
        d = self.dash()
        self.push(d)
        first = d.s.commits[0]["sites"]["site:b.com"]["keys"]
        d.s = WorkerSession()
        self.push(d, at="2026-11-30T11:00:00+00:00")
        self.assertNotIn("site:b.com", d.s.puts())
        self.assertEqual(d.s.commits[0]["sites"]["site:b.com"]["keys"], first)

    def test_a_failed_commit_leaves_the_summary_on_the_committed_versions(self):
        d = self.dash()
        self.push(d, at="2026-11-30T10:00:00+00:00")
        for s in pu.SITES:
            self.change(s)
        d.s = WorkerSession(commit_fails=True)
        _, failed = self.push(d, at="2026-11-30T11:00:00+00:00")
        self.assertIn("commit", failed)
        summary = json.loads(__import__("gzip").decompress(
            next(kw["data"] for m, u, kw in d.s.calls if u.endswith("/summary"))))
        self.assertEqual({s["table_at"] for s in summary["sites"]}, {"2026-11-30T10:00:00+00:00"})

    def test_a_dashboard_without_generations_gets_the_plain_upload_and_no_commit(self):
        d = Dashboard("https://dash.example.workers.dev", "tok-gen")
        from test_dashboard_client import FakeSession
        d.s = FakeSession()
        _, failed = self.push(d)
        self.assertEqual(failed, [])
        self.assertFalse([u for m, u, _ in d.s.calls if u.endswith("/commit")])


if __name__ == "__main__":
    unittest.main()
