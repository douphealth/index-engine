# -*- coding: utf-8 -*-
"""Measured results of the links the engine applied, and what the engine learns from them.

For every page that received an internal link from the engine, at least 31 days ago:
  * a page that already ranked ("growth"): its Google clicks, impressions and average position over the 28 days
    before the first link and the 28 days after, against similar pages of the same site that got no link in those
    weeks (the controls: the pages closest to its impressions before). The effect is the target's change minus
    the controls' median change (difference in differences), so a seasonal or site-wide swing cancels out. Where the
    link's anchor is a search the page shows for, that search's position before and after is measured too.
  * a page that was not indexed ("index"): whether Google indexed it within 30 days of the link, against the pages
    of the same site that were not indexed at the same time and got no link (their share indexed in the same 30 days).
Two Search Analytics calls per measurement window serve every page of a property (cached per run); one more call per
growth page reads its searches. Each page is measured once.

What the engine learns: once enough pages are measured, the measured effect scales how strongly each kind of link is
ranked against the other (calibration(): a multiplier between 0.5 and 1.5, 1 while the sample is small). These are
observational comparisons on the engine's own sites, not randomized experiments: a positive result is evidence, not
proof. The dashboard says so.
"""
import datetime as dt
import json
import math
import statistics
from collections import defaultdict

from .google import state_of
from .util import days_since, log, norm, now_iso, parse_ts

WINDOW = 28
MIN_AGE = WINDOW + 3            # Google's data trails by 2-3 days
MAX_AGE = 400                   # Search Analytics keeps about 16 months
PER_RUN = 40                    # pages measured per daily run
CONTROLS = 5
MIN_CALIBRATION = 15            # measured pages of a kind before its result changes how links are ranked
INDEX_DAYS = 30

SCHEMA = """CREATE TABLE IF NOT EXISTS results(target TEXT PRIMARY KEY, site TEXT, kind TEXT, applied_at TEXT, links INT,
  anchor TEXT, measured_at TEXT, data TEXT)"""


def _day(ts):
    t = parse_ts(ts)
    return t.date() if t else None


def _window(first_day):
    """((before_start, before_end), (after_start, after_end)) around the day of the first link."""
    return ((first_day - dt.timedelta(days=WINDOW), first_day - dt.timedelta(days=1)),
            (first_day + dt.timedelta(days=1), first_day + dt.timedelta(days=WINDOW)))


def _state_at(history, when):
    """Google state of a page at a moment, from its inspection history [(time, state)] (oldest first)."""
    state = None
    for t, s in history:
        if t and t <= when:
            state = s
    return state


def _indexed_between(history, start, end):
    return any(t and start < t <= end and s == "indexed" for t, s in history)


def _pages(client, prop, start, end, cache):
    """{url: (clicks, impressions, position)} for every page of the property in a date range (cached per run), from
    finalized Search Console data only."""
    key = (prop, start, end)
    if key not in cache:
        out = {}
        for r in client.search_pages(prop, start, end, final=True):
            u = norm(r["keys"][0])
            if u:
                c, i, p = out.get(u, (0, 0, 0.0))
                ri = int(r.get("impressions", 0))
                pos = float(r.get("position") or 0) * ri
                out[u] = (c + int(r.get("clicks", 0)), i + ri, p + pos)
        cache[key] = {u: (c, i, (p / i) if i else None) for u, (c, i, p) in out.items()}
    return cache[key]


AFTER_MIN_SHARE = 0.2   # see window_complete


def window_complete(before, after):
    """Whether two Search Console answers can be compared page by page. A page missing from a complete answer had no
    impressions (a real 0); a page missing from an empty or cut-short answer is missing data. So: both windows must
    have rows, and the window after must hold at least AFTER_MIN_SHARE of the property's impressions before (the same
    20% rule equity.py applies to snapshots). Below that the page stays due instead of scoring a collapse."""
    tb = sum(v[1] for v in before.values())
    ta = sum(v[1] for v in after.values())
    return bool(before) and bool(after) and tb > 0 and ta >= AFTER_MIN_SHARE * tb


