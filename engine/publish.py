# -*- coding: utf-8 -*-
"""Publish source-backed portfolio results and per-URL evidence without credentials.

push() uploads every site table on its own (one failure never stops the others), then the summary, then the logs, and
returns (run_summary, failed_keys). Besides each full site table it uploads the parts single pages need
(site:<s>:prune, :opportunities, :crawl, :revival, and :diagnosis and :aeo when the site has them). An unchanged table or
part is not sent again (dashboard.put), and summary.sites[].table_at says which version of the table the dashboard holds.
Keys of a site table that start with '_' travel only in a part, never in the full table.
"""
import json
import re
import time
import sqlite3
from collections import Counter

from . import actioncards, config, crawl, doctor, linkgaps, opportunities, recovery, report, sitemaps, store
from .triage import BLOCKERS
from .util import log

# The original columns retain their positions for older dashboard clients.
COLS = ["url", "bucket", "flags", "reason", "action", "value", "google", "bing", "kind", "in_sitemap", "words", "title",
        "odds", "why", "trust", "checked_at", "http_status", "canonical_state", "canonical", "robots_google", "noindex",
        "inspected_at", "google_verdict", "google_coverage", "google_error", "google_canonical", "last_crawl",
        "gsc_clicks", "gsc_impr", "gsc_at", "bing_clicks", "bing_impr", "bing_at", "linked_at", "gsc_link",
        "googlebot_last", "googlebot_7d", "googlebot_30d", "bingbot_last",
        "cls", "cause", "confidence", "cause_action"]          # v3: the page's diagnosis (engine/diagnose.py)
CRAWL_COLS = {"googlebot_last": "g_last", "googlebot_7d": "g_7d", "googlebot_30d": "g_30d", "bingbot_last": "b_last"}
KNOWN = ("INDEXED", "CRAWLED_NOT_INDEXED", "DISCOVERED_NOT_INDEXED", "UNKNOWN_TO_GOOGLE", "GOOGLE_STALE", "GOOGLE_PICKED_OTHER")
BASE_PARTS = ("prune", "opportunities", "crawl", "revival")
PARTS = BASE_PARTS + ("diagnosis", "aeo")      # the last two only when the site has them
CAUSES_TOP = 12             # summary.sites[].diagnosis_mix.causes: the most common causes
GA4_FIX = {"api_disabled": "Enable the Google Analytics Data API in the Google Cloud project of the engine service account",
           "no_access": "Give the engine service account Viewer access to this GA4 property",
           "ambiguous": "More than one GA4 property streams this site: name the one to use in "
                        "Index-Engine-Revenue/ga4_properties.json",
           "no_property": "No GA4 property visible to the engine streams this site"}
GA4_DETAIL = {"api_disabled": "The engine cannot read Google Analytics: its Data API is switched off",
              "no_access": "The engine cannot read this site's Google Analytics property",
              "ambiguous": "More than one Google Analytics property collects this site's visits",
              "no_property": "The engine sees no Google Analytics property for this site",
              "error": "Google Analytics could not be read"}
CRAWL_PART_COLS = ["url", "title", "bucket", "value", "googlebot_last", "googlebot_30d"]     # what the Crawlers page reads
FULL_TRIGGERS = ("schedule", "dashboard", "manual")     # runs that crawl and measure everything ('publish' only re-uploads)
BREAK_AFTER = 3             # uploads failing in a row: the dashboard is down, so the other site tables wait for next time
LOG_MAX = 200_000
CACHE_PURGE_FIX = "Add Zone > Cache Purge to the Index Engine Cloudflare token"


def gap(kind, status, detail, fix, **extra):
    return dict({"kind": kind, "status": status, "detail": detail, "fix": fix}, **extra)


def _access_gap(kind, meta, engine_name, service, fix):
    """Search Console or Bing access the engine does not have, with what onboarding last said about it."""
    onboarding = (meta.get("onboarding") or {}).get(engine_name) or {}
    lost = meta.get(f"{'gsc' if engine_name == 'google' else 'bing'}_lost_at")
    state = onboarding.get("state")
    status = "failed" if lost or state == "failed" else "waiting" if state == "waiting" else "missing"
    detail = (f"The engine lost its {service} access on {str(lost)[:10]}" if lost else
              f"Onboarding {state}: {onboarding.get('note')}" if state and onboarding.get("note") else
              f"The engine has no {service} access for this site")
    # Since 1 Dec 2026 a 'waiting' row says since when: the dashboard counts one waiting for days as needing the owner.
    since = onboarding.get("since") if status == "waiting" else None
    return gap(kind, status, detail, fix, **({"since": since} if since else {}))


