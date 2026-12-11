"""The runner lease on the engine side (engine/runner.py): one runner at a time, a local write gate that closes before
the dashboard can give the lease away, the legacy rule for a PC with no lease system, and the shared quota ledger."""
import time
import os
import unittest
from unittest import mock

import indexengine
from engine import runner


class FakeDash:
    """Answers /api/engine/lease and /api/engine/quota like the Worker (dashboard/lib/runner.js) would."""

    def __init__(self, acquire=(200, None), renew=(200, {"ok": True}), quota=None):
        self.acquire_answer, self.renew_answer, self.quota_answer = acquire, renew, quota
        self.calls, self.headers = [], {}

    def lease(self, action, body):
        self.calls.append((action, body))
        if action == "acquire":
            status, payload = self.acquire_answer
            if isinstance(status, Exception):
                raise status
            return status, payload if payload is not None else {
                "ok": True, "primary": True, "lease": {"runner_id": body["runner_id"], "kind": body["kind"], "fence": 7}}
        if action == "renew":
            return self.renew_answer
        return 200, {"ok": True}

    def set_fence(self, rid, fence):
        if rid:
            self.headers = {"X-Runner-Id": rid, "X-Runner-Fence": str(fence)}
        else:
            self.headers = {}

    def quota(self, body):
        self.calls.append(("quota", body))
        if isinstance(self.quota_answer, Exception):
            raise self.quota_answer
        return self.quota_answer(body) if callable(self.quota_answer) else (self.quota_answer or {"ok": True})


class Base(unittest.TestCase):
    def setUp(self):
        for p in (mock.patch.object(runner, "log"), mock.patch.dict("os.environ", {"INDEX_ENGINE_RUNNER_ID": "OWNER-PC"})):
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(runner.release)
        runner.CURRENT = None


class TakeTests(Base):
    def test_acquired_lease_sets_the_fence_on_every_request_and_release_clears_it(self):
        d = FakeDash()
        lease = runner.take(d, {})
        self.assertTrue(lease.ok)
        self.assertIsNone(runner.writes_blocked())
        self.assertEqual(d.headers, {"X-Runner-Id": "OWNER-PC", "X-Runner-Fence": "7"})
        runner.release()
        self.assertEqual(d.headers, {})
        self.assertIn(("release", {"runner_id": "OWNER-PC", "fence": 7}), d.calls)

    def test_another_holder_means_standby_and_no_writes(self):
        d = FakeDash(acquire=(409, {"ok": False, "why": "held by gha-1 (hosted) until 12:30",
                                    "holder": {"runner_id": "gha-1"}}))
        lease = runner.take(d, {"runner_hosted": "primary"})
        self.assertFalse(lease.ok)
        self.assertIn("gha-1", runner.writes_blocked())

    def test_pc_without_a_lease_system_runs_as_before_only_while_no_hosted_runner_exists(self):
        for dash, why in ((None, "no dashboard"), (FakeDash(acquire=(404, {"error": "not found"})), "old dashboard"),
                          (FakeDash(acquire=(ConnectionError("down"), None)), "unreachable")):
            with self.subTest(why):
                runner.CURRENT = None
                self.assertTrue(runner.take(dash, {}).legacy)
                self.assertIsNone(runner.writes_blocked())
                runner.CURRENT = None
                lease = runner.take(dash, {"runner_hosted": "standby"})
                self.assertFalse(lease.ok, "a hosted runner may hold the lease: the PC must not act")
                self.assertIn("runner_hosted standby", runner.writes_blocked())

    def test_hosted_runner_never_runs_without_the_lease(self):
        with mock.patch.dict("os.environ", {"INDEX_ENGINE_RUNNER_KIND": "hosted", "INDEX_ENGINE_RUNNER_ID": "gha-1"}):
            for dash in (None, FakeDash(acquire=(404, {})), FakeDash(acquire=(ConnectionError("x"), None))):
                runner.CURRENT = None
                self.assertFalse(runner.take(dash, {}).ok)
                self.assertTrue(runner.writes_blocked())