def _log_change(before, after):
    return math.log((after + 1) / (before + 1))


def _controls(target, before, after, linked, n=CONTROLS):
    """Pages with no link in the window, closest to the target's impressions before (and seen before at all)."""
    base = before.get(target, (0, 0, None))[1]
    pool = [u for u, (_c, i, _p) in before.items() if u != target and u not in linked and i > 0]
    pool.sort(key=lambda u: abs(math.log((before[u][1] + 1) / (base + 1))))
    return [(u, before[u], after.get(u, (0, 0, None))) for u in pool[:n]]


def measure_growth(target, anchor, before, after, linked, anchor_rows=None):
    """Difference-in-differences for one page that already ranked. Pure function (tested directly).
    clicks_log / impr_log: the page's log change minus the controls' median log change. An average over pages must be
    taken of these logs (ledger.summary): the mean of the lifts exp(log) - 1 is biased upwards whenever pages vary
    (Jensen), about +55% on pages nothing happened to."""
    b, a = before.get(target, (0, 0, None)), after.get(target, (0, 0, None))
    ctrl = _controls(target, before, after, linked)
    if not ctrl:
        return None
    med = lambda xs: statistics.median(xs) if xs else 0.0  # noqa: E731
    c_clicks = med([_log_change(cb[0], ca[0]) for _u, cb, ca in ctrl])
    c_impr = med([_log_change(cb[1], ca[1]) for _u, cb, ca in ctrl])
    c_pos = med([ca[2] - cb[2] for _u, cb, ca in ctrl if ca[2] is not None and cb[2] is not None])
    d_clicks, d_impr = _log_change(b[0], a[0]) - c_clicks, _log_change(b[1], a[1]) - c_impr
    out = {"before": {"clicks": b[0], "impr": b[1], "pos": round(b[2], 1) if b[2] else None},
           "after": {"clicks": a[0], "impr": a[1], "pos": round(a[2], 1) if a[2] else None},
           "controls": [u for u, _b, _a in ctrl],
           "clicks_lift": round(math.exp(d_clicks) - 1, 3),
           "impr_lift": round(math.exp(d_impr) - 1, 3),
           "clicks_log": round(d_clicks, 4), "impr_log": round(d_impr, 4),
           "pos_change": round((a[2] - b[2]) - c_pos, 1) if a[2] is not None and b[2] is not None else None}
    if anchor_rows:
        q = (anchor or "").lower().strip()
        qb, qa = anchor_rows.get("before", {}).get(q), anchor_rows.get("after", {}).get(q)
        if qb or qa:
            out["anchor_query"] = {"query": q, "pos_before": qb and round(qb[2], 1), "pos_after": qa and round(qa[2], 1),
                                   "impr_before": qb[1] if qb else 0, "impr_after": qa[1] if qa else 0}
    return out


def _history(db):
    hist = defaultdict(list)
    for r in db.execute("SELECT url, inspected_at, coverage FROM gsc_history ORDER BY url, inspected_at"):
        hist[r["url"]].append((parse_ts(r["inspected_at"]), state_of(r["coverage"])))
    return hist


def measure_index(db, site, target, first, hist, linked_any):
    """Indexed within INDEX_DAYS of the link, against same-site pages not indexed then and never linked."""
    end = first + dt.timedelta(days=INDEX_DAYS)
    got = _indexed_between(hist.get(target, []), first, end)
    peers = [r["url"] for r in db.execute("SELECT url FROM urls WHERE site=?", (site,))
             if r["url"] != target and r["url"] not in linked_any]
    pool = [u for u in peers if _state_at(hist.get(u, []), first) in ("crawled", "discovered", "unknown")]
    if not pool:
        return None
    rate = sum(_indexed_between(hist.get(u, []), first, end) for u in pool) / len(pool)
    return {"indexed": got, "control_rate": round(rate, 3), "controls": len(pool),
            "checked_after": any(t and t > first for t, _s in hist.get(target, []))}