def setup_gaps(site, meta):
    """What this site still lacks, from what the engine recorded in its meta: [{kind, status, detail, fix}].
    status is 'missing' (never set up), 'failed' (set up but refused) or 'waiting' (onboarding started)."""
    rows = []
    why = str((meta.get("cf_purge_denied") or {}).get("why") or "")
    if why and not why.startswith("failed ("):                  # a network error is not a setup gap
        fix = CACHE_PURGE_FIX if "not permitted" in why else \
            CACHE_PURGE_FIX + ", with this site's zone among its zone resources"
        rows.append(gap("cache_purge", "missing" if not why.startswith("failed") else "failed",
                        f"Cloudflare refused to clear this site's cached pages: {why}", fix))
    if meta.get("indexnow") == "no key file found":
        base = (meta.get("base") or config.site_base(site)).rstrip("/")
        rows.append(gap("indexnow_key", "missing",
                        f"No IndexNow key file at {base}/<key>.txt, so Bing gets this site's pages only within its "
                        "daily allowance", doctor.FIX["site_indexnow"], path=f"{base}/<key>.txt"))
    if doctor.is_wordpress(site, meta):
        path = doctor.credentials_path(site)
        login = meta.get("wp_login") if isinstance(meta.get("wp_login"), dict) else {}
        if doctor.credentials_dir(site) is None:
            rows.append(gap("wp_login", "missing", "No WordPress login on this PC, so no links, cleanups or fresh-post "
                                                   "checks run on this site", doctor.wp_folder_fix(path), path=str(path)))
        elif login.get("ok") is False:
            rows.append(gap("wp_login", "failed", login.get("why") or "WordPress refused the saved login",
                            doctor.wp_password_fix(path), path=str(path)))
    if not meta.get("gsc_property"):
        rows.append(_access_gap("gsc_access", meta, "google", "Search Console", doctor.FIX["site_google"]))
    if not meta.get("bing_site"):
        rows.append(_access_gap("bing_access", meta, "bing", "Bing Webmaster Tools", doctor.FIX["site_bing"]))
    ga4 = meta.get("ga4")
    if isinstance(ga4, dict) and ga4.get("state") != "ok":
        state, why = str(ga4.get("state") or "error"), str(ga4.get("why") or "").strip()
        fix = GA4_FIX.get(state) or "GA4 could not be read: " + (why or "no reason was given")
        rows.append(gap("ga4", "missing" if state == "no_property" else "failed", GA4_DETAIL.get(state, GA4_DETAIL["error"]),
                        fix))
    return rows


def wp_login_state(meta):
    """True / False from the last WordPress login the engine tried (site_meta wp_login), None when never tried."""
    login = meta.get("wp_login")
    ok = login.get("ok") if isinstance(login, dict) else None
    return ok if isinstance(ok, bool) else None


def full_run(db):
    """(at, trigger) of the last real full run: stored by push, else the newest ok full run in local_runs."""
    meta = store.get_meta(db, "__engine__")
    if meta.get("full_run_at"):
        return meta["full_run_at"], meta.get("full_run_trigger")
    try:
        row = db.execute(f"SELECT finished_at, trigger FROM local_runs WHERE status='ok' AND trigger IN "
                         f"({','.join('?' * len(FULL_TRIGGERS))}) ORDER BY finished_at DESC LIMIT 1",
                         FULL_TRIGGERS).fetchone()
    except sqlite3.Error:
        row = None
    return (row[0], row[1]) if row else (None, None)


