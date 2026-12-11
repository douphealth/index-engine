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
bootstrap interval; results.calibration() moves the ranking only by the end of the interval nearest its neutral point,
results.NEUTRAL_LIFT (+5 points or +5%, not 0): an interval containing 0 but lying below +5 lowers it. A Google
traffic effect is the typical page's change: the mean of the pages' log changes (and its interval) turned back into a
percentage. The mean of the percentages themselves would read about +55% on pages nothing happened to.
Read-only towards Google, Bing and the sites.
"""
import bisect
import datetime as dt
import hashlib
import json
import math
import sqlite3
import statistics
import zlib
from collections import defaultdict
from urllib.parse import urlsplit

import numpy as np

from . import config, store
from .google import state_of
from .util import log, norm, parse_ts

HORIZONS = (7, 28, 56)
LEAD_DAYS = 56                  # later changes to a page within this many days of its lead row are folded into it
CAPTURE_HOURS = 24              # a change synced this soon after it was made gets a full snapshot; older: reconstructed
CONTROL_DAYS = 30               # a page with its own ledger row from this many days before t up to t+H is no control
MAX_CONTROLS = 30
MIN_CONTROLS = 5
MIN_BASE_IMPR = 5               # Google impressions in the 28 days before, below which a log change is Poisson noise
TRAFFIC_WINDOW = 28
TRAFFIC_LAG = 3                 # Google's Search Analytics trails by 2-3 days
TRAFFIC_GRACE = 14              # days past due that an incomplete Search Console answer may stay due before it is skipped
CRAWL_KEEP = 35                 # crawl_hits are kept this many days (engine/crawl.py): an older refetch cannot be read
MAX_AGE = 400                   # Search Analytics keeps about 16 months
NOT_INDEXED = ("crawled", "discovered", "unknown")
INDEX_KINDS = ("link", "cleanup", "request", "external")   # external: engine/interventions.py
TRAFFIC = {"google_impr": "impr_lift", "google_clicks": "clicks_lift", "google_pos": "pos_change"}
# Ratio metrics are averaged as log changes (the outcome cell's log key; older cells only have the lift), and published
# as the typical page's change, expm1 of the mean log and of its interval's ends.
LOG_KEYS = {"google_impr": "impr_log", "google_clicks": "clicks_log"}
MIN_LIFT = -0.9995              # an older cell's lift (3 decimals) of -1.0 is read as a log change of about -7.6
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
    # Who applied a link lives in link_auto (store.py: kept out of link_ops for engines before v3).
    auto = "(SELECT a.auto FROM link_auto a WHERE a.id = l.id)" if _cols(db, "link_auto") else "NULL"
    for r in _all(db, f"SELECT l.id, l.site, l.target, l.applied_at, l.status, l.backup, {auto} AS auto FROM link_ops l "
                      "WHERE l.applied_at IS NOT NULL AND l.status IN ('applied', 'undone')"):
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
    try:                                        # changes made outside the engine, recorded by hand (kind 'external')
        from . import interventions
        out += interventions.ops(db)
    except Exception as e:
        log(f"[ledger] recorded interventions could not be read: {type(e).__name__}: {str(e)[:120]}")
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
    g = _row(_one(db, "SELECT coverage, verdict, inspected_at, last_crawl FROM gsc WHERE url=?", url))
    if g and _after(g["inspected_at"], t):
        # Google looked again after the change: that reading is an outcome, not the baseline. Use the last look before.
        state, seen = _History(db, url).last_before(url, t)
        g = {"inspected_at": _iso(seen), "last_crawl": None}
    else:
        state = state_of(g["coverage"], g["verdict"]) if g else None
    if g and _after(g["last_crawl"], t):
        g["last_crawl"] = None
    tri = _one(db, "SELECT bucket, flags, odds FROM triage WHERE url=?", url)
    odds = tri["odds"] if tri else None
    inl = _one(db, "SELECT COUNT(*) FROM links WHERE dst=? AND in_content=1", url)
    audit = _row(_one(db, "SELECT status, noindex, words, canonical_state, checked_at FROM audits WHERE url=?", url))
    audit_after = bool(audit and _after(audit.pop("checked_at"), t))
    base = {"google": {"state": state, "inspected_at": g["inspected_at"] if g else None,
                       "last_crawl": g["last_crawl"] if g else None},
            "triage": {"bucket": tri["bucket"], "flags": tri["flags"], "odds": odds} if tri else None,
            "trend": _row(_one(db, "SELECT g_now, g_prev, gi_now, gi_prev, g_end, b_now, b_prev, bi_now, bi_prev, b_end "
                                   "FROM page_trend WHERE url=?", url)),
            "perf": _row(_one(db, "SELECT gsc_clicks, gsc_impr, bing_clicks, bing_impr FROM perf WHERE url=?", url)),
            "bing": _row(_one(db, "SELECT discovered, last_crawled FROM bing_info WHERE url=?", url)),
            "googlebot_last": _googlebot_last(db, site, url),
            "audit": None if audit_after else audit,
            "inlinks": inl[0] if inl else None,
            "submitted": _submitted(db, url),
            "arm": _arm(db, kind, url),
            "controls": _pick_controls(db, site, url, state, odds, t, busy),
            "captured_at": _iso(_now(now))}
    if audit_after:
        base["audit_after_change"] = True       # the only audit was read after the change: no pre-change audit exists
    return base


def _after(stamp, t):
    """True when a stored reading was taken after the change at t."""
    x = parse_ts(stamp) if stamp else None
    return bool(x and t and x > t)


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

    def __init__(self, db, url=None):
        times, states = defaultdict(list), defaultdict(list)
        sql, args = "SELECT url, inspected_at, coverage FROM gsc_history", ()
        if url is not None:
            sql, args = sql + " WHERE url=?", (url,)
        rows = sorted(db.execute(sql, args), key=lambda r: (r["url"], parse_ts(r["inspected_at"]) or dt.datetime.min.replace(tzinfo=dt.timezone.utc)))
        for r in rows:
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

def _undone_at(o, stamp):
    """When a change was taken back: the time its record states (a recorded intervention's rolled_back_at), else now."""
    t = parse_ts(o.get("undone_at")) if o.get("undone_at") else None
    return _iso(t) if t else stamp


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
                                     (_undone_at(o, stamp), stamp, o["id"])).rowcount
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
                    _undone_at(o, stamp) if o["undone"] else None, lead_id, base.get("arm"), json.dumps(base), src, "{}", due))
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


