# -*- coding: utf-8 -*-
"""What the work is worth (v3 package R): money only where real revenue data exists, clicks with intervals everywhere.

The hard rule: the engine never estimates money. A site has a value per search click only when the owner's imported
revenue files (engine/revenue.py) or Google Analytics (engine/ga4.py) report revenue for it, in that currency; amounts
are never converted between currencies. Every other item is ranked by clicks in a separate 'revenue unknown' list.

site_values(db, sites)      {site: V} over the 90 days ending two days ago:
                              C   search clicks, Google + Bing (traffic_daily)
                              R   GA4 organic revenue (total revenue of Organic Search sessions), plus imported revenue
                                  overlapping the window, prorated by overlap days (a monthly total is assumed to be
                                  spread evenly) and apportioned to search by GA4's organic share of sessions (equal
                                  revenue per visit across channels). Imported 'sale' rows are ignored when GA4 already
                                  records purchases, so a sale is never counted twice; and when 'ad' rows are imported,
                                  GA4 counts its purchase revenue only (its total includes AdSense when the two are
                                  linked), so ad money is never counted twice either.
                              state, first match wins: unknown (no source, more than one currency, imports without
                              GA4 visits to apportion them, an imported source covering fewer than 28 days of the
                              window, or GA4 records no revenue and nothing was imported); too_little_traffic (C < 100,
                              or fewer than 100 clicks on the days an imported source covers); zero (tracked, nothing
                              earned); ok.
                              per_click v = R_ga4 / C + the sum over imported sources of R_s / C_s, where C_s is the
                              search clicks of the days the source's files cover: a day no file covers is not a day
                              without revenue (coverage = {source: days}). revenue = R as reported, never extrapolated.
                              90% interval from Garwood bounds on the order count N (Wilson-Hilferty chi-square
                              quantiles), null when N is not known. rho = organic visits per search click; above 1.5
                              other search engines are in GA4's count and v reads high.
annotate(db, site, opp, V, buckets)
                            each opportunity item gains a 90% click interval (Wilson bounds on the site's own
                            click-through at each position, from the impressions behind it: opp['curve_n']), the
                            effort in minutes, a risk from the clicks the page already gets (what a botched change can
                            lose), owner-click-only for strict sites, and money only when V.state == 'ok':
                            page value v_p = (R_p + 50 v) / (C_p + 50), 'page' when the page has 50+ clicks of its own
                            (a page's imported revenue is put on the window's footing by C / C_s, as in v).
                            p_reach stays null and calibrated false: nothing has measured how often such work succeeds,
                            so every figure is 'if it reaches the top 3'.
rank(results, actions, values, skip_urls)
                            two lists that never mix: money per currency (by money lower bound per effort hour) and
                            clicks for everything else (by click lower bound per effort hour, then lower risk, then
                            clicks). Indexation actions (model.score) join the clicks list as index_request /
                            index_links: clicks = rise in odds x the site's mean Google clicks per indexed page over 28
                            days, shrunk toward the portfolio's with 30 pages' weight. Items without a click estimate
                            (split, engine_gap, ...) are counted in no_estimate; pages the prune queue wants gone are
                            dropped. 30 per list.
revenue_summary(db, values) summary.revenue: GA4 state per site, the last imports, the site values. No amount beyond a
                            site's window total.

Stdlib only.
"""
import datetime as dt
import hashlib
import math
import re
from collections import defaultdict

from . import opportunities, store
from .util import log, parse_ts

WINDOW_DAYS = 90
END_LAG_DAYS = 2
Z = 1.645                       # 90% two-sided
K_PAGE = 50                     # clicks' worth of the site value a page's own value starts from
K_INDEX_PAGES = 30              # indexed pages' worth of the portfolio mean a site's mean starts from
MIN_CLICKS = 100                # search clicks in the window before a value per click is judged
MIN_COVER_DAYS = 28             # days of the window an imported source must cover before it backs a value per click
RHO_FLAG = 1.5
GA4_STALE_DAYS = 7              # GA4 rows whose window ends more than this before ours are not used
RISK_BANDS = (10, 30)           # page clicks in 28 days: medium from 10, high from 30
LIST_CAP = 30
EFFORT_MIN = {"low_ctr": 10, "close_to_top": 30, "long_tail": 30, "engine_gap": 15, "split": 30, "split_topic": 30,
              "fan_out": 30, "topic_gap": 45, "request": 1, "add_links": 3, "fix_trust": 10, "differentiate": 30,
              "expand": 45, "recover_equity": 30}
