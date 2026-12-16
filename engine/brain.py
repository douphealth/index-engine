# -*- coding: utf-8 -*-
"""Analysis, offline (local data only): triage -> prune plan -> odds model -> request list ranked by expected gain ->
best next actions -> measured impact of past actions -> alerts that have cleared.

The prune plan comes before the actions: a page the prune queue wants noindexed or redirected gets no other work (no
links, no request to index it), and a site Google has demoted as a whole gets no requests. On 30 Nov 2026 the Plan and
the request list pushed 8 pages that the prune queue proposed to noindex, and 11 requests on two collapsed sites."""
from . import aiaccess, alerts, impact, linkgaps, model, opportunities, recovery, results as measured, revival, traffic, triage
from .util import log

DEMOTED = ("collapsed", "severe_drop")


def _wp_sites(sites):
    from . import wp
    pick = getattr(wp, "wp_sites", None)
    return set(pick(sites)) if pick else {s for s in sites if s in wp.SITE_DIRS}


def prune_targets(db, results):
    """Pages this run's prune queue proposes to noindex or redirect (the same rule as prune.propose), plus pages a
    prune is applied to."""
    from . import prune
    applied = triage.pruned_urls(db)
    left_out = applied | {r[0] for r in db.execute("SELECT DISTINCT target FROM link_ops WHERE status='applied'")}
    out = set(applied)
    for site in _wp_sites(list(results)):
        if site in prune.EXCLUDED:
            continue
        for row in ((results.get(site) or {}).get("recovery") or {}).get("plan") or []:
            if prune.eligible(row, left_out):
                out.add(row["url"])
    return out


def demoted_sites(results):
    """Sites Google appears to judge as a whole: requesting indexing there cannot help (the Recovery page says so).
    A traffic collapse alone is never taken for such a judgment (a lost ranking, a seasonal drop or a tracking break
    look the same in impressions); it takes the collapse AND triage's whole-site indexation judgment."""
    from .recovery import needs_recovery
    out = set()
    for site, res in results.items():
        vis = (res.get("recovery") or {}).get("visibility") or {}
        if (vis.get("google") or {}).get("state") in DEMOTED and needs_recovery({}, res.get("diagnosis")):
            out.add(site)
    return out


def link_sources(actions, results, k=3):
    """Give each add_links action up to k pages that could link to it: link_gaps first (indexed or Bing-earning pages on
    the same subject that do not link to it yet), then the triage link plan."""
    for a in actions:
        if a["action"] != "add_links":
            continue
        res = results.get(a["site"]) or {}
        gap = next((x for x in (res.get("link_gaps") or {}).get("items") or [] if x["url"] == a["url"]), None)
        got = [{"url": s["url"], "title": s.get("title") or ""} for s in (gap or {}).get("sources") or []]
        for p in res.get("plan") or []:
            if p["target"] == a["url"] and p["source"] not in {s["url"] for s in got}:
                got.append({"url": p["source"], "title": p.get("source_title") or ""})
        a["sources"] = got[:k]


