# -*- coding: utf-8 -*-
"""Action ledger: every change the engine or the owner made, what the page looked like then, and what followed.

One row per change: an internal link the engine added (link_ops), a cleanup (cleanup_ops), a noindex or redirect from
the prune queue (prune_ops) and a manual indexing request the owner marked (owner_state). sync() copies new ones in
(idempotent), mirrors undo and withdrawal, and never deletes a row: owner_state is rebuilt on every pull from the
dashboard, so the ledger is the only lasting record of a request.

Baseline: a change synced within a day of being made gets a snapshot of the page then (Google's verdict, the triage
odds, traffic trend, crawler visits, audit, links, submissions, the experiment arm) and up to 30 comparable pages of the
same site and Google state, nearest by odds, as its controls ('captured'). Older changes (the backfill) get what can be
rebuilt for that moment: the Google state from the inspection history, the experiment arm, the last submission and
Googlebot visit before it ('reconstructed').

Outcomes (measure()), per lead row (the first change to a page; later changes of the same kind to the same page within
56 days are folded into it), at fixed horizons of 7, 28 and 56 days:
  * index (pages not indexed then): Google's verdict at its FIRST inspection after t+H, against comparable untouched
    pages read the same way. Pages that got a change are re-inspected sooner than others (every 3.6 days against
    7.5-14), so "indexed at any time in the window" would favour them; the first look after a fixed horizon does not.
  * refetch (7 days): whether a verified Googlebot fetched the page within 7 days, against the same controls.
  * Google traffic (28 and 56 days, pages with at least 5 Google impressions in the 28 days before): the change in
    impressions, clicks and position against untouched pages of the same site (results.measure_growth), over equal
    28-day windows. No 7-day traffic metric: the median page has about 5 impressions in 28 days.
These are comparisons with similar untouched pages, not randomized experiments. summary() gives each effect with a 90%
bootstrap interval; results.calibration() lets only an interval that excludes 'no effect' change the ranking.
Read-only towards Google, Bing and the sites.
"""
import bisect
import datetime as dt
import hashlib
import json
import sqlite3
from collections import defaultdict
from urllib.parse import urlsplit

from . import config
from .google import state_of
from .util import log, parse_ts

HORIZONS = (7, 28, 56)
LEAD_DAYS = 56                  # later changes to a page within this many days of its lead row are folded into it
CAPTURE_HOURS = 24              # a change synced this soon after it was made gets a full snapshot; older: reconstructed
CONTROL_DAYS = 30               # a page with its own ledger row from this many days before t up to t+H is no control
MAX_CONTROLS = 30
MIN_CONTROLS = 5
MIN_BASE_IMPR = 5               # Google impressions in the 28 days before, below which a log change is Poisson noise
TRAFFIC_WINDOW = 28
TRAFFIC_LAG = 3                 # Google's Search Analytics trails by 2-3 days
CRAWL_KEEP = 35                 # crawl_hits are kept this many days (engine/crawl.py): an older refetch cannot be read
MAX_AGE = 400                   # Search Analytics keeps about 16 months
NOT_INDEXED = ("crawled", "discovered", "unknown")
INDEX_KINDS = ("link", "cleanup", "request")
TRAFFIC = {"google_impr": "impr_lift", "google_clicks": "clicks_lift", "google_pos": "pos_change"}
BOOT = 2000
MIN_CI = 5                      # lead rows before an interval is given
ROWS = 100                      # latest lead rows in the published summary (the contract allows 300)
LEDGER_META = "__ledger__"
ACTOR = {1: "engine-auto", 0: "owner-approved"}
UTC = dt.timezone.utc


def _iso(t):
    return t.astimezone(UTC).isoformat(timespec="seconds") if t else None


def _now(now):
    return now.astimezone(UTC) if now else dt.datetime.now(UTC)


def _path(url):
    return (urlsplit(url).path or "/").rstrip("/") or "/"


def _grace(state):
    """Days after t+H to wait for Google's first look: its re-inspection interval for the state plus 2 (9 days for
    unknown and discovered pages, 16 for crawled), which covers the measured 90th percentile gaps (8.0, 7.9, 15.0)."""
    return config.REINSPECT_DAYS.get(state, 10) + 2


def _cols(db, table):
    return {r[1] for r in db.execute(f"PRAGMA table_info({table})")}