def due(db):
    """Pages to measure: first applied link at least MIN_AGE days ago, not measured yet."""
    db.execute(SCHEMA)
    rows = db.execute("""SELECT l.target, l.site, MIN(l.applied_at) AS first, COUNT(*) AS n,
                                (SELECT anchor FROM link_ops x WHERE x.target=l.target AND x.status='applied'
                                 ORDER BY x.applied_at LIMIT 1) AS anchor
                         FROM link_ops l LEFT JOIN results r ON r.target=l.target
                         WHERE l.status='applied' AND l.applied_at IS NOT NULL AND r.target IS NULL
                         GROUP BY l.target, l.site""").fetchall()
    return [r for r in rows if MIN_AGE <= (days_since(r["first"]) or 0) <= MAX_AGE]


def measure(db, client, props, max_pages=PER_RUN, cache=None):
    """Measure due pages with Google data. Returns the number measured. Read-only towards Google and the sites.
    cache: Search Analytics answers by (property, start, end), shared with ledger.measure in the same run."""
    todo = [r for r in due(db) if r["site"] in props][:max_pages]
    if not todo:
        return 0
    hist = _history(db)
    all_links = db.execute("SELECT target, applied_at FROM link_ops WHERE status IN ('applied', 'undone')").fetchall()
    linked_any = {r["target"] for r in all_links}
    cache, done = ({} if cache is None else cache), 0
    for r in todo:
        first_t = parse_ts(r["first"])
        first = first_t.date()
        (b0, b1), (a0, a1) = _window(first)
        linked = {x["target"] for x in all_links
                  if (_day(x["applied_at"]) or first) >= b0 and (_day(x["applied_at"]) or first) <= a1}
        kind = "growth" if _state_at(hist.get(r["target"], []), first_t) == "indexed" else "index"
        try:
            if kind == "index" and _state_at(hist.get(r["target"], []), first_t) is None:
                before = _pages(client, props[r["site"]], b0, b1, cache)
                if not before:          # no answer for the window: cannot tell a ranking page from an unindexed one
                    continue
                kind = "growth" if before.get(r["target"], (0, 0))[1] > 0 else "index"
            if kind == "growth":
                before = _pages(client, props[r["site"]], b0, b1, cache)
                after = _pages(client, props[r["site"]], a0, a1, cache)
                if not window_complete(before, after):
                    log(f"[results] {r['site']}: Search Console windows for {r['target']} are incomplete; left due")
                    continue
                anchor_rows = None
                if hasattr(client, "search_page_queries"):
                    anchor_rows = {"before": client.search_page_queries(props[r["site"]], r["target"], b0, b1),
                                   "after": client.search_page_queries(props[r["site"]], r["target"], a0, a1)}
                data = measure_growth(r["target"], r["anchor"], before, after, linked, anchor_rows)
            else:
                data = measure_index(db, r["site"], r["target"], first_t, hist, linked_any)
        except Exception as e:
            log(f"[results] {r['site']}: measuring {r['target']} failed: {type(e).__name__}: {str(e)[:120]}")
            continue
        if data is None:
            continue
        db.execute("INSERT OR REPLACE INTO results VALUES(?,?,?,?,?,?,?,?)",
                   (r["target"], r["site"], kind, r["first"], r["n"], r["anchor"], now_iso(), json.dumps(data)))
        done += 1
    db.commit()
    log(f"[results] measured {done} linked pages ({len(todo) - done} could not be measured yet)")
    return done


def _sign_p(wins, n):
    """Two-sided sign test: chance of a split at least this uneven if links made no difference."""
    if not n:
        return None
    k = max(wins, n - wins)
    tail = sum(math.comb(n, i) for i in range(k, n + 1)) / 2 ** n
    return round(min(1.0, 2 * tail), 4)


