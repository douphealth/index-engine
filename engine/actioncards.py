# -*- coding: utf-8 -*-
"""The decision and verification contracts of the dashboard payload (v3 shared contracts, sections 3 and 5).

clean()          validates the decisions the analysis producers (diagnose, aeo, keywords) put in
                 results[site]['decisions'] before they reach summary.decisions. A decision never executes anything: a
                 queue decision acts only through the existing link, cleanup and prune approvals.
clean_revenue()  checks summary.revenue: a site value the engine cannot back with owner revenue data is 'unknown' and
                 carries no money.
verification()   one row per change the engine made (links, cleanups, prunes) and per indexing request the owner made:
                 whether the change is live and what Google said after it.
site_freshness() how old each source of a site's evidence is.
evidence_at()    the observation times behind one page's row.

Stdlib only.
"""
import datetime as dt
import math
import re
from urllib.parse import urlsplit

SOURCES = ("gsc_inspection", "gsc_search", "bing", "audit", "crawl_logs", "ai_access", "model", "holdout", "sitemap",
           "owner_revenue", "serp_observed", "llms_txt")
UNITS = ("pages_indexed", "clicks_28d", "impressions_28d", "pages_deindexed", "ai_citations_28d")
KINDS = ("indexation", "links", "content", "technical", "aeo", "keyword", "revenue", "recovery", "setup")
RISK = ("none", "low", "medium", "high")
EXECUTION = ("manual", "queue:link", "queue:cleanup", "queue:prune", "request")
CONFIDENCE = ("high", "medium", "low")
TIERS = (1, 2, 3)               # tier 0 is reserved for the dashboard's own urgent items (guide.js)
DECISIONS_SCHEMA = 1
MAX_DECISIONS = 300
MAX_ID, MAX_TITLE, MAX_WHY, MAX_BASIS = 120, 120, 400, 160
MAX_LABEL, MAX_VALUE = 60, 120
MAX_EVIDENCE = 8
MAX_QUEUE_IDS = 50
MAX_EFFORT_MIN = 1440
PRODUCER = re.compile(r"^[a-z_]{2,20}$")
QUEUE_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
CURRENCY = re.compile(r"^[A-Z]{3}$")

VERIFICATION_COLS = ["kind", "id", "site", "url", "applied_at", "status", "live", "inspected_at", "google"]
# summary.verification is re-sent with every summary, so it is bounded: at most 400 rows, about 70 KB (120 days and
# 3,000 rows would have reached about 588 KB at the measured 24.7 changes a day, 3 Dec 2026). A change's card reads
# 'verified' (or 'not indexed in a later inspection') only from its row, so the rows Google judged after the change go
# in first and stay VERIFICATION_SEEN_DAYS (about 3 a day: ~100 on the audit DB). The rest, with no verdict yet, fill
# the cap from the newest within VERIFICATION_DAYS: without its row such a card reads the same (awaiting or overdue,
# from its own applied date) and loses only its live-on-the-page note. That covers the 14 days the dashboard waits for
# a later inspection (actions-model.js VERIFY_DAYS) at that pace.
VERIFICATION_DAYS = 30
VERIFICATION_SEEN_DAYS = 120
VERIFICATION_CAP = 400
REVENUE_FOLDER = "Index-Engine-Revenue"
REVENUE_STATES = ("unknown", "too_little_traffic", "zero", "ok")
REVENUE_MONEY = ("per_click", "lo", "hi", "revenue")
STALE_INSPECTION_DAYS = 14


# ---------------------------------------------------------------- evidence times

def evidence_at(row):
    """{inspection, audit, gsc, bing}: when Google last inspected the page, when the engine last read it, and the end of
    the search data behind its clicks; each ISO or None. row: a site-table row (publish.build's per-site query)."""
    keys = set(row.keys()) if hasattr(row, "keys") else set()

    def at(col):
        v = row[col] if col in keys else None
        return v or None
    return {"inspection": at("inspected_at"), "audit": at("checked_at"), "gsc": at("gsc_at"), "bing": at("bing_at")}


