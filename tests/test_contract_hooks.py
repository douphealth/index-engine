"""v3 shared contracts: the schema every package writes to, and the hooks they fill.

The table, column and index names below are the binding contract (shared_contracts section 1); a package that needs
another one changes the contract first."""
import datetime as dt
import shutil
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from engine import bing, brain, config, links, publish, recovery, store, util

NEW_TABLES = {
    "aeo_pages": ["url", "version", "digest", "extracted_at", "changed_at", "data", "terms"],
    "llms_txt": ["site", "fetched_at", "status", "kind", "sha", "text"],
    "link_auto": ["id", "auto"],
    "revenue": ["import_id", "source", "kind", "site", "url", "day_start", "day_end", "amount", "orders", "currency"],
    "revenue_imports": ["id", "origin", "name", "source", "rows", "rejected", "sites", "day_start", "day_end", "status",
                        "error", "replaced", "imported_at"],
    "ga4_pages": ["site", "url", "channel", "start", "end", "sessions", "key_events", "transactions", "purchase_revenue",
                  "total_revenue", "fetched_at"],
    "model_eval": ["evaluated_at", "spec", "role", "registered_at", "cut", "n_train", "n_test", "test_indexed", "clusters",
                   "brier", "ece", "auc", "auc_within", "transition_auc", "diff", "diff_lo", "diff_hi", "decision",
                   "reason", "calib"],
    "action_ledger": ["id", "kind", "site", "url", "op_ref", "executed_at", "actor", "backup", "status", "undone_at",
                      "lead_id", "arm", "baseline", "baseline_src", "outcomes", "next_due", "measured_at"],
}
NEW_INDEXES = {"triage_site": ("triage", ["site"]), "snapshots_site": ("snapshots", ["site", "run_at"]),
               "gsc_history_url": ("gsc_history", ["url", "inspected_at"]),
               "revenue_site": ("revenue", ["site", "source", "day_start"]),
               "ledger_kind": ("action_ledger", ["kind", "executed_at"]), "ledger_url": ("action_ledger", ["url"]),
               "ledger_due": ("action_ledger", ["next_due"])}
NEW_COLUMNS = {"triage": ["cls", "cause", "confidence", "cause_action", "evidence", "fresh"],
               "ai_access": ["known_state"], "page_trend": ["b_90"]}
# The columns engines before v3 insert into link_ops positionally (links.py:890 on main 0619624): never more.
LINK_OPS_V2 = ["id", "site", "source", "target", "anchor", "post_id", "post_type", "status", "applied_at", "backup",
               "result"]


def columns(db, table):
    return [r[1] for r in db.execute(f"PRAGMA table_info({table})")]


def schema_dump(db):
    return sorted(tuple(r) for r in db.execute("SELECT type, name, tbl_name, sql FROM sqlite_master"))


def pre_v3(path):
    """A database as the engine left it before v3: the schema and migrations without anything this contract adds."""
    db = sqlite3.connect(str(path))
    script = "\n".join(line for line in store.SCHEMA.splitlines() if not line.lstrip().startswith("--"))
    new_names = set(NEW_TABLES) | set(NEW_INDEXES)
    for stmt in script.split(";"):
        words = set(stmt.replace("(", " ").split())
        if stmt.strip() and not words & new_names:
            db.execute(stmt)
    new_alters = {f"ALTER TABLE {t} ADD COLUMN {c}" for t, cs in NEW_COLUMNS.items() for c in cs}
    for sql in store.MIGRATIONS:
        if any(sql.startswith(a + " ") for a in new_alters):
            continue
        try:
            db.execute(sql)
        except sqlite3.OperationalError:
            pass
    db.commit()
    return db


