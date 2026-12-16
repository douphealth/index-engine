# -*- coding: utf-8 -*-
"""One touch budget per site for every change the engine makes to a site (P0 pacing gate, 16 Dec 2026).

The owner's gate is 2-3 touches a week per site. Before this module the defaults allowed up to 40 a day per site
(5 links + 10 cleanups + 25 prunes), the link autopilot was on unless switched off, and only gearuptofit.com was strict.

Rules:
  * one weekly budget per site, shared by links, cleanups and prunes: a touch is one applied change (link_ops,
    cleanup_ops, prune_ops rows whose applied_at falls in the last 7 days, whatever their status now). Default
    DEFAULT_PER_WEEK (3), the owner may lower it to 0 or raise it to MAX_PER_WEEK in Settings
    (touches_per_site_per_week);
  * at least MIN_SPACING_HOURS (48) between two touches of one site (touch_spacing_hours may only lengthen it);
  * every site is strict (no change without the owner's click: no link autopilot, no Autonomous cleanup) until the
    owner opts it out by name in Settings (strict_opt_out). Approved work still counts against the budget;
  * undo requests are never gated: taking a change back only lowers the risk.
"""
import datetime as dt

from .util import log, parse_ts

DEFAULT_PER_WEEK = 3
MAX_PER_WEEK = 4                 # 48 h spacing allows 4 in 7 days at most
MIN_SPACING_HOURS = 48
MAX_SPACING_HOURS = 336
WINDOW_DAYS = 7
TABLES = ("link_ops", "cleanup_ops", "prune_ops")


def per_week(settings):
    try:
        v = int((settings or {}).get("touches_per_site_per_week", DEFAULT_PER_WEEK))
    except (TypeError, ValueError):
        v = DEFAULT_PER_WEEK
    return max(0, min(MAX_PER_WEEK, v))


def spacing_hours(settings):
    try:
        v = float((settings or {}).get("touch_spacing_hours", MIN_SPACING_HOURS))
    except (TypeError, ValueError):
        v = MIN_SPACING_HOURS
    return max(MIN_SPACING_HOURS, min(MAX_SPACING_HOURS, v))


def strict(site, settings):
    """True unless the owner opted this site out of strict treatment by name."""
    opted = (settings or {}).get("strict_opt_out") or []
    return not (isinstance(opted, list) and site in opted)


def touches(db, site, days=WINDOW_DAYS, now=None):
    """Applied-at times (datetime, UTC) of the site's engine changes in the last `days` days, newest first."""
    now = now or dt.datetime.now(dt.timezone.utc)
    since = (now - dt.timedelta(days=days)).isoformat()
    out = []
    for t in TABLES:
        try:
            rows = db.execute(f"SELECT applied_at FROM {t} WHERE site=? AND applied_at IS NOT NULL AND applied_at >= ?",
                              (site, since[:19])).fetchall()
        except Exception:                       # a database from before the table existed
            continue
        for r in rows:
            ts = parse_ts(r[0])
            if ts:
                out.append(ts if ts.tzinfo else ts.replace(tzinfo=dt.timezone.utc))
    return sorted(out, reverse=True)


def gate(db, site, settings, now=None, done=None):
    """(allowed, reason): may the engine make one more change to this site now? done: the touches to weigh (default:
    the database's)."""
    now = now or dt.datetime.now(dt.timezone.utc)
    budget = per_week(settings)
    done = sorted(touches(db, site, now=now) if done is None else done, reverse=True)
    if len(done) >= budget:
        return False, f"weekly touch budget used ({len(done)} of {budget} in {WINDOW_DAYS} days)"
    gap = spacing_hours(settings)
    if done and (now - done[0]).total_seconds() < gap * 3600:
        nxt = done[0] + dt.timedelta(hours=gap)
        return False, f"last change {done[0]:%d %b %H:%M} UTC; next allowed after {nxt:%d %b %H:%M} UTC ({gap:g} h spacing)"
    return True, ""


class Gate:
    """One run's view of the budget: logs each held site once."""

    def __init__(self, db, settings, what):
        self.db, self.settings, self.what, self.said, self.made = db, settings, what, set(), {}

    def allow(self, site):
        """The database's touches as the run found them, plus the ones this run made (never counted twice)."""
        if site not in self.made:
            self.made[site] = touches(self.db, site)
        ok, why = gate(self.db, site, self.settings, done=self.made[site])
        if not ok and site not in self.said:
            self.said.add(site)
            log(f"[pacing] {site}: {self.what} held: {why}")
        return ok

    def note(self, site, at=None):
        """A change this run just made (counted even before its row is committed)."""
        at = parse_ts(at) if isinstance(at, str) else at
        at = at or dt.datetime.now(dt.timezone.utc)
        if site not in self.made:
            self.made[site] = touches(self.db, site)
        self.made[site].append(at if at.tzinfo else at.replace(tzinfo=dt.timezone.utc))
