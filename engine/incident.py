# -*- coding: utf-8 -*-
"""Noindex incidents and the engine's own noindex rules (P0, 16 Dec 2026).

Two self-harm gaps this closes:

1. The prune helper is a render-time noindex mechanism (Code Snippets snippet "Index Engine helper": wpseo_robots at
   priority 99, X-Robots-Tag, sitemap exclusion, rules in the WordPress option index_engine_rules). That is exactly the
   signature of the noindex wave seen on several sites. So before anyone blames an unknown actor:
     * audit_rules(): a read-only check per site of the helper snippet and its rules against prune_ops. A rule this PC
       has no applied prune for is "unexplained" and raises an urgent alert (engine_rules_unexplained);
     * rules_note(): every wave alert says "engine-applied rules here: N".

2. An unexplained noindex used to become "intentional, needs no action" 30 days after it appeared. Now:
     * a noindex is intentional only with an applied, owner-approved prune or an owner attestation that is at most
       ATTEST_MAX_DAYS old (Index-Engine-Noindex-Attestations.json next to the other owner files);
     * a cohort of COHORT_MIN+ pages, or COHORT_SHARE+ of the site's indexable pages, flipping to noindex within
       COHORT_DAYS, or any page with search equity flipping, is a site incident: one urgent alert and one tier-1 owner
       decision with the source layer and the clicks at stake; while it is open, links touching the cohort, every prune
       on the site, and model training on the cohort are frozen.

Attestation file format (a JSON list; dates YYYY-MM-DD):
  [{"site": "gearuptofit.com", "scope": "all", "reason": "own prune gutf_prune_noindex_ids", "attested_at": "2026-12-16"},
   {"site": "frenchyfab.com", "urls": ["https://frenchyfab.com/x/"], "reason": "...", "attested_at": "2026-12-16"}]
"""
import datetime as dt
import json
from collections import Counter
from urllib.parse import urlsplit

from . import config, store
from .util import log, norm, now_iso, parse_ts

ATTEST_FILE = config.PORTFOLIO / "Index-Engine-Noindex-Attestations.json"
ATTEST_MAX_DAYS = 90
COHORT_DAYS = 14
COHORT_MIN = 5
COHORT_SHARE = 0.02
EQUITY_CLICKS = 3            # 16-month clicks that make a page an equity page (equity.py's threshold)
EQUITY_IMPR = 100
RULES_AUDIT_DAYS = 7
META_INCIDENT = "noindex_incident"
META_RULES = "engine_rules"


# ---------------------------------------------------------------- owner attestations

def attestations(now=None, path=None):
    """{site: [{"all": bool, "urls": set, "reason", "attested_at"}]} of the attestations at most ATTEST_MAX_DAYS old."""
    now = now or dt.datetime.now(dt.timezone.utc)
    path = path or ATTEST_FILE
    try:
        rows = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        log(f"[incident] attestations file unreadable ({type(e).__name__}): every noindex counts as unattested")
        return {}
    out = {}
    for r in rows if isinstance(rows, list) else []:
        if not isinstance(r, dict) or not r.get("site"):
            continue
        at = parse_ts(r.get("attested_at"))
        if not at or (now - at).days > ATTEST_MAX_DAYS or at > now + dt.timedelta(days=1):
            continue
        out.setdefault(r["site"], []).append({"all": r.get("scope") == "all", "urls": {norm(u) for u in r.get("urls") or []},
                                              "reason": str(r.get("reason") or "")[:200], "attested_at": at.date().isoformat()})
    return out


def attested(att, site, url):
    """The attestation covering this page, or None."""
    for a in (att or {}).get(site) or ():
        if a["all"] or norm(url) in a["urls"]:
            return a
    return None


# ---------------------------------------------------------------- the engine's own rules