def build(db, results, generated_at, submitted=None, disabled=(), intel=None):
    """Return (summary, {site: site_table}, run_totals). Missing evidence stays missing."""
    submitted = submitted or {}
    disabled = set(disabled or ())
    intel = intel or {}
    sites, tables, requests_ = [], {}, []
    glinks = report.result_links(db)
    seen_at = {}                # url -> evidence_at, from the rows each site table already reads
    order = {s: i for i, s in enumerate(config.SITES)}
    for site in sorted(results, key=lambda s: order.get(s, len(order))):
        res = results[site]
        meta = res["meta"]
        now_meta = dict(meta, **store.get_meta(db, site))   # the WordPress login and cache purge are tried after analysis
        snap = res["snapshot"]
        n_sub = db.execute("SELECT COUNT(DISTINCT url) FROM submissions s JOIN urls u USING(url) "
                           "WHERE u.site=? AND s.http_status BETWEEN 200 AND 299", (site,)).fetchone()[0]
        rows = db.execute("""SELECT t.url, t.bucket, t.flags, t.reason, t.action, t.value, t.google, t.bing, u.kind, u.in_sitemap,
                                    a.words, a.title, t.odds, t.why, a.trust, a.checked_at, a.status AS http_status,
                                    a.canonical_state, a.canonical, a.robots_google, a.noindex,
                                    g.inspected_at, g.verdict AS google_verdict, g.coverage AS google_coverage,
                                    g.error AS google_error, g.google_canonical, g.last_crawl,
                                    CASE WHEN p.gsc_at IS NOT NULL THEN p.gsc_clicks END AS gsc_clicks,
                                    CASE WHEN p.gsc_at IS NOT NULL THEN p.gsc_impr END AS gsc_impr, p.gsc_at,
                                    CASE WHEN p.bing_at IS NOT NULL THEN p.bing_clicks END AS bing_clicks,
                                    CASE WHEN p.bing_at IS NOT NULL THEN p.bing_impr END AS bing_impr, p.bing_at,
                                    (SELECT MAX(l.applied_at) FROM link_ops l
                                     WHERE l.target=t.url AND l.status='applied') AS linked_at, g.result_link AS gsc_link,
                                    t.cls, t.cause, t.confidence, t.cause_action
                             FROM triage t JOIN urls u ON u.url=t.url LEFT JOIN audits a ON a.url=t.url
                             LEFT JOIN gsc g ON g.url=t.url LEFT JOIN perf p ON p.url=t.url
                             WHERE t.site=? ORDER BY t.value DESC""", (site,)).fetchall()
        fetched_by = res.get("crawl_pages")                 # diagnose's read in this analysis (crawl.pull runs before it)
        if not isinstance(fetched_by, dict):
            fetched_by = crawl.pages(db, site)
        crawl_sum = crawl.site_summary(db, site, known=fetched_by)
        mix, evidence = diagnosis(db, site)
        sites.append({
            "site": site, "urls": snap["total"], "counts": dict(res["counts"]), "conflicts": snap.get("conflicts", 0),
            "excluded": snap.get("excluded", 0), "bing_earners": snap["bing_earners"], "indexnow": meta.get("indexnow"),
            "gsc_property": meta.get("gsc_property"), "bing_site": meta.get("bing_site"), "submitted_total": n_sub,
            "onboarding": meta.get("onboarding"),
            "disabled": site in disabled, "wp": bool(meta.get("wp")),
            "wp_login": wp_login_state(now_meta), "setup": setup_gaps(site, now_meta), "table_at": generated_at,
            "traffic": {k: v for k, v in (res.get("traffic") or {}).items() if k != "series"},
            "bing_health": res.get("health"), "data_health": res.get("data_health"),
            "revival_headline": (res.get("revival") or {}).get("headline"),
            "revival_findings": (res.get("revival") or {}).get("findings", []),
            "trust_risk": sum(1 for r in rows if "TRUST_RISK" in (r["flags"] or "")),
            "heavy_pages": sum(1 for r in rows if "HEAVY_PAGE" in (r["flags"] or "")),
            "schema_errors": sum(1 for r in rows if "SCHEMA_ERROR" in (r["flags"] or "")),
            "opportunities": opportunities.site_summary(res.get("opportunities")),
            "recovery": recovery.site_summary(res.get("recovery")),
            "link_gaps": linkgaps.site_summary(res.get("link_gaps")),
            "ai_access": res.get("ai_access"),
            "crawl": {k: v for k, v in (crawl_sum or {}).items() if k != "series"} or None,
            "flags": dict(Counter(f for r in rows if r["bucket"] not in BLOCKERS and "IGNORED" not in (r["flags"] or "")
                                  for f in (r["flags"] or "").split(",") if f)),
            "potential": (intel.get("potential") or {}).get(site, {}),
            "diagnosis": [[k, m] for k, m in res["diagnosis"]],
            "sitemaps": [{k: sm.get(k) for k in ("path", "lastDownloaded", "errors", "warnings")} for sm in meta.get("gsc_sitemaps") or []],
            "bing_sitemaps": [{k: sm.get(k) for k in ("path", "lastCrawled", "status", "urls")} for sm in meta.get("bing_sitemaps") or []],
            "feed": {k: (meta.get("feed") or {}).get(k) for k in ("url", "ok", "items", "hubs", "why")} if meta.get("feed") else None,
            "lastmod_trusted": sitemaps.lastmod_trusted(meta) if meta.get("lastmod_health") else None,
            "diagnosis_mix": mix,
            "aeo": (res.get("aeo") or {}).get("summary"),
            "freshness": actioncards.site_freshness(db, site),
        })
        cell = lambda r, c: ((fetched_by.get(r["url"]) or {}).get(CRAWL_COLS[c]) if c in CRAWL_COLS else r[c])  # noqa: E731
        tables[site] = {"site": site, "generated_at": generated_at, "schema_version": 2, "cols": COLS,
                        "rows": [[v if (v := cell(r, c)) is not None else "" for c in COLS] for r in rows],
                        "crawl": crawl_sum,
                        "plan": res["plan"][:200],
                        "traffic_series": (res.get("traffic") or {}).get("series") or [],
                        "revival": res.get("revival"),
                        "opportunities": res.get("opportunities"),
                        "link_gaps": res.get("link_gaps"),
                        "prune": ((res.get("recovery") or {}).get("plan") or [])[:1500],
                        "dups": [{"url": u, "similar_to": o, "estimated_overlap": j} for u, (o, j) in list(res["dups"].items())[:300]]}
        if res.get("aeo"):
            tables[site]["aeo"] = res["aeo"]
        if evidence:
            tables[site]["_diagnosis"] = evidence             # uploaded only as the site:<s>:diagnosis part
        titles = {r["url"]: r["title"] for r in rows}
        odds = {r["url"]: r["odds"] for r in rows}
        seen_at.update((r["url"], actioncards.evidence_at(r)) for r in rows)
        for m in res["manual"]:
            requests_.append({"site": site, "url": m["url"], "bucket": m["bucket"], "value": m["value"], "odds": odds.get(m["url"]),
                              "title": titles.get(m["url"]) or "", "link": report.inspect_link(meta.get("gsc_property"), m["url"], glinks.get(m["url"])),
                              "evidence_at": seen_at.get(m["url"]) or actioncards.evidence_at({})})

    imp = intel.get("impact") or {}
    series = {}
    for site, res in results.items():
        if site in disabled:
            continue
        for d, bc, bi, gc, gi in (res.get("traffic") or {}).get("series") or []:
            t = series.setdefault(d, [0, 0, 0, 0])
            t[0] += bc; t[1] += bi; t[2] += gc; t[3] += gi
    portfolio_series = [[d, *v] for d, v in sorted(series.items())]
    full_at, full_trigger = full_run(db)
    summary = {"generated_at": generated_at, "evidence_schema": 2, "sites": sites, "requests": requests_, "portfolio_series": portfolio_series,
               "full_run_at": full_at, "full_run_trigger": full_trigger,
               "model": intel.get("model"), "impact": imp, "results": intel.get("results"),
               "experiment": intel.get("experiment"), "crawl_after": intel.get("crawl_after"),
               "actions": [dict(a, gsc_link=glinks.get(a.get("url")),
                                evidence_at=seen_at.get(a.get("url")) or actioncards.evidence_at({}))
                           for a in intel.get("actions") or []],
               # v3 (shared contracts 3g-3j): validated decisions, the engine's changes and what followed, the ranked
               # opportunities and the owner's revenue data. Every key may be missing in an older payload.
               "decisions_schema": actioncards.DECISIONS_SCHEMA,
               "decisions": actioncards.clean(intel.get("decisions"), config.SITES, disabled),
               "verification": actioncards.verification(db),
               "ranked": intel.get("ranked"),
               "revenue": actioncards.clean_revenue(intel.get("revenue"))}
    return summary, tables, run_totals(sites, submitted, imp)


