# -*- coding: utf-8 -*-
"""Recovery: is each engine still showing this site at all, and if it has stopped, what to do with every page.

Two questions the rest of the engine did not answer:

1. Visibility. The traffic verdicts compare the latest 28 days with the 28 before. A site that collapsed months ago
   reads as "stable" on that test (stable at almost zero), and a site Google has dropped keeps getting
   submissions, request lists and link work that cannot help it. This compares the latest 14 days of impressions
   with the site's own reference level over the past ~13 months (the 80th percentile of its 28-day averages, last six
   weeks left out), and finds the date of the biggest step down. A collapse makes the site's first priority "rule out a
   manual action, then cut and fix", not "submit more".

2. Prune plan. When Google judges a whole site (most pages crawled or discovered but not indexed, or visibility
   collapsed), the lever is fewer, better pages. Every indexable post and page gets one decision with its evidence:
     keep      earns clicks or real impressions on either engine, or is the home page / a hub
     fix       has search demand but carries a trust or thin-content flag: keep the URL, fix the page
     merge     a near-duplicate of a stronger page on the site: move anything unique, then 301 to it
     redirect  no search value, but other sites link to it (Bing's inbound-link report): 301 to the closest page
     noindex   no clicks and next to no impressions on either engine, published long enough to have earned them, and
               thin, flagged, or left out of Google's index: noindex it (reversible) and drop it from the sitemap
     review    none of the rules above decide it: the owner's call
   Nothing here edits a site. The plan is evidence for the owner, applied one batch at a time.
"""
import datetime as dt
import html
import itertools
import re
from collections import Counter, defaultdict
from urllib.parse import quote, urlsplit

from . import memo, noindex_guard
from .triage import BLOCKERS, clean_title, tokens
from .util import days_since

RECENT_DAYS = 14
GUARD_DAYS = 42                 # the reference level leaves out the latest six weeks
REF_DAYS = 400
REF_PCTL = 0.8
MIN_REF_DAILY = 10              # impressions/day the reference must reach before a drop can be judged
COLLAPSED, SEVERE, DECLINING = 0.2, 0.5, 0.8
STEP_WINDOW = 14

KEEP_IMPR = 100                 # impressions on either engine that count as real search demand
DEMAND_IMPR = 20                # ... and that count as some demand (fix instead of prune)
MIN_AGE_DAYS = 120              # a page younger than this has not had time to earn impressions: never pruned
HUB_KINDS = {"category", "tag", "taxonomy", "author", "archive"}
NOT_INDEXED = {"CRAWLED_NOT_INDEXED", "DISCOVERED_NOT_INDEXED", "UNKNOWN_TO_GOOGLE", "GOOGLE_PICKED_OTHER"}
DECISIONS = ("keep", "fix", "merge", "redirect", "noindex", "review")
ENGINE = {"google": "Google", "bing": "Bing"}
VIS_STATES = ("collapsed", "severe_drop", "declining", "stable", "growing", "never_visible", "too_little_data")


# ---------------------------------------------------------------- visibility

def _daily(db, site, src):
    rows = db.execute("SELECT day, impr, clicks FROM traffic_daily WHERE site=? AND src=? ORDER BY day", (site, src)).fetchall()
    if not rows:
        return []
    first, last = dt.date.fromisoformat(rows[0][0]), dt.date.fromisoformat(rows[-1][0])
    have = {r[0]: (r[1] or 0, r[2] or 0) for r in rows}
    out, d = [], first
    while d <= last:                   # days an engine did not report are days with no impressions
        out.append((d.isoformat(), *have.get(d.isoformat(), (0, 0))))
        d += dt.timedelta(days=1)
    return out