def engine_rules_count(db, site):
    """Noindex and redirect rules the prune queue applied on this site and has not undone."""
    try:
        return db.execute("SELECT COUNT(*) FROM prune_ops WHERE site=? AND status='applied'", (site,)).fetchone()[0]
    except Exception:
        return 0


def rules_note(db, site):
    """'engine-applied rules here: N' plus what the last read-only rules audit saw live."""
    n = engine_rules_count(db, site)
    msg = f"Engine-applied rules here: {n:,}"
    seen = store.get_meta(db, site).get(META_RULES) or {}
    if seen.get("at"):
        live = f"{seen.get('noindex', 0):,} noindex + {seen.get('redirects', 0):,} redirect" if seen.get("helper") == "active" \
            else f"helper {seen.get('helper')}"
        msg += f" (live index_engine_rules on {str(seen['at'])[:10]}: {live}"
        if seen.get("unexplained"):
            msg += f", {len(seen['unexplained']):,} UNEXPLAINED"
        msg += ")"
    else:
        msg += " (live rules not audited yet)"
    return msg + "."


def _path(url):
    p = "/" + urlsplit(url).path.strip("/")
    return p if p == "/" else p + "/"


def audit_rules(db, site, wpc, force=False, now=None):
    """Read-only: is the Index Engine helper snippet on this site, and does every rule it holds match an applied prune?
    Stores meta engine_rules and raises engine_rules_unexplained (high) for rules this PC never applied. Returns the
    stored record, or None when skipped (audited within RULES_AUDIT_DAYS)."""
    from . import alerts, prune
    meta = store.get_meta(db, site).get(META_RULES) or {}
    if not force and meta.get("at") and (now or dt.datetime.now(dt.timezone.utc)) - parse_ts(meta["at"]) < \
            dt.timedelta(days=RULES_AUDIT_DAYS):
        return None
    rec = {"at": now_iso(), "helper": "unknown", "snippet": None, "noindex": 0, "redirects": 0, "unexplained": []}
    try:
        r = prune._wp(wpc, "GET", "code-snippets/v1/snippets")
        if r.status_code == 200:
            mine = [s for s in r.json() if (s.get("name") or "").strip() == prune.HELPER_NAME]
            rec["snippet"] = [{"id": s.get("id"), "active": bool(s.get("active"))} for s in mine]
            rec["helper"] = "active" if any(s.get("active") for s in mine) else ("inactive" if mine else "absent")
        else:
            rec["snippet"] = f"Code Snippets API HTTP {r.status_code}"
    except Exception as e:
        rec["snippet"] = f"{type(e).__name__}"
    rules = prune.helper_rules(wpc)
    if rules is not None:
        rec["helper"] = "active"
        ids = {str(k) for k in (rules.get("noindex") or {})}
        paths = set((rules.get("redirects") or {}).keys())
        rec["noindex"], rec["redirects"] = len(ids), len(paths)
        ops = db.execute("SELECT url, action, post_id FROM prune_ops WHERE site=? AND status='applied'", (site,)).fetchall()
        known_ids = {str(o["post_id"]) for o in ops if o["action"] == "noindex" and o["post_id"] is not None}
        known_paths = {_path(o["url"]) for o in ops if o["action"] == "redirect"}
        rec["unexplained"] = sorted([f"noindex post {i}" for i in ids - known_ids] +
                                    [f"redirect {p}" for p in paths - known_paths])[:200]
    store.set_meta(db, site, **{META_RULES: rec})
    if rec["unexplained"]:
        alerts.add(db, site, None, "engine_rules_unexplained", "high",
                   f"The Index Engine helper on {site} holds {len(rec['unexplained']):,} rule(s) this PC never applied "
                   f"(e.g. {', '.join(rec['unexplained'][:3])}). They noindex or redirect at render time. Find who set "
                   "them before blaming anything else for a noindex wave; deactivate the 'Index Engine helper' snippet to "
                   f"switch every rule off at once. {rules_note(db, site)}")
    log(f"[incident] {site}: helper {rec['helper']}, {rec['noindex']} noindex + {rec['redirects']} redirect rules live, "
        f"{len(rec['unexplained'])} unexplained, {engine_rules_count(db, site)} applied by this PC")
    db.commit()
    return rec