def diagnosis(db, site):
    """(diagnosis_mix, evidence) for one site from triage's v3 columns. diagnosis_mix is {classes, causes (the
    CAUSES_TOP most common), low_confidence} or None before diagnose has run; evidence is {url: {e: [[src, at, dir,
    fact], ...], f: {source: when it was last read, ISO or None}}} for the pages not confirmed indexed, with each 'at'
    and each time as stored: nothing in it depends on when it is built, so an unchanged part is not uploaded again."""
    classes, causes, low, evidence = Counter(), Counter(), 0, {}
    for r in db.execute("SELECT url, cls, cause, confidence, evidence, fresh FROM triage WHERE site=? AND cls IS NOT NULL",
                        (site,)):
        classes[r["cls"]] += 1
        if r["cause"]:
            causes[r["cause"]] += 1
        if r["cls"] == "indexed_ok":
            continue
        low += r["confidence"] == "low"
        evidence[r["url"]] = {"e": [[e.get("src"), e.get("at"), e.get("dir"), e.get("fact")]
                                    for e in _json(r["evidence"], []) if isinstance(e, dict)],
                              "f": _json(r["fresh"], {})}
    if not classes:
        return None, {}
    top = sorted(causes.items(), key=lambda kv: (-kv[1], kv[0]))[:CAUSES_TOP]
    return {"classes": dict(sorted(classes.items())), "causes": dict(top), "low_confidence": low}, evidence