def summary(db):
    """What the measured links did, per kind, for the dashboard and for calibration()."""
    db.execute(SCHEMA)
    rows = [dict(r, data=json.loads(r["data"])) for r in db.execute("SELECT * FROM results ORDER BY measured_at DESC")]
    growth = [r for r in rows if r["kind"] == "growth"]
    index = [r for r in rows if r["kind"] == "index"]
    out = {"growth": None, "index": None, "pages": [
        {k: r[k] for k in ("target", "site", "kind", "applied_at", "links", "anchor")} | {"data": r["data"]} for r in rows[:300]]}
    if growth:
        lifts = [r["data"]["clicks_lift"] for r in growth]
        imprs = [r["data"]["impr_lift"] for r in growth]
        pos = [r["data"]["pos_change"] for r in growth if r["data"].get("pos_change") is not None]
        wins = sum(1 for x in imprs if x > 0)
        out["growth"] = {"n": len(growth), "median_clicks_lift": round(statistics.median(lifts), 3),
                         "median_impr_lift": round(statistics.median(imprs), 3),
                         "median_pos_change": round(statistics.median(pos), 1) if pos else None,
                         "beat_controls": wins, "p_value": _sign_p(wins, len(imprs))}
    if index:
        measured = [r for r in index if r["data"].get("checked_after")]
        if measured:
            rate = sum(r["data"]["indexed"] for r in measured) / len(measured)
            ctrl = statistics.mean(r["data"]["control_rate"] for r in measured)
            out["index"] = {"n": len(measured), "indexed_rate": round(rate, 3), "control_rate": round(ctrl, 3),
                            "lift": round(rate - ctrl, 3)}
    return out


NEUTRAL_LIFT = 0.05             # a measured lift this size leaves the ranking as the model has it (multiplier 1)...
LIFT_STEP = 0.05                # ... and each LIFT_STEP more (or less) moves the multiplier by 0.5, between 0.5 and 1.5
HORIZON = "28"                  # the ledger horizon that sets the ranking
# multiplier -> (ledger kind, metric); 'index' and 'cleanup' may also come from the randomized experiment of that kind
CALIBRATED = {"growth": ("link", "google_impr"), "index": ("link", "index"), "request": ("request", "index"),
              "cleanup": ("cleanup", "index")}
RANDOMIZED = {"index": "link", "cleanup": "cleanup"}
CAL_META, CAL_KEEP = "__calibration__", 60
BRAKE_METRICS = (("index", "On {n} cleaned pages, the share Google had indexed at its first look 28 days later was lower "
                           "than on similar pages left alone (90% range {lo:+.0f} to {hi:+.0f} points)."),
                 ("google_impr", "On {n} cleaned pages, the typical page's Google impressions in the 28 days after did worse "
                                 "than on similar pages left alone (90% range {lo:+.0f}% to {hi:+.0f}%)."))


def _multiplier(lift, n):
    """How strongly a measured lift moves the ranking. The same anchors as the old steps (0 or less -> 0.5, above 0.1 ->
    1.5) but continuous, and shrunk towards neutral while the sample is small, so a few lucky pages cannot swing it."""
    if lift is None or not n:
        return 1.0
    eff = NEUTRAL_LIFT + (lift - NEUTRAL_LIFT) * n / (n + MIN_CALIBRATION)
    return round(max(0.5, min(1.5, 1 + 0.5 * (eff - NEUTRAL_LIFT) / LIFT_STEP)), 3)


def _conservative(ci):
    """The end of the 90% interval nearest to 'no effect' (NEUTRAL_LIFT), or neutral when the interval contains it."""
    lo, hi = ci
    return lo if lo > NEUTRAL_LIFT else hi if hi < NEUTRAL_LIFT else NEUTRAL_LIFT