# ---------------------------------------------------------------- outcomes

class _Data:
    """What measure() reads, loaded once per call."""

    def __init__(self, db):
        self.db = db
        self.hist = _History(db)
        self.touched = defaultdict(list)
        for r in db.execute("SELECT url, executed_at FROM action_ledger"):
            self.touched[r["url"]].append(parse_ts(r["executed_at"]))
        self.site_urls = defaultdict(list)
        for r in db.execute("SELECT url, site FROM urls"):
            self.site_urls[r["site"]].append(r["url"])
        self.hits = defaultdict(set)
        for r in _all(db, "SELECT site, path, day FROM crawl_hits WHERE bot='google'"):
            self.hits[(r["site"], r["path"].rstrip("/") or "/")].add(r["day"])
        self.cover = {r[0]: (r[1], r[2]) for r in _all(db, "SELECT site, MIN(day), MAX(day) FROM crawl_days GROUP BY site")}

    def is_touched(self, url, lo, hi):
        return any(x and lo <= x <= hi for x in self.touched.get(url, ()))

    def touched_urls(self, lo, hi):
        return {u for u, ts in self.touched.items() if any(x and lo <= x <= hi for x in ts)}

    def controls(self, row, base, t, h, state):
        """(control URLs, match): the captured ones, or for a reconstructed row every page of the site in the same
        Google state at t. A page with its own ledger row in [t-30d, t+H] is dropped."""
        lo, hi = t - dt.timedelta(days=CONTROL_DAYS), t + dt.timedelta(days=h)
        if base.get("controls") is not None:
            pool, match = [c[0] for c in base["controls"]], "odds"
        else:
            pool = [u for u in self.site_urls.get(row["site"], ()) if self.hist.state_at(u, t) == state]
            match = "site+state"
        return [u for u in pool if u != row["url"] and not self.is_touched(u, lo, hi)], match

    def fetched(self, site, url, d0, d1):
        return any(d0 < d <= d1 for d in self.hits.get((site, _path(url)), ()))