def _json(text, default):
    try:
        value = json.loads(text) if text else default
    except (TypeError, ValueError):
        return default
    return value if isinstance(value, type(default)) else default


def run_totals(sites, submitted, imp):
    """The run history's numbers: totals over the enabled sites only (paused ones are listed in excluded_sites),
    each site's counts, and what was submitted per site and channel."""
    totals = {"urls": 0, "indexed": 0, "known": 0, "crawled": 0, "discovered": 0, "unknown": 0, "conflicts": 0,
              "excluded": 0, "bing_earners": 0, "submitted": sum(sum(v.values()) for v in submitted.values()),
              "gained_30d": imp.get("gained", 0), "lost_30d": imp.get("lost", 0), "excluded_sites": []}
    per_site = {}
    for s in sites:
        c = s["counts"]
        known = sum(c.get(k, 0) for k in KNOWN)
        per_site[s["site"]] = {"urls": s["urls"], "indexed": c.get("INDEXED", 0), "known": known}
        if s["disabled"]:
            per_site[s["site"]]["disabled"] = True
            totals["excluded_sites"].append({"site": s["site"], "urls": s["urls"]})
            continue
        totals["urls"] += s["urls"]
        totals["indexed"] += c.get("INDEXED", 0)
        totals["known"] += known
        totals["crawled"] += c.get("CRAWLED_NOT_INDEXED", 0)
        totals["discovered"] += c.get("DISCOVERED_NOT_INDEXED", 0)
        totals["unknown"] += c.get("UNKNOWN_TO_GOOGLE", 0)
        totals["conflicts"] += s["conflicts"]
        totals["excluded"] += s["excluded"]
        totals["bing_earners"] += s["bing_earners"]
    by_site = {site: dict(channels or {}) for site, channels in submitted.items()}
    return {"totals": totals, "sites": per_site, "submitted_by_site": by_site}


def site_key(site):
    return f"site:{site.split('://')[-1].rstrip('/')}"


def parts(table):
    """{name: body}: the pieces of a site table that single pages need, each with the table's own header so a page
    reads it the same way as the full table."""
    head = {"site": table["site"], "generated_at": table["generated_at"], "schema_version": table["schema_version"]}
    idx = [table["cols"].index(c) for c in CRAWL_PART_COLS]
    out = {
        "prune": dict(head, part="prune", prune=table["prune"]),
        "opportunities": dict(head, part="opportunities", opportunities=table["opportunities"]),
        "crawl": dict(head, part="crawl", crawl=table["crawl"], cols=CRAWL_PART_COLS,
                      rows=[[r[i] for i in idx] for r in table["rows"]]),
        "revival": dict(head, part="revival", revival=table["revival"], traffic_series=table["traffic_series"]),
    }
    if table.get("_diagnosis"):
        out["diagnosis"] = dict(head, part="diagnosis", rows=table["_diagnosis"])
    if table.get("aeo"):
        out["aeo"] = dict(head, part="aeo", aeo=table["aeo"])
    return out


def full_table(table):
    """The site table as uploaded under site:<s>: without the keys that only travel as parts ('_' first)."""
    return {k: v for k, v in table.items() if not k.startswith("_")}


def _rejected(e):
    """True when the dashboard said it does not know the key (HTTP 400/404: a dashboard older than the engine)."""
    status = getattr(e, "status", None)
    if status is None:
        m = re.search(r"HTTP (\d{3})", str(e))
        status = int(m.group(1)) if m else None
    return status in (400, 404)