def site_freshness(db, site):
    """{gsc_at, bing_at, audit_at, inspection_none, inspection_over_14d} for the site's triaged pages: the newest search
    data and page read, how many pages Google never inspected and how many it last inspected over 14 days ago."""
    r = db.execute(f"""SELECT MAX(p.gsc_at), MAX(p.bing_at), MAX(a.checked_at), SUM(g.inspected_at IS NULL),
                              SUM(julianday('now') - julianday(g.inspected_at) > {STALE_INSPECTION_DAYS})
                       FROM triage t LEFT JOIN audits a ON a.url=t.url LEFT JOIN gsc g ON g.url=t.url
                       LEFT JOIN perf p ON p.url=t.url WHERE t.site=?""", (site,)).fetchone()
    return {"gsc_at": r[0], "bing_at": r[1], "audit_at": r[2], "inspection_none": r[3] or 0,
            "inspection_over_14d": r[4] or 0}


# ---------------------------------------------------------------- verification of the engine's changes

# Google's view of the page from its last inspection: None without one.
_GOOGLE = """CASE WHEN COALESCE(g.verdict, '') = '' AND COALESCE(g.coverage, '') = '' THEN NULL
                  WHEN g.verdict = 'PASS' THEN 'indexed'
                  WHEN g.coverage LIKE '%noindex%' THEN 'noindex'
                  WHEN g.coverage LIKE '%unknown to google%' THEN 'unknown'
                  WHEN g.coverage LIKE '%discovered%' THEN 'discovered'
                  WHEN g.coverage LIKE '%crawled%' THEN 'crawled'
                  ELSE 'other' END"""
# Only an inspection that reports a crawl after the change says anything about it: an inspection returns the state of
# Google's last crawl, so one made after the change that reports an older crawl has not seen the change (on 3 Dec 2026,
# 370 of 469 changes inspected since had no crawl since). Without one, inspected_at and google are both null.
_SEEN = "julianday(g.inspected_at) > julianday({at}) AND julianday(g.last_crawl) > julianday({at})"
_AFTER = "CASE WHEN " + _SEEN + " THEN g.inspected_at END AS inspected_at, CASE WHEN " + _SEEN + " THEN " + _GOOGLE +     " END AS google"
_RECENT = "julianday({at}) >= julianday('now', ?)"
# Within the longer window, judged rows first, then the newest; verification() puts the kept rows newest first.
VERIFICATION_SQL = f"""
SELECT * FROM (
SELECT 'link' AS kind, l.id AS id, l.site AS site, l.target AS url, l.applied_at AS applied_at, l.status AS status,
       CASE WHEN l.result LIKE '%visible to visitors%' THEN 1 ELSE 0 END AS live, {_AFTER.format(at='l.applied_at')}
  FROM link_ops l LEFT JOIN gsc g ON g.url = l.target WHERE {_RECENT.format(at='l.applied_at')}
UNION ALL
SELECT 'cleanup', c.id, c.site, c.url, c.applied_at, c.status,
       CASE WHEN c.result LIKE '%gone from the live page%' THEN 1 WHEN c.result LIKE '%could not be checked%' THEN NULL
            ELSE 0 END, {_AFTER.format(at='c.applied_at')}
  FROM cleanup_ops c LEFT JOIN gsc g ON g.url = c.url WHERE {_RECENT.format(at='c.applied_at')}
UNION ALL
SELECT 'prune', p.id, p.site, p.url, p.applied_at, p.status, p.verified, {_AFTER.format(at='p.applied_at')}
  FROM prune_ops p LEFT JOIN gsc g ON g.url = p.url WHERE {_RECENT.format(at='p.applied_at')}
UNION ALL
SELECT 'request', NULL, o.site, o.url, o.requested_at, 'requested', NULL, {_AFTER.format(at='o.requested_at')}
  FROM owner_state o LEFT JOIN gsc g ON g.url = o.url
 WHERE o.requested_at IS NOT NULL AND {_RECENT.format(at='o.requested_at')})
WHERE google IS NOT NULL OR julianday(applied_at) >= julianday('now', ?)
ORDER BY google IS NULL, applied_at DESC, kind, url
LIMIT ?"""