# ---------------------------------------------------------------- incidents

def _equity(db, site):
    """{url: (clicks, impressions)} from the site's current 16-month snapshot."""
    try:
        row = db.execute("SELECT id FROM equity_snapshots WHERE site=? AND status='current' ORDER BY id DESC LIMIT 1",
                         (site,)).fetchone()
        if not row:
            return {}
        return {r[0]: (r[1] or 0, r[2] or 0) for r in
                db.execute("SELECT url, clicks, impr FROM equity_rows WHERE snapshot_id=?", (row[0],))}
    except Exception:
        return {}


def cohort(db, site, now=None, att=None):
    """Pages of the site that flipped to noindex within COHORT_DAYS, are noindex now, and are explained by neither an
    applied prune nor an attestation: [{"url", "at", "clicks_90d", "clicks_16m", "impr_16m", "source"}]."""
    from . import alerts, diagnose
    now = now or dt.datetime.now(dt.timezone.utc)
    since = (now - dt.timedelta(days=COHORT_DAYS)).isoformat()[:19]
    att = attestations(now) if att is None else att
    pruned = {r[0] for r in db.execute("SELECT url FROM prune_ops WHERE site=? AND status='applied'", (site,))}
    eq = _equity(db, site)
    out = []
    for url, at in diagnose.recent_blocks(db, site).items():
        if str(at)[:19] < since or url in pruned or attested(att, site, url):
            continue
        a = db.execute("SELECT noindex FROM audits WHERE url=?", (url,)).fetchone()
        if not a or not a[0]:
            continue
        g, b = alerts.clicks(db, url)
        c16, i16 = eq.get(url, (0, 0))
        src = db.execute("SELECT verdict FROM noindex_src WHERE url=?", (url,)).fetchone()
        out.append({"url": url, "at": at, "clicks_90d": g + b, "clicks_16m": c16, "impr_16m": i16,
                    "source": src[0] if src else "not read"})
    return sorted(out, key=lambda x: (-x["clicks_16m"], -x["clicks_90d"], x["url"]))


def _is_equity(p):
    return p["clicks_16m"] >= EQUITY_CLICKS or p["impr_16m"] >= EQUITY_IMPR or p["clicks_90d"] > 0


def detect(db, site, now=None, att=None):
    """Open, update or close the site's noindex incident. Returns the open incident or None."""
    from . import alerts
    from .audit import _site_indexable
    pages = cohort(db, site, now, att)
    meta = store.get_meta(db, site)
    old = meta.get(META_INCIDENT)
    equity_pages = [p for p in pages if _is_equity(p)]
    indexable = _site_indexable(db, site)
    share = len(pages) / max(1, indexable + len(pages))
    if not pages or not (len(pages) >= COHORT_MIN or share >= COHORT_SHARE or equity_pages):
        if old:
            log(f"[incident] {site}: noindex incident closed (cohort explained, attested or indexable again)")
            store.set_meta(db, site, **{META_INCIDENT: None})
        return None
    inc = {"opened_at": (old or {}).get("opened_at") or now_iso(), "updated_at": now_iso(), "n": len(pages),
           "share": round(share, 4), "equity_pages": len(equity_pages),
           "clicks_90d": sum(p["clicks_90d"] for p in pages), "clicks_16m": sum(p["clicks_16m"] for p in pages),
           "impr_16m": sum(p["impr_16m"] for p in pages), "first": min(str(p["at"]) for p in pages),
           "sources": dict(Counter(p["source"] for p in pages)), "engine_rules": engine_rules_count(db, site),
           "urls": [p["url"] for p in pages][:500]}
    store.set_meta(db, site, **{META_INCIDENT: inc})
    grew = not old or inc["n"] > (old.get("n") or 0)
    if grew:
        top = ", ".join(urlsplit(p["url"]).path for p in (equity_pages or pages)[:3])
        alerts.add(db, site, None, "noindex_incident", "high",
                   f"Noindex incident on {site}: {inc['n']:,} pages ({share:.1%} of indexable) flipped to noindex since "
                   f"{inc['first'][:10]} with no approved prune and no owner attestation; {inc['equity_pages']:,} had search "
                   f"equity ({inc['clicks_16m']:,} clicks in 16 months, {inc['clicks_90d']:,} in 90 days). Source layer: "
                   f"{_sources(inc['sources'])}. Examples: {top}. Links, prunes and model training are frozen for these "
                   f"pages until it is resolved. {rules_note(db, site)}")
        log(f"[incident] {site}: noindex incident {'opened' if not old else 'grew'}: {inc['n']} pages, "
            f"{inc['equity_pages']} with equity")
    return inc