class Upload:
    """One publish: every key on its own, failures collected in .failed. After BREAK_AFTER failures in a row the
    dashboard is taken to be down: the rest is listed as failed without trying, except what is put with always=True."""

    def __init__(self, dash, generation=None):
        self.dash, self.failed, self.in_a_row, self.parts_ok = dash, [], 0, True
        self.refused = set()        # newer parts this dashboard does not accept yet (it still takes the others)
        # Atomic generations (dashboard lib/manifest.js): only with a dashboard client that can commit.
        self.generation = generation if callable(getattr(dash, "commit", None)) else None
        self.groups = {}            # site key -> {at, keys: {key: ref}} of sites whose every value arrived
        self.versioned = self.generation is not None   # False once the dashboard answers without a ref (older Worker)

    def put(self, key, body, always=False, optional=False, send=None):
        """(sent, answer). optional: a key an older dashboard may not accept; its refusal is not a failure.
        send(body) replaces dash.put(key, body)."""
        if self.in_a_row >= BREAK_AFTER and not always:
            if not optional:
                self.failed.append(key)
            return False, None
        try:
            if send:
                answer = send(body)
            elif self.generation is not None and key.startswith("site:"):
                answer = self.dash.put(key, body, generation=self.generation)
            else:
                answer = self.dash.put(key, body)
        except Exception as e:
            if optional and _rejected(e):
                return False, "rejected"
            self.in_a_row += 1
            self.failed.append(key)
            log(f"[dashboard] upload of {key} failed: {str(e)[:160]}")
            return False, None
        self.in_a_row = 0
        return True, answer

    def site(self, key, table):
        """Upload a site table, then its parts; returns the generated_at of the table the dashboard now holds.
        When the table itself failed its parts are not sent either, so the site stays at one consistent version.
        With generations, a site whose every value arrived is listed in .groups for push() to commit; any other keeps
        the version committed before (and its values are sent again next time)."""
        refs = {}
        stored_at = getattr(self.dash, "stored_at", None)
        before = stored_at(key) if callable(stored_at) else None     # the version sent before this upload
        sent, answer = self.put(key, full_table(table))
        if not sent:
            return self._previous(key, refs, before)
        self._ref(refs, key, answer)
        stored = answer.get("generated_at") if isinstance(answer, dict) and answer.get("skipped") else None
        bodies = parts(table)
        if "diagnosis" not in bodies and self._holds(f"{key}:diagnosis"):
            # The site had a diagnosis part and has none now (every page confirmed indexed, or no diagnosis this run):
            # an empty one, so the evidence of an older upload never shows under today's table. Sent like any part,
            # so it is skipped while unchanged.
            bodies["diagnosis"] = {"site": table["site"], "generated_at": table["generated_at"],
                                   "schema_version": table["schema_version"], "part": "diagnosis", "rows": {}}
        complete = True
        for name, body in bodies.items() if self.parts_ok else ():
            if name in self.refused:
                continue
            part_sent, answer = self.put(f"{key}:{name}", body, optional=True)
            if part_sent:
                self._ref(refs, f"{key}:{name}", answer)
            elif answer != "rejected":
                complete = False
            if answer == "rejected" and name not in BASE_PARTS:
                self.refused.add(name)
                log(f"[dashboard] the dashboard does not accept the {name} part yet; the other parts were uploaded")
            elif answer == "rejected":
                self.parts_ok = False
                log("[dashboard] the dashboard does not accept site parts yet; the full site tables were uploaded")
                break
        at = stored or table["generated_at"]
        if self.generation is None or not self.versioned:
            return at
        if not complete:
            return self._previous(key, refs, before)
        if not all(refs.values()):
            # Some values have no versioned copy yet (sent before generations): send them all again next time
            # and leave this site's committed set as it is.
            forget = getattr(self.dash, "forget", None)
            if callable(forget):
                forget(list(refs))
            return before if isinstance(before, str) else None
        self.groups[key] = {"at": at, "keys": refs}
        return at

    def _ref(self, refs, key, answer):
        ref = answer.get("ref") if isinstance(answer, dict) else None
        if ref:
            refs[key] = ref
        elif self.generation is not None and not (isinstance(answer, dict) and answer.get("skipped")):
            self.versioned = False          # an older dashboard stored it under the plain key: nothing to commit
        else:
            refs[key] = None                # skipped, but sent under the plain key before: no versioned copy yet

    def _previous(self, key, refs, before):
        """The version readers keep when this upload of the site is incomplete: what was committed (or, without
        generations, stored) before it. Values this upload did send are forgotten, so they are sent again."""
        if self.generation is not None and self.versioned:
            forget = getattr(self.dash, "forget", None)
            if callable(forget) and refs:
                forget([k for k, r in refs.items() if r])
            committed = getattr(self.dash, "committed_at", None)
            at = committed(key) if callable(committed) else None
            at = at if isinstance(at, str) else before
        else:
            at = before
        return at if isinstance(at, str) else None

    def commit(self):
        """Commit the complete sites of this generation. -> {site key: committed?}"""
        if self.generation is None or not self.versioned or not self.groups:
            return {}
        try:
            result = self.dash.commit(self.generation, self.groups)
            stale = set(result.get("stale") or []) if isinstance(result, dict) else set()
            if stale:
                log(f"[dashboard] {len(stale)} site(s) not committed: the dashboard already holds a newer generation "
                    f"({', '.join(sorted(stale))[:160]})")
            return {k: k not in stale for k in self.groups}
        except Exception as e:
            log(f"[dashboard] commit of this upload failed, the dashboard keeps the previous version: {str(e)[:160]}")
            self.failed.append("commit")
            forget = getattr(self.dash, "forget", None)
            for key, g in self.groups.items():
                if callable(forget):
                    forget(list(g["keys"]))
            return {k: False for k in self.groups}

    def _holds(self, key):
        """True when this engine sent the key to this dashboard before (dash.stored_at knows it)."""
        stored_at = getattr(self.dash, "stored_at", None)
        return callable(stored_at) and stored_at(key) is not None

    def run_log(self, run_id, text):
        """This run's own log (dash.put_log), under log:<run_id>."""
        key, put_log = f"log:{int(run_id)}", getattr(self.dash, "put_log", None)
        send = (lambda body: put_log(run_id, body)) if callable(put_log) else None
        _, answer = self.put(key, text, optional=True, send=send)
        if answer == "rejected":
            log(f"[dashboard] the dashboard does not accept per-run logs yet ({key})")


