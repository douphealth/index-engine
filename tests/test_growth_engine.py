"""Growth engine (Dec 2026): search equity at risk, noindex source, content churn, recorded interventions, DataforSEO."""
import datetime as dt
import json
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from engine import alerts, churn, config, dataforseo, equity, interventions, ledger, store

S = "site.example"
UTC = dt.timezone.utc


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


def U(p):
    return f"https://{S}/{p}/" if p else f"https://{S}/"


def audit(db, url, status=200, hops=0, final=None, noindex=0, src=None, canonical_state="self", canonical=None):
    db.execute("INSERT OR REPLACE INTO audits(url, checked_at, status, hops, final_url, noindex, noindex_src, canonical, "
               "canonical_state, robots_google) VALUES(?,?,?,?,?,?,?,?,?,1)",
               (url, dt.datetime.now(UTC).isoformat(timespec="seconds"), status, hops, final or url, noindex, src,
                canonical, canonical_state))


class FakeGoogle:
    def __init__(self, rows):
        self.rows, self.calls = rows, []

    def search_pages(self, prop, start, end, final=False):
        self.calls.append((prop, start, end))
        return self.rows


class Resp:
    def __init__(self, status=200, text="", headers=None, body=None):
        self.status_code, self.text, self.headers, self._body = status, text, headers or {}, body

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


# ---------------------------------------------------------------- equity

class EquityPullTests(unittest.TestCase):
    def test_pull_aggregates_16_months_and_is_weekly(self):
        db = new_db()
        g = FakeGoogle([{"keys": [U("a")], "clicks": 3, "impressions": 700, "position": 4.0},
                        {"keys": [U("a").rstrip("/")], "clicks": 1, "impressions": 100, "position": 8.0},
                        {"keys": ["https://other.example/x/"], "clicks": 9, "impressions": 900, "position": 1.0}])
        db.execute("INSERT INTO urls(url, site) VALUES(?,?)", (U("a"), S))
        self.assertEqual(equity.pull(db, g, {S: "sc-domain:" + S}, today=dt.date(2026, 12, 9)), 1)
        row = db.execute("SELECT * FROM page_equity WHERE url=?", (U("a"),)).fetchone()
        self.assertEqual((row["clicks"], row["impr"]), (4, 800))       # the variant spelling is credited to the page
        self.assertEqual(row["pos"], 4.5)                                # impression-weighted
        self.assertIsNone(db.execute("SELECT 1 FROM page_equity WHERE url LIKE 'https://other%'").fetchone())
        start, end = g.calls[0][1], g.calls[0][2]
        self.assertEqual(end, dt.date(2026, 12, 7))
        self.assertEqual((end - start).days, equity.WINDOW_DAYS - 1)
        self.assertEqual(equity.pull(db, g, {S: "p"}), 0)                # not due again within the week
        self.assertEqual(len(g.calls), 1)