ALWAYS_HIGH = ("split", "split_topic")         # consolidating pages always puts their clicks at stake
INDEX_KIND = {"request": "index_request", "add_links": "index_links"}
RISK_ORDER = {"low": 0, "medium": 1, "high": 2}
# Diminishing returns across a ranked list (2026-12-13): the n-th item of the same site counts SITE_DECAY ** n of its
# own score while the list is built, so one site cannot fill the owner's list (the 30 places) with near-equal items
# while other sites wait. Only the order changes; every item keeps its own estimate. 1.0 turns it off.
SITE_DECAY = 0.85
MONEY = ("money", "money_lo", "money_hi")
ITEM_KEYS = ("kind", "src", "url", "title", "query", "pos")


# ---------------------------------------------------------------- statistics

def wilson(p, n, z=Z):
    """90% Wilson score interval for a rate p observed over n trials."""
    if not n or n <= 0:
        return 0.0, 1.0
    p = min(1.0, max(0.0, float(p)))
    d = 1 + z * z / n
    c = p + z * z / (2 * n)
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n))
    return max(0.0, (c - h) / d), min(1.0, (c + h) / d)


def chi2_quantile(k, z):
    """Wilson-Hilferty approximation of the chi-square quantile with k degrees of freedom at normal quantile z."""
    if k <= 0:
        return 0.0
    a = 2.0 / (9.0 * k)
    return k * max(0.0, 1 - a + z * math.sqrt(a)) ** 3


def garwood(n, z=Z):
    """90% Garwood bounds on the mean of a Poisson count n (n may be prorated, so not whole)."""
    n = max(0.0, float(n))
    lo = 0.0 if n <= 0 else chi2_quantile(2 * n, -z) / 2
    return lo, chi2_quantile(2 * n + 2, z) / 2


def risk_of(clicks28):
    c = clicks28 or 0
    return "high" if c >= RISK_BANDS[1] else "medium" if c >= RISK_BANDS[0] else "low"


# ---------------------------------------------------------------- site values

def _day(end):
    if end is None:
        return dt.date.today() - dt.timedelta(days=END_LAG_DAYS)
    return end if isinstance(end, dt.date) else dt.date.fromisoformat(str(end)[:10])


def _overlap(a, b, start, end):
    a, b = dt.date.fromisoformat(a), dt.date.fromisoformat(b)
    days = (min(b, end) - max(a, start)).days + 1
    return max(0, days) / ((b - a).days + 1)


def _unknown_why(ga4):
    state = (ga4 or {}).get("state")
    if not ga4:
        return "No revenue data: the engine has not found Google Analytics for this site, and no revenue file was imported"
    if state == "ok":
        if ga4.get("revenue_tracked") is False:
            return "Google Analytics records no revenue for this site, and no revenue file was imported"
        return "Google Analytics data for this site has not been read yet, and no revenue file was imported"
    why = {"no_property": "no Google Analytics property the engine can see collects this site's visits",
           "ambiguous": "more than one Google Analytics property collects this site's visits",
           "no_access": "Google Analytics refused the engine for this site",
           "api_disabled": "Google Analytics cannot be read: its API is switched off"}.get(
        state, "Google Analytics could not be read")
    return f"No revenue data: {why}, and no revenue file was imported"