class LossTests(Base):
    def test_a_refused_renewal_closes_the_gate_at_once(self):
        d = FakeDash(renew=(409, {"ok": False}))
        lease = runner.take(d, {})
        self.assertFalse(lease.renew())
        self.assertIn("taken by another runner", runner.writes_blocked())
        runner.release()
        self.assertNotIn("release", [c[0] for c in d.calls], "a lost lease is not released: it is no longer ours")

    def test_network_loss_closes_the_gate_before_the_dashboard_could_give_the_lease_away(self):
        d = FakeDash(renew=(503, {"why": "down"}))
        lease = runner.take(d, {}, ttl_s=runner.SAFETY_S + 2)
        self.assertIsNone(runner.writes_blocked())
        self.assertFalse(lease.renew())                       # not refused, just not answered: still ours for now
        self.assertIsNone(runner.writes_blocked())
        lease.deadline = time.monotonic() - 0.01              # the local deadline (expiry minus SAFETY_S) passes
        self.assertIn("could not be renewed", runner.writes_blocked())

    def test_a_good_renewal_moves_the_deadline(self):
        d = FakeDash()
        lease = runner.take(d, {})
        lease.deadline = time.monotonic() + 1
        self.assertTrue(lease.renew())
        self.assertGreater(lease.deadline, time.monotonic() + runner.TTL_S - runner.SAFETY_S - 5)

    def test_the_renewal_thread_renews_and_stops_on_release(self):
        d = FakeDash()
        with mock.patch.object(runner, "MIN_EVERY_S", 0.01):
            lease = runner.take(d, {}, ttl_s=0.02)
            deadline = time.monotonic() + 5
            while sum(1 for c in d.calls if c[0] == "renew") < 2 and time.monotonic() < deadline:
                time.sleep(0.01)
            runner.release()
        self.assertGreaterEqual(sum(1 for c in d.calls if c[0] == "renew"), 2)
        self.assertIsNone(lease._thread)
        n = len(d.calls)
        time.sleep(0.05)
        self.assertEqual(len(d.calls), n, "no renewal after release")


class GateTests(Base):
    def test_changes_allowed_and_write_gate_follow_the_lease(self):
        args = indexengine.build_parser().parse_args(["run"])
        with mock.patch.object(indexengine.update, "writes_held", return_value=None), \
                mock.patch.object(indexengine.statebackup, "quiet", return_value=None):
            runner.take(FakeDash(), {})
            self.assertTrue(indexengine.changes_allowed(args, {}, "a.example"))
            self.assertIsNone(indexengine.write_gate())
            runner.CURRENT.lost = "the runner lease was taken by another runner"
            self.assertFalse(indexengine.changes_allowed(args, {}, "a.example"))
            self.assertIn("taken", indexengine.write_gate())

    def test_restored_state_holds_writes(self):
        args = indexengine.build_parser().parse_args(["run"])
        with mock.patch.object(indexengine.update, "writes_held", return_value=None), \
                mock.patch.object(indexengine.statebackup, "quiet", return_value="state restored"):
            self.assertFalse(indexengine.changes_allowed(args, {}, "a.example"))


class QuotaTests(Base):
    def test_no_ledger_without_a_real_lease(self):
        self.assertIsNone(runner.reserve("inspect", "sc-domain:a.example", "2026-12-11", 10, 1950))
        runner.take(None, {})                                 # legacy
        self.assertIsNone(runner.reserve("inspect", "sc-domain:a.example", "2026-12-11", 10, 1950))

    def test_reserve_and_settle(self):
        d = FakeDash(quota=lambda b: {"ok": True, "granted": 4} if b["action"] == "reserve" else {"ok": True})
        runner.take(d, {})
        g = runner.reserve("inspect", "sc-domain:a.example", "2026-12-11", 10, 1950)
        self.assertEqual(g["granted"], 4)
        self.assertTrue(runner.settle(g["id"], 3))
        sent = [c[1] for c in d.calls if c[0] == "quota"]
        self.assertEqual(sent[0]["want"], 10)
        self.assertEqual(sent[1], {"action": "settle", "id": g["id"], "used": 3})

    def test_ledger_failure_falls_back_to_the_local_count(self):
        runner.take(FakeDash(quota=RuntimeError("HTTP 500")), {})
        self.assertIsNone(runner.reserve("inspect", "sc-domain:a.example", "2026-12-11", 10, 1950))


class InspectQuotaTests(Base):
    def test_inspect_due_never_exceeds_the_shared_grant_and_settles_what_it_used(self):
        from engine import google, store
        from test_equity_v3 import S, U, new_db
        db = new_db()
        for i in range(6):
            db.execute("INSERT INTO urls(url, site, kind, in_sitemap) VALUES(?,?,?,1)", (U(f"p{i}"), S, "post"))
        d = FakeDash(quota=lambda b: {"ok": True, "granted": 2} if b["action"] == "reserve" else {"ok": True})
        runner.take(d, {})
        seen = {}

        class FakeInspection:
            def __init__(self, db_, client, props, queues, budget, day, workers):
                seen["queues"] = {k: list(v) for k, v in queues.items()}
                self.db_, self.day, self.props = db_, day, props

            def run(self):
                for site in seen["queues"]:
                    store.quota_add(self.db_, self.day, self.props[site], len(seen["queues"][site]))
                return {"attempted": 2}

        with mock.patch.object(google, "_Inspection", FakeInspection), \
                mock.patch.object(google, "inspection_candidates", return_value=[U(f"p{i}") for i in range(6)]), \
                mock.patch.object(google.portfolio_coord, "filter_inspections", side_effect=lambda db_, s, c: (c, 0)):
            google.inspect_due(db, object(), {S: f"sc-domain:{S}"})
        self.assertEqual(len(seen["queues"][S]), 2)
        settles = [c[1] for c in d.calls if c[0] == "quota" and c[1]["action"] == "settle"]
        self.assertEqual(settles[0]["used"], 2)

    def test_no_inspections_once_the_lease_is_lost(self):
        from engine import google
        from test_equity_v3 import S, new_db
        runner.take(FakeDash(), {})
        runner.CURRENT.lost = "lost"
        with mock.patch.object(google, "inspection_candidates", return_value=["https://site.example/a/"]), \
                mock.patch.object(google.portfolio_coord, "filter_inspections", side_effect=lambda db_, s, c: (c, 0)), \
                mock.patch.object(google, "_Inspection") as insp:
            out = google.inspect_due(new_db(), object(), {S: f"sc-domain:{S}"})
        insp.assert_not_called()
        self.assertEqual(out["attempted"], 0)