class SchemaContract(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "state.db"

    def test_a_fresh_database_has_every_new_table_column_and_index(self):
        db = store.connect(self.path)
        self.addCleanup(db.close)
        for table, cols in NEW_TABLES.items():
            self.assertEqual(columns(db, table), cols, table)
        for table, cols in NEW_COLUMNS.items():
            self.assertEqual(columns(db, table)[-len(cols):], cols, table)
        for name, (table, cols) in NEW_INDEXES.items():
            row = db.execute("SELECT tbl_name FROM sqlite_master WHERE type='index' AND name=?", (name,)).fetchone()
            self.assertIsNotNone(row, name)
            self.assertEqual(row[0], table)
            self.assertEqual([r[2] for r in db.execute(f"PRAGMA index_info({name})")], cols, name)
        ledger = {r[1]: r for r in db.execute("PRAGMA table_info(action_ledger)")}
        self.assertEqual((ledger["status"][3], ledger["status"][4]), (1, "'live'"))
        self.assertEqual(ledger["outcomes"][4], "'{}'")

    def test_a_rolled_back_engine_can_still_record_its_links(self):
        """Engines before v3 save the post, then INSERT OR REPLACE INTO link_ops VALUES(11 values). If the PC rolls back
        after v3 migrated its database, that insert must still work, or links reach WordPress with no record, no daily
        cap and no Undo. So v3 adds no column to link_ops."""
        db = store.connect(self.path)
        self.addCleanup(db.close)
        self.assertEqual(columns(db, "link_ops"), LINK_OPS_V2)
        db.execute("INSERT OR REPLACE INTO link_ops VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                   ("x", "a.example", "https://a.example/s/", "https://a.example/t/", "words", 1, "post", "applied",
                    "2026-12-03T10:00:00+00:00", "{}", "applied; visible to visitors"))
        self.assertEqual(db.execute("SELECT status FROM link_ops WHERE id='x'").fetchone()[0], "applied")

    def test_a_second_connect_changes_nothing(self):
        db = store.connect(self.path)
        before = schema_dump(db)
        db.close()
        db = store.connect(self.path)
        self.addCleanup(db.close)
        self.assertEqual(schema_dump(db), before)

    def test_an_older_database_upgrades_with_its_rows_unchanged(self):
        old = pre_v3(self.path)
        self.assertNotIn("cls", columns(old, "triage"))
        self.assertIsNone(old.execute("SELECT 1 FROM sqlite_master WHERE name='action_ledger'").fetchone())
        for i in range(30):
            url = f"https://a.example/p{i}/"
            old.execute("INSERT INTO urls(url, site) VALUES(?, 'a.example')", (url,))
            old.execute("INSERT INTO triage(url, site, bucket, value) VALUES(?, 'a.example', 'INDEXED', ?)", (url, i))
            old.execute("INSERT INTO link_ops(id, site, source, target, status) VALUES(?, 'a.example', ?, ?, 'applied')",
                        (f"l{i}", url, url + "x/"))
            old.execute("INSERT INTO cleanup_ops(id, site, url, status) VALUES(?, 'a.example', ?, 'applied')", (f"c{i}", url))
            old.execute("INSERT INTO page_trend(url, site, b_now) VALUES(?, 'a.example', ?)", (url, i))
            old.execute("INSERT INTO gsc_history(url, inspected_at, coverage) VALUES(?, '2026-11-01', 'x')", (url,))
        old.commit()
        tables = ("urls", "triage", "link_ops", "cleanup_ops", "page_trend", "gsc_history")
        counts = {t: old.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables}
        triage = old.execute("SELECT url, site, bucket, value FROM triage ORDER BY url").fetchall()
        old.close()
        db = store.connect(self.path)
        self.addCleanup(db.close)
        self.assertEqual({t: db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables}, counts)
        self.assertEqual([tuple(r) for r in db.execute("SELECT url, site, bucket, value FROM triage ORDER BY url")],
                         [tuple(r) for r in triage])
        self.assertEqual(db.execute("SELECT COUNT(*) FROM triage WHERE cls IS NOT NULL OR evidence IS NOT NULL")
                         .fetchone()[0], 0)
        self.assertEqual(db.execute("SELECT COUNT(*) FROM link_auto").fetchone()[0], 0)
        for name in NEW_INDEXES:
            self.assertIsNotNone(db.execute("SELECT 1 FROM sqlite_master WHERE name=?", (name,)).fetchone(), name)