def calibration(db, s=None, exp=None, led=None):
    """{growth, index, request, cleanup: multiplier, source: {name: randomized | ledger | none}, detail: {name: {n,
    effect, ci, source}}}: what the engine learned from its own measured changes, for ranking links (growth, index),
    manual requests (request) and cleanups (cleanup). A multiplier moves only on a measured effect whose 90% interval
    excludes neutral, and then only by the interval's end nearest neutral, shrunk while the sample is small:
      1. the randomized experiment's effect on pages that got the change (CACE), once it is 'ready';
      2. else the action ledger's 28-day effect against comparable pages, from MIN_CALIBRATION lead rows;
      3. else 1.
    s (the legacy results.summary) is accepted for old callers; it has no interval, so it no longer moves anything.
    led: ledger.summary() of this run, given once per run by brain.analyze: then, with a database, the result is kept in
    site_meta '__calibration__' (last 60) and the cleanup brake is checked (_brake). Without it (links.propose) the
    summary cached in site_meta is read and nothing is written."""
    from . import ledger
    record = led is not None and db is not None
    if led is None:
        led = ledger.cached(db) if db is not None else {}
    if exp is None and db is not None:
        from . import holdout
        try:
            exp = holdout.summary(db)
        except Exception:
            exp = {}
    out = {name: 1.0 for name in CALIBRATED}
    out["source"], out["detail"] = {}, {}
    for name, (kind, metric) in CALIBRATED.items():
        d = {"n": 0, "effect": None, "ci": None, "source": "none"}
        e = (exp or {}).get(RANDOMIZED.get(name)) or {}
        c = ledger.cell(led, kind, HORIZON, metric) or {}
        if e.get("ready") and e.get("cace") is not None and e.get("cace_ci"):
            d = {"n": min(e["treat"]["n"], e["hold"]["n"]), "effect": e["cace"], "ci": e["cace_ci"], "source": "randomized"}
        elif (c.get("n") or 0) >= MIN_CALIBRATION and c.get("ci"):
            d = {"n": c["n"], "effect": c["effect"], "ci": c["ci"], "source": "ledger"}
        if d["source"] != "none":
            out[name] = _multiplier(_conservative(d["ci"]), d["n"])
        out["source"][name], out["detail"][name] = d["source"], d
    if record:
        _remember(db, out)
        _brake(db, led)
    return out


def _remember(db, out):
    """Append the result to site_meta '__calibration__' when it changed or on a new day (last CAL_KEEP kept)."""
    from . import store
    hist = store.get_meta(db, CAL_META).get("history") or []
    entry = {"at": now_iso(), "values": {k: out[k] for k in CALIBRATED}, "detail": out["detail"]}
    last = hist[-1] if hist else {}
    if last.get("values") == entry["values"] and last.get("detail") == entry["detail"] and last.get("at", "")[:10] == entry["at"][:10]:
        return
    store.set_meta(db, CAL_META, history=(hist + [entry])[-CAL_KEEP:])


def _brake(db, led):
    """Autonomous cleanups stop (meta '__engine__'.cleanup_brake, cleanup.apply skips 'proposed' items) once the ledger
    has MIN_CALIBRATION measured cleanups at 28 days and the 90% interval of their index or impressions effect lies
    entirely below zero, with a high alert. Cleanups the owner approves still run. The brake is released only when the
    same evidence (at least MIN_CALIBRATION pages) no longer shows harm: it never adds autonomy on missing data."""
    from . import alerts, ledger, store
    cells = [(metric, words, ledger.cell(led, "cleanup", HORIZON, metric)) for metric, words in BRAKE_METRICS]
    measured = [(m, w, c) for m, w, c in cells if c and (c.get("n") or 0) >= MIN_CALIBRATION and c.get("ci")]
    harm = [(m, w, c) for m, w, c in measured if c["ci"][1] < 0]
    on = store.get_meta(db, "__engine__").get("cleanup_brake")
    if harm and not on:
        m, words, c = harm[0]
        why = words.format(n=c["n"], lo=c["ci"][0] * 100, hi=c["ci"][1] * 100)
        store.set_meta(db, "__engine__", cleanup_brake={"at": now_iso(), "why": why, "metric": m, "n": c["n"], "ci": c["ci"]})
        alerts.add(db, "", None, "cleanup_effect_negative", "high",
                   f"Autonomous cleanups are paused. {why} This is a comparison, not proof that cleanups caused it. "
                   "Cleanups you approve still run.")
        log(f"[ledger] autonomous cleanups paused: {why}")
    elif on and measured and not harm:
        store.set_meta(db, "__engine__", cleanup_brake=None)
        log("[ledger] autonomous cleanups resume: the measured cleanups no longer show harm")