def verification(db, since_days=VERIFICATION_DAYS, cap=VERIFICATION_CAP, seen_days=VERIFICATION_SEEN_DAYS):
    """summary.verification: {at, cols, rows}, newest first, at most cap: the changes Google judged after them in the last
    seen_days days first, then the newest others of the last since_days days. live is 1 when the change was seen on the live page, 0 when not (yet), None when it could not be checked (and for
    requests). inspected_at and google (Google's verdict) are set only when an inspection after the change reports a
    crawl after it: an inspection that reports an older crawl says nothing about the change."""
    seen, window = f"-{int(max(seen_days, since_days))} days", f"-{int(since_days)} days"
    rows = [list(r) for r in db.execute(VERIFICATION_SQL, (seen, seen, seen, seen, window, int(cap)))]
    rows.sort(key=lambda r: (r[0], r[3] or ""))
    rows.sort(key=lambda r: r[4] or "", reverse=True)             # newest first; equal times by kind, then url
    return {"at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "cols": list(VERIFICATION_COLS),
            "rows": rows}


# ---------------------------------------------------------------- decisions

def _bare(host):
    host = (host or "").lower().rstrip(".")
    return host[4:] if host.startswith("www.") else host


def _https_on(url, site):
    """True for an https URL on this site (with or without www)."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme == "https" and bool(parts.hostname) and _bare(parts.hostname) == _bare(site)


def _href(value):
    """An https URL or a dashboard route ('#/...'), else False; None stays None."""
    if value is None:
        return None
    if isinstance(value, str) and (value.startswith("#/") or value.startswith("https://")) and len(value) <= 500:
        return value
    return False


def _text(value, limit, required=True):
    if value is None and not required:
        return None
    if not isinstance(value, str) or len(value) > limit or (required and not value.strip()):
        return False
    return value


def _number(value):
    """A finite number >= 0, None for None, False for anything else."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
        return False
    return value


def _iso(value):
    if value is None:
        return None
    if not isinstance(value, str) or len(value) > 40:
        return False
    try:
        dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return value