def site_values(db, sites, end=None):
    """{site: V} for every site asked for (see the module text). Keys starting with '_' are the engine's own working
    data for annotate() and rank() and are never published."""
    end = _day(end)
    start = end - dt.timedelta(days=WINDOW_DAYS - 1)
    window = {"start": start.isoformat(), "end": end.isoformat(), "days": WINDOW_DAYS}
    sites = list(sites)
    want = set(sites)
    daily = defaultdict(dict)                   # {site: {day: search clicks}}: imports count over the days they cover
    for site, day, c in db.execute("SELECT site, day, SUM(clicks) FROM traffic_daily WHERE day BETWEEN ? AND ? "
                                   "GROUP BY site, day", (start.isoformat(), end.isoformat())):
        daily[site][day] = c or 0
    clicks = {site: sum(d.values()) for site, d in daily.items()}
    ga = {(r[0], r[1]): r for r in db.execute(
        'SELECT site, channel, SUM(sessions), SUM(transactions), SUM(purchase_revenue), SUM(total_revenue), MAX("end") '
        "FROM ga4_pages GROUP BY site, channel")}
    imports = defaultdict(list)
    for r in db.execute("SELECT import_id, source, kind, site, url, day_start, day_end, amount, orders, currency "
                        "FROM revenue WHERE day_end >= ? AND day_start <= ?", (start.isoformat(), end.isoformat())):
        if r[3] in want:
            imports[r[3]].append(r)
    p28, b90 = defaultdict(dict), defaultdict(dict)
    for url, site, now, b_90 in db.execute("SELECT url, site, COALESCE(b_now,0)+COALESCE(g_now,0), COALESCE(b_90,0) "
                                           "FROM page_trend"):
        if site in want:
            p28[site][url] = now
            b90[site][url] = b_90
    # Mean Google clicks per indexed page over 28 days, per site and for the portfolio (indexation actions).
    means = {r[0]: (r[1], r[2] or 0, r[3] or 0) for r in db.execute(
        "SELECT t.site, COUNT(*), SUM(COALESCE(p.g_now,0)), SUM(COALESCE(p.g_now,0)*COALESCE(p.g_now,0)) "
        "FROM triage t LEFT JOIN page_trend p ON p.url=t.url WHERE t.bucket='INDEXED' GROUP BY t.site")}
    n_all = sum(v[0] for v in means.values())
    m_port = sum(v[1] for v in means.values()) / n_all if n_all else 0.0
    e2_port = sum(v[2] for v in means.values()) / n_all if n_all else 0.0

    out = {}
    for site in sites:
        meta = store.get_meta(db, site).get("ga4")
        meta = meta if isinstance(meta, dict) else None
        out[site] = V = _site_value(site, meta, clicks.get(site, 0), ga.get((site, "organic")), ga.get((site, "all")),
                                    imports.get(site, []), start, end, window, daily.get(site, {}))
        n, c, c2 = means.get(site, (0, 0, 0))
        m = (c + K_INDEX_PAGES * m_port) / (n + K_INDEX_PAGES)
        e2 = (c2 + K_INDEX_PAGES * e2_port) / (n + K_INDEX_PAGES)
        V["_index"] = (m, math.sqrt(max(0.0, e2 - m * m) / (n + K_INDEX_PAGES)), n)
        V["_p28"] = p28.get(site, {})
        V["_ga4"] = meta
    ok = [s for s in sites if out[s]["state"] == "ok"]
    if ok:
        _page_data(db, ok, out, ga, imports, b90, start, end)
    return out


def _covered(rows, start, end, daily):
    """{source: (days, clicks)}: the days of the window an imported source's rows cover, and the search clicks of those
    days."""
    spans = defaultdict(list)
    for r in rows:
        a, b = max(dt.date.fromisoformat(r[5]), start), min(dt.date.fromisoformat(r[6]), end)
        if a <= b:
            spans[r[1]].append((a, b))
    out = {}
    for src, periods in spans.items():
        merged = []
        for a, b in sorted(periods):
            if merged and a <= merged[-1][1] + dt.timedelta(days=1):
                merged[-1][1] = max(merged[-1][1], b)
            else:
                merged.append([a, b])
        days = clicks = 0
        for a, b in merged:
            n = (b - a).days + 1
            days += n
            clicks += sum(daily.get((a + dt.timedelta(days=i)).isoformat(), 0) or 0 for i in range(n))
        out[src] = (days, clicks)
    return out


