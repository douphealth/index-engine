# -*- coding: utf-8 -*-
"""Recovery-first queue: every valuable URL Google does not index, with why, what would fix it and how success is judged.

A URL enters when it is excluded and worth recovering:
  excluded  Google's last inspection says it is not indexed (crawled / discovered / unknown / other), or the latest audit
            shows a technical blocker (not 200, redirected, noindex, robots-blocked, canonical to another page);
  valuable  it earned clicks or KEEP_IMPR impressions in the 16-month history (page_equity), other sites link to it
            (inbound_links), or it earns now (perf). Owner-ignored URLs never enter.

Each row (table recovery_items) carries reason, confidence, evidence_at (the older of the inspection and the audit),
action, dependency, owner (engine / owner), next_check (config.REINSPECT_DAYS after the last inspection), success
(the measured outcome engine/transitions.py checks) and a score:

    score = 10 x historical clicks + historical impressions / 50 + 5 x min(inbound links, 20) + value_score
            + fixability (3 engine, 1 owner, 0 unknown) - risk (2 when the fix changes a live page's indexability)

Nothing here writes to a site. The only effects are this table and the order of Google inspections: a recovery URL due
a check takes every third inspection slot (google.inspection_candidates), so recovery never starves new pages.

cohort() picks a small evidence-backed treatment group with matched controls (same exclusion state, similar history)
for one site, deterministic for a seed, and records it in `experiment` only when asked (--save).
"""
import datetime as dt
import hashlib

from . import config
from .google import state_of
from .recovery import KEEP_IMPR
from .triage import value_score
from .util import now_iso, parse_ts

UTC = dt.timezone.utc
CONF_FRESH_DAYS = 14
SUCCESS = ("Google URL Inspection reports it indexed on two inspections at least 7 days apart, with no reversal "
           "(engine/transitions.py); a submission, a save or an impression alone is not indexation")

_SQL = """
SELECT u.url, u.kind, u.lastmod, a.status, a.hops, a.noindex, a.noindex_src, a.canonical_state, a.robots_google,
       a.checked_at, a.words, g.coverage, g.verdict, g.inspected_at, t.reason AS t_reason, t.cause AS t_cause,
       COALESCE(e.clicks,0) AS eq_clicks, COALESCE(e.impr,0) AS eq_impr, e.start AS eq_start, e.end AS eq_end,
       COALESCE(p.gsc_clicks,0) AS gsc_clicks, COALESCE(p.gsc_impr,0) AS gsc_impr,
       COALESCE(p.bing_clicks,0) AS bing_clicks, COALESCE(p.bing_impr,0) AS bing_impr,
       l.links AS inbound
FROM urls u LEFT JOIN audits a ON a.url=u.url LEFT JOIN gsc g ON g.url=u.url LEFT JOIN triage t ON t.url=u.url
     LEFT JOIN page_equity e ON e.url=u.url LEFT JOIN perf p ON p.url=u.url LEFT JOIN inbound_links l ON l.url=u.url
     LEFT JOIN owner_state o ON o.url=u.url
WHERE u.site=? AND COALESCE(o.ignored,0)=0"""


def _blocker(r):
    if r["status"] is None:
        return None
    if r["status"] != 200:
        return f"answers HTTP {r['status']}"
    if r["hops"]:
        return "redirects"
    if r["noindex"]:
        return f"noindex ({r['noindex_src'] or 'source unknown'})"
    if not r["robots_google"]:
        return "robots.txt blocks Googlebot"
    if r["canonical_state"] == "other":
        return "canonical points to another page"
    return None


def _plan(r, state, blocker):
    """(reason, action, dependency, owner, fixability, risk)"""
    if blocker:
        if blocker.startswith("noindex"):
            return (f"{blocker}; it has search history", "Owner decides: if the noindex is not intentional, remove it; "
                    "an intentional noindex is kept", "the owner's decision (theme, Yoast or a snippet)", "owner", 1, 2)
        if blocker.startswith("answers") or blocker == "redirects":
            return (f"{blocker}; it has search history", "Restore the page, or redirect it to a page that answers the "
                    "same need (semantic equivalence)", "the owner's choice of target", "owner", 1, 2)
        if blocker.startswith("robots"):
            return (blocker, "Allow it in robots.txt if it should be found", "the owner's robots.txt", "owner", 1, 2)
        return (blocker, "Point the canonical to itself, or accept the consolidation", "the owner's SEO plugin settings",
                "owner", 1, 2)
    reason = {"crawled": "crawled, not indexed", "discovered": "discovered, not crawled",
              "unknown": "unknown to Google", "other": "excluded for another reason"}.get(state, state or "not inspected")
    if state == "crawled":
        return (reason, "Strengthen the page where it is thin or duplicated, add links from indexed pages, then "
                "re-inspect", "content work and the links queue", "engine", 3, 0)
    if state in ("discovered", "unknown"):
        return (reason, "Link it from indexed, crawled pages and keep it in the sitemap; re-inspect", "the links queue",
                "engine", 3, 0)
    return (reason, "Read Google's inspection detail and decide", "none", "owner", 0, 0)