def _one(db, sql, *args):
    try:
        return db.execute(sql, args).fetchone()
    except sqlite3.OperationalError:            # a table this install does not have yet
        return None


def _all(db, sql, *args):
    try:
        return db.execute(sql, args).fetchall()
    except sqlite3.OperationalError:
        return []


# ---------------------------------------------------------------- sources

def _ops(db):
    """Every change in the op tables and every request mark, as dicts {id, kind, ref, site, url, t, actor, backup, undone}."""
    out = []
    auto = "auto" if "auto" in _cols(db, "link_ops") else "NULL AS auto"
    for r in _all(db, f"SELECT id, site, target, applied_at, status, backup, {auto} FROM link_ops "
                      "WHERE applied_at IS NOT NULL AND status IN ('applied', 'undone')"):
        out.append({"kind": "link", "ref": r["id"], "site": r["site"], "url": r["target"], "at": r["applied_at"],
                    "actor": ACTOR.get(r["auto"], "unknown"), "backup": r["backup"], "undone": r["status"] == "undone"})
    auto = "auto" if "auto" in _cols(db, "cleanup_ops") else "NULL AS auto"
    for r in _all(db, f"SELECT id, site, url, applied_at, status, backup, {auto} FROM cleanup_ops "
                      "WHERE applied_at IS NOT NULL AND status IN ('applied', 'undone')"):
        out.append({"kind": "cleanup", "ref": r["id"], "site": r["site"], "url": r["url"], "at": r["applied_at"],
                    "actor": ACTOR.get(r["auto"], "unknown"), "backup": r["backup"], "undone": r["status"] == "undone"})
    for r in _all(db, "SELECT id, site, url, action, applied_at, status FROM prune_ops "
                      "WHERE applied_at IS NOT NULL AND status IN ('applied', 'undone')"):
        kind = "prune_noindex" if r["action"] == "noindex" else "prune_redirect"
        out.append({"kind": kind, "ref": r["id"], "site": r["site"], "url": r["url"], "at": r["applied_at"],
                    "actor": "owner-approved", "backup": None, "undone": r["status"] == "undone"})
    for r in _all(db, "SELECT url, site, requested_at FROM owner_state WHERE requested_at IS NOT NULL"):
        out.append({"kind": "request", "ref": None, "site": r["site"], "url": r["url"], "at": r["requested_at"],
                    "actor": "owner", "backup": None, "undone": False,
                    "id": "request:" + hashlib.sha1(f"{r['url']}|{r['requested_at']}".encode()).hexdigest()[:16]})
    for o in out:
        o.setdefault("id", f"{o['kind']}:{o['ref']}")
        o["t"] = parse_ts(o["at"])
    return [o for o in out if o["t"] and o["url"] and o["site"]]


def _arm(db, kind, url):
    if kind not in ("link", "cleanup"):
        return None
    r = _one(db, "SELECT arm FROM experiment WHERE kind=? AND url=?", kind, url)
    return r["arm"] if r else None


def _googlebot_last(db, site, url, until=None):
    p = _path(url)
    sql = "SELECT MAX(day) FROM crawl_hits WHERE site=? AND bot='google' AND (path=? OR path=?)"
    args = [site, p, p + "/" if p != "/" else p]
    if until:
        sql += " AND day<=?"
        args.append(until.date().isoformat())
    r = _one(db, sql, *args)
    return r[0] if r else None


def _submitted(db, url, until=None):
    out = {}
    for ch in ("indexnow", "bing"):
        sql, args = "SELECT MAX(submitted_at) FROM submissions WHERE url=? AND channel=?", [url, ch]
        if until:
            sql += " AND submitted_at<=?"
            args.append(_iso(until))
        r = _one(db, sql, *args)
        out[ch] = r[0] if r else None
    return out


def _row(r):
    return dict(r) if r else None