def _site_value(site, ga4, C, org, alls, rows, start, end, window, daily=None):
    V = {"state": "unknown", "currency": None, "per_click": None, "lo": None, "hi": None, "revenue": None,
         "orders": None, "clicks": int(C or 0), "window": window, "sources": [], "rho": None, "why": None}
    ga_ok = bool(ga4) and ga4.get("state") == "ok" and org is not None and alls is not None \
        and (org[6] or "") >= (end - dt.timedelta(days=GA4_STALE_DAYS)).isoformat()
    s_org = (org[2] or 0) if ga_ok else 0
    s_all = (alls[2] or 0) if ga_ok else 0
    r_g, n_g = ((org[5] or 0.0), (org[3] or 0)) if ga_ok else (0.0, 0)
    purchases = (alls[4] or 0.0) if ga_ok else 0.0
    tracked = ga_ok and (ga4.get("revenue_tracked") is True or r_g > 0 or (alls[5] or 0) > 0)
    if ga_ok and s_org and C:
        V["rho"] = round(s_org / C, 3)
    used, ignored_sales, n_known = [], 0, True
    r_i = n_i = 0.0
    r_src = defaultdict(float)
    for r in rows:
        _id, source, kind, _s, _url, a, b, amount, orders, _cur = r
        if kind == "sale" and purchases > 0:
            ignored_sales += 1
            continue
        frac = _overlap(a, b, start, end)
        if frac <= 0:
            continue
        used.append(r)
        r_i += amount * frac
        r_src[source] += amount * frac
        if orders is None:
            n_known = False
        else:
            n_i += orders * frac
    ga4_purchases_only = tracked and any(r[2] == "ad" for r in used)
    if ga4_purchases_only:
        # GA4's total revenue includes AdSense when the two are linked: with ad revenue imported, GA4 counts its
        # purchase revenue only, so ad money comes from the import and is never counted twice.
        r_g = org[4] or 0.0
        V["_ga4_col"] = "purchase_revenue"
    V["_used"] = used
    currencies =sorted({r[9] for r in used} | ({ga4.get("currency")} if tracked and ga4.get("currency") else set()))
    sources = ([{"source": "ga4", "property": ga4.get("property")}] if tracked else []) + \
        [{"source": src, "import_id": iid} for src, iid in sorted({(r[1], r[0]) for r in used})]
    if ignored_sales:
        V["ignored_sales"] = ignored_sales
    if not tracked and not used:
        V["why"] = _unknown_why(ga4)
        return V
    if tracked and not ga4.get("currency"):
        V["why"] = "Google Analytics did not say which currency this site's revenue is in"
        return V
    if len(currencies) > 1:
        V["why"] = (f"This site's revenue data is in more than one currency ({', '.join(currencies)}); amounts are never "
                    "converted")
        return V
    if used and not s_all:
        V["why"] = ("Imported revenue cannot be split between search visitors and other visitors without Google "
                    "Analytics visit counts for this site")
        return V
    # Imported revenue counts over the days its files cover: a day no file covers is not a day without revenue.
    cover = _covered(used, start, end, daily or {})
    thin = sorted((d, s) for s, (d, _c) in cover.items() if d < MIN_COVER_DAYS)
    if thin:
        d, s = thin[0]
        V["why"] = (f"The revenue imported from {s} covers only {d} of the last {WINDOW_DAYS} days: at least "
                    f"{MIN_COVER_DAYS} are needed to judge a value per click (a monthly total needs its start and end "
                    "dates)")
        return V
    V["currency"], V["sources"] = currencies[0], sources
    if cover:
        V["coverage"] = {s: d for s, (d, _c) in sorted(cover.items())}
    if C < MIN_CLICKS:
        V["state"] = "too_little_traffic"
        V["why"] = f"{C} search clicks in {WINDOW_DAYS} days: fewer than {MIN_CLICKS}, too few to judge a value per click"
        return V
    few = sorted((c, s, d) for s, (d, c) in cover.items() if c < MIN_CLICKS)
    if few:
        c, s, d = few[0]
        V["state"] = "too_little_traffic"
        V["why"] = (f"{c} search clicks on the {d} days the revenue imported from {s} covers: fewer than {MIN_CLICKS}, "
                    "too few to judge a value per click")
        return V
    share = (s_org / s_all) if used else 0.0
    R = (r_g if tracked else 0.0) + r_i * share
    N = (n_g if tracked else 0) + n_i * share
    if tracked and r_g > 0 and n_g <= 0:
        n_known = False                    # GA4 revenue without transactions (ads, subscriptions): no order count
    V["revenue"], V["orders"] = round(R, 2), (round(N, 1) if n_known else None)
    # GA4 covers the whole window; each imported source counts over the clicks of the days it covers.
    v = (r_g / C if tracked else 0.0) + sum(r_src[s] * share / c for s, (_d, c) in cover.items())
    if R <= 0 or v <= 0:
        V.update(state="zero", per_click=0.0,
                 why=f"Revenue is tracked, and none came from search visitors in {WINDOW_DAYS} days")
        return V
    V.update(state="ok", per_click=round(v, 4))
    V["_scale"] = {s: C / c for s, (_d, c) in cover.items()}       # a page's imported revenue on the same footing
    if n_known and N > 0:
        lo, hi = garwood(N)
        V["lo"], V["hi"] = round(v * lo / N, 4), round(v * hi / N, 4)
    parts = ["Google Analytics" if tracked else None, "imported revenue" if used else None]
    partial = {s: d for s, (d, _c) in sorted(cover.items()) if d < WINDOW_DAYS}
    if partial:
        days = ", ".join(f"{s}: {d} of the {WINDOW_DAYS} days" for s, d in partial.items())
        head = (f"From Google Analytics over {WINDOW_DAYS} days and " if tracked else "From ") + \
            f"imported revenue over the days its files cover ({days})"
    else:
        head = f"From {' and '.join(p for p in parts if p)} over {WINDOW_DAYS} days"
    if ga4_purchases_only:
        head += ("; Google Analytics purchase revenue only, since its total can include the ad revenue imported from "
                 "your files")
    V["why"] = (head
                + ("" if V["lo"] is not None else "; no order count, so no range")
                + (f"; organic visits are {V['rho']}x search clicks, so other search engines are in the count and "
                   "the value per click reads high" if (V["rho"] or 0) > RHO_FLAG else ""))
    if used and share < 1:
        V["search_share"] = round(share, 3)
    return V


