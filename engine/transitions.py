# -*- coding: utf-8 -*-
"""The primary recovery outcome: confirmed not-indexed -> indexed transitions among eligible inspected URLs.

Only Google URL Inspection verdicts (gsc_history) count. A submission Bing or IndexNow accepted, a WordPress save, or an
impression is reported beside it, labelled, and never counted as indexation.

  eligible     the URL is in the sitemap or WordPress, its latest audit shows it indexable (200, no redirect, no
               noindex, robots allow Googlebot, canonical not to another page), and the owner has not ignored it;
  baseline     its last verdict at or before `since` was not indexed (crawled / discovered / unknown) -> the denominator;
  transition   a later verdict says indexed; observed_at is the first such inspection;
  persistent   at least one more inspection 7+ days after observed_at still says indexed, and none in between says
               otherwise (until then it is 'unconfirmed', counted separately);
  reversal     a verdict after observed_at says not indexed again.

`by_cohort` splits the same numbers by recovery_cohort arm (treat / hold) when a cohort exists.
"""
import datetime as dt
from collections import defaultdict

from .google import state_of
from .util import parse_ts

UTC = dt.timezone.utc
NOT_INDEXED = ("crawled", "discovered", "unknown")
PERSIST_DAYS = 7


def _eligible(db, site):
    rows = db.execute("""SELECT u.url FROM urls u JOIN audits a ON a.url=u.url LEFT JOIN owner_state o ON o.url=u.url
                         WHERE u.site=? AND (u.in_sitemap=1 OR u.in_wp=1) AND a.status=200 AND COALESCE(a.hops,0)=0
                               AND COALESCE(a.noindex,0)=0 AND COALESCE(a.robots_google,1)=1
                               AND COALESCE(a.canonical_state,'') != 'other' AND COALESCE(o.ignored,0)=0""", (site,))
    return {r[0] for r in rows}


def _history(db, urls):
    hist = defaultdict(list)
    for r in db.execute("SELECT url, inspected_at, coverage FROM gsc_history ORDER BY inspected_at"):
        if r["url"] in urls:
            t = parse_ts(r["inspected_at"])
            if t:
                hist[r["url"]].append((t, state_of(r["coverage"])))
    return hist


def outcome(h, since):
    """For one URL's verdicts [(t, state)] -> None (not in the baseline) or one of
    'none', 'unconfirmed', 'persistent', 'reversed', with observed_at."""
    before = [s for t, s in h if t <= since and s is not None]
    if not before or before[-1] not in NOT_INDEXED:
        return None, None
    after = [(t, s) for t, s in h if t > since and s is not None]
    first = next((i for i, (_, s) in enumerate(after) if s == "indexed"), None)
    if first is None:
        return "none", None
    at = after[first][0]
    later = after[first + 1:]
    if any(s in NOT_INDEXED for _, s in later):
        return "reversed", at
    if any(s == "indexed" and t - at >= dt.timedelta(days=PERSIST_DAYS) for t, s in later):
        return "persistent", at
    return "unconfirmed", at


def report(db, site, since, now=None):
    since = parse_ts(since) if isinstance(since, str) else since
    now = now or dt.datetime.now(UTC)
    eligible = _eligible(db, site)
    hist = _history(db, eligible)
    counts = defaultdict(int)
    urls = defaultdict(list)
    for url in sorted(eligible):
        res, at = outcome(hist.get(url, []), since)
        if res is None:
            continue
        counts[res] += 1
        if res != "none":
            urls[res].append({"url": url, "observed_at": at.isoformat(timespec="seconds")})
    base = sum(counts.values())
    gained = counts["persistent"] + counts["unconfirmed"]
    arms = {}
    try:
        for arm, url in db.execute("SELECT arm, url FROM experiment WHERE kind='recovery_cohort' AND site=?", (site,)):
            res, _ = outcome(hist.get(url, []), since)
            a = arms.setdefault(arm, defaultdict(int))
            a["enrolled"] += 1
            a[res or "not_in_baseline"] += 1
    except Exception:
        pass
    acc = db.execute("""SELECT channel, COUNT(DISTINCT s.url) FROM submissions s JOIN urls u ON u.url=s.url
                        WHERE u.site=? AND s.http_status BETWEEN 200 AND 299 AND s.submitted_at > ? GROUP BY channel""",
                     (site, since.isoformat(timespec="seconds"))).fetchall()
    return {
        "site": site, "since": since.isoformat(timespec="seconds"), "observed_until": now.isoformat(timespec="seconds"),
        "eligible_urls": len(eligible),
        "baseline_not_indexed": base,                                          # the denominator
        "transitions": gained, "persistent": counts["persistent"], "unconfirmed": counts["unconfirmed"],
        "reversed": counts["reversed"], "no_change": counts["none"],
        "rate": round(gained / base, 4) if base else None,
        "persistent_rate": round(counts["persistent"] / base, 4) if base else None,
        "urls": {k: v[:100] for k, v in urls.items()},
        "by_cohort": {k: dict(v) for k, v in arms.items()},
        "not_indexation": {"submissions_accepted": {ch: n for ch, n in acc},
                           "note": "accepted submissions are requests, not indexation; impressions are reported by "
                                   "the search data stages, not here"},
    }
