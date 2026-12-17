# -*- coding: utf-8 -*-
"""SQLite state. Every stage reads and writes here, so runs are resumable and incremental.

All URL keys are util.norm() form (no query, no fragment)."""
import json
import re
import sqlite3
import zlib

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS urls(
  url TEXT PRIMARY KEY, site TEXT, kind TEXT, sitemap TEXT, lastmod TEXT,
  in_sitemap INT DEFAULT 0, in_wp INT DEFAULT 0, first_seen TEXT, last_seen TEXT);
CREATE INDEX IF NOT EXISTS urls_site ON urls(site);

CREATE TABLE IF NOT EXISTS audits(
  url TEXT PRIMARY KEY, checked_at TEXT, lastmod_at_check TEXT, status INT, final_url TEXT, hops INT,
  ctype TEXT, ms INT, noindex INT, noindex_src TEXT, robots_google INT, robots_bing INT,
  canonical TEXT, canonical_state TEXT, title TEXT, h1 TEXT, words INT, sketch TEXT,
  out_links INT, error TEXT);

CREATE TABLE IF NOT EXISTS links(src TEXT, dst TEXT, in_content INT, PRIMARY KEY(src, dst));
CREATE INDEX IF NOT EXISTS links_dst ON links(dst);

CREATE TABLE IF NOT EXISTS gsc(
  url TEXT PRIMARY KEY, property TEXT, inspected_at TEXT, verdict TEXT, coverage TEXT,
  indexing_state TEXT, fetch_state TEXT, robots_state TEXT, last_crawl TEXT,
  google_canonical TEXT, user_canonical TEXT, error TEXT);
CREATE TABLE IF NOT EXISTS gsc_history(url TEXT, inspected_at TEXT, coverage TEXT);

CREATE TABLE IF NOT EXISTS perf(
  url TEXT PRIMARY KEY, site TEXT, gsc_clicks INT DEFAULT 0, gsc_impr INT DEFAULT 0,
  gsc_recent_impr INT DEFAULT 0, gsc_at TEXT, bing_clicks INT DEFAULT 0, bing_impr INT DEFAULT 0, bing_at TEXT);

CREATE TABLE IF NOT EXISTS bing_info(url TEXT PRIMARY KEY, checked_at TEXT, discovered TEXT, last_crawled TEXT, http_status INT);

CREATE TABLE IF NOT EXISTS submissions(url TEXT, channel TEXT, submitted_at TEXT, lastmod TEXT, http_status INT);
CREATE INDEX IF NOT EXISTS sub_url ON submissions(url, channel);

CREATE TABLE IF NOT EXISTS quota(day TEXT, property TEXT, used INT DEFAULT 0, exhausted INT DEFAULT 0,
  PRIMARY KEY(day, property));

CREATE TABLE IF NOT EXISTS sitemap_submits(site TEXT, feed TEXT, submitted_at TEXT, url_count INT, http_status INT);
CREATE TABLE IF NOT EXISTS manual_queue(url TEXT PRIMARY KEY, queued_at TEXT);

CREATE TABLE IF NOT EXISTS triage(
  url TEXT PRIMARY KEY, site TEXT, bucket TEXT, flags TEXT, reason TEXT, action TEXT,
  value REAL, google TEXT, bing TEXT);

CREATE TABLE IF NOT EXISTS snapshots(run_at TEXT, site TEXT, data TEXT);

-- The owner's decisions from the dashboard, refreshed before every run.
CREATE TABLE IF NOT EXISTS owner_state(url TEXT PRIMARY KEY, site TEXT, ignored INT DEFAULT 0, requested_at TEXT);
-- Local run log for the scheduler (tick): one row per run.
CREATE TABLE IF NOT EXISTS local_runs(started_at TEXT, finished_at TEXT, status TEXT, trigger TEXT);
CREATE TABLE IF NOT EXISTS site_meta(site TEXT PRIMARY KEY, data TEXT);

-- Things the owner should know about (regressions, drops, gains); pushed to the dashboard once.
CREATE TABLE IF NOT EXISTS alerts(id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT, site TEXT, url TEXT, kind TEXT,
  severity TEXT, message TEXT, pushed INT DEFAULT 0);