def _index_cell(data, row, base, t, h):
    state = base["google"]["state"]
    a = t + dt.timedelta(days=h)
    b = a + dt.timedelta(days=_grace(state))
    y = data.hist.first_after(row["url"], a, b)
    if y is None:
        return {"skip": "Google did not look at the page in the days after"}
    pool, match = data.controls(row, base, t, h, state)
    seen = [s for s in (data.hist.first_after(u, a, b) for u in pool) if s is not None]
    if len(seen) < MIN_CONTROLS:
        return {"skip": "too few comparable pages"}
    return {"y": int(y == "indexed"), "c": round(sum(s == "indexed" for s in seen) / len(seen), 4), "n_c": len(seen),
            "match": match}


def _refetch_cell(data, row, base, t, h, now):
    """None while the crawler days after the change are not all read yet."""
    d0, d1 = t.date().isoformat(), (t.date() + dt.timedelta(days=h)).isoformat()
    cov = data.cover.get(row["site"])
    if not cov or cov[0] > (t.date() + dt.timedelta(days=1)).isoformat():
        if cov or now - t > dt.timedelta(days=h + CRAWL_KEEP):
            return {"skip": "no crawler data for those days"}
        return None
    if cov[1] < d1:
        return {"skip": "no crawler data for those days"} if now - t > dt.timedelta(days=h + CRAWL_KEEP) else None
    pool, match = data.controls(row, base, t, h, base["google"]["state"])
    if len(pool) < MIN_CONTROLS:
        return {"skip": "too few comparable pages"}
    y = data.fetched(row["site"], row["url"], d0, d1)
    c = sum(data.fetched(row["site"], u, d0, d1) for u in pool) / len(pool)
    return {"y": int(y), "c": round(c, 4), "n_c": len(pool), "match": match}


def _traffic_cell(data, gclient, prop, row, t, h, cache, now=None):
    """One Google traffic reading, None while Search Console's answer for a window is empty or cut short (the cell
    stays due; after TRAFFIC_GRACE days past its due date it is skipped with that reason, never scored as a drop)."""
    from . import results
    d = t.date()
    b0, b1 = d - dt.timedelta(days=TRAFFIC_WINDOW), d - dt.timedelta(days=1)
    a0 = d + dt.timedelta(days=1 if h == 28 else TRAFFIC_WINDOW + 1)
    a1 = a0 + dt.timedelta(days=TRAFFIC_WINDOW - 1)
    url = norm(row["url"]) or row["url"]
    late = now is not None and now - t > dt.timedelta(days=h + TRAFFIC_LAG + TRAFFIC_GRACE)
    before = results._pages(gclient, prop, b0, b1, cache)
    if not before:
        return {"skip": "Search Console returned no rows for the window before the change"} if late else None
    bi = before.get(url, (0, 0, None))[1]
    if bi < MIN_BASE_IMPR:
        return {"skip": "too few Google impressions before the change", "before_impr": bi}
    after = results._pages(gclient, prop, a0, a1, cache)
    if not results.window_complete(before, after):
        return ({"skip": "Search Console's window after the change is empty or holds under "
                         f"{int(results.AFTER_MIN_SHARE * 100)}% of the impressions before (incomplete answer or a "
                         "site-wide collapse), so it is not scored"} if late else None)
    touched = data.touched_urls(t - dt.timedelta(days=TRAFFIC_WINDOW), t + dt.timedelta(days=h))
    g = results.measure_growth(url, None, before, after, {norm(u) or u for u in touched} - {url})
    if g is None:
        return {"skip": "too few comparable pages"}
    swing = [abs(results._log_change(before[u][1], after.get(u, (0, 0, None))[1])) for u in g["controls"]]
    return {"impr_lift": g["impr_lift"], "clicks_lift": g["clicks_lift"], "pos_change": g["pos_change"],
            "impr_log": g["impr_log"], "clicks_log": g["clicks_log"], "before_impr": bi, "after_impr": g["after"]["impr"], "n_c": len(g["controls"]),
            "site_swing": bool(swing and statistics.median(swing) > math.log(2))}