def analyze(db, sites):
    extra = {}                                     # intel keys the v3 hooks add (ranked, revenue)
    results = triage.run(db, sites, with_manual=False)
    for site, res in results.items():
        res["recovery"] = recovery.analyze(db, site, res)
        flagged = [x["url"] for x in res["recovery"]["plan"] if x["artifacts"]]
        for url in flagged:                        # visible on the Site page filter like every other flag
            bucket, flags = res["buckets"][url]
            if "TEMPLATE_ARTIFACT" not in flags:
                res["buckets"][url] = (bucket, list(flags) + ["TEMPLATE_ARTIFACT"])
                db.execute("UPDATE triage SET flags = CASE WHEN flags = '' THEN 'TEMPLATE_ARTIFACT' ELSE flags || ',TEMPLATE_ARTIFACT' END "
                           "WHERE url=?", (url,))
    try:
        from . import diagnose
        diag = diagnose.run(db, results)
        for _s, _msgs in diagnose.site_rollup(db, results, diag).items():
            results[_s]['diagnosis'].extend(_msgs)
            results[_s].setdefault('decisions', []).extend(diagnose.decisions(_s, diag.get(_s)))
    except Exception as e:
        log(f'[diagnose] failed: {str(e)[:160]}')
    try:                                           # noindex incidents: urgent alert, tier-1 decision, freeze (P0)
        from . import incident
        incident.run(db, list(results))
        for _s in results:
            results[_s].setdefault('decisions', []).extend(incident.decisions(db, _s))
    except Exception as e:
        log(f'[incident] failed: {type(e).__name__}: {str(e)[:160]}')
    pruned, demoted = prune_targets(db, results), demoted_sites(results)
    try:
        from . import interventions, ledger
        interventions.load(db)                     # changes made outside the engine, measured as kind 'external'
        ledger.sync(db)
        _led = ledger.summary(db)
        learned = measured.summary(db)
        learned["ledger"] = _led
        _cal = learned["calibration"] = measured.calibration(db, learned, led=_led)
    except Exception as e:                         # never at the cost of the analysis
        log(f"[ledger] could not update the action ledger: {type(e).__name__}: {str(e)[:160]}")
        learned = measured.summary(db)
        learned["calibration"] = measured.calibration(db, learned)
        _cal = learned["calibration"]
    meta, actions, gains, potential = model.score(
        db, request_rate=min(0.9, max(0.01, impact.request_rate(db) * _cal.get("request", 1.0))), skip_urls=pruned,
        no_request_sites=demoted, calibration=_cal)
    prior = opportunities.portfolio_curves(db)
    for site, res in results.items():
        res["opportunities"] = opportunities.analyze(db, site, res["buckets"], prior=prior)
        try:                                       # keywords (K): the owner's decisions on the site's topics
            from . import keywords
            res.setdefault("decisions", []).extend(keywords.decisions(site, res["opportunities"]))
        except Exception as e:
            log(f"[keywords] {site}: decisions could not be built ({type(e).__name__}: {str(e)[:160]})")
        res["ai_access"] = aiaccess.summary(db, site)
        try:                                       # AI answer readiness: an estimate from page HTML (engine/aeo.py)
            from . import aeo
            res["aeo"] = aeo.analyze(db, site)
            res.setdefault("decisions", []).extend(aeo.decisions(site, res["aeo"]))
        except Exception as e:                     # never at the cost of the analysis
            log(f"[aeo] {site}: {type(e).__name__}: {str(e)[:160]}")
        res["link_gaps"] = linkgaps.analyze(db, site, res["buckets"])
        res["traffic"] = traffic.site_traffic(db, site)
        res["health"] = traffic.bing_health(db, site)
        res["data_health"] = traffic.data_health(db, site)
        res["revival"] = revival.analyze(db, site, res["traffic"])
        res["revival"]["headline"] = revival.headline(site, res["traffic"], res["revival"], res["health"])
    link_sources(actions, results)
    try:                                           # v3: clicks with intervals; money only where revenue is known
        from . import value
        vals = value.site_values(db, list(results))
        for _s, _r in results.items():
            value.annotate(db, _s, _r.get("opportunities"), vals.get(_s), _r["buckets"])
        lost = value.equity_items(db, list(results), vals)     # 16-month Google equity out of search now
        extra["ranked"] = value.rank(results, actions, vals, skip_urls=pruned, equity=lost)
        extra["revenue"] = value.revenue_summary(db, vals)
    except Exception as e:
        log(f"[value] the ranked work could not be built: {str(e)[:160]}")
    # Google has demoted these sites as a whole: a manual request cannot help there, and the dashboard hides them.
    for site, items in triage.manual_portfolio(db, results, gains["request"], skip=demoted, skip_urls=pruned).items():
        results[site]["manual"] = items
    db.commit()
    imp = impact.compute(db)
    listing = triage.listing_outcomes(db, days=imp.get("days", 30))
    imp["requests"].update(listed=listing["listed"], crawled_after_listing=listing["crawled_after_listing"])
    try:
        alerts.resolve_cleared(db)
    except Exception as e:                         # never at the cost of the analysis
        log(f"[alerts] could not check which alerts cleared: {str(e)[:160]}")
    # What the analysis producers want the owner to decide (results[site]['decisions']); publish validates them.
    decisions = [d for r in results.values() for d in r.get("decisions") or []]
    return results, {"results": learned, "model": meta, "actions": actions, "potential": potential, "link_gain": gains["add_links"],
                     "impact": imp, "decisions": decisions, **extra}
