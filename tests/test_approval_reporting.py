"""What the engine reports back for approved links, cleanups and prunes: a failed undo says the change is still live
('undo_failed'), a result whose report was lost is sent again instead of applying the change twice, undo requests run
on their own while changes are paused, and Autonomous mode waiting on a failed WordPress login raises one warning."""
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from engine import cleanup, config, links, prune, store

S = "site.example"
URL = f"https://{S}/old-post/"
SRC, TGT = f"https://{S}/source/", f"https://{S}/target/"
AT = "2026-11-29T10:00:00+00:00"
LINKED = f'<p>Read the <a href="{TGT}">anchor words</a> guide.</p>'
CUT_SECTIONS = json.dumps([{"heading": "Use-case notes for ASICS Gel-Nimbus 27 review #1", "kind": "numbered", "words": 30}])


def new_db():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript(store.SCHEMA)
    for sql in store.MIGRATIONS:
        try:
            db.execute(sql)
        except sqlite3.OperationalError:
            pass
    return db


class Reports(list):
    """The report(id, status, result, applied_at) callback the engine mirrors to the dashboard with."""
    def __call__(self, *a):
        self.append(a)

    def statuses(self):
        return [r[1] for r in self]


class WP:
    """A WordPress client that records every call. broken: saving raises, as a 500 from WordPress would."""
    def __init__(self, raw="", broken=False):
        self.site, self.base, self.ok = S, f"https://{S}", True
        self.posts = {(7, "posts"): raw}
        self.broken = broken
        self.calls = []

    def raw(self, pid, typ):
        self.calls.append(("raw", pid))
        return self.posts[(pid, typ)], "2026-11-01T00:00:00"

    def update(self, pid, typ, raw, **kw):
        self.calls.append(("update", pid))
        if self.broken:
            raise RuntimeError("WordPress answered HTTP 500")
        self.posts[(pid, typ)] = raw

    def find(self, url):
        self.calls.append(("find", url))
        return 7, "posts"


def link_item(status, lid="x"):
    return {"id": lid, "site": S, "source": SRC, "target": TGT, "anchor": "anchor words", "status": status}


def cleanup_item(status, cid="c" * 16, url=URL):
    return {"id": cid, "site": S, "url": url, "status": status, "sections": CUT_SECTIONS}


def prune_item(status, pid="p" * 16, site=S):
    return {"id": pid, "site": site, "url": URL, "action": "noindex", "target": None, "status": status}


