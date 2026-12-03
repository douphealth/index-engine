# -*- coding: utf-8 -*-
"""SQLite state. Every stage reads and writes here, so runs are resumable and incremental.

All URL keys are util.norm() form (no query, no fragment)."""
import json
import sqlite3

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

-- Whether each search and AI crawler may read the site (robots.txt) and what a request in its name gets (the edge).
CREATE TABLE IF NOT EXISTS ai_access(site TEXT, bot TEXT, role TEXT, robots_ok INT, http INT, state TEXT, checked_at TEXT,
  PRIMARY KEY(site, bot));

-- Results computed from a post's stored content (engine/memo.py), reused until that content or the code version changes.
-- url is the post, or '*<site>' for a result that depends on all of a site's posts. Safe to delete: it only costs time.
CREATE TABLE IF NOT EXISTS content_memo(url TEXT, kind TEXT, site TEXT, digest TEXT, data BLOB, PRIMARY KEY(url, kind));
CREATE INDEX IF NOT EXISTS content_memo_site ON content_memo(site, kind);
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
    "ALTER TABLE ai_access ADD COLUMN known_state TEXT",
]


def connect(path=None):
    path = path or config.DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(path), timeout=60)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA synchronous=NORMAL")
    db.executescript(SCHEMA)
    for sql in MIGRATIONS:
        try:
            db.execute(sql)
        except sqlite3.OperationalError:
            pass
    db.commit()
    return db


def get_meta(db, site):
    row = db.execute("SELECT data FROM site_meta WHERE site=?", (site,)).fetchone()
    return json.loads(row["data"]) if row else {}


def set_meta(db, site, **kw):
    data = get_meta(db, site)
    data.update(kw)
    db.execute("INSERT INTO site_meta(site, data) VALUES(?, ?) ON CONFLICT(site) DO UPDATE SET data=excluded.data",
               (site, json.dumps(data)))
    db.commit()
    return data


def quota_used(db, day, prop):
    row = db.execute("SELECT used, exhausted FROM quota WHERE day=? AND property=?", (day, prop)).fetchone()
    return (row["used"], bool(row["exhausted"])) if row else (0, False)


def quota_add(db, day, prop, n=1, exhausted=False):
    db.execute("INSERT INTO quota(day, property, used, exhausted) VALUES(?,?,?,?) "
               "ON CONFLICT(day, property) DO UPDATE SET used=used+excluded.used, "
               "exhausted=MAX(exhausted, excluded.exhausted)", (day, prop, n, int(exhausted)))