def _page_data(db, sites, out, ga, imports, b90, start, end):
    """Page revenue and 90-day page clicks for the sites with a value (one query each, not one per site)."""
    marks = ",".join("?" * len(sites))
    gsc = defaultdict(dict)
    for url, site, c in db.execute(f"SELECT url, site, COALESCE(gsc_clicks,0) FROM perf WHERE site IN ({marks})", sites):
        gsc[site][url] = c
    rev = defaultdict(lambda: defaultdict(float))
    for site, url, total, purchase in db.execute(
            f"SELECT site, url, total_revenue, purchase_revenue FROM ga4_pages WHERE channel='organic' AND url != '' "
            f"AND site IN ({marks})", sites):
        if out[site]["sources"] and out[site]["sources"][0]["source"] == "ga4":
            rev[site][url] += (purchase if out[site].get("_ga4_col") == "purchase_revenue" else total) or 0.0
    for site in sites:
        used = out[site].get("_used") or []            # the rows the site's value counts (an ignored sale is not one)
        share = out[site].get("search_share", 1.0 if used else 0.0)
        scale = out[site].get("_scale") or {}
        for r in used:
            if r[4]:
                # Over the clicks of the days the source covers, like the site's value: scaled to the window's clicks.
                rev[site][r[4]] += r[7] * _overlap(r[5], r[6], start, end) * share * scale.get(r[1], 1.0)
        urls = set(gsc[site]) | set(b90.get(site, {})) | set(rev[site])
        out[site]["_pages"] = {u: (rev[site].get(u, 0.0), gsc[site].get(u, 0) + b90.get(site, {}).get(u, 0)) for u in urls}


def page_value(V, url):
    """{basis, per_click, lo, hi, currency, sources} for one page of a site whose value is known, else None."""
    if not V or V.get("state") != "ok" or V.get("per_click") is None:
        return None
    v = V["per_click"]
    r_p, c_p = (V.get("_pages") or {}).get(url, (0.0, 0)) if url else (0.0, 0)
    vp = (r_p + K_PAGE * v) / (c_p + K_PAGE)
    scale = (lambda b: round(vp * b / v, 4) if b is not None and v else None)
    return {"basis": "page" if c_p >= K_PAGE else "site_avg", "per_click": round(vp, 4), "lo": scale(V.get("lo")),
            "hi": scale(V.get("hi")), "currency": V["currency"], "sources": list(V.get("sources") or [])}


# ---------------------------------------------------------------- opportunity items

def _wilson_curves(opp):
    out = {}
    for src, curve in (opp.get("curves") or {}).items():
        n = (opp.get("curve_n") or {}).get(src) or [opportunities.PRIOR_IMPR] * len(curve)
        out[src] = [wilson(p, n[b] if b < len(n) else opportunities.PRIOR_IMPR) for b, p in enumerate(curve)]
    return out


def _queries(x):
    qs = [q for q in x.get("queries") or [] if (q.get("impr") or 0) > 0]
    if qs:
        return qs
    if (x.get("impr") or 0) > 0 and x.get("pos") is not None:
        return [{"impr": x["impr"], "clicks": x.get("clicks") or 0, "pos": x["pos"], "gain": x.get("gain") or 0}]
    return []


def interval(x, curves, wil):
    """(clicks_lo, clicks_hi) of an estimated item, or (None, None) when its kind has no click model here."""
    src, kind, gain = x.get("src"), x.get("kind"), x.get("gain")
    curve, w = curves.get(src), wil.get(src)
    if gain is None or not curve or not w or kind not in ("close_to_top", "long_tail", "low_ctr"):
        return None, None
    qs = _queries(x)
    lo = hi = impr = got = 0.0
    if kind == "low_ctr":
        for q in qs:
            b = opportunities._bucket(q["pos"]) - 1
            ctr = (q.get("clicks") or 0) / q["impr"]
            lo += q["impr"] * max(0.0, w[b][0] - ctr)
            hi += q["impr"] * max(0.0, w[b][1] - ctr)
            impr, got = impr + q["impr"], got + (q.get("gain") or 0)
        top = range(0, min(6, len(curve)))           # low_ctr is listed at positions up to about 5
        down, up = max(curve[b] - w[b][0] for b in top), max(w[b][1] - curve[b] for b in top)
    else:
        t, (t_lo, t_hi) = curve[2], w[2]
        for q in qs:
            m = max((q.get("clicks") or 0) / q["impr"], opportunities.at(curve, q["pos"]))
            lo += q["impr"] * max(0.0, t_lo - m)
            hi += q["impr"] * max(0.0, t_hi - m)
            impr, got = impr + q["impr"], got + (q.get("gain") or 0)
        down, up = t - t_lo, t_hi - t
    # Searches beyond the ones the item lists (it keeps 8): their total is known, their positions are not. Their upper
    # bound is exact for close_to_top and long_tail; the lower bound errs low.
    rest_impr = (x.get("impr_total") or x.get("impr") or 0) - impr
    rest_gain = gain - got
    if rest_impr > 0.5 and rest_gain > 0.05:
        lo += max(0.0, rest_gain - rest_impr * down)
        hi += rest_gain + rest_impr * up
    return round(min(lo, gain), 1), round(max(hi, gain), 1)