class EquityJudgeTests(unittest.TestCase):
    def setUp(self):
        self.db = new_db()
        rows = [(U("keto"), 0, 762, 6.0), (U("gone"), 4, 300, 5.0), (U("home"), 0, 316, 7.0), (U("ok"), 2, 500, 3.0),
                (U("tiny"), 0, 20, 30.0), (U("pruned"), 0, 400, 9.0), (U("ignored"), 0, 400, 9.0),
                (U("unlisted"), 12, 1500, 4.0)]
        self.db.executemany("INSERT INTO page_equity(url, site, clicks, impr, pos) VALUES(?,?,?,?,?)",
                            [(u, S, c, i, p) for u, c, i, p in rows])
        audit(self.db, U("keto"), noindex=1, src="meta")
        audit(self.db, U("gone"), status=404)
        audit(self.db, U("home"), hops=1, final=U(""))
        audit(self.db, U("ok"))
        audit(self.db, U("tiny"), noindex=1, src="meta")
        audit(self.db, U("pruned"), noindex=1, src="meta")
        audit(self.db, U("ignored"), noindex=1, src="meta")
        self.db.execute("INSERT INTO prune_ops(id, site, url, action, status) VALUES('p1', ?, ?, 'noindex', 'applied')",
                        (S, U("pruned")))
        self.db.execute("INSERT INTO owner_state(url, site, ignored) VALUES(?,?,1)", (U("ignored"), S))

    def test_only_equity_pages_out_of_search_and_not_handled(self):
        got = {it["url"]: it["state"] for it in equity.check(self.db, S)}
        self.assertEqual(got, {U("keto"): "noindex", U("gone"): "gone", U("home"): "redirect_home"})

    def test_unaudited_page_is_read_live_like_the_audit_reads_it(self):
        calls = []

        def fetch(url, rp):
            calls.append(url)
            return {"url": url, "checked_at": dt.datetime.now(UTC).isoformat(timespec="seconds"), "status": 200,
                    "final_url": url, "hops": 0, "noindex": 1, "noindex_src": "meta", "canonical": None,
                    "canonical_state": "self", "error": None}

        self.assertEqual(equity.probe(self.db, S, fetch=fetch), 1)
        self.assertEqual(calls, [U("unlisted")])
        got = {it["url"]: it for it in equity.check(self.db, S)}
        self.assertEqual(got[U("unlisted")]["state"], "noindex")
        self.assertEqual(equity.probe(self.db, S, fetch=fetch), 0)          # fresh for EQUITY_EVIDENCE_DAYS

    def test_noindex_served_outside_yoast_is_named(self):
        items = equity.check(self.db, S)

        class Sess:
            def get(self, url, **kw):
                self.url = url
                return Resp(200, headers={"Content-Type": "application/json"},
                            body={"json": {"robots": {"index": "index", "follow": "follow"}}})

        sess = Sess()
        self.assertEqual(equity.source(self.db, S, items, sess), 1)
        self.assertIn("/wp-json/yoast/v1/get_head?url=https%3A%2F%2Fsite.example%2Fketo%2F", sess.url)
        keto = next(i for i in items if i["url"] == U("keto"))
        self.assertEqual(keto["source"], "outside_yoast")
        self.assertIn("served outside Yoast", equity._detail(keto))

    def test_site_without_yoast_api_is_asked_once(self):
        audit(self.db, U("tiny2"), noindex=1)
        items = [{"url": U("keto"), "state": "noindex"}, {"url": U("tiny2"), "state": "noindex"}]
        n = []

        class Sess:
            def get(self, url, **kw):
                n.append(url)
                return Resp(404, headers={"Content-Type": "text/html"})

        equity.source(self.db, S, items, Sess())
        self.assertEqual(len(n), 1)

    def test_alert_groups_pages_rates_by_stakes_and_clears_when_back(self):
        found = {S: equity.check(self.db, S)}
        equity.raise_alerts(self.db, found)
        a = self.db.execute("SELECT * FROM alerts WHERE kind='equity_at_risk'").fetchone()
        self.assertEqual(a["severity"], "warn")
        self.assertIn("3 pages that earned Google search traffic in the last 16 months", a["message"])
        self.assertNotIn("/home/ (", a["message"].split("Bring back")[1])
        self.assertEqual(alerts.resolve_cleared(self.db), 0)
        time.sleep(1.1)                                                     # only an answer newer than the alert clears it
        audit(self.db, U("keto"))
        audit(self.db, U("gone"))
        audit(self.db, U("home"))
        self.assertEqual(alerts.resolve_cleared(self.db), 1)

    def test_page_with_real_clicks_is_urgent(self):
        self.db.execute("UPDATE page_equity SET clicks=25 WHERE url=?", (U("gone"),))
        equity.raise_alerts(self.db, {S: equity.check(self.db, S)})
        self.assertEqual(self.db.execute("SELECT severity FROM alerts WHERE kind='equity_at_risk'").fetchone()[0], "high")

    def test_csv(self):
        with tempfile.TemporaryDirectory() as d:
            p = equity.write_csv({S: equity.check(self.db, S)}, Path(d) / "e.csv")
            lines = p.read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines[0].split(",")[:3], ["site", "url", "state"])
        self.assertEqual(len(lines), 4)


# ---------------------------------------------------------------- churn

def wp_listing(n, modified, published="2024-01-01T00:00:00"):
    return {U(f"p{i}"): ("post", modified, published) for i in range(n)}