class LeaseCommandTests(Base):
    def test_lease_writes_the_fence_for_later_job_steps_and_asks_for_the_ttl(self):
        import argparse
        import tempfile
        import indexengine
        d = FakeDash()
        with tempfile.TemporaryDirectory() as tmp:
            env = os.path.join(tmp, "github_env")
            with mock.patch.object(indexengine.Dashboard, "from_config", return_value=d), \
                    mock.patch.dict("os.environ", {"GITHUB_ENV": env}), mock.patch("builtins.print"):
                code = indexengine.lease_cmd(argparse.Namespace(release=False, ttl=1800))
            with open(env, encoding="utf-8") as f:
                self.assertEqual(f.read(), "INDEX_ENGINE_RUNNER_FENCE=7\n")
        self.assertEqual(code, 0)
        self.assertEqual(d.calls[0][1]["ttl_s"], 1800)


class LedgerFailClosedTests(Base):
    def test_a_required_ledger_that_is_down_grants_nothing(self):
        d = FakeDash(quota=lambda body: (_ for _ in ()).throw(OSError("down")))
        runner.take(d, {"runner_hosted": "standby"})
        g = runner.reserve("inspect", "sc-domain:a.example", "2026-12-11", 50, 1900)
        self.assertEqual((g["id"], g["granted"]), (None, 0))

    def test_a_single_runner_keeps_its_local_count_when_the_ledger_is_down(self):
        d = FakeDash(quota=lambda body: (_ for _ in ()).throw(OSError("down")))
        runner.take(d, {"runner_hosted": "off"})
        self.assertIsNone(runner.reserve("inspect", "sc-domain:a.example", "2026-12-11", 50, 1900))

    def test_inspect_due_spends_nothing_when_the_required_ledger_refuses(self):
        from engine import google, portfolio_coord
        db = mock.Mock()
        db.execute.return_value = [{"url": "https://a.example/p/"}]
        refusal = {"id": None, "granted": 0, "why": "quota ledger not reached (OSError)"}
        with mock.patch.object(runner, "writes_blocked", return_value=None), \
                mock.patch.object(runner, "reserve", return_value=refusal), \
                mock.patch.object(portfolio_coord, "sibling_spend", return_value=0), \
                mock.patch.object(google.store, "quota_used", return_value=(0, False)), \
                mock.patch.object(google, "_Inspection", side_effect=AssertionError("no calls")), \
                mock.patch.object(google, "log"):
            got = google.inspect_due(db, None, {"a.example": "sc-domain:a.example"}, only_urls=["https://a.example/p/"])
        self.assertEqual(got["attempted"], 0)


class KeepLeaseTests(Base):
    def test_a_hosted_tick_leaves_the_lease_to_its_snapshot_step_and_records_the_previous_holder(self):
        prev = {"runner_id": "OWNER-PC", "kind": "pc", "fence": 6, "renewed_at": "2026-12-11T10:00:00+00:00"}
        d = FakeDash(acquire=(200, {"ok": True, "lease": {"fence": 7}, "primary": False, "previous": prev}))
        with mock.patch.dict("os.environ", {"INDEX_ENGINE_KEEP_LEASE": "1"}):
            lease = runner.take(d, {"runner_hosted": "standby"})
            self.assertEqual(lease.previous, prev)
            runner.release()
        self.assertFalse([c for c in d.calls if c[0] == "release"], "the snapshot step still needs the fence")
        self.assertEqual(d.headers, {})


class StandbyInspectTests(Base):
    def test_a_blocked_runner_stops_before_reading_candidates_or_sibling_claims(self):
        from engine import google, portfolio_coord
        runner.CURRENT = mock.Mock(blocked=mock.Mock(return_value="runner_hosted standby: gha-1 holds the lease"))
        with mock.patch.object(google, "inspection_candidates", side_effect=AssertionError("not read on standby")), \
                mock.patch.object(portfolio_coord, "prefetch", side_effect=AssertionError("not read on standby")), \
                mock.patch.object(google, "log"):
            got = google.inspect_due(None, None, {"a.example": "sc-domain:a.example"})
        self.assertEqual(got["attempted"], 0)
        runner.CURRENT = None

if __name__ == "__main__":
    unittest.main()
