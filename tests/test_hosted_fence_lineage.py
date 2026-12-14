"""A restored hosted job must never relabel its state with a new fence."""
import argparse
import os
import unittest
from unittest import mock

import indexengine
from engine import runner
from test_runner_lease import FakeDash


class HostedFenceLineage(unittest.TestCase):
    def setUp(self):
        env = mock.patch.dict(os.environ, {"INDEX_ENGINE_RUNNER_KIND": "hosted",
                                          "INDEX_ENGINE_RUNNER_ID": "gha-test",
                                          "INDEX_ENGINE_RUNNER_FENCE": "7"})
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(runner.release)

    def test_expired_fence_is_never_reacquired(self):
        dash = FakeDash(renew=(409, {"ok": False, "why": "expired"}))
        lease = runner.take(dash, {"runner_hosted": "primary"})
        self.assertFalse(lease.ok)
        self.assertIsNotNone(runner.writes_blocked())
        self.assertEqual([a for a, _ in dash.calls], ["renew"])

    def test_renewal_must_confirm_original_identity_and_fence(self):
        for rid, fence in (("other", 7), ("gha-test", 8)):
            dash = FakeDash(renew=(200, {"ok": True, "lease": {"runner_id": rid, "fence": fence}}))
            self.assertEqual(runner.lease_request(dash)[0], 409)
            self.assertEqual([a for a, _ in dash.calls], ["renew"])

    def test_same_fence_can_continue(self):
        dash = FakeDash(renew=(200, {"ok": True, "lease": {"runner_id": "gha-test", "fence": 7}}))
        lease = runner.take(dash, {"runner_hosted": "primary"})
        self.assertTrue(lease.ok)
        self.assertEqual(lease.fence, 7)
        self.assertEqual(dash.calls[0][0], "renew")

    def test_invalid_fence_fails_without_network(self):
        with mock.patch.dict(os.environ, {"INDEX_ENGINE_RUNNER_FENCE": "0"}):
            dash = FakeDash()
            self.assertEqual(runner.lease_request(dash)[0], 400)
            self.assertFalse(dash.calls)

    def test_cli_distinguishes_unavailable_from_standby(self):
        for status, expected in ((503, 2), (409, 75)):
            dash = FakeDash(renew=(status, {"ok": False}))
            with mock.patch.object(indexengine.Dashboard, "from_config", return_value=dash), mock.patch("builtins.print"):
                self.assertEqual(indexengine.lease_cmd(argparse.Namespace(release=False, ttl=900)), expected)
            self.assertEqual([a for a, _ in dash.calls], ["renew"])