class ChurnTests(unittest.TestCase):
    def setUp(self):
        self.db = new_db()
        self.db.executemany("INSERT INTO urls(url, site, in_wp) VALUES(?,?,1)", [(U(f"p{i}"), S) for i in range(100)])
        self.now = dt.datetime(2026, 12, 9, 15, tzinfo=UTC)

    def test_record_keeps_each_distinct_save_once(self):
        self.assertEqual(churn.record(self.db, S, wp_listing(3, "2026-12-08T10:00:00")), 3)
        self.assertEqual(churn.record(self.db, S, wp_listing(3, "2026-12-08T10:00:00")), 0)
        self.assertEqual(churn.record(self.db, S, wp_listing(3, "2026-12-09T10:00:00")), 3)

    def test_bulk_rewrite_by_others_raises_urgent_alert_and_clears(self):
        churn.record(self.db, S, wp_listing(40, "2026-12-08T10:00:00"))
        s = churn.state(self.db, S, self.now)
        self.assertEqual((s["posts"], s["total"], s["level"]), (40, 100, "high"))
        churn.raise_alerts(self.db, [S], self.now)
        a = self.db.execute("SELECT * FROM alerts WHERE kind='content_churn'").fetchone()
        self.assertEqual(a["severity"], "high")
        self.assertIn("40 of 100 published posts", a["message"])
        later = self.now + dt.timedelta(days=10)
        self.assertIsNone(churn.state(self.db, S, later)["level"])

    def test_new_posts_and_engine_own_saves_are_not_churn(self):
        wp = wp_listing(30, "2026-12-08T10:00:00", published="2026-12-08T09:30:00")      # 30 new posts
        churn.record(self.db, S, wp)
        self.assertEqual(churn.state(self.db, S, self.now)["posts"], 0)
        db = new_db()
        db.executemany("INSERT INTO urls(url, site, in_wp) VALUES(?,?,1)", [(U(f"p{i}"), S) for i in range(100)])
        churn.record(db, S, wp_listing(30, "2026-12-08T10:05:00"))
        db.executemany("INSERT INTO cleanup_ops(id, site, url, status, applied_at) VALUES(?,?,?,'applied',?)",
                       [(f"c{i}", S, U(f"p{i}"), "2026-12-08T10:00:00+00:00") for i in range(30)])
        self.assertEqual(churn.state(db, S, self.now)["posts"], 0)

    def test_ordinary_editing_is_quiet(self):
        churn.record(self.db, S, wp_listing(5, "2026-12-08T10:00:00"))
        self.assertIsNone(churn.state(self.db, S, self.now)["level"])
        self.assertEqual(churn.raise_alerts(self.db, [S], self.now), 0)


# ---------------------------------------------------------------- interventions + ledger

def record(**kw):
    r = {"id": "2026-12-09-test-fix", "site": S, "urls": [U("a"), U("b")], "executed_at": "2026-12-09T12:59:00Z",
         "change": "prerendered hubs", "hypothesis": "404s become 200", "expected": "up", "actor": "claude-thread",
         "ref": "https://github.com/x/y/pull/20", "rollback": "revert 28265e4"}
    r.update(kw)
    return r


class InterventionTests(unittest.TestCase):
    def test_validation(self):
        ok = interventions.validate(record(), [S])
        self.assertEqual(ok["urls"], [U("a"), U("b")])
        for bad, why in ((record(site="nope.example"), "not one of"), (record(urls=["https://other.example/x/"]), "not a page"),
                         (record(executed_at="2026-12-09 12:59"), "zone"), (record(id="Bad Id!"), "'id'"),
                         (record(expected="sideways"), "expected"), (record(status="rolled_back"), "rolled_back_at"),
                         (record(hypothesis=""), "hypothesis"), (record(urls=[]), "urls")):
            with self.assertRaises(ValueError) as e:
                interventions.validate(bad, [S])
            self.assertIn(why, str(e.exception))

    def _folder(self, d, recs):
        Path(d, "a.json").write_text(json.dumps(recs), encoding="utf-8")
        Path(d, "broken.json").write_text("{not json", encoding="utf-8")
        return Path(d)

    def test_load_and_ledger_measures_each_page_as_external(self):
        db = new_db()
        with tempfile.TemporaryDirectory() as d:
            got = interventions.load(db, self._folder(d, [record(), record(id="2026-12-09-bad", site="x.example")]), [S])
        self.assertEqual((got["ok"], got["invalid"], got["files"]), (1, 2, 2))
        now = dt.datetime(2026, 12, 9, 14, tzinfo=UTC)
        res = ledger.sync(db, now=now)
        self.assertEqual(res["new"], 2)
        rows = db.execute("SELECT * FROM action_ledger WHERE kind='external' ORDER BY url").fetchall()
        self.assertEqual([r["url"] for r in rows], [U("a"), U("b")])
        self.assertEqual({r["op_ref"] for r in rows}, {"2026-12-09-test-fix"})
        self.assertEqual(rows[0]["baseline_src"], "captured")
        self.assertIsNotNone(rows[0]["next_due"])
        cells = ledger._cells("external", {"google": {"state": "discovered"}})
        self.assertIn((28, "index"), cells)                              # measured like the engine's own changes
        self.assertIn((56, "google"), cells)
        rep = interventions.report(db)
        self.assertEqual({r["id"] for r in rep if r["error"]}, {"2026-12-09-bad", "file:broken"})

    def test_rollback_is_mirrored_with_its_own_time(self):
        db = new_db()
        with tempfile.TemporaryDirectory() as d:
            interventions.load(db, self._folder(d, [record()]), [S])
            ledger.sync(db, now=dt.datetime(2026, 12, 9, 14, tzinfo=UTC))
            Path(d, "a.json").write_text(json.dumps([record(status="rolled_back", rolled_back_at="2026-12-10T08:00:00Z")]))
            interventions.load(db, Path(d), [S])
        ledger.sync(db, now=dt.datetime(2026, 12, 11, tzinfo=UTC))
        r = db.execute("SELECT status, undone_at FROM action_ledger WHERE kind='external' LIMIT 1").fetchone()
        self.assertEqual(r["status"], "undone")
        self.assertTrue(r["undone_at"].startswith("2026-12-10T08:00"))

    def test_missing_folder_is_quiet(self):
        self.assertEqual(interventions.load(new_db(), Path("/nonexistent/x"), [S])["files"], 0)

    def test_other_writers_are_noted_on_measured_cells(self):
        db = new_db()
        t = dt.datetime(2026, 11, 1, tzinfo=UTC)
        db.execute("INSERT INTO post_saves(url, site, modified, published) VALUES(?,?,?,?)",
                   (U("a"), S, "2026-11-05T10:00:00", "2024-01-01T00:00:00"))
        row = {"site": S, "url": U("a")}
        out = {"7": {"refetch": {"y": 1, "c": 0.2, "n_c": 9}}, "28": {"google": {"skip": "too few"}}}
        ledger._note_others(db, row, t, out, {})
        self.assertTrue(out["7"]["refetch"]["others_saved"])
        self.assertNotIn("others_saved", out["28"]["google"])