def _note_others(db, row, t, out, cache):
    """Mark each measured cell with whether someone other than this engine saved the page between the change and the
    horizon (engine/churn.py): such a result measures two changes at once. The effect itself is left as measured."""
    site = row["site"]
    if site not in cache:
        try:
            from . import churn
            cache[site] = churn.by_url(db, site)
        except Exception:                       # an older database without post_saves
            cache[site] = {}
    times = cache[site].get(row["url"], ())
    for h, cells in out.items():
        for c in cells.values():
            if isinstance(c, dict) and "skip" not in c and "others_saved" not in c:
                hi = t + dt.timedelta(days=int(h))
                if any(t < x <= hi for x in times):     # set only when true: a cell without it saw no other save
                    c["others_saved"] = True


def measure(db, gclient=None, props=None, cache=None, now=None, max_rows=60):
    """Measure the due outcomes of live lead rows. Returns the number of outcomes measured (skips not counted).
    Local reads (index verdicts, Googlebot visits) for every due row; Google traffic (Search Analytics, shared cache
    with results.measure) for at most max_rows rows per call. Read-only towards Google."""
    now = _now(now)
    props = props or {}
    cache = {} if cache is None else cache
    rows = db.execute("SELECT * FROM action_ledger WHERE lead_id=id AND next_due IS NOT NULL AND next_due<=? "
                      "ORDER BY next_due, id", (_iso(now),)).fetchall()
    if not rows:
        return 0
    data = _Data(db)
    done = api_rows = 0
    others = {}
    for r in rows:
        t = parse_ts(r["executed_at"])
        base = json.loads(r["baseline"] or "{}")
        base.setdefault("google", {}).setdefault("state", None)
        out = json.loads(r["outcomes"] or "{}")
        pending = _pending(r["kind"], t, base, out)
        stamp = None
        if r["status"] != "live":
            gone = parse_ts(r["undone_at"])
            why = "undone" if r["status"] == "undone" else "withdrawn"
            for h, m, _d in pending:
                before_h = gone is None or gone < t + dt.timedelta(days=h)
                out.setdefault(str(h), {})[m] = {"skip": f"{why} before the horizon" if before_h
                                                  else f"{why} before it was measured"}
            db.execute("UPDATE action_ledger SET outcomes=?, next_due=NULL WHERE id=?", (json.dumps(out), r["id"]))
            continue
        traffic = []
        for h, m, due in pending:
            if due > now:
                continue
            if now - t > dt.timedelta(days=MAX_AGE):
                res = {"skip": "too old to measure"}
            elif m == "index":
                res = _index_cell(data, r, base, t, h)
            elif m == "refetch":
                res = _refetch_cell(data, r, base, t, h, now)
            else:
                traffic.append(h)
                continue
            if res is not None:
                out.setdefault(str(h), {})[m] = res
                stamp = now
                done += 0 if "skip" in res else 1
        if traffic and gclient is not None and r["site"] in props and api_rows < max_rows:
            api_rows += 1
            for h in traffic:
                try:
                    res = _traffic_cell(data, gclient, props[r["site"]], r, t, h, cache, now)
                except Exception as e:      # Google failing leaves the outcome due for the next run
                    log(f"[ledger] {r['site']}: Google traffic for {r['url']} could not be read: "
                        f"{type(e).__name__}: {str(e)[:120]}")
                    break
                if res is None:             # an incomplete Search Console answer: still due, not a zero
                    continue
                out.setdefault(str(h), {})["google"] = res
                stamp = now
                done += 0 if "skip" in res else 1
        if stamp:
            _note_others(db, r, t, out, others)
            db.execute("UPDATE action_ledger SET outcomes=?, next_due=?, measured_at=? WHERE id=?",
                       (json.dumps(out), _next_due(r["kind"], t, base, out), _iso(stamp), r["id"]))
    db.commit()
    if done:
        log(f"[ledger] measured {done} outcomes of earlier changes")
    return done