def _sources(counts):
    words = {"yoast": "Yoast setting", "outside_yoast": "theme/plugin/snippet (Yoast says index)", "no_yoast_api": "no Yoast head API",
             "not read": "not read yet"}
    return ", ".join(f"{n:,} {words.get(k, k)}" for k, n in sorted(counts.items(), key=lambda kv: -kv[1])) or "unknown"


def run(db, sites, now=None):
    """detect() for every site; one failing site never stops the others. Returns {site: incident}."""
    att = attestations(now)
    out = {}
    for site in sites:
        try:
            inc = detect(db, site, now, att)
            if inc:
                out[site] = inc
        except Exception as e:
            log(f"[incident] {site}: check failed: {type(e).__name__}: {str(e)[:160]}")
    db.commit()
    return out


# ---------------------------------------------------------------- freeze

def open_incident(db, site):
    return store.get_meta(db, site).get(META_INCIDENT) or None


def frozen_urls(db):
    """Every URL in an open incident's cohort (links touching them and model training on them are frozen)."""
    out = set()
    for r in db.execute("SELECT site FROM urls GROUP BY site"):
        inc = open_incident(db, r[0])
        if inc:
            out |= set(inc.get("urls") or [])
    return out


def decisions(db, site):
    """One tier-1 owner decision per open incident (shared contracts section 5)."""
    inc = open_incident(db, site)
    if not inc:
        return []
    return [{"id": f"incident:{site}:noindex", "producer": "incident", "kind": "technical", "tier": 1, "site": site,
             "url": None, "title": f"{inc['n']:,} pages on {site} flipped to noindex: find the source"[:120],
             "why": (f"Since {inc['first'][:10]}, {inc['n']:,} pages ({inc['share']:.1%} of indexable) became noindex with no "
                     f"approved prune and no attestation; {inc['equity_pages']:,} had search equity. Source layer: "
                     f"{_sources(inc.get('sources') or {})}. Engine-applied rules here: {inc.get('engine_rules', 0):,}. "
                     "Remove the noindex at its source, or attest it as deliberate (expires after 90 days).")[:400],
             "evidence": [{"label": "Clicks at stake", "value": f"{inc['clicks_16m']:,} in 16 months, {inc['clicks_90d']:,} in 90 days",
                           "source": "gsc_search", "at": inc["updated_at"][:19], "href": f"#/site/{site}"},
                          {"label": "First flip", "value": f"{inc['n']:,} pages, the first on {inc['first'][:10]}",
                           "source": "audit", "at": inc["first"][:19], "href": f"#/site/{site}"}],
             "impact": {"value": None, "unit": None, "low": None, "high": None, "confidence": "low",
                        "basis": "not estimated: past clicks are in the evidence"},
             "revenue": None, "effort_minutes": None, "risk": "high", "reversible": True, "execution": "manual",
             "queue_ids": [], "href": f"#/site/{site}"}]