def _pick_controls(db, site, url, state, odds, t, busy=()):
    """Up to MAX_CONTROLS [url, odds] of the same site and Google state, with no ledger row since t-30d (and not
    changed in this batch), nearest to the page's odds."""
    recent = {r[0] for r in _all(db, "SELECT DISTINCT url FROM action_ledger WHERE executed_at>=?",
                                 _iso(t - dt.timedelta(days=CONTROL_DAYS)))} | set(busy)
    cands = []
    for r in _all(db, "SELECT t.url, t.odds, g.coverage, g.verdict FROM triage t LEFT JOIN gsc g ON g.url=t.url "
                      "WHERE t.site=?", site):
        if r["url"] == url or r["url"] in recent or state_of(r["coverage"], r["verdict"]) != state:
            continue
        cands.append((r["url"], r["odds"]))
    ref = odds if odds is not None else 0.5
    cands.sort(key=lambda c: (c[1] is None, abs((c[1] if c[1] is not None else ref) - ref), c[0]))
    return [[u, None if o is None else round(o, 4)] for u, o in cands[:MAX_CONTROLS]]


def capture(db, kind, site, url, t, now=None, busy=()):
    """The page as it is now (within a day of the change): the 'captured' baseline."""
    g = _one(db, "SELECT coverage, verdict, inspected_at, last_crawl FROM gsc WHERE url=?", url)
    state = state_of(g["coverage"], g["verdict"]) if g else None
    tri = _one(db, "SELECT bucket, flags, odds FROM triage WHERE url=?", url)
    odds = tri["odds"] if tri else None
    inl = _one(db, "SELECT COUNT(*) FROM links WHERE dst=? AND in_content=1", url)
    return {"google": {"state": state, "inspected_at": g["inspected_at"] if g else None,
                       "last_crawl": g["last_crawl"] if g else None},
            "triage": {"bucket": tri["bucket"], "flags": tri["flags"], "odds": odds} if tri else None,
            "trend": _row(_one(db, "SELECT g_now, g_prev, gi_now, gi_prev, g_end, b_now, b_prev, bi_now, bi_prev, b_end "
                                   "FROM page_trend WHERE url=?", url)),
            "perf": _row(_one(db, "SELECT gsc_clicks, gsc_impr, bing_clicks, bing_impr FROM perf WHERE url=?", url)),
            "bing": _row(_one(db, "SELECT discovered, last_crawled FROM bing_info WHERE url=?", url)),
            "googlebot_last": _googlebot_last(db, site, url),
            "audit": _row(_one(db, "SELECT status, noindex, words, canonical_state FROM audits WHERE url=?", url)),
            "inlinks": inl[0] if inl else None,
            "submitted": _submitted(db, url),
            "arm": _arm(db, kind, url),
            "controls": _pick_controls(db, site, url, state, odds, t, busy),
            "captured_at": _iso(_now(now))}


def reconstruct(db, kind, site, url, t, hist=None):
    """What can be rebuilt for a change synced more than a day late: the 'reconstructed' baseline."""
    hist = _History(db) if hist is None else hist
    state, at = hist.last_before(url, t)
    return {"google": {"state": state, "inspected_at": _iso(at)}, "arm": _arm(db, kind, url),
            "submitted": _submitted(db, url, t), "googlebot_last": _googlebot_last(db, site, url, t)}


# ---------------------------------------------------------------- horizons and history

def _cells(kind, base):
    """[(H, metric)] measured for a lead row of this kind and baseline."""
    state = ((base or {}).get("google") or {}).get("state")
    out = [(h, "index") for h in HORIZONS] if kind in INDEX_KINDS and state in NOT_INDEXED else []
    out.append((7, "refetch"))
    if kind in INDEX_KINDS:
        out += [(28, "google"), (56, "google")]
    return out


def _due(metric, h, t, base):
    if metric == "index":
        return t + dt.timedelta(days=h + _grace(base["google"]["state"]))
    if metric == "refetch":
        return t + dt.timedelta(days=h)
    return t + dt.timedelta(days=h + TRAFFIC_LAG)


def _pending(kind, t, base, outcomes):
    return [(h, m, _due(m, h, t, base)) for h, m in _cells(kind, base) if m not in outcomes.get(str(h), {})]


def _next_due(kind, t, base, outcomes):
    p = _pending(kind, t, base, outcomes)
    return _iso(min(d for _h, _m, d in p)) if p else None


