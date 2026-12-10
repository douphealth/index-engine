"""Undo while paused: taking a change back only lowers the risk, so 'Pause everything', a paused site
(sites_disabled) and a site whose changes are paused (writes_paused_sites) stop new changes but not undo requests.
A dry run, no credentials or no WordPress stop both."""
import sqlite3
import unittest
from unittest.mock import patch

import indexengine as ie
from engine import store

SITE = "a.example"
_off = patch.dict("os.environ", {"INDEX_ENGINE_COORDINATION": "off"})   # pause rules here; coordination in test_coordination*


def setUpModule():
    _off.start()


def tearDownModule():
    _off.stop()


def memory_db():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript(store.SCHEMA)
    for migration in store.MIGRATIONS:
        try:
            db.execute(migration)
        except sqlite3.OperationalError:
            pass
    return db


class Dash:
    def __init__(self):
        self.reports = []

    def link_result(self, *a):
        self.reports.append(("link",) + a)

    def cleanup_result(self, *a):
        self.reports.append(("cleanup",) + a)

    def prune_result(self, *a):
        self.reports.append(("prune",) + a)

    def alerts(self, items, resolved=None):
        pass


def args(*flags):
    return ie.build_parser().parse_args(["run", *flags])


def link(lid, status):
    return {"id": lid, "site": SITE, "status": status, "source": f"https://{SITE}/a/", "target": f"https://{SITE}/b/",
            "anchor": "b"}


class Links(unittest.TestCase):
    def run_links(self, settings, flags=()):
        state = {"links": [link("u" * 16, "undo"), link("a" * 16, "approved")]}
        with patch.object(ie.links, "_undo") as undo, \
                patch.object(ie.links, "_apply_one", return_value=(True, "applied")) as apply_one, \
                patch.object(ie.links, "recheck") as recheck, \
                patch.object(ie.links, "_log_change"), \
                patch.object(ie, "wp_clients", return_value={SITE: object()}) as clients:
            ie.apply_links(memory_db(), Dash(), state, settings, args(*flags))
        return undo, apply_one, recheck, clients

    def test_pause_everything_still_runs_undo(self):
        undo, apply_one, recheck, _ = self.run_links({"submit_paused": True})
        undo.assert_called_once()
        self.assertEqual(undo.call_args.args[1]["status"], "undo")
        apply_one.assert_not_called()
        recheck.assert_not_called()

    def test_a_paused_site_still_runs_undo(self):
        for settings in ({"sites_disabled": [SITE]}, {"writes_paused_sites": [SITE]}):
            undo, apply_one, _, _ = self.run_links(settings)
            undo.assert_called_once()
            apply_one.assert_not_called()

    def test_dry_run_no_credentials_or_no_wordpress_stop_both(self):
        for flag in ("--dry-run", "--no-creds", "--no-wp"):
            undo, apply_one, _, clients = self.run_links({"submit_paused": True}, (flag,))
            undo.assert_not_called()
            apply_one.assert_not_called()
            clients.assert_not_called()
        undo, apply_one, _, _ = self.run_links({}, ("--dry-run",))
        undo.assert_not_called()
        apply_one.assert_not_called()

    def test_with_nothing_paused_both_run(self):
        undo, apply_one, recheck, _ = self.run_links({})
        undo.assert_called_once()
        apply_one.assert_called_once()
        recheck.assert_called_once()

    def test_another_sites_pause_does_not_stop_this_one(self):
        undo, apply_one, _, _ = self.run_links({"writes_paused_sites": ["other.example"]})
        apply_one.assert_called_once()


class CleanupsAndPrunes(unittest.TestCase):
    def test_cleanup_undo_runs_while_paused(self):
        state = {"cleanups": [{"id": "c1", "site": SITE, "url": f"https://{SITE}/x/", "status": "undo", "sections": []},
                              {"id": "c2", "site": SITE, "url": f"https://{SITE}/y/", "status": "approved", "sections": []}]}
        with patch.object(ie.cleanup, "_undo") as undo, patch.object(ie.cleanup, "_apply_one") as apply_one, \
                patch.object(ie.cleanup, "recheck"), patch.object(ie, "wp_clients", return_value={SITE: object()}):
            ie.apply_cleanups(memory_db(), Dash(), state, {"writes_paused_sites": [SITE]}, args())
        undo.assert_called_once()
        apply_one.assert_not_called()

    def test_prune_undo_runs_while_paused(self):
        state = {"prunes": [{"id": "p1", "site": SITE, "url": f"https://{SITE}/x/", "status": "undo", "action": "noindex"},
                            {"id": "p2", "site": SITE, "url": f"https://{SITE}/y/", "status": "approved", "action": "noindex"}]}
        with patch.object(ie.prune, "_undo", return_value=False) as undo, \
                patch.object(ie.prune, "_apply_one") as apply_one, patch.object(ie.prune, "install_helper") as helper, \
                patch.object(ie.prune, "recheck"), patch.object(ie, "wp_clients", return_value={SITE: object()}):
            ie.apply_prunes(memory_db(), Dash(), state, {"submit_paused": True}, args())
        undo.assert_called_once()
        apply_one.assert_not_called()
        helper.assert_not_called()


class Rules(unittest.TestCase):
    def test_changes_allowed_and_undo_allowed(self):
        plain = args()
        self.assertTrue(ie.changes_allowed(plain, {}, SITE))
        self.assertFalse(ie.changes_allowed(plain, {"writes_paused_sites": [SITE]}, SITE))
        self.assertTrue(ie.changes_allowed(plain, {"writes_paused_sites": [SITE]}, "b.example"))
        self.assertTrue(ie.changes_allowed(plain, {"writes_paused_sites": [SITE]}), "only that site's changes stop")
        self.assertFalse(ie.changes_allowed(args("--no-submit"), {}, SITE))
        self.assertTrue(ie.undo_allowed(args("--no-submit")))
        self.assertFalse(ie.undo_allowed(args("--dry-run")))
        self.assertTrue(ie.changes_allowed(None, {}), "no flags given: nothing blocks")


if __name__ == "__main__":
    unittest.main()