class Base(unittest.TestCase):
    def setUp(self):
        self.db = new_db()
        self.reports = Reports()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        for target, attr, value in ((config, "OUT", self.tmp), (links, "purge", lambda *a: "purged"),
                                    (links, "_log_change", lambda *a: None), (cleanup, "purge", lambda *a: "purged"),
                                    (cleanup, "_log_change", lambda *a: None), (links, "_site_guard_check", lambda: "CLEAN"),
                                    (cleanup, "_site_guard_check", lambda: "CLEAN")):
            p = patch.object(target, attr, value)
            p.start()
            self.addCleanup(p.stop)

    def link_op(self, status="applied", lid="x"):
        self.db.execute("INSERT INTO link_ops(id, site, source, target, anchor, post_id, post_type, status, applied_at, "
                        "backup, result) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                        (lid, S, SRC, TGT, "anchor words", 7, "posts", status, AT, "bk.json", "applied; visible to visitors"))

    def cleanup_op(self, after, status="applied", cid="c" * 16):
        backup = self.tmp / f"{cid}.json"
        backup.write_text(json.dumps({"raw_before": "<p>before</p>" + after}), encoding="utf-8")
        self.db.execute("INSERT INTO cleanup_ops(id, site, url, post_id, post_type, status, applied_at, backup, after_hash, "
                        "result) VALUES(?,?,?,?,?,?,?,?,?,?)",
                        (cid, S, URL, 7, "posts", status, AT, str(backup), cleanup._digest(after),
                         "cut 1 section; gone from the live page"))

    def prune_op(self, status="applied", pid="p" * 16, site=S):
        self.db.execute("INSERT INTO prune_ops(id, site, url, action, target, post_id, status, applied_at, result, verified) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?)", (pid, site, URL, "noindex", None, 7, status, AT,
                                                         "served noindex, follow; verified on the live page", 1))

    def status_of(self, table, oid):
        return self.db.execute(f"SELECT status FROM {table} WHERE id=?", (oid,)).fetchone()[0]


class UndoFailedTest(Base):
    """A change that is still live after a failed undo is 'undo_failed', never 'failed', and stays 'applied' here."""

    def test_prune_rules_call_raises(self):
        self.prune_op()
        boom = RuntimeError("helper answered HTTP 500: busy")
        with patch.object(prune, "_rules_call", side_effect=boom):
            prune.apply(self.db, [prune_item("undo")], {}, {S: WP()}, self.reports)
        self.assertEqual(self.reports.statuses(), ["undo_failed"])
        self.assertIn("still live", self.reports[0][2])
        self.assertIsNone(self.reports[0][3])
        self.assertEqual(self.status_of("prune_ops", "p" * 16), "applied")

    def test_link_update_raises(self):
        self.link_op()
        wp = WP(LINKED, broken=True)
        links.apply(self.db, [link_item("undo")], {}, {S: wp}, self.reports)
        self.assertEqual(self.reports.statuses(), ["undo_failed"])
        self.assertIn("still live", self.reports[0][2])
        self.assertEqual(self.status_of("link_ops", "x"), "applied")

    def test_cleanup_update_raises(self):
        self.cleanup_op("<p>after</p>")
        wp = WP("<p>after</p>", broken=True)
        cleanup.apply(self.db, [cleanup_item("undo")], {}, {S: wp}, self.reports)
        self.assertEqual(self.reports.statuses(), ["undo_failed"])
        self.assertIn("still live", self.reports[0][2])
        self.assertEqual(self.status_of("cleanup_ops", "c" * 16), "applied")

    def test_no_login_with_a_recorded_change_is_undo_failed(self):
        self.link_op()
        self.cleanup_op("<p>after</p>")
        self.prune_op()
        links.apply(self.db, [link_item("undo")], {}, {}, self.reports)
        cleanup.apply(self.db, [cleanup_item("undo")], {}, {}, self.reports)
        prune.apply(self.db, [prune_item("undo")], {}, {S: SimpleNamespace(ok=False)}, self.reports)
        self.assertEqual(self.reports.statuses(), ["undo_failed"] * 3)
        for r in self.reports:
            self.assertIn("no WordPress login", r[2])
        self.assertEqual([self.status_of(t, i) for t, i in (("link_ops", "x"), ("cleanup_ops", "c" * 16),
                                                              ("prune_ops", "p" * 16))], ["applied"] * 3)

    def test_an_excluded_site_keeps_its_rule_and_says_so(self):
        self.prune_op(site="gearuptofit.com")
        prune.apply(self.db, [prune_item("undo", site="gearuptofit.com")], {}, {"gearuptofit.com": WP()}, self.reports)
        self.assertEqual(self.reports.statuses(), ["undo_failed"])
        self.assertIn("not done: gearuptofit.com", self.reports[0][2])

    def test_nothing_recorded_on_this_pc_is_still_failed(self):
        links.apply(self.db, [link_item("undo")], {}, {S: WP()}, self.reports)
        cleanup.apply(self.db, [cleanup_item("undo")], {}, {S: WP()}, self.reports)
        prune.apply(self.db, [prune_item("undo")], {}, {S: WP()}, self.reports)
        self.assertEqual(self.reports.statuses(), ["failed"] * 3)
        for r in self.reports:
            self.assertEqual(r[2], "nothing recorded to undo on this PC")

    def test_an_undo_whose_report_was_lost_is_reported_again(self):
        self.link_op(status="undone")
        self.cleanup_op("<p>after</p>", status="undone")
        self.prune_op(status="undone")
        wp = WP("<p>before</p><p>after</p>", broken=True)
        with patch.object(prune, "_rules_call", side_effect=AssertionError("no helper call")):
            links.apply(self.db, [link_item("undo")], {}, {S: wp}, self.reports)
            cleanup.apply(self.db, [cleanup_item("undo")], {}, {S: wp}, self.reports)
            prune.apply(self.db, [prune_item("undo")], {}, {S: wp}, self.reports)
        self.assertEqual(self.reports.statuses(), ["undone"] * 3)
        self.assertEqual(wp.calls, [])


class LostReportTest(Base):
    """A change applied on this PC whose report never reached the dashboard comes back 'approved': it is reported
    again from the local record, and WordPress is not touched."""

    def test_link_already_applied_is_reported_not_reapplied(self):
        self.link_op()
        wp = WP(LINKED, broken=True)
        links.apply(self.db, [link_item("approved")], {}, {S: wp}, self.reports)
        self.assertEqual(self.reports, [("x", "applied", "applied; visible to visitors", AT)])
        self.assertEqual(wp.calls, [])

    def test_cleanup_already_applied_is_reported_not_reapplied(self):
        self.cleanup_op("<p>after</p>")
        wp = WP("<p>after</p>", broken=True)
        settings = {"autonomous": True}
        cleanup.apply(self.db, [cleanup_item("approved")], settings, {S: wp}, self.reports)
        cleanup.apply(self.db, [cleanup_item("proposed")], settings, {S: wp}, self.reports)   # Autonomous mode
        self.assertEqual(self.reports, [("c" * 16, "applied", "cut 1 section; gone from the live page", AT)] * 2)
        self.assertEqual(wp.calls, [])
        self.assertIsNone(cleanup.breaker(self.db, S))

    def test_prune_already_applied_is_reported_not_reapplied(self):
        self.prune_op()
        with patch.object(prune, "_rules_call", side_effect=AssertionError("no helper call")), \
                patch.object(prune, "install_helper", side_effect=AssertionError("no install")):
            prune.apply(self.db, [prune_item("approved")], {}, {S: WP()}, self.reports)
        self.assertEqual(self.reports, [("p" * 16, "applied", "served noindex, follow; verified on the live page", AT)])

    def test_a_change_undone_and_approved_again_is_applied_again(self):
        self.link_op(status="undone")
        with patch.object(links, "_apply_one", return_value=(True, "applied; visible to visitors")) as one:
            links.apply(self.db, [link_item("approved")], {}, {S: WP(LINKED)}, self.reports)
        self.assertEqual(one.call_count, 1)
        self.assertEqual(self.reports.statuses(), ["applied"])


class UndoOnlyTest(Base):
    """While changes are paused the engine still takes changes back: undo_only processes the undo requests alone."""

    def run_undo_only(self, module, items, settings=None):
        with patch.object(module, "_undo", return_value=True) as undo, \
                patch.object(module, "_apply_one", return_value=(True, "ok")) as one:
            module.apply(self.db, items, settings or {}, {S: WP()}, self.reports, undo_only=True)
        self.assertEqual(undo.call_count, 1)
        self.assertEqual(undo.call_args[0][1]["status"], "undo")
        self.assertEqual(one.call_count, 0)
        self.assertEqual(self.reports, [])               # everything else is skipped without a word

    def test_links(self):
        self.link_op(lid="y")                             # even a lost report waits until changes resume
        self.run_undo_only(links, [link_item("undo"), link_item("approved", "y"), link_item("proposed", "z")])

    def test_cleanups(self):
        self.run_undo_only(cleanup, [cleanup_item("undo"), cleanup_item("approved", "d" * 16),
                                     cleanup_item("proposed", "e" * 16)], {"autonomous": True})

    def test_prunes(self):
        self.run_undo_only(prune, [prune_item("undo"), prune_item("approved", "q" * 16)])

    def test_default_still_applies_everything(self):
        with patch.object(links, "_undo") as undo, patch.object(links, "_apply_one", return_value=(True, "ok")) as one:
            links.apply(self.db, [link_item("undo"), link_item("approved", "y")], {}, {S: WP()}, self.reports)
        self.assertEqual((undo.call_count, one.call_count), (1, 1))


class BlockedLoginAlertTest(Base):
    """Autonomous cleanups waiting on a failed WordPress login: one warning per site per week, nothing reported."""

    def alerts(self):
        return self.db.execute("SELECT site, kind, severity, message FROM alerts").fetchall()

    def test_one_warning_a_week_when_autonomous_work_waits_for_a_login(self):
        items = [cleanup_item("proposed", "a" * 16, f"https://{S}/a/"), cleanup_item("proposed", "b" * 16, f"https://{S}/b/")]
        cleanup.apply(self.db, items, {"autonomous": True, "strict_opt_out": [S]}, {}, self.reports)
        got = [tuple(r) for r in self.alerts()]
        self.assertEqual(got, [(S, "autonomous_blocked_no_login", "warn",
                                f"2 automatic cleanups on {S} are waiting because the WordPress login failed.")])
        self.assertEqual(self.reports, [])
        cleanup.apply(self.db, items, {"autonomous": True}, {}, self.reports)
        self.assertEqual(len(self.alerts()), 1)

    def test_no_warning_when_nothing_would_run_on_its_own(self):
        owner = dict(cleanup_item("proposed"), sections=json.dumps([{"heading": "Sources and further reading"}]))
        cleanup.apply(self.db, [cleanup_item("proposed")], {}, {}, self.reports)                    # Autonomous mode off
        cleanup.apply(self.db, [owner], {"autonomous": True}, {}, self.reports)                     # owner-only section
        strict = dict(cleanup_item("proposed"), site="gearuptofit.com")
        cleanup.apply(self.db, [strict], {"autonomous": True}, {}, self.reports)                    # strict site
        self.assertEqual(self.alerts(), [])
        cleanup.apply(self.db, [cleanup_item("approved")], {}, {}, self.reports)
        self.assertEqual(self.reports.statuses(), ["failed"])                                       # as before
        self.assertEqual(self.alerts(), [])


class SiteGuardWindowTest(unittest.TestCase):
    def test_site_guard_runs_without_a_console_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            gate = Path(tmp) / "site_guard" / "site_guard.py"
            gate.parent.mkdir()
            gate.write_text("", encoding="utf-8")
            run = MagicMock(return_value=SimpleNamespace(returncode=0))
            with patch.dict(config.SITE_GATES, {"gearuptofit.com": gate}), patch.object(links.subprocess, "run", run):
                self.assertEqual(links._site_guard_check(), "CLEAN")
        expected = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        self.assertEqual(run.call_args.kwargs["creationflags"], expected)


if __name__ == "__main__":
    unittest.main()