CREATE INDEX IF NOT EXISTS alerts_dedupe ON alerts(url, kind, at);

-- Stored content (zlib) of every published post/page, for finding natural link anchors; refreshed incrementally.
CREATE TABLE IF NOT EXISTS link_corpus(url TEXT PRIMARY KEY, site TEXT, post_id INT, post_type TEXT, modified TEXT, raw BLOB);
CREATE INDEX IF NOT EXISTS link_corpus_site ON link_corpus(site);

-- Internal links the engine inserted (for verification, impact tracking and undo).
CREATE TABLE IF NOT EXISTS link_ops(id TEXT PRIMARY KEY, site TEXT, source TEXT, target TEXT, anchor TEXT, post_id INT,
  post_type TEXT, status TEXT, applied_at TEXT, backup TEXT, result TEXT);
-- 1 when the autopilot applied the link without an owner click, 0 when the owner approved it (links._apply_one).
-- Kept out of link_ops on purpose: engines before v3 insert into link_ops with 11 positional values after the post
-- is saved, so a twelfth column would make a rolled-back engine edit WordPress without recording the link.
CREATE TABLE IF NOT EXISTS link_auto(id TEXT PRIMARY KEY, auto INT NOT NULL);
CREATE INDEX IF NOT EXISTS link_ops_target_status_at ON link_ops(target, status, applied_at);

-- Search traffic per day and engine (Bing: GetRankAndTrafficStats; Google: Search Analytics by date). Re-pulled
-- windows overwrite, so late revisions by the engines are picked up.
CREATE TABLE IF NOT EXISTS traffic_daily(site TEXT, day TEXT, src TEXT, clicks INT, impr INT, PRIMARY KEY(site, day, src));

-- Bing's own daily crawl report for a site: pages it holds in its index, what it crawled and what went wrong.
CREATE TABLE IF NOT EXISTS bing_crawl(site TEXT, day TEXT, crawled INT, in_index INT, errors INT, c4xx INT, c5xx INT,
  robots INT, timeouts INT, dns INT, in_links INT, PRIMARY KEY(site, day));

-- Per page: clicks and impressions in the latest 28 days of data vs the 28 before (per engine), for revival analysis.
CREATE TABLE IF NOT EXISTS page_trend(url TEXT PRIMARY KEY, site TEXT, b_now INT DEFAULT 0, b_prev INT DEFAULT 0,
  bi_now INT DEFAULT 0, bi_prev INT DEFAULT 0, g_now INT DEFAULT 0, g_prev INT DEFAULT 0, gi_now INT DEFAULT 0,
  gi_prev INT DEFAULT 0, b_end TEXT, g_end TEXT, at TEXT);
CREATE INDEX IF NOT EXISTS page_trend_site ON page_trend(site);

-- URLs the engines report under a second spelling of a listed page (no trailing slash, say). Their clicks are credited to
-- the listed URL; whether the variant answers 200 (served twice) or redirects is a finding in its own right.
CREATE TABLE IF NOT EXISTS url_variants(variant TEXT PRIMARY KEY, site TEXT, listed TEXT);

-- What a live request to a URL that earned clicks but is unknown to the engine returned (gone, moved, or just unlisted).
CREATE TABLE IF NOT EXISTS trend_probe(url TEXT PRIMARY KEY, status INT, location TEXT, at TEXT);

-- The indexation-odds model's last training (coefficients, quality).
CREATE TABLE IF NOT EXISTS model(trained_at TEXT, data TEXT);

-- What each page is shown for: per search engine, page and query, totals over one 28-day window (win_end = its last day).
-- pos is the impression-weighted average position. Bing pages are refreshed a few per tick (query_fetch says when).
CREATE TABLE IF NOT EXISTS page_queries(src TEXT, url TEXT, site TEXT, query TEXT, clicks INT, impr INT, pos REAL,
  win_end TEXT, PRIMARY KEY(src, url, query));
CREATE INDEX IF NOT EXISTS page_queries_site ON page_queries(site, src);
CREATE TABLE IF NOT EXISTS query_fetch(src TEXT, url TEXT, site TEXT, fetched_at TEXT, rows INT, PRIMARY KEY(src, url));