def _reword(x, lo, hi):
    """'if it reaches the top 3': the estimate is conditional, and now has a range."""
    a = x.get("advice")
    if not isinstance(a, str) or lo is None or "Likely range" in a:
        return
    a = a.replace("In the top 3 it would get an estimated", "If it reaches the top 3, it would get an estimated")
    a = a.replace("in the top 3 they would bring an estimated", "if the page reaches the top 3, they would bring an estimated")
    a = re.sub(r"Estimated (\+\d+ clicks(?: \(all its searches together\))?) per 4 weeks\.",
               r"Estimated \1 per 4 weeks if it gets clicked at the usual rate.", a)
    x["advice"] = a + f" Likely range: {lo:.0f} to {hi:.0f} more clicks per 4 weeks (90%), if it works."


def _money(V, vp, x, lo, hi):
    if not vp:
        return {"value": None, "money": None, "money_lo": None, "money_hi": None}
    if x.get("gain") is None or lo is None:
        return {"value": vp, "money": None, "money_lo": None, "money_hi": None}
    v = vp["per_click"]
    return {"value": vp, "money": round(x["gain"] * v, 2), "money_lo": round(lo * (vp["lo"] if vp["lo"] is not None else v), 2),
            "money_hi": round(hi * (vp["hi"] if vp["hi"] is not None else v), 2), "currency": V["currency"]}


def _strict():
    from .links import STRICT_SITES
    return STRICT_SITES


def annotate(db, site, opp, V, buckets=None):
    """Add the interval, effort, risk and (only for a site whose value is known) money fields to every opportunity
    item of one site, in place. 'gain' stays as it was."""
    if not opp or not opp.get("items"):
        return opp
    p28 = (V or {}).get("_p28")
    if p28 is None:
        p28 = {r[0]: r[1] for r in db.execute("SELECT url, COALESCE(b_now,0)+COALESCE(g_now,0) FROM page_trend WHERE site=?",
                                              (site,))}
    curves, wil = opp.get("curves") or {}, _wilson_curves(opp)
    ok = bool(V) and V.get("state") == "ok"
    strict = site in _strict()
    for x in opp["items"]:
        kind = x.get("kind")
        lo, hi = interval(x, curves, wil)
        if kind in ("split", "split_topic") and x.get("pages"):
            at_stake = sum(p28.get(p.get("url"), 0) for p in x["pages"] if isinstance(p, dict))
        else:
            at_stake = p28.get(x.get("url") or x.get("lead") or "", 0)
        vp = page_value(V, x.get("url")) if ok else None
        money = _money(V, vp, x, lo, hi)
        x.update({"clicks_lo": lo, "clicks_hi": hi, "p_reach": None, "calibrated": False,
                  "effort_min": EFFORT_MIN.get(kind, 30), "risk": "high" if kind in ALWAYS_HIGH else risk_of(at_stake),
                  "at_stake": {"clicks": at_stake, "money": round(at_stake * vp["per_click"], 2) if vp else None},
                  "strict": strict, **money, "list": "none" if lo is None else "clicks", "rank": None})
        if not vp:
            x.pop("currency", None)
        _reword(x, lo, hi)
    return opp


# ---------------------------------------------------------------- ranking

def _id(site, *parts):
    return "v" + hashlib.sha1("|".join([site, *map(str, parts)]).encode("utf-8")).hexdigest()[:12]