# ---------------------------------------------------------------- summary

def boot_ci(xs, key, B=BOOT):
    """90% percentile bootstrap interval of the mean, seeded by crc32(key) so a run is reproducible. None when n < 5."""
    if len(xs) < MIN_CI:
        return None
    x = np.asarray(xs, float)
    rng = np.random.default_rng(zlib.crc32(key.encode()))
    means = np.sort(x[rng.integers(0, len(x), size=(B, len(x)))].mean(axis=1))
    return [round(float(means[int(0.05 * B)]), 4), round(float(means[int(0.95 * B)]), 4)]


def _r(v, k=4):
    return None if v is None else round(float(v), k)


def _other_change(changes, lead, t, h):
    """True when the page has a recorded change outside this lead's own rows in (t, t+H days]."""
    if not t:
        return False
    hi = t + dt.timedelta(days=int(h))
    return any(t < x <= hi and other != lead for x, other in changes)


def _traffic_value(cell, name, key):
    """One row's value of a Google traffic metric: the log change for impressions and clicks (from the lift for a cell
    measured before the log was stored), the position change as it is."""
    if name not in LOG_KEYS:
        return cell.get(key)
    if cell.get(LOG_KEYS[name]) is not None:
        return cell[LOG_KEYS[name]]
    return math.log1p(max(cell[key], MIN_LIFT)) if cell.get(key) is not None else None