-- Measured result of the engine's links per target page (engine/results.py): before/after against unlinked pages.
CREATE TABLE IF NOT EXISTS results(target TEXT PRIMARY KEY, site TEXT, kind TEXT, applied_at TEXT, links INT,
  anchor TEXT, measured_at TEXT, data TEXT);

-- Posts the cleanup queue changed (engine/cleanup.py): for verification, re-checks and undo.
CREATE TABLE IF NOT EXISTS cleanup_ops(id TEXT PRIMARY KEY, site TEXT, url TEXT, post_id INT, post_type TEXT, status TEXT,
  applied_at TEXT, backup TEXT, after_hash TEXT, result TEXT, gone TEXT, live_before TEXT);

-- Noindex and 301 rules the prune queue set through the sites' Index Engine helper (engine/prune.py): verification, undo.
CREATE TABLE IF NOT EXISTS prune_ops(id TEXT PRIMARY KEY, site TEXT, url TEXT, action TEXT, target TEXT, post_id INT,
  status TEXT, applied_at TEXT, result TEXT, verified INT DEFAULT 0);

-- Randomized holdout (engine/holdout.py): every page that became eligible for a kind of change, and its arm.
CREATE TABLE IF NOT EXISTS experiment(kind TEXT, site TEXT, url TEXT, arm TEXT, since TEXT, state TEXT,
  PRIMARY KEY(kind, url));

-- External links pointing at each page (Bing GetLinkCounts), read weekly: a page other sites link to is redirected, never
-- just noindexed, by the prune plan.
CREATE TABLE IF NOT EXISTS inbound_links(url TEXT PRIMARY KEY, site TEXT, links INT, at TEXT);
CREATE INDEX IF NOT EXISTS inbound_links_site ON inbound_links(site);
-- Every weekly read of it kept (inbound_links holds only the latest), so the model can read the counts as they were
-- on a past day (model.signals_asof). A read with no linked page keeps one row with url '' and links 0.
CREATE TABLE IF NOT EXISTS inbound_links_hist(site TEXT, at TEXT, url TEXT, links INT, PRIMARY KEY(site, at, url))
  WITHOUT ROWID;

-- Whether each search and AI crawler may read the site (robots.txt) and what a request in its name gets (the edge).
CREATE TABLE IF NOT EXISTS ai_access(site TEXT, bot TEXT, role TEXT, robots_ok INT, http INT, state TEXT, checked_at TEXT,
  PRIMARY KEY(site, bot));

-- Results computed from a post's stored content (engine/memo.py), reused until that content or the code version changes.
-- url is the post, or '*<site>' for a result that depends on all of a site's posts. Safe to delete: it only costs time.
CREATE TABLE IF NOT EXISTS content_memo(url TEXT, kind TEXT, site TEXT, digest TEXT, data BLOB, PRIMARY KEY(url, kind));
CREATE INDEX IF NOT EXISTS content_memo_site ON content_memo(site, kind);

-- v3: per-site reads of triage and snapshots, and the per-URL inspection history in order, without a full scan or sort.
CREATE INDEX IF NOT EXISTS triage_site ON triage(site);
CREATE INDEX IF NOT EXISTS snapshots_site ON snapshots(site, run_at);
CREATE INDEX IF NOT EXISTS gsc_history_url ON gsc_history(url, inspected_at);

-- v3: answer-engine readiness per page (engine/aeo.py) and each site's llms.txt as last fetched.
CREATE TABLE IF NOT EXISTS aeo_pages(url TEXT PRIMARY KEY, version TEXT, digest TEXT, extracted_at TEXT, changed_at TEXT, data BLOB, terms BLOB);
CREATE TABLE IF NOT EXISTS llms_txt(site TEXT PRIMARY KEY, fetched_at TEXT, status INT, kind TEXT, sha TEXT, text TEXT);