def candidates(db, site, now=None):
    now = now or dt.datetime.now(UTC)
    out = []
    for r in db.execute(_SQL, (site,)).fetchall():
        state = state_of(r["coverage"], r["verdict"])
        blocker = _blocker(r)
        if state == "indexed" and not blocker:
            continue
        if state is None and not blocker:
            continue                                         # never inspected and no blocker: nothing known to fix
        hist_c, hist_i, links = r["eq_clicks"], r["eq_impr"], r["inbound"] or 0
        now_val = r["gsc_clicks"] + r["bing_clicks"]
        if not (hist_c >= 1 or hist_i >= KEEP_IMPR or links >= 1 or now_val >= 1):
            continue
        reason, action, dep, owner, fix, risk = _plan(r, state, blocker)
        if r["t_cause"]:
            reason += f" (diagnosis: {r['t_cause']})"
        insp, aud = parse_ts(r["inspected_at"]), parse_ts(r["checked_at"])
        stamps = [t for t in (insp, aud) if t]
        evidence_at = min(stamps) if stamps else None
        fresh = sum(1 for t in (insp, aud) if t and (now - t).days <= CONF_FRESH_DAYS)
        confidence = "high" if fresh == 2 else "medium" if fresh == 1 else "low"
        nxt = (insp + dt.timedelta(days=config.REINSPECT_DAYS.get(state or "other", 10))) if insp else now
        score = (10 * hist_c + hist_i / 50 + 5 * min(links, 20) + value_score(r) + fix - risk)
        out.append({"url": r["url"], "site": site, "reason": reason, "confidence": confidence,
                    "evidence_at": evidence_at.isoformat(timespec="seconds") if evidence_at else None,
                    "action": action, "dependency": dep, "owner": owner,
                    "next_check": nxt.isoformat(timespec="seconds"), "success": SUCCESS, "score": round(score, 2),
                    "state": state or "blocked", "hist_impr": hist_i})
    out.sort(key=lambda x: (-x["score"], x["url"]))
    for i, x in enumerate(out, 1):
        x["rank"] = i
    return out


def build(db, site, now=None):
    """Rebuild the site's recovery_items. -> the rows, best first."""
    rows = candidates(db, site, now)
    db.execute("DELETE FROM recovery_items WHERE site=?", (site,))
    stamp = now_iso()
    db.executemany("""INSERT INTO recovery_items(url, site, reason, confidence, evidence_at, action, dependency, owner,
                                                 next_check, success, score, rank, updated_at)
                      VALUES(:url, :site, :reason, :confidence, :evidence_at, :action, :dependency, :owner,
                             :next_check, :success, :score, :rank, :updated_at)""",
                   [dict(x, updated_at=stamp) for x in rows])
    db.commit()
    return rows


def due_urls(db, site, now=None):
    """Recovery URLs whose next check is due, best first (for the inspection order)."""
    now = (now or dt.datetime.now(UTC)).isoformat(timespec="seconds")
    try:
        return [r[0] for r in db.execute("SELECT url FROM recovery_items WHERE site=? AND next_check<=? ORDER BY rank",
                                         (site, now)).fetchall()]
    except Exception:
        return []


def interleave(rest, recovery, every=3):
    """One recovery URL in every `every` slots, the rest in their own order; nothing is lost or repeated."""
    rec = [u for u in recovery if u in set(rest)]
    others = [u for u in rest if u not in set(rec)]
    out, i, j = [], 0, 0
    while i < len(rec) or j < len(others):
        if i < len(rec) and (len(out) % every == 0 or j >= len(others)):
            out.append(rec[i])
            i += 1
        else:
            out.append(others[j])
            j += 1
    return out


def _bucket(x):
    h = x["hist_impr"]
    return (x["state"], 0 if h < 100 else 1 if h < 1000 else 2)


def cohort(db, site, n=10, seed="recovery-1", now=None, save=False):
    """Up to n treated URLs and n matched controls: same exclusion state and history bucket, paired by score, split by
    a hash of (seed, url). -> {'treated': [...], 'control': [...], 'unmatched': k}."""
    rows = [x for x in candidates(db, site, now) if x["owner"] == "engine" and x["confidence"] != "low"
            and x["state"] in ("crawled", "discovered", "unknown")]
    by = {}
    for x in rows:
        by.setdefault(_bucket(x), []).append(x)
    treated, control, unmatched = [], [], 0
    for _, xs in sorted(by.items(), key=lambda kv: -max(x["score"] for x in kv[1])):
        xs.sort(key=lambda x: -x["score"])
        for a, b in zip(xs[0::2], xs[1::2]):
            if len(treated) >= n:
                break
            flip = int(hashlib.sha1(f"{seed}|{a['url']}|{b['url']}".encode()).hexdigest(), 16) % 2
            t, c = (a, b) if flip == 0 else (b, a)
            treated.append(t["url"])
            control.append(c["url"])
        unmatched += len(xs) % 2
    if save:                     # arms named as holdout.py measures them: share indexed per arm, lift, p-value
        since = now_iso()
        state = {x["url"]: x["state"] for x in rows}
        db.executemany("INSERT OR IGNORE INTO experiment(kind, site, url, arm, since, state) VALUES('recovery_cohort',?,?,?,?,?)",
                       [(site, u, "treat", since, state[u]) for u in treated]
                       + [(site, u, "hold", since, state[u]) for u in control])
        db.commit()
    return {"site": site, "seed": seed, "treated": treated, "control": control, "unmatched": unmatched}
