# -*- coding: utf-8 -*-
"""Mutation paths fail closed: no runner context, no URL identity or an unusable lock store stops a write while
coordination / the shared lock is enforced (the 2026-12-13 audit of runner.py, sharedlocks.py, wp.py)."""
import os
import unittest
from unittest import mock

from engine import runner, sharedlocks, wp


class RunnerContext(unittest.TestCase):
    def setUp(self):
        runner.CURRENT = None
        self.addCleanup(setattr, runner, "CURRENT", None)

    def test_no_lease_blocks_writes_while_coordination_is_enforced(self):
        with mock.patch.dict(os.environ, {"INDEX_ENGINE_COORDINATION": "enforce"}):
            self.assertIn("no runner lease", runner.writes_blocked())
        with mock.patch.dict(os.environ, {"INDEX_ENGINE_COORDINATION": "off"}):
            self.assertIsNone(runner.writes_blocked())

    def test_local_context_allows_and_restores(self):
        with mock.patch.dict(os.environ, {"INDEX_ENGINE_COORDINATION": "enforce"}):
            with runner.local_context("fixtures"):
                self.assertIsNone(runner.writes_blocked())
            self.assertIsNone(runner.CURRENT)
            self.assertTrue(runner.writes_blocked())

    def test_a_lost_lease_still_blocks_inside_any_context(self):
        lost = runner.Lease(False, why="another runner holds the lease")
        runner.CURRENT = lost
        with mock.patch.dict(os.environ, {"INDEX_ENGINE_COORDINATION": "off"}):
            self.assertIn("another runner", runner.writes_blocked())


class SharedLockIdentity(unittest.TestCase):
    def env(self, **kw):
        base = {"INDEX_ENGINE_LOCKS_URL": "", "ACE_LOCKS_URL": "", "INDEX_ENGINE_LOCKS_TOKEN": "", "ACE_LOCKS_TOKEN": ""}
        base.update(kw)
        p = mock.patch.dict(os.environ, base)
        p.start()
        self.addCleanup(p.stop)
        q = mock.patch.object(sharedlocks.config, "LOCKS_FILE", sharedlocks.Path("/nonexistent/locks.txt"))
        q.start()
        self.addCleanup(q.stop)
        sharedlocks._locker[:] = [None, None]
        self.addCleanup(sharedlocks._locker.__setitem__, slice(None), [None, None])

    def test_enforce_refuses_a_save_without_a_page_address(self):
        self.env(INDEX_ENGINE_SHARED_LOCKS="enforce", INDEX_ENGINE_LOCKS_URL="file:///tmp/ie-locks-test")
        with self.assertRaises(sharedlocks.Refused) as e:
            with sharedlocks.guard(None, "body"):
                pass
        self.assertIn("URL identity", str(e.exception))

    def test_enforce_refuses_when_the_store_setting_is_unusable(self):
        self.env(INDEX_ENGINE_SHARED_LOCKS="enforce", INDEX_ENGINE_LOCKS_URL="s3://bucket/locks")
        with mock.patch.object(sharedlocks, "log"), self.assertRaises(sharedlocks.Refused) as e:
            with sharedlocks.guard("https://site.example/a/", "body"):
                pass
        self.assertIn("not usable", str(e.exception))

    def test_observe_only_logs(self):
        self.env(INDEX_ENGINE_SHARED_LOCKS="observe")
        with mock.patch.object(sharedlocks, "log") as log:
            with sharedlocks.guard(None, "body"):
                pass
        self.assertIn("URL identity", log.call_args[0][0])

    def test_wpclient_update_without_url_is_refused_in_enforce(self):
        self.env(INDEX_ENGINE_SHARED_LOCKS="enforce", INDEX_ENGINE_LOCKS_URL="file:///tmp/ie-locks-test")
        c = wp.WPClient.__new__(wp.WPClient)
        c._call = mock.Mock()
        c.raw = mock.Mock(return_value=("body", "2026-12-01T00:00:00"))
        with runner.local_context("test"), self.assertRaises(wp.LockRefused):
            c.update(1, "posts", "new", expect="body")
        c._call.assert_not_called()


class FakeWP:
    """A WordPress post that stores what it is sent, optionally through a content filter."""

    def __init__(self, body, link="https://site.example/a/", filt=None):
        self.body, self.link, self.filt, self.posts = body, link, filt, []

    def client(self):
        c = wp.WPClient.__new__(wp.WPClient)
        c.site, c.base = "site.example", "https://site.example"
        c.helper_features = lambda: frozenset()
        fake = self

        def call(method, path, params=None, json=None):
            if method == "GET":
                return {"id": 1, "content": {"raw": fake.body}, "modified_gmt": "x", "link": fake.link}
            fake.posts.append(json["content"])
            fake.body = fake.filt(json["content"]) if fake.filt else json["content"]
            return {"id": 1, "content": {"raw": fake.body}}
        c._call = call
        return c