def summary(db, B=BOOT, now=None):
    """Section 3l ledger: {kinds: {kind: {'7'|'28'|'56': {metric: {n, treated, control, effect, median, ci, sites,
    reconstructed, confounded}}}}, counts {kind: {rows, leads, live, undone, withdrawn, actors}}, next_due {kind: {H: {metric: when
    the earliest pending reading is due}}}, submissions {sent, pages, share} (IndexNow/Bing submissions reach almost
    every page, so they have no untouched comparison group), rows (latest lead rows), at}. A cell whose page another
    change touched inside its window (another engine change, or a save by someone else) is left out of n and the
    effect and counted under confounded; a Google traffic cell taken during a site-wide swing (site_swing) is left out
    of n and the effect the same way and counted under site_swing. Cached without rows in
    site_meta '__ledger__'."""
    now = _now(now)
    vals, confounded = defaultdict(list), defaultdict(int)
    counts, next_due, rows = {}, {}, []
    changes = defaultdict(list)                 # url -> [(time, lead)] of every recorded change, any kind or status
    for r in db.execute("SELECT url, executed_at, lead_id FROM action_ledger"):
        x = parse_ts(r["executed_at"])
        if x:
            changes[r["url"]].append((x, r["lead_id"]))
    for r in db.execute("SELECT id, kind, site, url, executed_at, actor, status, lead_id, baseline, baseline_src, "
                        "outcomes, next_due FROM action_ledger ORDER BY executed_at DESC, id"):
        c = counts.setdefault(r["kind"], {"rows": 0, "leads": 0, "live": 0, "undone": 0, "withdrawn": 0, "actors": {}})
        c["rows"] += 1
        c[r["status"]] = c.get(r["status"], 0) + 1
        c["actors"][r["actor"] or "unknown"] = c["actors"].get(r["actor"] or "unknown", 0) + 1
        if r["lead_id"] != r["id"]:
            continue
        c["leads"] += 1
        base = json.loads(r["baseline"] or "{}")
        out = json.loads(r["outcomes"] or "{}")
        rec = r["baseline_src"] == "reconstructed"
        t = parse_ts(r["executed_at"])
        for h, cells in out.items():
            other = _other_change(changes[r["url"]], r["id"], t, h)
            for m, cell in cells.items():
                if "skip" in cell:
                    continue
                if other or cell.get("others_saved"):
                    # two changes inside one window: the result cannot be credited to this one. Kept on the row,
                    # left out of the clean estimate, and counted.
                    for name in (TRAFFIC if m == "google" else (m,)):
                        confounded[(r["kind"], h, name)] += 1
                    continue
                if m in ("index", "refetch"):
                    vals[(r["kind"], h, m)].append((cell["y"] - cell["c"], cell["y"], cell["c"], r["site"], rec, False))
                elif m == "google":
                    for name, key in TRAFFIC.items():
                        v = _traffic_value(cell, name, key)
                        if v is not None:
                            vals[(r["kind"], h, name)].append((v, None, None, r["site"], rec, bool(cell.get("site_swing"))))
        if r["status"] == "live" and t:
            base.setdefault("google", {}).setdefault("state", None)
            nd = next_due.setdefault(r["kind"], {})
            for h, m, d in _pending(r["kind"], t, base, out):
                x = nd.setdefault(str(h), {})
                x[m] = min(x.get(m) or _iso(d), _iso(d))
        if len(rows) < ROWS:
            g, tri = base.get("google") or {}, base.get("triage") or {}
            rows.append({"id": r["id"], "kind": r["kind"], "site": r["site"], "url": r["url"],
                         "executed_at": r["executed_at"], "actor": r["actor"], "status": r["status"],
                         "baseline_src": r["baseline_src"],
                         "baseline": {"state": g.get("state"), "odds": tri.get("odds"), "arm": base.get("arm")},
                         "outcomes": out, "next_due": r["next_due"]})
    kinds = {}
    for key in sorted(set(vals) | set(confounded)):
        kind, h, m = key
        every = vals.get(key, [])
        # A traffic cell taken while the comparison pages themselves moved more than 2x (site_swing: an update or a
        # site-wide change) measures the swing, not the change: counted, kept on the row, left out of the effect.
        xs = [x for x in every if not x[5]]
        eff = [x[0] for x in xs]
        tr = [x[1] for x in xs if x[1] is not None]
        co = [x[2] for x in xs if x[2] is not None]
        ci = boot_ci(eff, f"{kind}|{h}|{m}", B) if eff else None
        back = math.expm1 if m in LOG_KEYS else float        # log changes back to the typical page's change
        cell = {"n": len(xs), "treated": _r(statistics.fmean(tr)) if tr else None,
                "control": _r(statistics.fmean(co)) if co else None,
                "effect": _r(back(statistics.fmean(eff))) if eff else None,
                "median": _r(back(statistics.median(eff))) if eff else None, "ci": [_r(back(v)) for v in ci] if ci else None,
                "sites": len({x[3] for x in xs}), "reconstructed": sum(1 for x in xs if x[4]),
                "confounded": confounded.get(key, 0)}
        if m in TRAFFIC:
            cell["site_swing"] = len(every) - len(xs)
        kinds.setdefault(kind, {}).setdefault(h, {})[m] = cell
    sent = _one(db, "SELECT COUNT(DISTINCT s.url) FROM submissions s JOIN urls u ON u.url=s.url")
    pages = _one(db, "SELECT COUNT(*) FROM urls")
    subs = {"sent": sent[0], "pages": pages[0], "share": round(sent[0] / pages[0], 3)} if sent and pages and pages[0] else None
    res = {"kinds": kinds, "counts": counts, "next_due": next_due, "submissions": subs, "at": _iso(now)}
    store.set_meta(db, LEDGER_META, **res)
    return dict(res, rows=rows)


def cached(db):
    """The last summary() (kinds, counts, next_due, at) without its rows: {} before the first one."""
    return store.get_meta(db, LEDGER_META)


def cell(led, kind, h, metric):
    """One measured effect {n, effect, ci, ...} from a summary, or None."""
    return (((led or {}).get("kinds") or {}).get(kind) or {}).get(str(h), {}).get(metric)