def _pctl(xs, p):
    xs = sorted(xs)
    if not xs:
        return 0.0
    k = (len(xs) - 1) * p
    lo = int(k)
    hi = min(lo + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def _mean(xs):
    return sum(xs) / len(xs) if xs else 0.0


def step_down(series, window=STEP_WINDOW, lookback=240):
    """The day the biggest sustained fall began: the split point where the mean of the `window` days before it most
    exceeds the mean of the `window` days after it (relative). None when nothing fell."""
    impr = [x[1] for x in series]
    best = None
    start = max(window, len(impr) - lookback)
    for i in range(start, len(impr) - window + 1):
        before, after = _mean(impr[i - window:i]), _mean(impr[i:i + window])
        if before <= 0:
            continue
        drop = (before - after) / before
        if best is None or drop > best[0]:
            best = (drop, i, before, after)
    if not best or best[0] < 0.4:
        return None
    drop, i, before, after = best
    return {"day": series[i][0], "before": round(before, 1), "after": round(after, 1), "drop": round(drop, 3)}


def engine_visibility(series, min_ref=MIN_REF_DAILY):
    """Visibility verdict for one engine's daily (day, impressions, clicks) series."""
    if len(series) < GUARD_DAYS + 28:
        return {"state": "too_little_data", "days": len(series)}
    recent = series[-RECENT_DAYS:]
    ref_part = series[-REF_DAYS:-GUARD_DAYS]
    means = [_mean([x[1] for x in ref_part[i:i + 28]]) for i in range(0, max(1, len(ref_part) - 27))]
    ref = _pctl(means, REF_PCTL)
    now_i, now_c = _mean([x[1] for x in recent]), _mean([x[2] for x in recent])
    out = {"days": len(series), "end": series[-1][0], "recent_impr_per_day": round(now_i, 1),
           "recent_clicks_per_day": round(now_c, 2), "ref_impr_per_day": round(ref, 1),
           "ratio": round(now_i / ref, 3) if ref else None, "step": step_down(series)}
    if ref < min_ref:
        out["state"] = "never_visible" if now_i < min_ref else "growing"
    elif now_i / ref < COLLAPSED:
        out["state"] = "collapsed"
    elif now_i / ref < SEVERE:
        out["state"] = "severe_drop"
    elif now_i / ref < DECLINING:
        out["state"] = "declining"
    else:
        out["state"] = "growing" if now_i / ref > 1.25 else "stable"
    return out


def page_breadth(db, site):
    """How many pages Google showed at all in the last 90 days vs the last 14 (Search Analytics by page)."""
    r = db.execute("""SELECT SUM(CASE WHEN gsc_impr > 0 THEN 1 ELSE 0 END), SUM(CASE WHEN gsc_recent_impr > 0 THEN 1 ELSE 0 END)
                      FROM perf WHERE site=? AND gsc_at IS NOT NULL""", (site,)).fetchone()
    return {"pages_90d": r[0] or 0, "pages_14d": r[1] or 0}


def console_links(prop):
    if not prop:
        return {}
    rid = quote(prop, safe="")
    return {"manual_actions": f"https://search.google.com/search-console/manual-actions?resource_id={rid}",
            "security_issues": f"https://search.google.com/search-console/security-issues?resource_id={rid}",
            "pages_report": f"https://search.google.com/search-console/index?resource_id={rid}"}


def visibility(db, site, meta=None, counts=None):
    """{google, bing: engine verdict, breadth, links, state (the worse of the two that can be judged), headline, steps}."""
    meta = meta or {}
    out = {src: engine_visibility(_daily(db, site, src)) for src in ENGINE}
    out["breadth"] = page_breadth(db, site)
    out["links"] = console_links(meta.get("gsc_property"))
    rank = {"collapsed": 0, "severe_drop": 1, "declining": 2, "stable": 3, "growing": 4, "never_visible": 5, "too_little_data": 6}
    judged = [(rank[out[s]["state"]], s) for s in ENGINE if out[s]["state"] in rank]
    worst = min(judged)[1] if judged else None
    out["state"] = out[worst]["state"] if worst else "too_little_data"
    out["engine"] = worst
    out["headline"], out["steps"] = _advice(site, out, counts or Counter())
    return out


def times_a_day(n):
    """'once a day', 'N times a day' or 'less than once a day' for an average per day."""
    k = round(n or 0)
    return "less than once a day" if k < 1 else "once a day" if k == 1 else f"{k:,} times a day"


def _advice(site, v, counts):
    g, b = v["google"], v["bing"]
    bits, steps = [], []
    for src, e in (("google", g), ("bing", b)):
        if e["state"] in ("collapsed", "severe_drop", "declining"):
            step = e.get("step")
            when = (f"; the biggest step down began around {step['day']} ({step['before']:.0f} to {step['after']:.0f} impressions/day)"
                    if step else "; a gradual slide, no single step")
            bits.append(f"{ENGINE[src]} now shows the site {times_a_day(e['recent_impr_per_day'])} against its usual "
                        f"{e['ref_impr_per_day']:,.0f} ({e['ratio']:.0%} of normal){when}")
    br = v["breadth"]
    if g["state"] in ("collapsed", "severe_drop") and br["pages_90d"]:
        bits.append(f"pages Google showed at all: {br['pages_14d']} in the last 14 days against {br['pages_90d']} in 90 days")
    if not bits:
        return "", []
    links = v["links"]
    if g["state"] in ("collapsed", "severe_drop"):
        steps.append({"what": "Rule out a manual action and a security issue in Search Console (no API reports either; it takes one minute).",
                      "href": links.get("manual_actions"), "cta": "Manual actions"})
        steps.append({"what": "Check Search Console's Page indexing report for a jump in 'Excluded by noindex', 'Blocked by robots.txt', "
                              "'Server error (5xx)' or 'Duplicate, Google chose different canonical' starting near the step date: "
                              "a technical block shows there, a quality judgment does not.",
                      "href": links.get("pages_report"), "cta": "Page indexing"})
        blocked = sum(n for k, n in counts.items() if k in BLOCKERS)
        total = sum(counts.values())
        if total and blocked / total >= 0.2:
            steps.append({"what": f"{blocked} of {total} known URLs on this site are blocked right now (noindex, redirect, canonical "
                                  "elsewhere, robots or errors). Check that this is intended before anything else."})
        steps.append({"what": "If neither shows a cause, a site-wide quality judgment is one hypothesis, not a finding: traffic alone cannot "
                              "prove it (lost rankings, seasonality or a tracking break look the same). Compare Search Console's "
                              "Page indexing counts before and after the step date, fix the flagged pages that still earn "
                              "impressions first, and treat the prune plan's 'review' rows as investigations.", "href": f"#/recovery?site={site}", "cta": "Prune plan"})
    elif b["state"] in ("collapsed", "severe_drop"):
        steps.append({"what": "Open Bing Webmaster Tools > Site Explorer and URL Inspection for a sample of lost pages; check Bing's crawl "
                              "report (Revival page) for robots blocks or server errors around the step date.",
                      "href": "https://www.bing.com/webmasters", "cta": "Bing Webmaster"})
    return ". ".join(b[0].upper() + b[1:] for b in bits) + ".", steps


# ---------------------------------------------------------------- template artifacts (scaled-content signals)

HEADING = re.compile(r"<h([2-4])[^>]*>(.*?)</h\1>", re.I | re.S)
TAG = re.compile(r"<[^>]+>")
# Text an automated pipeline leaves behind and a reader should never see.
# High precision only: phrases that never belong in a published article. (No "placeholder" or "{{...}}": a prompt site
# uses both legitimately.)
LEFTOVERS = re.compile(r"wordpress media library|image generation failed|as an ai language model|\[insert [^\]]{1,40}\]|"
                       r"lorem ipsum dolor|\[(?:image|citation|source) needed\]", re.I)
BOILER_SHARE, BOILER_MIN = 0.25, 5    # a heading on this share of posts (and at least this many) is site boilerplate
NUMBERED_RUN = 3                      # this many headings on one page that differ only by a number are a template...
NUMBERED_MIN_WORDS = 4                # ... when they say more than "Week N" or "Day N workout" (training plans are fine)
NUMBERED_SAME_TEXT = 0.8              # ... and carry near-identical text under every heading (mean pairwise overlap)
SHINGLE = 5                           # words per shingle when texts are compared
# Section names every editor uses on many posts; repeating them is normal, not scaffolding.
GENERIC = {"faq", "faqs", "frequently asked questions", "conclusion", "final thoughts", "key takeaways", "table of contents",
           "summary", "related posts", "related articles", "references", "sources", "introduction", "overview",
           "pros and cons", "bottom line", "the bottom line", "verdict", "our verdict", "about the author", "you may also like",
           "further reading", "takeaways", "what you need", "how we chose", "methodology", "disclaimer", "wrap-up", "wrapping up",
           "next steps", "pros", "cons", "specs", "specifications", "comments", "share this", "in this article"}


def _text(fragment):
    return re.sub(r"\s+", " ", html.unescape(TAG.sub(" ", fragment or ""))).strip()


def _shape(heading):
    return re.sub(r"#?\d+", "#", heading.lower())


def shingles(text):
    """Every run of SHINGLE consecutive words of a text (a shorter text is one shingle), as a set."""
    w = re.findall(r"[a-z0-9]+", text.lower())
    if len(w) <= SHINGLE:
        return {tuple(w)} if w else set()
    return set(zip(*(w[i:] for i in range(SHINGLE))))


def overlap(a, b):
    """Shared shingles over the smaller set: 1.0 when one text is contained in the other."""
    return len(a & b) / max(1, min(len(a), len(b))) if a and b else 0.0


def numbered_templates(items):
    """items: [(heading, shingle set of the text under it)]. Returns {shape: count} for every run of NUMBERED_RUN+
    headings that differ only by a number, say more than "Week N", and carry near-identical text under each heading
    ("Use-case notes for ASICS Gel-Nimbus 27 review #1" ... "#7", "Example 8: adjust slowly and observe clearly").
    Content numbered by its subject has its own text under each heading and is not a template ("The Meaning of
    Birthday Number 1" ... "7", "What are the 3/4/5 C's of content marketing?"): on 27 Nov 2026 the heading-only rule
    cut such sections on three posts, which were restored. On the portfolio's 3,324 posts the texts of real numbered
    content overlap 0.48 at most, and template runs 0.98 or more."""
    groups = defaultdict(list)
    for heading, sh in items:
        if re.search(r"\d", heading):
            groups[_shape(heading)].append(sh)
    out = {}
    for shape, shs in groups.items():
        if len(shs) < NUMBERED_RUN or len(re.findall(r"[a-z]+", shape)) < NUMBERED_MIN_WORDS:
            continue
        pairs = list(itertools.combinations(shs, 2))
        if sum(overlap(a, b) for a, b in pairs) / len(pairs) >= NUMBERED_SAME_TEXT:
            out[shape] = len(shs)
    return out


POST_SCAN_VERSION = "post-scan-2"     # change it whenever post_scan (or a pattern it uses) changes: cached scans are redone


def post_scan(text):
    """What one post's content shows by itself: {"heads": its h2-h4 headings, "found": numbered-template and leftover
    findings}. Depends on nothing but the text, so engine/memo.py keeps it until the post changes."""
    ms = list(HEADING.finditer(text))
    hs, numbered = [], []
    for i, m in enumerate(ms):
        h = _text(m.group(2))
        if not 3 <= len(h) <= 160:
            continue
        hs.append(h)
        if re.search(r"\d", h):
            end = ms[i + 1].start() if i + 1 < len(ms) else len(text)
            numbered.append((h, shingles(_text(text[m.end():end]))))
    found = []
    for shape, n in numbered_templates(numbered).items():
        found.append(f"{n} headings follow one numbered template (“{shape.replace('#', 'N')}”)")
    for x in hs:
        if LEFTOVERS.search(x):
            found.append(f"automation leftover in a heading: “{x[:90]}”")
    body = _text(text)
    m = LEFTOVERS.search(body)
    if m and not any("leftover" in f for f in found):
        found.append(f"automation leftover in the text: “…{body[max(0, m.start() - 30):m.end() + 40].strip()}…”")
    return {"heads": hs, "found": found}


def template_scan(db, site):
    """Scaled-content signals in the stored WordPress content: headings repeated on a large share of the site's posts,
    runs of headings that differ only by a number ("... #1", "... #2", ...), and text an automated pipeline left behind.
    Returns {"pages": {url: [findings]}, "boilerplate": [(heading, posts)], "scanned": n}. Read-only on the sites; each
    post is read once and again only after it changes (engine/memo.py)."""
    heads, found = {}, defaultdict(list)
    for url, scan in memo.per_post(db, site, "post_scan", POST_SCAN_VERSION, post_scan).items():
        heads[url] = scan["heads"]
        if scan["found"]:
            found[url].extend(scan["found"])
    n = len(heads)
    norm_h = lambda x: re.sub(r"[^\w\s&-]", "", x.lower()).strip()  # noqa: E731
    per = Counter(h for hs in heads.values() for h in {norm_h(x) for x in hs})
    floor = max(BOILER_MIN, BOILER_SHARE * n)
    boiler = sorted(((h, k) for h, k in per.items() if k >= floor and h not in GENERIC
                     and len(re.findall(r"[^\W\d_]{3,}", h)) >= 2),
                    key=lambda x: (-x[1], x[0]))             # ties in a fixed order: two runs on the same data agree
    bset = {h for h, _ in boiler}
    for url, hs in heads.items():
        mine = sorted({norm_h(x) for x in hs} & bset)
        if len(mine) >= 2:
            found[url].append(f"{len(mine)} headings repeated across the site (“{mine[0][:60]}”, …)")
    return {"pages": {u: f for u, f in found.items() if f}, "boilerplate": boiler[:15], "scanned": n}


def template_message(scan):
    """Site-level diagnosis line, or None."""
    if not scan or not scan["scanned"]:
        return None
    k = len(scan["pages"])
    if k < max(3, 0.1 * scan["scanned"]):
        return None
    top = "; ".join(f"“{h[:50]}” on {n}" for h, n in scan["boilerplate"][:3])
    return ("site", f"{k} of {scan['scanned']} posts carry signs of templated, automated content (flag TEMPLATE_ARTIFACT): numbered "
                    "template headings, pipeline leftovers or the same headings repeated across posts"
                    + (f" ({top})" if top else "") + ". This is what Google's scaled-content policy targets. Remove the "
                    "leftovers and the repeated scaffolding, worst pages first; never replace them with invented detail.")


# ---------------------------------------------------------------- prune plan

def _closest(url, title, candidates, min_shared=2):
    """The most related page among candidates (url, title, strength) by shared title words; None when fewer than
    min_shared words are shared."""
    mine = tokens(clean_title(title))
    best = None
    for u, t, strength in candidates:
        if u == url:
            continue
        shared = len(mine & tokens(clean_title(t)))
        if shared >= min_shared and (best is None or (shared, strength) > best[0]):
            best = ((shared, strength), u, t)
    return (best[1], best[2]) if best else (None, None)


def _home(url):
    return urlsplit(url).path in ("", "/")


# ---------------------------------------------------------------- evidence states (unknown means investigate)

PERF_FRESH_DAYS = 7             # search performance older than this cannot back a destructive decision
INBOUND_FRESH_DAYS = 21         # Bing's link report is read weekly; three missed weeks make it stale
EQUITY_FRESH_DAYS = 21          # equity.STALE_DAYS: the weekly 16-month snapshot, three missed weeks make it stale
AUDIT_FRESH_DAYS = 8            # the page itself must have been read this recently before a rule is written
REDIRECT_MIN_SHARED = 3         # title words a redirect target must share: a redirect must lead to the same subject
EQUITY_KEEP_CLICKS = 1          # any click in the 16-month history makes a page a historical winner


def _age_state(stamp, fresh_days):
    if not stamp:
        return "unknown"
    age = days_since(stamp)
    return "unknown" if age is None else ("stale" if age > fresh_days else "known")


def site_evidence(db, site):
    """{perf_google, perf_bing, trend, inbound, equity: 'known'|'stale'|'partial'|'unknown', at: {...}} for the site's
    sources. A source's time is that of its last complete read: every row a performance pull stores carries the pull's
    time, so MAX(gsc_at) is the last successful Google pull (absent rows of a fresh pull are true zeros)."""
    r = db.execute("SELECT MAX(gsc_at), MAX(bing_at) FROM perf WHERE site=?", (site,)).fetchone()
    t = db.execute("SELECT MAX(at) FROM page_trend WHERE site=?", (site,)).fetchone()
    inb = db.execute("SELECT MAX(at) FROM inbound_links WHERE site=?", (site,)).fetchone()
    from . import store
    meta = store.get_meta(db, site)
    try:
        eq = db.execute("SELECT at FROM equity_snapshots WHERE site=? AND status='current' ORDER BY id DESC LIMIT 1",
                        (site,)).fetchone()
    except Exception:                                 # a database from before equity snapshots
        eq = None
    inbound = _age_state(inb[0], INBOUND_FRESH_DAYS)
    if inbound == "known" and meta.get("inbound_complete") is not True:
        inbound = "partial"                           # capped at INBOUND_MAX_PAGES, or read before completeness was kept
    return {"perf_google": _age_state(r[0], PERF_FRESH_DAYS), "perf_bing": _age_state(r[1], PERF_FRESH_DAYS),
            "trend": _age_state(t[0], PERF_FRESH_DAYS), "inbound": inbound,
            # A current snapshot is the last complete 16-month answer; three missed weekly refreshes make it stale
            # (a page that lost its history since then would read as never having had any).
            "equity": _age_state(eq["at"], EQUITY_FRESH_DAYS) if eq is not None else "unknown",
            "at": {"perf_google": r[0], "perf_bing": r[1], "trend": t[0], "inbound": inb[0], "equity": eq["at"] if eq else None}}


def _missing(ev, need):
    return [k for k in need if ev.get(k) != "known"]


SEARCH_SOURCES = ("perf_google", "perf_bing", "trend", "equity")


def prune_plan(db, site, buckets, dups, inbound=None, artifacts=None):
    """One decision per indexable URL of the site, with the evidence behind it. buckets: {url: (bucket, flags)} from triage;
    dups: {url: (other, overlap)}; inbound: {url: external inbound links} or None when unknown."""
    # A missing perf/trend/equity row is a true zero only while the site's source is known (fresh, complete): see
    # site_evidence. Otherwise the decision below is 'review' (investigate), never a destructive one.
    sev = site_evidence(db, site)
    rows = db.execute("""SELECT u.url, u.kind, u.lastmod, u.first_seen, u.published, a.title, a.words,
                                COALESCE(p.gsc_clicks, 0) AS gc, COALESCE(p.gsc_impr, 0) AS gi,
                                COALESCE(p.bing_clicks, 0) AS bc, COALESCE(p.bing_impr, 0) AS bi,
                                COALESCE(t.g_prev, 0) + COALESCE(t.b_prev, 0) AS prev_clicks,
                                COALESCE(e.clicks, 0) AS hist_clicks, COALESCE(e.impr, 0) AS hist_impr
                         FROM urls u LEFT JOIN audits a ON a.url=u.url LEFT JOIN perf p ON p.url=u.url
                         LEFT JOIN page_trend t ON t.url=u.url LEFT JOIN page_equity e ON e.url=u.url
                         WHERE u.site=?""", (site,)).fetchall()
    live = [r for r in rows if r["url"] in buckets and buckets[r["url"]][0] not in BLOCKERS
            and "IGNORED" not in buckets[r["url"]][1]]
    strength = {r["url"]: 5 * (r["gc"] + r["bc"]) + 0.05 * (r["gi"] + r["bi"]) for r in live}
    indexed = [(r["url"], r["title"] or "", strength[r["url"]]) for r in live
               if buckets[r["url"]][0] == "INDEXED" or r["gc"] + r["bc"] > 0]
    out, guard = [], None
    for r in live:
        url = r["url"]
        bucket, flags = buckets[url]
        flags = set(flags) | ({"TEMPLATE_ARTIFACT"} if (artifacts or {}).get(url) else set())
        clicks, impr = r["gc"] + r["bc"] + r["prev_clicks"], max(r["gi"], 0) + max(r["bi"], 0)
        age = days_since(r["published"] or r["first_seen"])
        # Bing's report lists only pages that have links: once it has been read completely, a page missing from it has
        # none. A partial or stale report says nothing about a page it does not list.
        listed = (inbound or {}).get(url)
        inbound_state = sev["inbound"] if inbound is not None else "unknown"
        links = listed if listed is not None else (0 if inbound_state == "known" else None)
        ev = {"url": url, "title": r["title"] or "", "kind": r["kind"] or "", "bucket": bucket, "flags": ",".join(sorted(flags)),
              "google_clicks_90d": r["gc"], "google_impr_90d": r["gi"], "bing_clicks": r["bc"], "bing_impr": r["bi"],
              "words": r["words"] or 0, "age_days": round(age) if age is not None else None,
              "inbound_links": links if inbound is not None else None,
              "artifacts": (artifacts or {}).get(url, [])[:3],
              "hist_clicks": r["hist_clicks"], "hist_impr": r["hist_impr"],
              "evidence": {**{k: sev[k] for k in SEARCH_SOURCES}, "inbound": inbound_state,
                           "age": "known" if age is not None else "unknown"},
              "evidence_at": sev["at"]}
        missing = _missing(ev["evidence"], SEARCH_SOURCES + ("age",))
        ev["evidence_complete"] = not missing
        dup = dups.get(url)
        quality_flags = flags & {"TRUST_RISK", "THIN", "SOFT_404", "NEAR_DUPLICATE", "TEMPLATE_ARTIFACT"}
        if _home(url) or (r["kind"] or "") in HUB_KINDS:
            d, why = "keep", "Home page or hub: it carries the site's structure."
        elif r["hist_clicks"] >= EQUITY_KEEP_CLICKS or r["hist_impr"] >= KEEP_IMPR:
            d, why = ("fix" if quality_flags - {"NEAR_DUPLICATE"} else "keep"), (
                f"Earned {r['hist_clicks']} clicks and {r['hist_impr']:,} impressions on Google over the last 16 months: "
                "a historical winner. Recover it; never prune it.")
        elif missing:
            d, why = "review", (f"Investigate before deciding: {', '.join(m.replace('_', ' ') for m in missing)} "
                                "unknown or out of date, and unknown is not zero.")
        elif clicks > 0 or impr >= KEEP_IMPR:
            if quality_flags - {"NEAR_DUPLICATE"}:
                d, why = "fix", (f"Earns search traffic ({clicks} clicks, {impr:,} impressions) but is flagged "
                                 f"{', '.join(sorted(quality_flags - {'NEAR_DUPLICATE'})).lower().replace('_', ' ')}: fix this page first, "
                                 "it is one Google still shows.")
            else:
                d, why = "keep", f"Earns search traffic: {clicks} clicks, {impr:,} impressions."
        elif dup and strength.get(dup[0], -1) >= strength[url] and dup[0] in strength:
            d, why = "merge", (f"Shares about {dup[1]:.0%} of its main text with a page that is as strong or stronger. Move anything "
                               "unique into that page, then 301 this URL to it.")
            ev["target"] = dup[0]
        elif impr >= DEMAND_IMPR and quality_flags:
            d, why = "fix", (f"Some search demand ({impr} impressions, no clicks) and flagged "
                             f"{', '.join(sorted(quality_flags)).lower().replace('_', ' ')}: fix it before deciding.")
        elif age is not None and age < MIN_AGE_DAYS:
            d, why = "review", f"Only {age:.0f} days old: too new to judge by search data."
        elif impr < DEMAND_IMPR and (quality_flags or bucket in NOT_INDEXED):
            reason = ([f"Google: {bucket.replace('_', ' ').lower()}"] if bucket in NOT_INDEXED else []) + \
                     [f.replace("_", " ").lower() for f in sorted(quality_flags)]
            if links is None:
                d, why = "review", (f"No search value (0 clicks, {impr} impressions; {', '.join(reason)}), but Bing's "
                                    f"inbound-link report is {inbound_state}: investigate links before noindexing.")
            elif links:
                tgt, tt = _closest(url, r["title"], indexed, REDIRECT_MIN_SHARED)
                d = "redirect" if tgt else "review"
                why = (f"No search value (0 clicks, {impr} impressions; {', '.join(reason)}) but {links} external links point at it. "
                       + ("301 it to the closest page Google shows, so the links keep counting." if tgt else
                          "No closely related indexed page to redirect to: decide by hand."))
                if tgt:
                    ev["target"] = tgt
            else:
                d, why = "noindex", (f"No search value on either engine (0 clicks, {impr} impressions) and {', '.join(reason)}. "
                                     "Noindex it (reversible) so Google judges the site by its better pages.")
        else:
            d, why = "review", (f"No clicks and {impr} impressions, but nothing else counts against it"
                                f"{' (indexed by Google)' if bucket == 'INDEXED' else ''}. Owner's call: improve, merge or keep.")
        if d in ("noindex", "redirect", "merge"):
            # Trust and utility pages and pages in the site navigation are never pruned (noindex incident, Dec 2026).
            guard = guard or noindex_guard.Context(db)
            held = noindex_guard.page_reasons(db, site, url, "redirect", guard, r["kind"] or "", r["title"] or "")
            if held:
                d, why = "keep", f"Never pruned: {'; '.join(held)}."
                ev.pop("target", None)
        out.append({**ev, "decision": d, "why": why})
    order = {d: i for i, d in enumerate(("fix", "noindex", "merge", "redirect", "review", "keep"))}
    out.sort(key=lambda x: (order[x["decision"]], -(x["google_impr_90d"] + x["bing_impr"]), x["url"]))
    return out


def revalidate(db, item):
    """Why an approved noindex or redirect must not be written now (evidence changed since it was proposed), or None.
    Checked immediately before execution, from the database as it is now."""
    url, site, action = item["url"], item["site"], item.get("action")
    sev = site_evidence(db, site)
    missing = _missing(sev, SEARCH_SOURCES)
    if missing:
        return f"search data not current ({', '.join(m.replace('_', ' ') for m in missing)})"
    if _home(url):
        return "it is the home page"
    u = db.execute("SELECT kind, first_seen, published FROM urls WHERE url=?", (url,)).fetchone()
    if u is None:
        return "no longer a known page of the site"
    if (u["kind"] or "") in HUB_KINDS:
        return "it is a hub page"
    age = days_since(u["published"] or u["first_seen"])
    if age is None or age < MIN_AGE_DAYS:
        return "its age is unknown or under 120 days"
    p = db.execute("SELECT gsc_clicks, gsc_impr, bing_clicks, bing_impr FROM perf WHERE url=?", (url,)).fetchone()
    if p is not None and ((p["gsc_clicks"] or 0) + (p["bing_clicks"] or 0)) > 0:
        return "it has search clicks now"
    if p is not None and ((p["gsc_impr"] or 0) + (p["bing_impr"] or 0)) >= DEMAND_IMPR:
        return "it has search impressions now"
    t = db.execute("SELECT COALESCE(g_prev,0) + COALESCE(b_prev,0) FROM page_trend WHERE url=?", (url,)).fetchone()
    if t is not None and t[0]:
        return "it had clicks in the previous period"
    e = db.execute("SELECT clicks, impr FROM page_equity WHERE url=?", (url,)).fetchone()
    if e is not None and ((e["clicks"] or 0) >= EQUITY_KEEP_CLICKS or (e["impr"] or 0) >= KEEP_IMPR):
        return "it earned Google clicks or impressions in the last 16 months"
    a = db.execute("SELECT checked_at, status, noindex, canonical_state, hops FROM audits WHERE url=?", (url,)).fetchone()
    if a is None or _age_state(a["checked_at"], AUDIT_FRESH_DAYS) != "known":
        return "the page has not been read recently"
    if a["status"] != 200 or a["hops"]:
        return f"the page answers {a['status']}{' with a redirect' if a['hops'] else ''}"
    if a["noindex"]:
        return "the page is already noindex (intentional or not: left as it is)"
    if a["canonical_state"] != "self":
        return f"its canonical is '{a['canonical_state'] or 'unknown'}', not the page itself"
    tr = db.execute("SELECT bucket, flags FROM triage WHERE url=?", (url,)).fetchone()
    if tr is None:
        return "no current triage verdict"
    if tr["bucket"] == "INDEXED" and not (set((tr["flags"] or "").split(",")) & {"THIN", "TRUST_RISK", "SOFT_404",
                                                                              "NEAR_DUPLICATE", "TEMPLATE_ARTIFACT"}):
        return "Google has indexed it and nothing flags it"
    if db.execute("SELECT 1 FROM link_ops WHERE target=? AND status='applied' LIMIT 1", (url,)).fetchone():
        return "the engine linked to it"
    own = db.execute("SELECT ignored FROM owner_state WHERE url=?", (url,)).fetchone()
    if own is not None and own["ignored"]:
        return "the owner marked it to be left alone"
    links = db.execute("SELECT links FROM inbound_links WHERE url=?", (url,)).fetchone()
    if action == "noindex":
        if sev["inbound"] != "known":
            return f"Bing's inbound-link report is {sev['inbound']}"
        if links is not None and links["links"]:
            return f"{links['links']} links from other sites point at it now"
    elif action == "redirect":
        target = item.get("target")
        ta = db.execute("SELECT status, noindex, canonical_state, hops, title FROM audits WHERE url=?", (target,)).fetchone() \
            if target else None
        if ta is None or ta["status"] != 200 or ta["noindex"] or ta["hops"] or ta["canonical_state"] != "self":
            return "the redirect target is not a live, indexable page"
        mine = db.execute("SELECT title FROM audits WHERE url=?", (url,)).fetchone()
        if len(tokens(clean_title((mine or {"title": ""})["title"] or "")) & tokens(clean_title(ta["title"] or ""))) \
                < REDIRECT_MIN_SHARED:
            return "the redirect target is not about the same subject"
    else:
        return f"unknown action {action}"
    # The noindex guard (engine/noindex_guard.py): trust/utility and navigation pages, sites at or over 50% indexed,
    # any click, 20+ impressions, inbound links, and any source missing for the site.
    held = noindex_guard.check(db, site, url, action)
    if held:
        return "; ".join(held)
    return None


def summarize(plan):
    c = Counter(x["decision"] for x in plan)
    return {d: c.get(d, 0) for d in DECISIONS}


def needs_recovery(vis, diagnosis):
    """A site needs the prune plan when Google's visibility collapsed or fell hard, or triage judged the whole site."""
    if (vis or {}).get("google", {}).get("state") in ("collapsed", "severe_drop"):
        return True
    return any(k == "site" and "judgment about the whole site" in m for k, m in diagnosis or [])


def inbound_links(db, site):
    """{url: external links} from Bing's inbound-link report, or None when it has never been read for this site."""
    rows = db.execute("SELECT url, links FROM inbound_links WHERE site=?", (site,)).fetchall()
    return {r[0]: r[1] for r in rows} if rows else None


def analyze(db, site, res):
    vis = visibility(db, site, res.get("meta"), res.get("counts"))
    scan = template_scan(db, site)
    inbound = inbound_links(db, site)
    plan = prune_plan(db, site, res["buckets"], res.get("dups") or {}, inbound, scan["pages"])
    msg = template_message(scan)
    if msg and msg not in res.get("diagnosis", []):
        res.setdefault("diagnosis", []).insert(0, msg)
    return {"visibility": vis, "active": needs_recovery(vis, res.get("diagnosis")) or bool(msg), "plan": plan,
            "totals": summarize(plan), "inbound_known": inbound is not None,
            "templates": {"pages": len(scan["pages"]), "scanned": scan["scanned"], "boilerplate": scan["boilerplate"][:10]}}


def site_summary(rec):
    if not rec:
        return None
    v = rec["visibility"]
    return {"state": v["state"], "engine": v.get("engine"), "headline": v["headline"], "steps": v["steps"], "links": v["links"],
            "google": v["google"], "bing": v["bing"], "breadth": v["breadth"], "active": rec["active"], "totals": rec["totals"],
            "inbound_known": rec["inbound_known"], "templates": rec.get("templates")}