class WordPressWrites(unittest.TestCase):
    URL = "https://site.example/a/"

    def setUp(self):
        p = mock.patch.dict(os.environ, {"INDEX_ENGINE_COORDINATION": "enforce", "INDEX_ENGINE_SHARED_LOCKS": "off"})
        p.start()
        self.addCleanup(p.stop)
        runner.CURRENT = None
        self.addCleanup(setattr, runner, "CURRENT", None)
        q = mock.patch.object(wp, "log")
        q.start()
        self.addCleanup(q.stop)

    def test_saved_and_verified(self):
        f = FakeWP("<p>old</p>")
        with runner.local_context("t"):
            f.client().update(1, "posts", "<p>new</p>", expect="<p>old</p>", url=self.URL)
        self.assertEqual(f.body, "<p>new</p>")

    def test_retry_of_a_landed_save_sends_nothing(self):
        f = FakeWP("<p>new</p>")                         # the first attempt landed, its answer was lost
        with runner.local_context("t"):
            out = f.client().update(1, "posts", "<p>new</p>", expect="<p>old</p>", url=self.URL)
        self.assertTrue(out["idempotent"])
        self.assertEqual(f.posts, [])

    def test_a_post_id_that_names_another_page_is_refused(self):
        f = FakeWP("<p>old</p>", link="https://site.example/other/")
        with runner.local_context("t"), self.assertRaises(wp.WriteConflict):
            f.client().update(1, "posts", "<p>new</p>", expect="<p>old</p>", url=self.URL)
        self.assertEqual(f.posts, [])

    def test_no_base_content_is_refused_while_enforced(self):
        f = FakeWP("<p>old</p>")
        with runner.local_context("t"), self.assertRaises(wp.WriteConflict):
            f.client().update(1, "posts", "<p>new</p>", url=self.URL)
        self.assertEqual(f.posts, [])

    def test_a_filtered_save_is_rolled_back(self):
        f = FakeWP("<p>old</p>", filt=lambda c: c.replace("<script>x</script>", ""))
        with runner.local_context("t"), self.assertRaises(wp.WriteUnverified) as e:
            f.client().update(1, "posts", "<p>new</p><script>x</script>", expect="<p>old</p>", url=self.URL)
        self.assertTrue(e.exception.rolled_back)
        self.assertEqual(f.body, "<p>old</p>")
        self.assertEqual(f.posts, ["<p>new</p><script>x</script>", "<p>old</p>"])

    def test_a_concurrent_change_after_a_filtered_save_is_never_overwritten(self):
        f = FakeWP("<p>old</p>", filt=lambda c: c.replace("<script>x</script>", ""))
        c = f.client()
        orig = c._call

        def call(method, path, params=None, json=None):
            out = orig(method, path, params=params, json=json)
            if method == "POST":
                f.body = "<p>their edit</p>"          # someone saves right after us
            return out
        c._call = call
        with runner.local_context("t"), self.assertRaises(wp.WriteUnverified) as e:
            c.update(1, "posts", "<p>new</p><script>x</script>", expect="<p>old</p>", url=self.URL)
        self.assertFalse(e.exception.rolled_back)
        self.assertEqual(f.body, "<p>their edit</p>")
        self.assertEqual(len(f.posts), 1)

    def test_missing_receipt_is_read_back_and_not_assumed_successful(self):
        f = FakeWP("<p>old</p>")
        c = f.client()
        call = c._call

        def proxy(method, path, params=None, json=None):
            out = call(method, path, params=params, json=json)
            return {"id": 1} if method == "POST" else out

        c._call = proxy
        with runner.local_context("t"):
            c.update(1, "posts", "<p>new</p>", expect="<p>old</p>", url=self.URL)
        self.assertEqual(f.body, "<p>new</p>")
        self.assertEqual(len(f.posts), 1)

    def test_missing_receipt_with_different_content_is_not_rolled_back_blindly(self):
        f = FakeWP("<p>old</p>", filt=lambda c: "<p>another edit</p>")
        c = f.client()
        call = c._call

        def proxy(method, path, params=None, json=None):
            out = call(method, path, params=params, json=json)
            return {"id": 1} if method == "POST" else out

        c._call = proxy
        with runner.local_context("t"), self.assertRaises(wp.WriteUnverified) as e:
            c.update(1, "posts", "<p>new</p>", expect="<p>old</p>", url=self.URL)
        self.assertFalse(e.exception.rolled_back)
        self.assertEqual(f.body, "<p>another edit</p>")
        self.assertEqual(len(f.posts), 1)

    def test_rollback_stops_if_runner_loses_lease(self):
        f = FakeWP("<p>old</p>", filt=lambda c: c.replace("do not", "donot"))
        c = f.client()
        call = c._call

        def lose_after_save(method, path, params=None, json=None):
            out = call(method, path, params=params, json=json)
            if method == "POST":
                runner.CURRENT = runner.Lease(False, why="lease lost")
            return out

        c._call = lose_after_save
        with runner.local_context("t"), self.assertRaises(wp.WriteUnverified) as e:
            c.update(1, "posts", "<p>do not</p>", expect="<p>old</p>", url=self.URL)
        self.assertFalse(e.exception.rolled_back)
        self.assertEqual(len(f.posts), 1)
        self.assertFalse(wp._same("<p>do not</p>", "<p>donot</p>"))

    def test_whitespace_normalisation_is_not_a_mismatch(self):
        f = FakeWP("<p>old</p>", filt=lambda c: c.replace("\r\n", "\n").strip())
        with runner.local_context("t"):
            f.client().update(1, "posts", "<p>new</p>\r\n", expect="<p>old</p>", url=self.URL)
        self.assertEqual(len(f.posts), 1)


if __name__ == "__main__":
    unittest.main()