# ---------------------------------------------------------------- DataforSEO

ANSWER = {"cost": 0.0102, "tasks": [{"status_code": 20000, "cost": 0.0102, "result": [{"items": [
    {"year": 2026, "month": m, "metrics": {"organic": {"count": c, "pos_1": 1, "pos_2_3": 2, "pos_4_10": 3, "etv": 12.5}}}
    for m, c in ((1, 90), (2, 95), (3, 100), (4, 100), (5, 104), (6, 40), (7, 10), (8, 0), (9, 0), (10, 2), (11, 1))]}]}]}


class DataforseoTests(unittest.TestCase):
    def test_parse(self):
        rows, cost = dataforseo.parse(ANSWER)
        self.assertEqual(rows[0], ("2026-01", 90, 3, 6, 12.5))
        self.assertEqual(cost, 0.0102)
        with self.assertRaises(RuntimeError):
            dataforseo.parse({"tasks": [{"status_code": 40100, "status_message": "auth"}]})

    def test_no_credentials_no_call(self):
        with mock.patch.object(dataforseo, "credentials", return_value=None):
            sess = mock.Mock()
            self.assertEqual(dataforseo.pull(new_db(), [S], session=sess), 0)
            sess.post.assert_not_called()

    def test_pull_budget_and_collapse_alert(self):
        db = new_db()
        sess = mock.Mock()
        sess.post.return_value = Resp(200, body=ANSWER)
        with mock.patch.object(dataforseo, "credentials", return_value=("login-x", "secret-pw")), \
                mock.patch.object(dataforseo, "_month", return_value="2026-12"), \
                mock.patch.object(config, "DATAFORSEO_MONTHLY_USD", 0.025):    # one reservation (0.02) fits, two do not
            self.assertEqual(dataforseo.pull(db, [S, "two.example", "three.example"], session=sess), 1)
            self.assertEqual(sess.post.call_count, 1)                 # the second site would pass the cap: first stops
            self.assertAlmostEqual(dataforseo.spent(db), 0.0102)
            args = sess.post.call_args
            self.assertEqual(args.kwargs["json"][0]["target"], S)
            dataforseo.raise_alerts(db, [S])
            v = dataforseo.verdict(db, S)
        self.assertEqual((v["latest"], v["peak"], v["peak_month"]), (1, 104, "2026-05"))
        a = db.execute("SELECT * FROM alerts WHERE kind='rankings_collapsed'").fetchone()
        self.assertIn("third-party sample", a["message"])

    def test_current_partial_month_is_not_compared(self):
        db = new_db()
        db.executemany("INSERT INTO rank_history(site, month, keywords) VALUES(?,?,?)",
                       [(S, "2026-09", 100), (S, "2026-10", 100), (S, "2026-11", 100), (S, "2026-12", 0)])
        with mock.patch.object(dataforseo, "_month", return_value="2026-12"):
            self.assertEqual(dataforseo.verdict(db, S)["latest"], 100)


if __name__ == "__main__":
    unittest.main()