class WP:
    """A WordPress client holding one post in memory."""

    def __init__(self):
        self.content = "<p>Read the guide on anchor words before you start planting.</p>"

    def find(self, url):
        return 7, "posts"

    def raw(self, post_id, post_type):
        return self.content, None

    def update(self, post_id, post_type, new, **kw):
        self.content = new


class LinkOpsAuto(unittest.TestCase):
    """link_ops.auto says whether the autopilot added the link (1) or the owner approved it (0)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = store.connect(Path(self.tmp.name) / "state.db")
        self.addCleanup(self.db.close)
        self.wp = WP()

        class Page:
            text = property(lambda _: self.wp.content)

        for target, attr, value in ((links, "_backups", lambda: Path(self.tmp.name) / "backups"),
                                    (links, "get", lambda *a, **k: Page()), (links, "purge", lambda *a: "purged"),
                                    (links, "visible_to_visitors", lambda *a: (True, None, None)),
                                    (links.time, "sleep", lambda s: None), (links, "_log_change", lambda *a: None),
                                    (links, "_site_guard_check", lambda: "CLEAN")):
            p = patch.object(target, attr, value)
            p.start()
            self.addCleanup(p.stop)

    def applied(self, status):
        lk = {"id": f"{status:0>16}", "site": "a.example", "source": "https://a.example/s/",
              "target": f"https://a.example/{status}/", "anchor": "anchor words", "status": status}
        reports = []
        links.apply(self.db, [lk], {"link_autopilot": True, "strict_opt_out": ["a.example"]}, {"a.example": self.wp},
                    lambda *a: reports.append(a))
        self.assertEqual(reports[0][1], "applied", reports)
        return self.db.execute("SELECT l.status, a.auto, l.result FROM link_ops l LEFT JOIN link_auto a ON a.id = l.id "
                               "WHERE l.id=?", (lk["id"],)).fetchone()

    def test_a_proposed_link_the_autopilot_applies_is_auto(self):
        row = self.applied("proposed")
        self.assertEqual((row["status"], row["auto"], row["result"]), ("applied", 1, "applied; visible to visitors"))

    def test_a_link_the_owner_approved_is_not_auto(self):
        row = self.applied("approved")
        self.assertEqual((row["status"], row["auto"]), ("applied", 0))


class BingNinetyDays(unittest.TestCase):
    """page_trend.b_90: a page's Bing clicks over the 90 days ending at the series end (bing.store_page_trend)."""

    def test_b_90_is_the_sum_of_the_last_90_days(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        db = store.connect(Path(tmp) / "state.db")
        self.addCleanup(db.close)
        end = dt.date(2026, 11, 30)
        days = [(end - dt.timedelta(days=k)).isoformat() for k in range(120)]       # newest first
        url, old_only, known = "https://a.example/p/", "https://a.example/old/", "https://a.example/known/"
        daily = {url: {d: (k + 1, 10) for k, d in enumerate(days)},                   # clicks k+1 on the day k back
                 old_only: {days[70]: (5, 9)}, known: {days[80]: (4, 8)}}
        db.execute("INSERT INTO page_trend(url, site, g_now) VALUES(?, 'a.example', 3)", (known,))
        bing.store_page_trend(db, "a.example", daily)
        rows = {r["url"]: r for r in db.execute("SELECT url, b_now, b_prev, b_90, b_end FROM page_trend")}
        self.assertEqual(rows[url]["b_90"], sum(range(1, 91)))
        self.assertEqual((rows[url]["b_now"], rows[url]["b_prev"]), (sum(range(1, 29)), sum(range(29, 57))))
        self.assertEqual(rows[url]["b_end"], end.isoformat())
        self.assertNotIn(old_only, rows)                    # no new row for clicks older than both 28-day windows ...
        self.assertEqual(rows[known]["b_90"], 4)            # ... but a page already listed keeps them
        bing.store_page_trend(db, "a.example", {url: {days[0]: (2, 3)}})
        self.assertEqual({r[0]: r[1] for r in db.execute("SELECT url, b_90 FROM page_trend")},
                         {url: 2, known: 0})


ROOT = Path(__file__).resolve().parents[1]
# shared_contracts section 2: each anchor line, exactly as a wave-2 package replaces it, and the line it follows (+1)
# or precedes (-1).
# What each package's hook block calls once it has replaced its anchor line (plan shared contracts section 2).
WIRED = {"# hook:diagnose": "diagnose.run(db, results)", "# hook:learning": "ledger.sync(db)",
         "# hook:keywords": "keywords.decisions(site, res[", "# hook:aeo": "aeo.analyze(db, site)",
         "# hook:value": "value.rank(results, actions, vals", "# hook:ledger-measure": "ledger.measure(db, gclient, props",
         "# hook:llms": "_aeo.fetch_llms(db, sites)", "# hook:revenue": "revenue.import_folder(db)"}
# LRN may change the line next to its anchor (it shares a cache with the measure call and passes calibration to score).
NEIGHBOUR = {"# hook:ledger-measure": "            _mcache = {}; measured.measure(db, gclient, props, cache=_mcache)"}
HOOKS = {
    "engine/brain.py": [("    # hook:diagnose", -1, "    pruned, demoted = prune_targets(db, results), demoted_sites(results)"),
                        ("    # hook:learning", -1, "    meta, actions, gains, potential = model.score("),
                        ("        # hook:keywords", 1, '        res["opportunities"] = opportunities.analyze('),
                        ("        # hook:aeo", 1, '        res["ai_access"] = aiaccess.summary(db, site)'),
                        ("    # hook:value", 1, "    link_sources(actions, results)")],
    "indexengine.py": [("            # hook:ledger-measure", 1, "            measured.measure(db, gclient, props)"),
                       ("            # hook:llms", 1, "            aiaccess.run(db, sites)"),
                       ("            # hook:revenue", 1, "            crawl.pull(db, sites)")],
}
SITE = "a.test"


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


def decision(slug, **extra):
    return {"id": f"diagnose:{SITE}:{slug}", "producer": "diagnose", "kind": "indexation", "site": SITE,
            "url": f"https://{SITE}/{slug}/", "title": f"Fix {slug}", "why": "Google has not indexed it.",
            "evidence": [{"label": "Google", "value": "Crawled, not indexed", "source": "gsc_inspection", "at": None}],
            "impact": {"value": 1, "unit": "pages_indexed", "low": 0, "high": 1, "confidence": "low",
                       "basis": "One page."}, **extra}


class AnalysisHooks(unittest.TestCase):
    """brain.analyze gathers the decisions the producers put in results[site]['decisions'], publish validates them, and
    every hook line sits where the contract says, once."""

    def setUp(self):
        self.db = memory_db()
        self.addCleanup(self.db.close)
        now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
        for k, path in enumerate(("/", "/tents/", "/stoves/")):
            url, at = f"https://{SITE}{path}", (now - dt.timedelta(days=2 + k)).isoformat()
            self.db.execute("INSERT INTO urls(url, site, kind, in_sitemap, in_wp, first_seen, published) "
                            "VALUES(?,?,'post',1,1,?,?)", (url, SITE, at, at))
            self.db.execute("INSERT INTO audits(url, checked_at, status, hops, ctype, noindex, robots_google, robots_bing, "
                            "canonical_state, title, h1, words, sketch, out_links) "
                            "VALUES(?,?,200,0,'text/html',0,1,1,'self',?,?,900,'[]',0)", (url, at, path, path))
            self.db.execute("INSERT INTO gsc(url, inspected_at, coverage) VALUES(?,?,?)",
                            (url, at, "Crawled - currently not indexed"))
        self.db.commit()

    def analyze(self):
        with patch.object(brain, "_wp_sites", lambda sites: set()):
            return brain.analyze(self.db, [SITE])

    def test_without_a_producer_there_are_no_decisions(self):
        results, intel = self.analyze()
        self.assertEqual(intel["decisions"], [])
        self.assertIn(SITE, results)

    def test_a_producer_decision_reaches_the_summary_after_clean(self):
        real = recovery.analyze

        def producing(db, site, res):
            res.setdefault("decisions", []).extend([decision("tents", tier=1), decision("stoves", url="https://elsewhere.test/x/"),
                                                    decision("tents", tier=3)])
            return real(db, site, res)
        with patch.object(recovery, "analyze", producing):
            results, intel = self.analyze()
        self.assertEqual([d["id"] for d in intel["decisions"]], [f"diagnose:{SITE}:tents", f"diagnose:{SITE}:stoves",
                                                                  f"diagnose:{SITE}:tents"])
        with patch.object(config, "SITES", [SITE]):
            summary, _, _ = publish.build(self.db, results, util.now_iso(), {}, (), intel)
        self.assertEqual(summary["decisions_schema"], 1)
        self.assertEqual([(d["id"], d["tier"]) for d in summary["decisions"]], [(f"diagnose:{SITE}:tents", 1)],
                         "a URL on another site is left out and the first of two equal ids is kept")
        self.assertFalse(summary["decisions"][0]["owner_only"])

    def test_every_hook_is_open_once_or_wired_once_in_its_place(self):
        """Each hook is either still its anchor line next to its neighbour, or the package that owns it has replaced it
        with its call, once, inside a try block (a hook never fails the run), near the same neighbour."""
        for name, hooks in HOOKS.items():
            lines = (ROOT / name).read_text(encoding="utf-8").splitlines()
            for anchor, where, neighbour in hooks:
                near = [i for i, line in enumerate(lines) if line.startswith(NEIGHBOUR.get(anchor.strip(), neighbour))]
                self.assertEqual(len(near), 1, f"{anchor!r}: its neighbour {neighbour!r} once")
                n = near[0]
                if lines.count(anchor):
                    self.assertEqual(lines.count(anchor), 1, anchor)
                    self.assertEqual(lines.index(anchor) + where, n, f"{anchor!r} next to {neighbour!r}")
                    continue
                call = WIRED[anchor.strip()]
                at = [i for i, line in enumerate(lines) if call in line]
                self.assertEqual(len(at), 1, f"{anchor!r} replaced by one {call!r}")
                i = at[0]
                self.assertTrue(0 < (i - n) * where <= 16, f"{call!r} sits where {anchor!r} was, by {neighbour!r}")
                indent = len(lines[i]) - len(lines[i].lstrip())
                opened = [j for j in range(max(0, i - 6), i) if lines[j].strip().startswith("try:")]
                self.assertTrue(any(len(lines[j]) - len(lines[j].lstrip()) < indent for j in opened),
                                f"{call!r} runs inside a try block")
        anywhere = [line.strip() for p in [*sorted((ROOT / "engine").glob("*.py")), ROOT / "indexengine.py"]
                    for line in p.read_text(encoding="utf-8").splitlines() if line.strip().startswith("# hook:")]
        known = {a.strip() for hooks in HOOKS.values() for a, _, _ in hooks}
        self.assertEqual([h for h in anywhere if h not in known], [], "no other hook lines")
        self.assertEqual(len(anywhere), len(set(anywhere)), "no hook line twice")

if __name__ == "__main__":
    unittest.main()
