# -*- coding: utf-8 -*-
"""Third-party ranking history from DataforSEO Labs (opt-in, paid per call, capped per month).

Search Console shows a site's own impressions for 16 months, and only from the day its property was verified. For the
question "when did this site lose its rankings, and has any of it come back?" a second, independent series helps: on
9 Dec 2026 DataforSEO's monthly history showed gearuptofit.com at about 100 ranking keywords in May 2026 and none by
August, which dated the loss that Search Console's thin numbers could not.

pull(): every DATAFORSEO_REFRESH_DAYS per site, one call to dataforseo_labs/google/historical_rank_overview/live
  (United States, English by default), kept in rank_history by month: keywords ranked (metrics.organic.count), in the
  top 3 and top 10, and DataforSEO's estimated traffic (etv). The cost each answer states is added to this calendar
  month's spend, and no call is made that would take it past DATAFORSEO_MONTHLY_USD (the next call is assumed to cost
  what the last one did).
raise_alerts(): `rankings_collapsed` (warn) when the latest month holds under 20% of the keywords of the best of the 12
  months before, and that best was at least 20 keywords. It closes when the latest month is back to half of it.

Off unless credentials exist: Index-Engine-DataforSEO.txt next to the other credential files (login on the first line,
API password on the second) or DATAFORSEO_LOGIN and DATAFORSEO_PASSWORD. The credentials are never logged. These are
estimates from DataforSEO's own SERP samples, not Google's data, and the alert says so.
"""
import datetime as dt
import os

import requests

from . import alerts, config, store
from .util import SECRETS, days_since, log, now_iso

API = "https://api.dataforseo.com/v3/dataforseo_labs/google/historical_rank_overview/live"
META = "__dataforseo__"
COLLAPSE_SHARE = 0.2
RECOVER_SHARE = 0.5
MIN_PEAK = 20


def credentials(path=None):
    login, pw = os.environ.get("DATAFORSEO_LOGIN"), os.environ.get("DATAFORSEO_PASSWORD")
    if login and pw:
        return login.strip(), pw.strip()
    path = path or config.DATAFORSEO_FILE
    try:
        lines = [ln.strip() for ln in path.read_text(encoding="utf-8-sig").splitlines() if ln.strip()]
    except OSError:
        return None
    return (lines[0], lines[1]) if len(lines) >= 2 else None


def _month():
    return dt.date.today().strftime("%Y-%m")


def spent(db):
    m = store.get_meta(db, META)
    return float(m.get("spent") or 0) if m.get("month") == _month() else 0.0


def _add_spend(db, cost):
    m = store.get_meta(db, META)
    total = (float(m.get("spent") or 0) if m.get("month") == _month() else 0.0) + float(cost or 0)
    store.set_meta(db, META, month=_month(), spent=round(total, 4), last_cost=float(cost or 0))
    return total


def parse(body):
    """[(month 'YYYY-MM', keywords, top3, top10, etv)] from one answer, and its cost."""
    rows = []
    for task in body.get("tasks") or []:
        if task.get("status_code") not in (20000, None):
            raise RuntimeError(f"DataforSEO task {task.get('status_code')}: {str(task.get('status_message'))[:120]}")
        for res in task.get("result") or []:
            for it in res.get("items") or []:
                org = ((it.get("metrics") or {}).get("organic") or {})
                y, mo = it.get("year"), it.get("month")
                if not y or not mo:
                    continue
                top3 = int(org.get("pos_1") or 0) + int(org.get("pos_2_3") or 0)
                rows.append((f"{int(y):04d}-{int(mo):02d}", int(org.get("count") or 0), top3,
                             top3 + int(org.get("pos_4_10") or 0), float(org.get("etv") or 0)))
    return rows, float(body.get("cost") or 0)


def pull(db, sites, session=None, force=False):
    creds = credentials()
    if not creds:
        return 0
    SECRETS.extend(c for c in creds if c not in SECRETS)
    s = session or requests
    n = 0
    for site in sites:
        meta = store.get_meta(db, site)
        age = days_since(meta.get("dataforseo_at"))
        if not force and age is not None and age < config.DATAFORSEO_REFRESH_DAYS:
            continue
        # The next call is assumed to cost what the last one did: the cap is never passed, not merely reached.
        if spent(db) + float(store.get_meta(db, META).get("last_cost") or 0) > config.DATAFORSEO_MONTHLY_USD:
            log(f"[dataforseo] this month's budget (${config.DATAFORSEO_MONTHLY_USD:.2f}) is used; "
                "ranking history waits for next month")
            break
        target = site[4:] if site.startswith("www.") else site
        try:
            r = s.post(API, auth=creds, timeout=(10, 120),
                       json=[{"target": target, "location_code": config.DATAFORSEO_LOCATION,
                              "language_code": config.DATAFORSEO_LANGUAGE}])
            if r.status_code != 200:
                raise RuntimeError(f"HTTP {r.status_code}")
            rows, cost = parse(r.json())
        except Exception as e:
            log(f"[dataforseo] {site}: ranking history could not be read: {str(e)[:160]}")
            continue
        total = _add_spend(db, cost)
        now = now_iso()
        db.executemany("INSERT OR REPLACE INTO rank_history(site, month, keywords, top3, top10, etv, at) "
                       "VALUES(?,?,?,?,?,?,?)", [(site, *row, now) for row in rows])
        store.set_meta(db, site, dataforseo_at=now)
        n += 1
        log(f"[dataforseo] {site}: {len(rows)} months of ranking history (cost ${cost:.4f}; ${total:.4f} this month)")
    db.commit()
    return n


def verdict(db, site):
    """{latest, month, peak, peak_month, share} or None when there is too little history."""
    # The current month can be partial in DataforSEO's history: only complete months are compared.
    rows = db.execute("SELECT month, keywords FROM rank_history WHERE site=? AND month<? ORDER BY month",
                      (site, _month())).fetchall()
    if len(rows) < 3:
        return None
    latest = rows[-1]
    prior = rows[-13:-1]
    peak = max(prior, key=lambda r: r["keywords"])
    if peak["keywords"] < MIN_PEAK:
        return None
    return {"latest": latest["keywords"], "month": latest["month"], "peak": peak["keywords"],
            "peak_month": peak["month"], "share": latest["keywords"] / peak["keywords"]}


def raise_alerts(db, sites):
    n = 0
    for site in sites:
        v = verdict(db, site)
        if v and v["share"] < COLLAPSE_SHARE:
            n += alerts.add(db, site, None, "rankings_collapsed", "warn",
                            f"DataforSEO's estimate: {site} ranked for {v['latest']:,} Google keywords in {v['month']}, "
                            f"against {v['peak']:,} in {v['peak_month']} ({v['share']:.0%}). This is a third-party "
                            "sample, not Search Console; the Recovery page has Google's own view. A collapse this size is "
                            "a site-level judgment: page fixes and resubmissions do not reverse it.")
    db.commit()
    return n


def cleared(db, site):
    v = verdict(db, site) if site else None
    return (f"Back to {v['latest']:,} keywords in {v['month']}." if v and v["share"] >= RECOVER_SHARE else None)