def _compact(site, x):
    out = {"id": _id(site, x.get("kind"), x.get("src"), x.get("url"), x.get("query")), "site": site,
           **{k: x.get(k) for k in ITEM_KEYS}, "impr": x.get("impr_total") or x.get("impr"), "gain": x.get("gain")}
    for k in ("clicks_lo", "clicks_hi", "p_reach", "calibrated", "effort_min", "risk", "at_stake", "strict", "value",
              "money", "money_lo", "money_hi"):
        out[k] = x.get(k)
    if x.get("currency"):
        out["currency"] = x["currency"]
    return out


def index_item(a, V, strict=False):
    """A model.score action in clicks: (p_after - p_now) x the site's shrunk mean Google clicks per indexed page."""
    idx = (V or {}).get("_index")
    if not idx or a.get("p_now") is None or a.get("p_after") is None:
        return None
    m, se, _n = idx
    dp = max(0.0, float(a["p_after"]) - float(a["p_now"]))
    lo, hi = dp * max(0.0, m - Z * se), dp * (m + Z * se)
    url = a.get("url")
    stake = ((V or {}).get("_p28") or {}).get(url, 0)
    item = {"id": _id(a.get("site"), "index", a.get("action"), url), "site": a.get("site"),
            "kind": INDEX_KIND.get(a.get("action"), f"index_{a.get('action')}"), "src": "google", "url": url,
            "title": a.get("title"), "query": None, "pos": None, "impr": None, "p_now": a["p_now"], "p_after": a["p_after"],
            "gain": round(dp * m, 2), "clicks_lo": round(lo, 2), "clicks_hi": round(max(hi, dp * m), 2),
            "p_reach": None, "calibrated": False, "effort_min": EFFORT_MIN.get(a.get("action"), 30), "risk": risk_of(stake),
            "strict": strict}
    vp = page_value(V, url) if V and V.get("state") == "ok" else None
    item["at_stake"] = {"clicks": stake, "money": round(stake * vp["per_click"], 2) if vp else None}
    item.update(_money(V, vp, item, item["clicks_lo"], item["clicks_hi"]))
    return item


EQUITY_STATES = ("gone", "redirect_offsite", "redirect_home", "redirect_broken", "noindex", "canonical_other")


def equity_items(db, sites, values=None, strict=None):
    """Ranked-work items for pages that earned Google clicks over the last ~16 months and are out of search now on
    definitive evidence (engine/equity.py check()): kind 'recover_equity'. The clicks are the page's own past rate per
    28 days with 90% Garwood bounds on its click count: what it earned before, 'if it earns that again' (p_reach stays
    null, as for every item). Never money unless the site's value is known, as for every item."""
    from . import equity
    from .triage import EQUITY_DEFAULT_DAYS
    strict = _strict() if strict is None else strict
    out = []
    for site in sites:
        try:
            found = equity.check(db, site)
        except Exception as e:                   # an older database, or a failed read: never at the cost of the ranking
            log(f"[value] {site}: lost-equity pages could not be read ({type(e).__name__}: {str(e)[:120]})")
            continue
        for f in found:
            if f["state"] not in EQUITY_STATES or not f.get("clicks"):
                continue
            row = db.execute("SELECT start, end FROM page_equity WHERE url=?", (f["url"],)).fetchone()
            a, b = (parse_ts(row["start"]), parse_ts(row["end"])) if row else (None, None)
            days = (b - a).days + 1 if a and b and b > a else EQUITY_DEFAULT_DAYS
            lo, hi = garwood(f["clicks"])
            k = 28 / days
            item = {"id": _id(site, "recover_equity", f["state"], f["url"]), "site": site, "kind": "recover_equity",
                    "src": "google", "url": f["url"], "title": None, "query": None, "pos": f.get("pos"),
                    "impr": f.get("impr"), "state": f["state"], "detail": f.get("detail"),
                    "gain": round(f["clicks"] * k, 2), "clicks_lo": round(lo * k, 2), "clicks_hi": round(hi * k, 2),
                    "p_reach": None, "calibrated": False, "effort_min": EFFORT_MIN["recover_equity"], "risk": "low",
                    "strict": site in strict, "at_stake": {"clicks": 0, "money": None}}
            V = (values or {}).get(site)
            vp = page_value(V, f["url"]) if V and V.get("state") == "ok" else None
            item.update(_money(V, vp, item, item["clicks_lo"], item["clicks_hi"]))
            out.append(item)
    return out


def _hours(x):
    return max(1, x.get("effort_min") or 30) / 60


