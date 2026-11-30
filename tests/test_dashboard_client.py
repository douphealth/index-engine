"""The dashboard client: a short heartbeat, alert resolutions, per-run logs, and previews that leave the live settings
alone."""
import gzip
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import requests

from engine import dashboard, store
from engine.dashboard import Dashboard, apply_state


class FakeResp:
    def __init__(self, status=200, body=None):
        self.status_code = status
        self.headers = {"Content-Type": "application/json"}
        self._body = body if body is not None else {"ok": True}
        self.text = json.dumps(self._body)

    def json(self):
        return self._body


class FakeSession:
    """Records every request; answers from a script of responses or exceptions (then 200 {"ok": true})."""

    def __init__(self, script=()):
        self.calls, self.script, self.headers = [], list(script), {}

    def request(self, method, url, **kw):
        self.calls.append((method, url, kw))
        step = self.script.pop(0) if self.script else FakeResp()
        if isinstance(step, Exception):
            raise step
        return step

    def keys(self):
        """The ingest keys PUT so far."""
        return [u.rsplit("/api/engine/ingest/", 1)[1] for m, u, _ in self.calls if m == "PUT"]


def client(url="https://dash.example.workers.dev", script=()):
    d = Dashboard(url, "test-token-123456")
    d.s = FakeSession(script)
    return d


class HeartbeatTests(unittest.TestCase):
    def test_heartbeat_posts_the_payload_once(self):
        d = client()
        payload = {"at": "2026-11-30T10:00:00+00:00", "busy": None, "consecutive_errors": 0}
        d.heartbeat(payload)
        self.assertEqual(len(d.s.calls), 1)
        method, url, kw = d.s.calls[0]
        self.assertEqual((method, url), ("POST", "https://dash.example.workers.dev/api/engine/heartbeat"))
        self.assertEqual(json.loads(kw["data"]), payload)
        self.assertEqual(kw["timeout"], 20)

    def test_heartbeat_retries_once_after_a_connection_error(self):
        d = client(script=[requests.ConnectionError("reset")])
        with patch("engine.dashboard.time.sleep") as slept:
            d.heartbeat({"at": "x"})
        self.assertEqual(len(d.s.calls), 2)
        slept.assert_called_once_with(2)

    def test_heartbeat_gives_up_after_one_retry(self):
        d = client(script=[requests.ConnectionError("a"), requests.ConnectionError("b"), FakeResp()])
        with patch("engine.dashboard.time.sleep"), self.assertRaises(requests.ConnectionError):
            d.heartbeat({"at": "x"})
        self.assertEqual(len(d.s.calls), 2)          # never _call's 4 attempts

    def test_an_older_dashboard_without_the_endpoint_is_one_quick_error(self):
        d = client(script=[FakeResp(404, {"error": "not found"})])
        with patch("engine.dashboard.time.sleep") as slept, self.assertRaises(dashboard.HTTPStatusError) as e:
            d.heartbeat({"at": "x"})
        self.assertEqual(e.exception.status, 404)
        self.assertEqual(len(d.s.calls), 1)
        slept.assert_not_called()
        self.assertIsNone(dashboard.safe(client(script=[FakeResp(404)]).heartbeat, {"at": "x"}))


class AlertsAndLogsTests(unittest.TestCase):
    def test_alerts_carry_a_resolved_list(self):
        d = client()
        d.alerts([{"engine_id": 1, "at": "a", "kind": "x"}])
        self.assertEqual(d.s.calls[0][2]["json"], {"alerts": [{"engine_id": 1, "at": "a", "kind": "x"}], "resolved": []})
        gone = [{"engine_id": 7, "at": "2026-11-26T12:57:00+00:00", "resolved_at": "2026-11-30T10:00:00+00:00",
                 "reason": "the site answers again"}]
        d.alerts([], resolved=gone)
        self.assertEqual(d.s.calls[1][2]["json"]["resolved"], gone)

    def test_put_log_uses_the_run_id_key_and_keeps_the_end(self):
        d = client()
        d.put_log(123, "x" * 250_000 + "END")
        self.assertEqual(d.s.keys(), ["log:123"])
        body = gzip.decompress(d.s.calls[0][2]["data"]).decode()
        self.assertEqual(len(body), 200_000)
        self.assertTrue(body.endswith("END"))

    def test_put_log_without_a_run_id_does_nothing(self):
        d = client()
        self.assertIsNone(d.put_log(None, "text"))
        self.assertIsNone(d.put_log(0, "text"))
        self.assertEqual(d.s.calls, [])


class StateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = store.connect(Path(self.tmp.name) / "state.db")
        store.set_meta(self.db, "__dashboard__", settings={"autonomous": True, "sites_disabled": ["a.com"]},
                       pulled_at="2026-11-30T08:00:00+00:00")
        self.state = {"settings": {"autonomous": False}, "url_state": []}

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_a_local_preview_leaves_the_live_settings_alone(self):
        for url in ("http://127.0.0.1:8788", "http://localhost:8788", "http://preview.localhost"):
            settings = apply_state(self.db, self.state, url=url)
            self.assertEqual(settings, {"autonomous": False})          # the run itself follows the preview
            self.assertEqual(store.get_meta(self.db, "__dashboard__")["settings"],
                             {"autonomous": True, "sites_disabled": ["a.com"]}, url)
            self.assertEqual(store.get_meta(self.db, "__dashboard_local__")["settings"], {"autonomous": False})
        self.assertEqual(dashboard.cached_settings(self.db), {"autonomous": True, "sites_disabled": ["a.com"]})

    def test_a_pulled_state_remembers_the_dashboard_it_came_from(self):
        d = client(url="http://127.0.0.1:8788", script=[FakeResp(200, {"settings": {"autonomous": False}, "url_state": []})])
        state = d.state()
        self.assertEqual(state[dashboard.STATE_FROM], "http://127.0.0.1:8788")
        apply_state(self.db, state)
        self.assertTrue(store.get_meta(self.db, "__dashboard__")["settings"]["autonomous"])
        self.assertFalse(store.get_meta(self.db, "__dashboard_local__")["settings"]["autonomous"])

    def test_the_configured_preview_url_counts_as_local(self):
        env = {"INDEX_ENGINE_DASHBOARD_URL": "http://127.0.0.1:8788", "INDEX_ENGINE_DASHBOARD_TOKEN": "t" * 20}
        with patch.dict("os.environ", env):
            apply_state(self.db, self.state)
        self.assertTrue(store.get_meta(self.db, "__dashboard__")["settings"]["autonomous"])

    def test_the_live_dashboard_replaces_the_snapshot(self):
        apply_state(self.db, self.state, url="https://index-engine.pages.dev")
        self.assertEqual(store.get_meta(self.db, "__dashboard__")["settings"], {"autonomous": False})

    def test_is_local(self):
        self.assertTrue(dashboard.is_local("http://[::1]:8788/"))
        self.assertFalse(dashboard.is_local("https://localhost.example.com"))
        self.assertFalse(dashboard.is_local(None))


class ContentHashTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = store.connect(Path(self.tmp.name) / "state.db")

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def test_an_unchanged_site_table_is_sent_once(self):
        d = client()
        d.track(self.db)
        d.put("site:a.com", {"site": "a.com", "generated_at": "T1", "rows": [[1]]})
        answer = d.put("site:a.com", {"site": "a.com", "generated_at": "T2", "rows": [[1]]})
        self.assertEqual(d.s.keys(), ["site:a.com"])
        self.assertEqual(answer, {"ok": True, "skipped": True, "generated_at": "T1"})
        self.assertEqual(d.stored_at("site:a.com"), "T1")
        d.put("site:a.com", {"site": "a.com", "generated_at": "T3", "rows": [[2]]})
        self.assertEqual(d.s.keys(), ["site:a.com", "site:a.com"])
        self.assertEqual(d.stored_at("site:a.com"), "T3")

    def test_summary_and_logs_are_always_sent(self):
        d = client()
        d.track(self.db)
        for _ in range(2):
            d.put("summary", {"generated_at": "T", "sites": []})
            d.put("log", "same text")
        self.assertEqual(d.s.keys(), ["summary", "log", "summary", "log"])

    def test_a_failed_upload_is_not_remembered(self):
        d = client(script=[FakeResp(413, {"error": "too large"})])
        d.track(self.db)
        with self.assertRaises(RuntimeError):
            d.put("site:a.com", {"generated_at": "T1", "rows": []})
        d.put("site:a.com", {"generated_at": "T2", "rows": []})
        self.assertEqual(len(d.s.keys()), 2)

    def test_another_dashboard_url_forgets_the_hashes(self):
        d = client()
        d.track(self.db)
        d.put("site:a.com", {"generated_at": "T1", "rows": []})
        other = client(url="https://other.pages.dev")
        other.track(self.db)
        other.put("site:a.com", {"generated_at": "T1", "rows": []})
        self.assertEqual(other.s.keys(), ["site:a.com"])

    def test_an_unchanged_table_is_still_sent_once_a_day(self):
        d = client()
        d.track(self.db)
        d.put("site:a.com", {"generated_at": "T1", "rows": []})
        keys = store.get_meta(self.db, dashboard.HASHES_KEY)["keys"]
        keys["site:a.com"]["sent_at"] = "2026-01-01T00:00:00+00:00"
        store.set_meta(self.db, dashboard.HASHES_KEY, keys=keys)
        d.put("site:a.com", {"generated_at": "T2", "rows": []})
        self.assertEqual(len(d.s.keys()), 2)


if __name__ == "__main__":
    unittest.main()
