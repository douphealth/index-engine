"""P0 (16 Dec 2026): noindex incidents (cohort flips are never normalised as intentional) and the engine's own rules."""
import datetime as dt
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from engine import incident, links, prune, store

S = "wave.example"
NOW = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)


def ago(days):
    return (NOW - dt.timedelta(days=days)).isoformat()


class Base(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.db.row_factory = sqlite3.Row
        self.db.executescript(store.SCHEMA)
        for sql in store.MIGRATIONS:
            try:
                self.db.execute(sql)
            except sqlite3.OperationalError:
                pass

    def page(self, n, noindex=1, flipped_days=3, clicks=0):
        url = f"https://{S}/p{n}/"
        self.db.execute("INSERT INTO urls(url, site) VALUES(?,?)", (url, S))
        self.db.execute("INSERT INTO audits(url, status, hops, noindex, robots_google) VALUES(?,200,0,?,1)", (url, noindex))
        if clicks:
            self.db.execute("INSERT INTO perf(url, gsc_clicks) VALUES(?,?)", (url, clicks))
        if flipped_days is not None:
            self.db.execute("INSERT INTO alerts(at, site, url, kind, severity, message) VALUES(?,?,?,?,?,?)",
                            (ago(flipped_days), S, url, "became_blocked", "warn", "now noindex"))
        return url


class AttestationTests(unittest.TestCase):
    def test_expired_and_malformed_attestations_are_ignored(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "att.json"
            f.write_text(json.dumps([
                {"site": S, "scope": "all", "attested_at": (NOW - dt.timedelta(days=10)).date().isoformat()},
                {"site": "old.example", "scope": "all", "attested_at": (NOW - dt.timedelta(days=91)).date().isoformat()},
                {"site": "x.example", "urls": ["https://x.example/a/"], "attested_at": NOW.date().isoformat()},
                "junk"]), encoding="utf-8")
            att = incident.attestations(NOW, f)
        self.assertTrue(incident.attested(att, S, f"https://{S}/any/"))
        self.assertIsNone(incident.attested(att, "old.example", "https://old.example/a/"))
        self.assertTrue(incident.attested(att, "x.example", "https://x.example/a/"))
        self.assertIsNone(incident.attested(att, "x.example", "https://x.example/b/"))


class IncidentTests(Base):
    def test_a_cohort_of_five_opens_one_incident_alert_and_decision(self):
        urls = [self.page(i) for i in range(5)]
        for i in range(5, 300):
            self.page(i, noindex=0, flipped_days=None)
        inc = incident.detect(self.db, S, att={})
        self.assertEqual(inc["n"], 5)
        self.assertEqual(set(inc["urls"]), set(urls))
        a = self.db.execute("SELECT severity, message FROM alerts WHERE kind='noindex_incident'").fetchone()
        self.assertEqual(a["severity"], "high")
        self.assertIn("Engine-applied rules here: 0", a["message"])
        d = incident.decisions(self.db, S)
        self.assertEqual((len(d), d[0]["tier"]), (1, 1))
        from engine import actioncards
        self.assertEqual(len(actioncards.clean(d, [S])), 1, "the decision keeps the shared contract")

    def test_one_equity_page_is_enough(self):
        self.page(1, clicks=4)
        for i in range(2, 400):
            self.page(i, noindex=0, flipped_days=None)
        self.assertEqual(incident.detect(self.db, S, att={})["equity_pages"], 1)

    def test_pruned_attested_old_and_small_cohorts_open_nothing(self):
        pruned = self.page(1)
        self.db.execute("INSERT INTO prune_ops(id, site, url, action, status, applied_at) VALUES('p', ?, ?, 'noindex', 'applied', ?)",
                        (S, pruned, ago(4)))
        for i in range(2, 6):
            self.page(i)
        self.page(9, flipped_days=20)                               # outside the 14-day window
        for i in range(10, 400):
            self.page(i, noindex=0, flipped_days=None)
        self.assertIsNone(incident.detect(self.db, S, att={}))       # 4 unexplained of ~400: under both thresholds
        att = {S: [{"all": True, "urls": set(), "reason": "", "attested_at": NOW.date().isoformat()}]}
        for i in range(400, 410):
            self.page(i)
        self.assertIsNone(incident.detect(self.db, S, att=att))

    def test_an_incident_freezes_links_prunes_and_closes_when_explained(self):
        urls = [self.page(i) for i in range(6)]
        incident.detect(self.db, S, att={})
        self.assertTrue(set(urls) <= incident.frozen_urls(self.db))
        applied = []
        lk = {"id": "1" * 16, "site": S, "source": f"https://{S}/other/", "target": urls[0], "anchor": "a b", "status": "approved"}
        with patch.object(links, "_apply_one", lambda db, lk, wpc, auto=False: applied.append(lk) or (True, "ok")), \
                patch.object(links, "_log_change"):
            links.apply(self.db, [lk], {}, {S: object()}, lambda *a: None)
        self.assertEqual(applied, [])
        reports = []
        with patch("engine.recovery.revalidate", return_value=None), patch.object(prune, "_apply_one") as one:
            prune.apply(self.db, [{"id": "2" * 16, "site": S, "url": f"https://{S}/x/", "action": "noindex",
                                   "status": "approved"}], {}, {S: type("W", (), {"ok": True})()}, lambda *a: reports.append(a))
            one.assert_not_called()
        att = {S: [{"all": True, "urls": set(), "reason": "", "attested_at": NOW.date().isoformat()}]}
        self.assertIsNone(incident.detect(self.db, S, att=att))
        self.assertEqual(incident.frozen_urls(self.db), set())


class RulesAuditTests(Base):
    def test_rules_this_pc_never_applied_raise_an_urgent_alert(self):
        self.db.execute("INSERT INTO prune_ops(id, site, url, action, post_id, status, applied_at) "
                        "VALUES('p', ?, ?, 'noindex', 11, 'applied', ?)", (S, f"https://{S}/mine/", ago(3)))

        class R:
            def __init__(self, code, body):
                self.status_code, self._b = code, body

            def json(self):
                return self._b
        snippets = R(200, [{"id": 5, "name": prune.HELPER_NAME, "active": True}])
        with patch.object(prune, "_wp", return_value=snippets), \
                patch.object(prune, "helper_rules", return_value={"noindex": {"11": "x", "12": "y"}, "redirects": {}}):
            rec = incident.audit_rules(self.db, S, object(), force=True)
        self.assertEqual((rec["helper"], rec["noindex"], rec["unexplained"]), ("active", 2, ["noindex post 12"]))
        a = self.db.execute("SELECT severity, message FROM alerts WHERE kind='engine_rules_unexplained'").fetchone()
        self.assertEqual(a["severity"], "high")
        self.assertIn("1 UNEXPLAINED", incident.rules_note(self.db, S))
        self.assertIn("Engine-applied rules here: 1", incident.rules_note(self.db, S))


if __name__ == "__main__":
    unittest.main()