class _History:
    """Google's inspection history per URL, oldest first, for state-at-a-time and first-look-after reads."""

    def __init__(self, db):
        times, states = defaultdict(list), defaultdict(list)
        for r in db.execute("SELECT url, inspected_at, coverage FROM gsc_history ORDER BY url, inspected_at"):
            t = parse_ts(r["inspected_at"])
            if t:
                times[r["url"]].append(t)
                states[r["url"]].append(state_of(r["coverage"]))
        self.times, self.states = times, states

    def last_before(self, url, t):
        ts = self.times.get(url)
        i = bisect.bisect_right(ts, t) - 1 if ts else -1
        return (self.states[url][i], ts[i]) if i >= 0 else (None, None)

    def state_at(self, url, t):
        return self.last_before(url, t)[0]

    def first_after(self, url, a, b):
        """State at the first inspection in (a, b], or None when Google did not look."""
        ts = self.times.get(url)
        if not ts:
            return None
        i = bisect.bisect_right(ts, a)
        return self.states[url][i] if i < len(ts) and ts[i] <= b else None


# ---------------------------------------------------------------- sync

def sync(db, now=None):
    """Copy new changes into the ledger, mirror undo and withdrawn requests. -> {new, undone, withdrawn}."""
    now = _now(now)
    stamp = _iso(now)
    have = {r["id"]: r["status"] for r in db.execute("SELECT id, status FROM action_ledger")}
    leads = defaultdict(list)
    for r in db.execute("SELECT id, kind, url, executed_at FROM action_ledger WHERE lead_id=id AND status='live'"):
        leads[(r["kind"], r["url"])].append((parse_ts(r["executed_at"]), r["id"]))
    ops = sorted(_ops(db), key=lambda o: (o["t"], o["id"]))
    fresh = [o for o in ops if o["id"] not in have]
    busy = {o["url"] for o in fresh if now - o["t"] <= dt.timedelta(hours=CAPTURE_HOURS)}
    hist = None
    new = undone = withdrawn = 0
    for o in ops:
        if o["id"] in have:
            if o["undone"] and have[o["id"]] == "live":
                undone += db.execute("UPDATE action_ledger SET status='undone', undone_at=?, "
                                     "next_due=CASE WHEN lead_id=id THEN ? END WHERE id=? AND undone_at IS NULL",
                                     (stamp, stamp, o["id"])).rowcount
            continue
        t = o["t"]
        lead = next((i for t0, i in sorted(leads[(o["kind"], o["url"])])
                     if t0 and t0 <= t < t0 + dt.timedelta(days=LEAD_DAYS)), None)
        if now - t <= dt.timedelta(hours=CAPTURE_HOURS):
            base, src = capture(db, o["kind"], o["site"], o["url"], t, now, busy - {o["url"]}), "captured"
        else:
            hist = hist or _History(db)
            base, src = reconstruct(db, o["kind"], o["site"], o["url"], t, hist), "reconstructed"
        status = "undone" if o["undone"] else "live"
        lead_id = lead or o["id"]
        if lead is None and status == "live":
            leads[(o["kind"], o["url"])].append((t, o["id"]))
        due = _next_due(o["kind"], t, base, {}) if lead_id == o["id"] else None
        if status != "live" and lead_id == o["id"]:
            due = stamp                         # measure() writes its skips
        db.execute("INSERT OR IGNORE INTO action_ledger(id, kind, site, url, op_ref, executed_at, actor, backup, status, "
                   "undone_at, lead_id, arm, baseline, baseline_src, outcomes, next_due) "
                   "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                   (o["id"], o["kind"], o["site"], o["url"], o["ref"], _iso(t), o["actor"], o["backup"], status,
                    stamp if o["undone"] else None, lead_id, base.get("arm"), json.dumps(base), src, "{}", due))
        have[o["id"]] = status
        new += 1
        undone += 1 if o["undone"] else 0
    marked = {o["id"] for o in ops if o["kind"] == "request"}
    for r in db.execute("SELECT id FROM action_ledger WHERE kind='request' AND status='live'").fetchall():
        if r["id"] not in marked:           # unmarked on the dashboard: kept, never deleted
            withdrawn += db.execute("UPDATE action_ledger SET status='withdrawn', undone_at=?, "
                                    "next_due=CASE WHEN lead_id=id THEN ? END WHERE id=?", (stamp, stamp, r["id"])).rowcount
    db.commit()
    if new or undone or withdrawn:
        log(f"[ledger] {new} new changes recorded, {undone} undone, {withdrawn} requests withdrawn")
    return {"new": new, "undone": undone, "withdrawn": withdrawn}