def diversify(entries, score, decay=None, cap=LIST_CAP):
    """entries already sorted best first; -> the same entries with the first `cap` places picked greedily by
    score(e) * decay ** (items of that site already placed), ties keeping the sorted order. Deterministic."""
    decay = SITE_DECAY if decay is None else decay
    if decay >= 1.0 or len(entries) <= 1:
        return entries
    left = list(enumerate(entries))
    placed, per_site = [], defaultdict(int)
    site_of = lambda e: (e[1].get("site") or (e[0] or {}).get("site") or "")
    while left and len(placed) < cap:
        def eff(ie):
            v = score(ie[1]) or 0.0
            return (v * decay ** per_site[site_of(ie[1])] if v > 0 else v, -ie[0])
        best = max(left, key=eff)
        left.remove(best)
        placed.append(best[1])
        per_site[site_of(best[1])] += 1
    return placed + [e for _, e in left]


def rank(results, actions, values, skip_urls=(), equity=()):
    """summary.ranked = {money: {CUR: [<=30]}, clicks: [<=30], no_estimate, listed, method}. The money lists hold only
    items of sites whose value is known, each in its site's currency; everything else is in clicks without money."""
    skip, strict = set(skip_urls or ()), _strict()
    entries, no_estimate = [], 0
    for site in sorted(results):
        for x in ((results[site] or {}).get("opportunities") or {}).get("items") or []:
            if x.get("url") and x["url"] in skip:
                x.update(list="none", rank=None)
                continue
            if x.get("gain") is None or x.get("clicks_lo") is None:
                no_estimate += 1
                x.update(list="none", rank=None)
                continue
            entries.append((site, x, _compact(site, x)))
    for a in actions or []:
        if a.get("url") in skip:
            continue
        item = index_item(a, values.get(a.get("site")), a.get("site") in strict)
        if item is None:
            no_estimate += 1
            continue
        entries.append((a.get("site"), None, item))
    for item in equity or ():                       # pages that earned clicks before and are out of search now
        if item.get("url") not in skip:
            entries.append((item.get("site"), None, item))
    money, clicks = defaultdict(list), []
    for site, src, item in entries:
        V = values.get(site) or {}
        if V.get("state") == "ok" and item.get("money_lo") is not None and item.get("currency") == V.get("currency"):
            money[item["currency"]].append((src, item))
        else:
            # The hard rule: no known site value, no money, whatever an item carried in.
            for target in (item, src) if src is not None else (item,):
                target.update({k: None for k in MONEY + ("value",)})
                target.pop("currency", None)
                if isinstance(target.get("at_stake"), dict):
                    target["at_stake"]["money"] = None
            clicks.append((src, item))
    for cur in money:
        money[cur].sort(key=lambda e: (-e[1]["money_lo"] / _hours(e[1]), RISK_ORDER.get(e[1]["risk"], 1),
                                       -(e[1]["money"] or 0), e[1]["id"]))
        money[cur] = diversify(money[cur], lambda e: e[1]["money_lo"] / _hours(e[1]))
    clicks.sort(key=lambda e: (-e[1]["clicks_lo"] / _hours(e[1]), RISK_ORDER.get(e[1]["risk"], 1), -(e[1]["gain"] or 0),
                               e[1]["id"]))
    clicks = diversify(clicks, lambda e: e[1]["clicks_lo"] / _hours(e[1]))
    for name, lst in [("clicks", clicks)] + [("money", lst) for lst in money.values()]:
        for i, (src, item) in enumerate(lst, start=1):
            item.update(list=name, rank=i)
            if src is not None:
                src.update(list=name, rank=i)
    return {"money": {cur: [e[1] for e in lst[:LIST_CAP]] for cur, lst in sorted(money.items())},
            "clicks": [e[1] for e in clicks[:LIST_CAP]], "no_estimate": no_estimate,
            "listed": {"clicks": len(clicks), "money": {cur: len(lst) for cur, lst in sorted(money.items())}},
            "method": {"value_days": WINDOW_DAYS, "k_page": K_PAGE, "k_index_pages": K_INDEX_PAGES, "z": Z,
                       "risk_bands": list(RISK_BANDS), "effort_min": dict(EFFORT_MIN)}}


def revenue_summary(db, values):
    """summary.revenue (shared contract 3j): the revenue folder's name, the last imports, GA4 per site, site values."""
    from . import revenue
    ga4 = {}
    for site, V in values.items():
        meta = V.get("_ga4") if "_ga4" in V else store.get_meta(db, site).get("ga4")
        if isinstance(meta, dict):
            ga4[site] = {k: meta.get(k) for k in ("state", "name", "currency", "revenue_tracked", "why", "at")}
    return {"folder": revenue.REVENUE_DIR.name, "imports": revenue.summary(db), "ga4": ga4,
            "sites": {site: {k: v for k, v in V.items() if not k.startswith("_")} for site, V in values.items()}}