-- v3: the owner's own revenue figures (imported files) and GA4 landing-page data; never estimated.
CREATE TABLE IF NOT EXISTS revenue(import_id TEXT NOT NULL, source TEXT NOT NULL, kind TEXT NOT NULL, site TEXT NOT NULL, url TEXT, day_start TEXT NOT NULL, day_end TEXT NOT NULL, amount REAL NOT NULL, orders INT, currency TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS revenue_site ON revenue(site, source, day_start);
CREATE TABLE IF NOT EXISTS revenue_imports(id TEXT PRIMARY KEY, origin TEXT, name TEXT, source TEXT, rows INT, rejected INT, sites TEXT, day_start TEXT, day_end TEXT, status TEXT, error TEXT, replaced INT, imported_at TEXT);
CREATE TABLE IF NOT EXISTS ga4_pages(site TEXT NOT NULL, url TEXT NOT NULL, channel TEXT NOT NULL, start TEXT, end TEXT, sessions INT, key_events REAL, transactions INT, purchase_revenue REAL, total_revenue REAL, fetched_at TEXT, PRIMARY KEY(site, url, channel));

-- v3: daily out-of-time evaluation of the live indexation model and its candidates.
CREATE TABLE IF NOT EXISTS model_eval(evaluated_at TEXT NOT NULL, spec TEXT NOT NULL, role TEXT NOT NULL, registered_at TEXT, cut TEXT, n_train INT, n_test INT, test_indexed INT, clusters INT, brier REAL, ece REAL, auc REAL, auc_within REAL, transition_auc REAL, diff REAL, diff_lo REAL, diff_hi REAL, decision TEXT, reason TEXT, calib TEXT, PRIMARY KEY(evaluated_at, spec));

-- v3: one row per change the engine or the owner made, with its baseline and measured outcomes.
CREATE TABLE IF NOT EXISTS action_ledger(id TEXT PRIMARY KEY, kind TEXT NOT NULL, site TEXT NOT NULL, url TEXT NOT NULL, op_ref TEXT, executed_at TEXT NOT NULL, actor TEXT, backup TEXT, status TEXT NOT NULL DEFAULT 'live', undone_at TEXT, lead_id TEXT, arm TEXT, baseline TEXT, baseline_src TEXT, outcomes TEXT DEFAULT '{}', next_due TEXT, measured_at TEXT);
CREATE INDEX IF NOT EXISTS ledger_kind ON action_ledger(kind, executed_at);
CREATE INDEX IF NOT EXISTS ledger_url ON action_ledger(url);
CREATE INDEX IF NOT EXISTS ledger_due ON action_ledger(next_due);

-- The internal link graph per page (engine/graph.py), replaced every triage: clicks from the home page (NULL when it
-- cannot be reached or the home page was not read) and internal PageRank scaled to a site mean of 1.0.
CREATE TABLE IF NOT EXISTS page_graph(url TEXT PRIMARY KEY, site TEXT, depth INT, pagerank REAL, out_links INT,
  in_links INT, at TEXT);
CREATE INDEX IF NOT EXISTS page_graph_site ON page_graph(site);

-- Growth engine (Dec 2026). Search equity: every page's Google clicks, impressions and position over the ~16 months
-- Search Console keeps (engine/equity.py), replaced per site weekly, and the live answer for equity pages the audit does
-- not read (unlisted, deleted). Which layer serves a noindex, from Yoast's own head output (noindex_src).
CREATE TABLE IF NOT EXISTS page_equity(url TEXT PRIMARY KEY, site TEXT, clicks INT, impr INT, pos REAL, start TEXT,
  end TEXT, at TEXT);
CREATE INDEX IF NOT EXISTS page_equity_site ON page_equity(site);
CREATE TABLE IF NOT EXISTS equity_probe(url TEXT PRIMARY KEY, site TEXT, status INT, location TEXT, noindex INT,
  at TEXT);
-- 3.0: the 16-month page history as immutable snapshots (equity_rows is insert-only; a snapshot's status moves from
-- current to superseded, or is rejected when it looks incomplete), and the resumable queue of live reads.
CREATE TABLE IF NOT EXISTS equity_snapshots(id INTEGER PRIMARY KEY AUTOINCREMENT, site TEXT NOT NULL, start TEXT,
  end TEXT, coverage_start TEXT, rows INT, impr INT, clicks INT, method TEXT, status TEXT, reason TEXT, at TEXT);
CREATE INDEX IF NOT EXISTS equity_snapshots_site ON equity_snapshots(site, status);
CREATE TABLE IF NOT EXISTS equity_rows(snapshot_id INT NOT NULL, url TEXT NOT NULL, clicks INT, impr INT, pos REAL,
  PRIMARY KEY(snapshot_id, url));
CREATE TABLE IF NOT EXISTS equity_queue(url TEXT PRIMARY KEY, site TEXT, priority REAL, next_at TEXT, attempts INT DEFAULT 0,
  last_status INT, last_error TEXT, at TEXT);
CREATE INDEX IF NOT EXISTS equity_queue_due ON equity_queue(site, next_at);
CREATE TABLE IF NOT EXISTS noindex_src(url TEXT PRIMARY KEY, site TEXT, yoast TEXT, verdict TEXT, at TEXT);
-- Content churn (engine/churn.py): each distinct WordPress save the public REST listing showed (modified_gmt), so
-- bulk rewrites by other writers (agents, plugins, schedules) are seen within a run.
CREATE TABLE IF NOT EXISTS post_saves(url TEXT, site TEXT, modified TEXT, published TEXT, seen_at TEXT,
  PRIMARY KEY(url, modified));
CREATE INDEX IF NOT EXISTS post_saves_site ON post_saves(site, modified);
-- Interventions made outside the engine (engine/interventions.py): one row per record file, measured by the ledger.
CREATE TABLE IF NOT EXISTS interventions(id TEXT PRIMARY KEY, site TEXT, file TEXT, sha TEXT, data TEXT,
  imported_at TEXT, error TEXT);
-- Retired (16 Dec 2026): ranking history of the removed DataForSEO module. Kept so existing databases and the canary
-- stay readable; nothing writes it any more.
CREATE TABLE IF NOT EXISTS rank_history(site TEXT, month TEXT, keywords INT, top3 INT, top10 INT, etv REAL, at TEXT,
  PRIMARY KEY(site, month));
-- Retired (16 Dec 2026): the removed DataForSEO module's spend ledger. Kept for existing databases; never written.
CREATE TABLE IF NOT EXISTS dataforseo_spend(id INTEGER PRIMARY KEY AUTOINCREMENT, month TEXT, site TEXT,
  reserved REAL, actual REAL, status TEXT, at TEXT, settled_at TEXT, note TEXT);
CREATE INDEX IF NOT EXISTS dataforseo_spend_month ON dataforseo_spend(month, status);
"""

# Columns added after the first release; ALTER fails harmlessly when the column exists.
MIGRATIONS = [
    "ALTER TABLE urls ADD COLUMN published TEXT",
    "ALTER TABLE audits ADD COLUMN trust TEXT",
    "ALTER TABLE audits ADD COLUMN bytes INT",
    "ALTER TABLE audits ADD COLUMN inline_b64 INT",
    "ALTER TABLE audits ADD COLUMN description TEXT",
    "ALTER TABLE audits ADD COLUMN jsonld INT",
    "ALTER TABLE audits ADD COLUMN jsonld_errors INT",
    "ALTER TABLE triage ADD COLUMN odds REAL",
    "ALTER TABLE triage ADD COLUMN why TEXT",
    "ALTER TABLE gsc ADD COLUMN last_attempt_at TEXT",
    "ALTER TABLE sitemap_submits ADD COLUMN engine TEXT",
    "ALTER TABLE gsc ADD COLUMN result_link TEXT",
    "ALTER TABLE alerts ADD COLUMN data TEXT",                       # grouped alerts (alerts.add_to_group): the pages so far
    "ALTER TABLE cleanup_ops ADD COLUMN auto INT DEFAULT 0",        # applied in Autonomous mode (no owner click)            # Search Console's own link to this URL's inspection report      # NULL = google (rows written before Bing was added)
    # The run lifecycle (indexengine.RunRecord, reap_dead_runs): which process ran it, its dashboard run, the stage it
    # was in, why it ended, whether that was the engine's own fault ('engine') or the world's ('external'), and its log.
    "ALTER TABLE local_runs ADD COLUMN pid INT",
    "ALTER TABLE local_runs ADD COLUMN dash_run_id INT",
    "ALTER TABLE local_runs ADD COLUMN stage TEXT",
    "ALTER TABLE local_runs ADD COLUMN error TEXT",
    "ALTER TABLE local_runs ADD COLUMN error_class TEXT",
    "ALTER TABLE local_runs ADD COLUMN log_path TEXT",
    # Alerts that cleared by themselves (engine/alerts.py), and whether the dashboard was told.
    "ALTER TABLE alerts ADD COLUMN resolved_at TEXT",
    "ALTER TABLE alerts ADD COLUMN resolved_reason TEXT",
    "ALTER TABLE alerts ADD COLUMN resolved_pushed INT DEFAULT 0",
    # One row per scheduler tick (idle|fresh|run|dashboard|doctor|locked|updated|error), kept 30 days.
    "CREATE TABLE IF NOT EXISTS ticks(at TEXT, outcome TEXT, ms INT, error TEXT)",
    "CREATE INDEX IF NOT EXISTS ticks_at ON ticks(at)",
    # Inspections of this URL that failed in a row on the network or Google's server: the wait before the next try
    # grows with it (google.error_due), so a URL Google keeps answering with a 5xx does not cost quota every 30 min.
    "ALTER TABLE gsc ADD COLUMN error_count INT DEFAULT 0",
    # When the page's current run of failed answers began (no answer, 429, 5xx, a fetch error; or a 4xx): audit.due_rows
    # puts a failure first only on its first re-read, so deleted pages a sitemap keeps listing cannot fill every run.
    "ALTER TABLE audits ADD COLUMN failed_since TEXT",
    # 1 when the run did the whole job on every enabled site (indexengine.full_scope), 0 for a scoped or fresh one; NULL
    # on rows from before 1 Dec 2026. Only a full run closes a dead daily run's alert (alerts.later_full_run_ok).
    "ALTER TABLE local_runs ADD COLUMN full INT",
    # The last conclusive crawler-access state: a day of "unknown" neither re-raises a known block nor hides a recovery.
    "ALTER TABLE ai_access ADD COLUMN known_state TEXT",
    # v3 diagnosis per page (engine/diagnose.py is the only writer): class, cause, confidence, the one action, the
    # evidence list (JSON) and the age in days of each source (JSON).
    "ALTER TABLE triage ADD COLUMN cls TEXT",
    "ALTER TABLE triage ADD COLUMN cause TEXT",
    "ALTER TABLE triage ADD COLUMN confidence TEXT",
    "ALTER TABLE triage ADD COLUMN cause_action TEXT",
    "ALTER TABLE triage ADD COLUMN evidence TEXT",
    "ALTER TABLE triage ADD COLUMN fresh TEXT",
    # Bing clicks over the 90 days ending at the series end (bing.store_page_trend).
    "ALTER TABLE page_trend ADD COLUMN b_90 INT",
    # The validators of the page's last full answer (audit.fetch_page): the next audit sends them as If-None-Match /
    # If-Modified-Since, and a 304 keeps the stored row without downloading or parsing the page again.
    "ALTER TABLE audits ADD COLUMN etag TEXT",
    "ALTER TABLE audits ADD COLUMN last_modified TEXT",
    "ALTER TABLE audits ADD COLUMN body_at TEXT",                   # when the page's body was last read in full
    # 3.0: a live read of an equity page records what the audit records (engine/equity.py).
    "ALTER TABLE equity_probe ADD COLUMN final_url TEXT",
    "ALTER TABLE equity_probe ADD COLUMN hops INT",
    "ALTER TABLE equity_probe ADD COLUMN noindex_src TEXT",
    "ALTER TABLE equity_probe ADD COLUMN canonical TEXT",
    "ALTER TABLE equity_probe ADD COLUMN canonical_state TEXT",
    "ALTER TABLE equity_probe ADD COLUMN error TEXT",
    "ALTER TABLE submissions ADD COLUMN content_sig TEXT",          # the audit sketch of the text that was sent
    # Recovery P1: each stage of each run (runtime.py reads it): where a run spends its time, and where it stopped.
    "CREATE TABLE IF NOT EXISTS run_stages(run_id INT, stage TEXT, started_at TEXT, finished_at TEXT, status TEXT, "
    "error_class TEXT)",
    "CREATE INDEX IF NOT EXISTS run_stages_run ON run_stages(run_id)",
    # Recovery P1: one row per valuable URL Google does not index, with why, what to do and how success is judged.
    # Noindex guard (Dec 2026): 1 when the page links to dst outside its content (menu, header, footer, sidebar), even
    # if it also links to it from the text; NULL on rows read before (noindex_guard falls back to in_content=0).
    "ALTER TABLE links ADD COLUMN in_nav INT",
    "CREATE TABLE IF NOT EXISTS recovery_items(url TEXT PRIMARY KEY, site TEXT, reason TEXT, confidence TEXT, "
    "evidence_at TEXT, action TEXT, dependency TEXT, owner TEXT, next_check TEXT, success TEXT, score REAL, rank INT, "
    "updated_at TEXT)",
]

# connect() used to run SCHEMA and every MIGRATION on each call (41 calls across the engine, each one 36+ ALTERs that
# fail because the column exists). The schema is now stamped in PRAGMA user_version as a checksum of SCHEMA and
# MIGRATIONS, and skipped while the stamp matches and every table and index it names still exists (content_memo, for one,
# is documented as safe to delete). Any change to SCHEMA or MIGRATIONS changes the stamp, so the next connect() applies
# it; an older engine ignores the stamp and runs its own idempotent schema as before, so a rollback stays safe.
SCHEMA_STAMP = zlib.crc32((SCHEMA + "\0" + "\0".join(MIGRATIONS)).encode("utf-8")) & 0x7FFFFFFF or 1
_ALL_SQL = SCHEMA + "\n".join(MIGRATIONS)
TABLES = frozenset(re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", _ALL_SQL))
INDEXES = frozenset(re.findall(r"CREATE INDEX IF NOT EXISTS (\w+)", _ALL_SQL))


def _schema_current(db):
    if db.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_STAMP:
        return False
    have = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type IN ('table', 'index')")}
    return TABLES <= have and INDEXES <= have


def migrate(db):
    """Create every table and index and add every column (idempotent), then stamp the schema."""
    db.executescript(SCHEMA)
    for sql in MIGRATIONS:
        try:
            db.execute(sql)
        except sqlite3.OperationalError:
            pass
    db.execute(f"PRAGMA user_version={SCHEMA_STAMP}")
    db.commit()


def connect(path=None):
    path = path or config.DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(path), timeout=60)        # timeout=60 is SQLite's busy_timeout of 60 s
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    db.execute("PRAGMA temp_store=MEMORY")              # sorts and GROUP BYs of the big joins stay off the disk
    db.execute("PRAGMA cache_size=-64000")              # 64 MB page cache per connection (default 2 MB)
    if not _schema_current(db):
        migrate(db)
    return db


def get_meta(db, site):
    row = db.execute("SELECT data FROM site_meta WHERE site=?", (site,)).fetchone()
    return json.loads(row["data"]) if row else {}


def set_meta(db, site, **kw):
    """Merge kw into the site's meta. Read and write happen under one write lock (BEGIN IMMEDIATE) so two processes
    (the tick and a run) cannot each read the old row and drop the other's keys. When the caller already has a
    transaction open, its write lock (or the one it takes here) covers the read as before, and its work is committed
    with the meta as it always was."""
    own = not db.in_transaction
    if own:
        db.execute("BEGIN IMMEDIATE")
    try:
        data = get_meta(db, site)
        data.update(kw)
        db.execute("INSERT INTO site_meta(site, data) VALUES(?, ?) ON CONFLICT(site) DO UPDATE SET data=excluded.data",
                   (site, json.dumps(data)))
        db.commit()
    except BaseException:
        if own and db.in_transaction:
            db.rollback()
        raise
    return data


def quota_used(db, day, prop):
    row = db.execute("SELECT used, exhausted FROM quota WHERE day=? AND property=?", (day, prop)).fetchone()
    return (row["used"], bool(row["exhausted"])) if row else (0, False)


def quota_add(db, day, prop, n=1, exhausted=False):
    db.execute("INSERT INTO quota(day, property, used, exhausted) VALUES(?,?,?,?) "
               "ON CONFLICT(day, property) DO UPDATE SET used=used+excluded.used, "
               "exhausted=MAX(exhausted, excluded.exhausted)", (day, prop, n, int(exhausted)))
    # Committed at once: a run that dies between google's every-100 commits must not forget quota Google already
    # counted, or the next run spends it again and meets a quota error instead of planning around it.
    db.commit()