def _current_trigger(db, run_id):
    """The trigger of the run being published: its local_runs row (by dashboard run id when recorded), else the
    newest run still 'running'."""
    queries = [("SELECT trigger FROM local_runs WHERE dash_run_id=? ORDER BY rowid DESC LIMIT 1", (run_id,))] * bool(run_id)
    queries.append(("SELECT trigger FROM local_runs WHERE status='running' AND trigger!='fresh' "
                    "ORDER BY rowid DESC LIMIT 1", ()))
    for sql, args in queries:
        try:
            row = db.execute(sql, args).fetchone()
        except sqlite3.Error:
            continue
        if row:
            return row[0]
    return None


def push(dash, db, results, generated_at, submitted, log_text, disabled=(), intel=None, *, run_id=None, full=False,
         trigger=None):
    """Upload everything and return (run_summary, failed_keys). Site tables first, each on its own, then the
    summary (always attempted), then this run's log under log:<run_id> and, for a full run, the plain 'log'.
    A full run also becomes the summary's full_run_at (a 'publish' re-upload does not count as one)."""
    if full:
        trigger = trigger or _current_trigger(db, run_id)
        if trigger != "publish":
            store.set_meta(db, "__engine__", full_run_at=generated_at, full_run_trigger=trigger)
    summary, tables, run_summary = build(db, results, generated_at, submitted, disabled, intel)
    track = getattr(dash, "track", None)
    if callable(track):
        track(db)
    up = Upload(dash, generation=int(time.time() * 1000))
    table_at = {site: up.site(site_key(site), table) for site, table in tables.items()}
    for key, ok in up.commit().items():           # before the summary: it must never name an uncommitted version
        if not ok:
            committed = getattr(dash, "committed_at", None)
            at = committed(key) if callable(committed) else None
            for site in tables:
                if site_key(site) == key:
                    table_at[site] = at if isinstance(at, str) else None
    for s in summary["sites"]:
        s["table_at"] = table_at.get(s["site"])
    up.put("summary", summary, always=True)
    text = (log_text or "")[-LOG_MAX:]
    if run_id:
        up.run_log(run_id, text)
    if full:
        up.put("log", text)                 # the plain 'log': the last full run's, never a fresh tick's
    return run_summary, up.failed