def _evidence(items):
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_EVIDENCE:
        return None
    out = []
    for e in items:
        if not isinstance(e, dict) or e.get("source") not in SOURCES:
            return None
        label, value = _text(e.get("label"), MAX_LABEL), e.get("value")
        value = str(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else value
        value, at, href = _text(value, MAX_VALUE), _iso(e.get("at")), _href(e.get("href"))
        if label is False or value is False or at is False or href is False:
            return None
        out.append({"label": label, "value": value, "source": e["source"], "at": at, "href": href})
    return out


def _impact(obj, evidence):
    if obj is None:
        return {"value": None, "unit": None, "low": None, "high": None, "confidence": "low", "basis": None}
    if not isinstance(obj, dict):
        return None
    value, low, high = _number(obj.get("value")), _number(obj.get("low")), _number(obj.get("high"))
    unit, confidence = obj.get("unit"), obj.get("confidence")
    basis = _text(obj.get("basis"), MAX_BASIS, required=value is not None)
    if any(x is False for x in (value, low, high, basis)) or (unit is not None and unit not in UNITS) \
            or confidence not in CONFIDENCE:
        return None
    if value is not None and unit is None:
        return None
    if confidence == "high" and not any(e["source"] == "holdout" for e in evidence):
        confidence = "medium"                      # only a randomized holdout backs a 'high'
    return {"value": value, "unit": unit, "low": low, "high": high, "confidence": confidence, "basis": basis}


def _revenue(obj, evidence):
    """Kept only when an owner_revenue evidence item with a date backs it; never converted between currencies."""
    if not isinstance(obj, dict) or not any(e["source"] == "owner_revenue" and e["at"] for e in evidence):
        return None
    value, basis = _number(obj.get("value")), _text(obj.get("basis"), MAX_BASIS)
    currency = obj.get("currency")
    if value is None or value is False or basis is False or obj.get("period") != "28d" or not isinstance(currency, str) \
            or not CURRENCY.match(currency):
        return None
    return {"value": value, "currency": currency, "period": "28d", "basis": basis}


def _decision(d, sites, strict):
    """The cleaned decision, or None when it breaks the contract."""
    if not isinstance(d, dict):
        return None
    producer, site, ident = d.get("producer"), d.get("site"), d.get("id")
    if not isinstance(producer, str) or not PRODUCER.match(producer) or site not in sites:
        return None
    if not isinstance(ident, str) or len(ident) > MAX_ID or not ident.startswith(f"{producer}:{site}:") \
            or len(ident) == len(f"{producer}:{site}:"):
        return None
    url = d.get("url")
    if url is not None and (not isinstance(url, str) or len(url) > 2000 or not _https_on(url, site)):
        return None
    tier = d.get("tier", 2)
    tier = 2 if tier is None else tier
    title, why = _text(d.get("title"), MAX_TITLE), _text(d.get("why"), MAX_WHY)
    evidence = _evidence(d.get("evidence"))
    if d.get("kind") not in KINDS or type(tier) is not int or tier not in TIERS or title is False or why is False \
            or evidence is None:
        return None
    impact = _impact(d.get("impact"), evidence)
    effort = d.get("effort_minutes")
    effort = effort if isinstance(effort, int) and not isinstance(effort, bool) and 0 <= effort <= MAX_EFFORT_MIN else None
    risk, execution = d.get("risk", "low"), d.get("execution", "manual")
    href = _href(d.get("href"))
    queue_ids = d.get("queue_ids") or []
    if impact is None or risk not in RISK or execution not in EXECUTION or href is False \
            or not isinstance(queue_ids, list) or len(queue_ids) > MAX_QUEUE_IDS \
            or not all(isinstance(q, str) and QUEUE_ID.match(q) for q in queue_ids):
        return None
    return {"id": ident, "producer": producer, "kind": d["kind"], "tier": tier, "site": site, "url": url, "title": title,
            "why": why, "evidence": evidence, "impact": impact, "revenue": _revenue(d.get("revenue"), evidence),
            "effort_minutes": effort, "risk": risk, "reversible": d.get("reversible") is True, "execution": execution,
            "queue_ids": list(queue_ids), "href": href,
            "owner_only": True if site in strict else d.get("owner_only") is True}


def clean(items, sites, disabled=()):
    """summary.decisions: the valid decisions of enabled sites, one per id, by tier and then by the largest impact,
    at most MAX_DECISIONS. Anything that breaks the contract is left out rather than repaired."""
    from .links import STRICT_SITES                  # gearuptofit.com: never acted on without the owner
    allowed = set(sites or ()) - set(disabled or ())
    out, seen = [], set()
    for d in items or ():
        c = _decision(d, allowed, STRICT_SITES)
        if c and c["id"] not in seen:
            seen.add(c["id"])
            out.append(c)
    out.sort(key=lambda c: (c["tier"], -(c["impact"]["value"] if c["impact"]["value"] is not None else -1), c["id"]))
    return out[:MAX_DECISIONS]


# ---------------------------------------------------------------- revenue

def _site_value(v):
    if not isinstance(v, dict):
        return None
    v = dict(v)
    state = v.get("state")
    ok = state == "ok" and isinstance(v.get("currency"), str) and bool(CURRENCY.match(v["currency"])) \
        and _number(v.get("per_click")) is not None and _number(v.get("per_click")) is not False \
        and bool(v.get("window")) \
        and isinstance(v.get("sources"), list) and len(v["sources"]) >= 1
    if (state == "ok" and not ok) or state not in REVENUE_STATES:
        v["state"], v["why"] = "unknown", "The revenue data does not back a value per click yet"
    if v["state"] in ("unknown", "too_little_traffic"):
        v.update({k: None for k in REVENUE_MONEY})        # no known value: no money at all
    for k in REVENUE_MONEY:
        if _number(v.get(k)) is False:
            v[k] = None
    return v


def clean_revenue(obj):
    """summary.revenue with every site value checked: a state 'ok' value needs a three-letter currency, a finite
    per_click >= 0, a window and at least one source; one that fails becomes 'unknown' with its money fields null."""
    if not isinstance(obj, dict):
        return None
    out = dict(obj)
    out["folder"] = obj.get("folder") or REVENUE_FOLDER
    out["imports"] = list(obj.get("imports") or [])[:20]
    out["ga4"] = obj.get("ga4") if isinstance(obj.get("ga4"), dict) else {}
    sites = obj.get("sites") if isinstance(obj.get("sites"), dict) else {}
    out["sites"] = {site: cleaned for site, v in sites.items() if (cleaned := _site_value(v)) is not None}
    return out
