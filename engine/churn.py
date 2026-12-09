# -*- coding: utf-8 -*-
"""Content churn: posts that writers other than this engine keep rewriting.

Between 1 and 9 Dec 2026, 749 of gearuptofit.com's 1,350 posts were saved again by an automation nobody had scheduled
for that (Hermes plugins and Code Snippets added by agents), and some posts were re-noindexed on the same day they were
fixed by hand. A site whose pages change wholesale every few days gives Google no stable version to re-evaluate, and
every result the ledger measures on it is confounded. The engine saw the evidence every run (discovery reads each post's
modified date from the public WordPress REST API) and threw it away.

record(): discovery hands over {url: (kind, modified_gmt, date_gmt)}; each distinct (url, modified) is kept in
  post_saves. No extra request is made. Saves less often than once per run collapse into one, so counts are a floor.
state(): over the last CHURN_DAYS, the posts saved by someone else: not a new post (saved within an hour of its
  publication) and not within CHURN_OWN_SAVE_MINUTES after one of this engine's own changes to that page (link_ops,
  cleanup_ops). Another engine of the owner's that keeps the modified date (aeo-optimization's keep_modified) leaves no
  trace here; one that moves it is counted like any other writer.
raise_alerts(): `content_churn` when at least CHURN_MIN_POSTS posts and CHURN_WARN_SHARE of the site's published posts
  were rewritten (urgent from CHURN_HIGH_SHARE). It closes by itself when a later window is below the limit.
touched(): pages saved by someone else in a time range, for the ledger and anyone judging a measured result.

Read-only. It cannot tell WHO saved a post (that needs the post's revisions, behind a login); it says how many, which,
and when, so the owner can find the writer by its schedule.
"""
import datetime as dt
from collections import Counter

from . import alerts, config
from .util import log, now_iso, parse_ts

UTC = dt.timezone.utc


def record(db, site, wp):
    """Keep each distinct save discovery saw. wp: {url: (kind, modified_gmt, date_gmt)}. Returns rows added."""
    if not wp:
        return 0
    now = now_iso()
    rows = [(url, site, mod, pub, now) for url, (_k, mod, pub) in wp.items() if mod]
    before = db.total_changes
    db.executemany("INSERT OR IGNORE INTO post_saves(url, site, modified, published, seen_at) VALUES(?,?,?,?,?)", rows)
    return db.total_changes - before


def _gmt(s):
    """WordPress' modified_gmt has no zone ('2026-12-09T10:11:00'): it is UTC."""
    t = parse_ts(s)
    if t and t.tzinfo is None:
        t = t.replace(tzinfo=UTC)
    return t


def _own_saves(db, site):
    """{url: [times]} of this engine's own changes on the site (links are saved into their source page)."""
    own = {}
    for sql in ("SELECT source AS url, applied_at FROM link_ops WHERE site=? AND applied_at IS NOT NULL",
                "SELECT url, applied_at FROM cleanup_ops WHERE site=? AND applied_at IS NOT NULL"):
        try:
            for r in db.execute(sql, (site,)):
                t = parse_ts(r["applied_at"])
                if t:
                    own.setdefault(r["url"], []).append(t if t.tzinfo else t.replace(tzinfo=UTC))
        except Exception:                               # an older database without the table
            pass
    return own


def saves(db, site, lo, hi):
    """[(url, time)] of saves by others in [lo, hi)."""
    own = _own_saves(db, site)
    gap = dt.timedelta(minutes=config.CHURN_OWN_SAVE_MINUTES)
    out = []
    lo_s = (lo - dt.timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S")     # string prefilter; exact test below
    for r in db.execute("SELECT url, modified, published FROM post_saves WHERE site=? AND modified>=?", (site, lo_s)):
        t = _gmt(r["modified"])
        if not t or not (lo <= t < hi):
            continue
        pub = _gmt(r["published"])
        if pub and abs((t - pub).total_seconds()) <= 3600:
            continue                                    # a new post, not a rewrite
        if any(a <= t <= a + gap for a in own.get(r["url"], ())):
            continue                                    # this engine's own save
        out.append((r["url"], t))
    return out


def by_url(db, site):
    """{url: [times]} of every recorded save by others on the site (for many lookups at once)."""
    out = {}
    for u, t in saves(db, site, dt.datetime(2000, 1, 1, tzinfo=UTC), dt.datetime.now(UTC) + dt.timedelta(days=1)):
        out.setdefault(u, []).append(t)
    return out


def touched(db, site, lo, hi):
    return {u for u, _t in saves(db, site, lo, hi)}


def state(db, site, now=None, days=None):
    """{posts, saves, total, share, level, top, days, first, last} for the last `days`; level None, 'warn' or 'high'."""
    now = now or dt.datetime.now(UTC)
    days = days or config.CHURN_DAYS
    got = saves(db, site, now - dt.timedelta(days=days), now)
    total = db.execute("SELECT COUNT(*) FROM urls WHERE site=? AND in_wp=1", (site,)).fetchone()[0]
    posts = Counter(u for u, _t in got)
    share = len(posts) / total if total else 0.0
    level = None
    if len(posts) >= config.CHURN_MIN_POSTS and share >= config.CHURN_WARN_SHARE:
        level = "high" if share >= config.CHURN_HIGH_SHARE else "warn"
    per_day = Counter(t.date().isoformat() for _u, t in got)
    return {"posts": len(posts), "saves": len(got), "total": total, "share": round(share, 3), "level": level,
            "top": [u for u, _n in posts.most_common(3)], "days": days, "per_day": dict(sorted(per_day.items())),
            "first": min((t for _u, t in got), default=None), "last": max((t for _u, t in got), default=None)}


def message(site, s):
    busiest = sorted(s["per_day"].items(), key=lambda kv: -kv[1])[:3]
    when = ", ".join(f"{n} on {d}" for d, n in sorted(busiest))
    return (f"{s['posts']:,} of {s['total']:,} published posts on {site} ({s['share']:.0%}) were rewritten in the last "
            f"{s['days']} days by something other than the Index Engine ({s['saves']:,} saves; busiest days: {when}). "
            "A site that changes wholesale gives Google no stable version to judge, and measured results on it are "
            "unreliable. Find the writer (an agent, plugin, Code Snippet or schedule) and pause it for this site; "
            "its saves leave the post's modified date, so the busiest days point to its schedule.")


def raise_alerts(db, sites, now=None):
    n = 0
    for site in sites:
        try:
            s = state(db, site, now)
        except Exception as e:
            log(f"[churn] {site}: could not be measured: {type(e).__name__}: {str(e)[:120]}")
            continue
        if s["level"]:
            n += alerts.add(db, site, None, "content_churn", s["level"], message(site, s))
            log(f"[churn] {site}: {s['posts']} of {s['total']} posts rewritten by others in {s['days']} days")
    db.commit()
    return n


def cleared(db, site):
    """Clearing check (alerts.RESOLVE): the latest window is below the limit."""
    if not site:
        return None
    s = state(db, site)
    return f"Only {s['posts']} posts were rewritten by others in the last {s['days']} days." if not s["level"] else None
