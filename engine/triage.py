# -*- coding: utf-8 -*-
"""Stage 5 - decide, per URL, why it is not indexed and the one thing that would change that.

Combines the live audit, Google's own verdict (URL Inspection or Search impressions), Bing
traffic and crawl status, the internal link graph and near-duplicate detection. Also produces:
  * a site-level diagnosis (is this a discovery problem or a site-wide quality judgment?),
  * an internal-link plan: which already-indexed, related pages should link to each stuck page,
  * a short daily queue for the manual "Request indexing" button, limited to URLs where a
    request can actually help.
Read-only. It recommends; it never edits a site.
"""
import datetime as dt
import json
import math
import re
from collections import Counter, defaultdict

from . import cannibal, config, store
from . import graph as site_graph
from .google import state_of
from .util import days_since, log, now_iso, parse_ts

STOP = set("""a an the and or but of to in on for with at by from as is are be was were it its this that these those your you
our we i my me how what why when where which who whom vs versus best top guide complete ultimate tips ways things
review reviews new 2023 2024 2025 2026 2027 can do does should will get make using use into about more most than
need know every all any one two three five ten simple easy quick really actually here there their them they""".split())
STALE_STATES = ("noindex", "redirect", "not found", "404", "soft 404", "blocked", "server error", "5xx", "redirect error")
MANUAL_ORDER = ["GOOGLE_STALE", "UNKNOWN_TO_GOOGLE", "DISCOVERED_NOT_INDEXED", "CRAWLED_NOT_INDEXED"]
SOFT404 = re.compile(r"\b(page not found|not found|404|nothing found|no results)\b", re.I)
BLOCKERS = {"FETCH_FAILED", "BROKEN", "SERVER_ERROR", "REDIRECTS", "NOINDEX", "ROBOTS_BLOCKED", "CANONICAL_ELSEWHERE", "NOT_HTML"}
# Diagnosis causes (engine/diagnose.py) that keep a page off the request list: verified Googlebot already re-fetched
# the fixed page (the report clears by itself), or Google's verdict is older than its other evidence (re-inspect first).
NO_REQUEST_CAUSES = ("FAILURE_FIXED_RECRAWLED", "VERDICT_OUTDATED")
LABELS = {"NOINDEX": "noindexed", "REDIRECTS": "redirected", "BROKEN": "broken", "SERVER_ERROR": "server error",
          "ROBOTS_BLOCKED": "robots-blocked", "CANONICAL_ELSEWHERE": "canonical elsewhere", "FETCH_FAILED": "unreachable",
          "NOT_HTML": "not HTML"}


def plural(n, word):
    return f"{n:,} {word}{'' if n == 1 else 's'}"


def _g(r, k, default=0):
    try:
        v = r[k]
    except (IndexError, KeyError):
        return default
    return default if v is None else v


EQUITY_WEIGHT = 0.5             # lost search demand counts half as much as demand the page still earns
EQUITY_DEFAULT_DAYS = 485       # Search Console's ~16 months, when a row does not say its window


def _equity_per_90(r):
    """(clicks, impressions) per 90 days the page earned over its 16-month Google history (page_equity), or (0, 0)."""
    c, i = _g(r, "eq_clicks"), _g(r, "eq_impr")
    if not c and not i:
        return 0.0, 0.0
    a, b = parse_ts(_g(r, "eq_start", None)), parse_ts(_g(r, "eq_end", None))
    days = (b - a).days + 1 if a and b and b > a else EQUITY_DEFAULT_DAYS
    return c * 90 / days, i * 90 / days


def value_score(r):
    """How much a URL is worth to the owner. Clicks on either engine dominate; recency and depth break ties. Google
    demand the page earned over the last ~16 months and no longer earns counts at EQUITY_WEIGHT."""
    v = 5 * (_g(r, "bing_clicks") + _g(r, "gsc_clicks")) + 0.05 * (_g(r, "bing_impr") + _g(r, "gsc_impr"))
    hc, hi = _equity_per_90(r)
    v += EQUITY_WEIGHT * (5 * max(0.0, hc - _g(r, "gsc_clicks")) + 0.05 * max(0.0, hi - _g(r, "gsc_impr")))
    if _g(r, "kind", "") in ("post", "page", "product"):
        v += 1
    age = days_since(_g(r, "lastmod", None))
    if age is not None and age < 60:
        v += 1.5
    v += min(_g(r, "words"), 2000) / 1000
    return round(v, 2)


def tokens(text):
    out = set()
    for w in re.findall(r"[a-z0-9]+", (text or "").lower()):
        if len(w) < 3 or w in STOP or w.isdigit():
            continue
        out.add(w[:-1] if len(w) > 4 and w.endswith("s") and not w.endswith("ss") else w)
    return out


def clean_title(t):
    return re.split(r"\s+[|–—-]\s+(?=[^|–—-]*$)", t or "")[0].strip().lower()


def near_duplicates(pages, threshold=0.5):
    """pages: {url: sketch list}. Returns {url: (other_url, est_jaccard)} using bottom-k sketches."""
    from . import neardup
    return neardup.near_duplicates(pages, threshold)


def load_site(db, site):
    return db.execute("""
        SELECT u.url, u.kind, u.lastmod, u.in_sitemap, u.in_wp,
               a.checked_at, a.status, a.final_url, a.hops, a.ctype, a.ms, a.noindex, a.noindex_src, a.robots_google,
               a.robots_bing, a.canonical, a.canonical_state, a.title, a.h1, a.words, a.sketch, a.error AS aerr, a.trust,
               a.bytes, a.inline_b64, a.description, a.jsonld, a.jsonld_errors,
               u.published,
               g.inspected_at, g.verdict, g.coverage, g.last_crawl, g.google_canonical, g.error AS gerr,
               COALESCE(p.gsc_clicks,0) AS gsc_clicks, COALESCE(p.gsc_impr,0) AS gsc_impr,
               COALESCE(p.gsc_recent_impr,0) AS recent, COALESCE(p.bing_clicks,0) AS bing_clicks,
               COALESCE(p.bing_impr,0) AS bing_impr,
               b.checked_at AS bing_checked, b.last_crawled AS bing_crawled, pt.g_end AS impr_end,
               COALESCE(e.clicks,0) AS eq_clicks, COALESCE(e.impr,0) AS eq_impr, e.start AS eq_start, e.end AS eq_end,
               (SELECT MAX(submitted_at) FROM submissions s WHERE s.url=u.url AND s.http_status BETWEEN 200 AND 299) AS submitted_at
        FROM urls u LEFT JOIN audits a ON a.url=u.url LEFT JOIN gsc g ON g.url=u.url
        LEFT JOIN perf p ON p.url=u.url LEFT JOIN bing_info b ON b.url=u.url LEFT JOIN page_trend pt ON pt.url=u.url
        LEFT JOIN page_equity e ON e.url=u.url
        WHERE u.site=? AND (u.in_sitemap=1 OR u.in_wp=1)""", (site,)).fetchall()


def link_graph(db, site, urls):
    """Inlinks counted from this site's audited pages.
    Returns ({url_without_slash: (all_inlinks, body_inlinks)}, {src: {dst_without_slash}})."""
    keys = {u.rstrip("/") for u in urls}
    counts = defaultdict(lambda: [set(), set()])
    out_of = defaultdict(set)
    # A site's links are hundreds of thousands of rows: start from its own URLs (indexed), read plain tuples.
    cur = db.execute("SELECT l.src, l.dst, l.in_content FROM urls u JOIN audits a ON a.url=u.url AND a.status=200 AND a.hops=0 "
                     "JOIN links l ON l.src=u.url WHERE u.site=?", (site,))
    cur.row_factory = None
    last, last_bare, outs = None, None, None
    for src, dst, in_content in cur:
        if src != last:
            last, last_bare, outs = src, src.rstrip("/"), out_of[src]
        d = dst.rstrip("/")
        outs.add(d)
        if d in keys and last_bare != d:
            pair = counts[d]
            pair[0].add(src)
            if in_content:
                pair[1].add(src)
    return {k: (len(a), len(c)) for k, (a, c) in counts.items()}, out_of


def verdict_is_newer(r, st):
    """True when Google's not-indexed verdict may be newer than the page's recent impressions: it was given after the
    first day of the impression window (the EVIDENCE_DAYS that end at its Search data end, page_trend), so the
    impressions can be older news than the verdict. Comparing with the window's end instead let every verdict lose to
    impressions from before it as soon as the next traffic pull moved the end past it (SIG-1). Recent impressions
    otherwise count as indexed. On 30 Nov 2026, 72 pages read as indexed from impressions while their latest
    inspection said not indexed."""
    end, at = _g(r, "impr_end", None), _g(r, "inspected_at", None)
    if st not in ("crawled", "discovered", "unknown") or not (end and at):
        return False
    try:
        start = dt.date.fromisoformat(str(end)[:10]) - dt.timedelta(days=config.EVIDENCE_DAYS - 1)
    except ValueError:
        return False
    return str(at)[:10] >= start.isoformat()


def classify(r, inl, audit_coverage, dup, dup_title, site=""):
    flags = []
    words = _g(r, "words")
    if r["bing_clicks"]:
        flags.append("BING_EARNER")
    if r["status"] == 200 and words < config.THIN_WORDS and r["kind"] != "taxonomy":
        flags.append("THIN")
    if (r["ms"] or 0) > config.SLOW_MS:
        flags.append("SLOW")
    if r["status"] == 200 and SOFT404.search(r["title"] or "") and words < 400:
        flags.append("SOFT_404")
    all_in, body_in = inl.get(r["url"].rstrip("/"), (0, 0))
    if audit_coverage >= 0.9 and r["status"] == 200:
        if all_in == 0:
            flags.append("ORPHAN")
        elif body_in == 0:
            flags.append("NO_BODY_LINKS")
    if dup:
        flags.append("NEAR_DUPLICATE")
    if dup_title:
        flags.append("DUPLICATE_TITLE")
    if r["submitted_at"] and not r["bing_crawled"] and r["bing_checked"]:
        flags.append("BING_NOT_CRAWLED")

    # ---- technical blockers (fix these; no search engine will index the URL as it is)
    if r["checked_at"] is None:
        return "NOT_CHECKED", flags, "Not fetched yet.", "Run the audit stage."
    if r["status"] is None:
        return ("FETCH_FAILED", flags, f"Fetch failed: {(r['aerr'] or 'no response')[:120]}",
                "The server did not answer a normal crawler request. Fix hosting/caching; crawlers slow down on sites that time out.")
    if r["aerr"] == "bot challenge":
        return ("FETCH_FAILED", flags, f"HTTP {r['status']} bot challenge",
                "A firewall (e.g. Cloudflare) challenged the audit's fetcher. Make sure verified Googlebot and bingbot are allowed; "
                "confirm with URL Inspection's live test.")
    if r["status"] >= 500:
        return "SERVER_ERROR", flags, f"HTTP {r['status']}", "Server error. Fix it before anything else; repeated 5xx makes crawlers back off site-wide."
    if r["status"] >= 400:
        return ("BROKEN", flags, f"HTTP {r['status']}",
                "Listed for indexing but broken. Restore the page or drop it from the sitemap. Check 16 months of Bing and Google clicks before redirecting it.")
    if r["hops"]:
        if r["in_sitemap"]:
            return ("REDIRECTS", flags, f"Redirects to {r['final_url']}",
                    "The sitemap lists a URL that redirects. List the final URL instead (engines index the target, not this one).")
        if site in config.DELIBERATE_REDIRECT_SITES:
            return ("REDIRECTS", flags, f"Published post redirects to {r['final_url']}",
                    "Deliberate legacy redirect (the site's AGENTS.md). Leave it; do not republish or restore it.")
        return ("REDIRECTS", flags + ["PUBLISHED_BUT_REDIRECTED"], f"Published post redirects to {r['final_url']}",
                "Still published in WordPress but redirected, so it can never be indexed (the target is). If the merge was "
                "intended, move the post to draft/trash and keep the redirect; if not, remove the redirect. "
                "Check its Bing clicks before deciding (guardrail 1).")
    if "html" not in (r["ctype"] or ""):
        return "NOT_HTML", flags, f"Content-Type {r['ctype']}", "Not an HTML page; remove it from the sitemap unless that is intended."
    if r["noindex"]:
        return ("NOINDEX", flags, f"noindex via {r['noindex_src']}",
                "Tells engines not to index it. If it should rank, remove the noindex; if not, remove it from the sitemap.")
    if not r["robots_google"] or not r["robots_bing"]:
        who = " and ".join(n for n, ok in (("Googlebot", r["robots_google"]), ("bingbot", r["robots_bing"])) if not ok)
        return "ROBOTS_BLOCKED", flags, f"robots.txt blocks {who}", "Allow it in robots.txt or remove it from the sitemap."
    if r["canonical_state"] == "other":
        return ("CANONICAL_ELSEWHERE", flags, f"canonical -> {r['canonical']}",
                "The page names another URL as canonical, so engines index that one. Make it self-canonical if this page should rank; otherwise drop it from the sitemap.")

    # ---- the page is indexable: what does Google say?
    if r["in_wp"] and not r["in_sitemap"] and r["url"] not in config.INTENTIONAL_OUT_OF_SITEMAP:
        flags.append("NOT_IN_SITEMAP")              # only here: sitemap plugins rightly omit noindexed/redirected posts
    st = state_of(r["coverage"], r["verdict"])
    cov = r["coverage"] or ""
    if st == "indexed" or (r["recent"] and not verdict_is_newer(r, st)):
        return "INDEXED", flags, cov or f"{r['recent']} Google impressions in the last {config.EVIDENCE_DAYS} days", ""
    if st == "other" and any(s in cov.lower() for s in STALE_STATES):
        return ("GOOGLE_STALE", flags, f"Google last saw: {cov} (crawled {(r['last_crawl'] or '?')[:10]})",
                "That problem is fixed on the live page. Request indexing in Search Console so Google re-reads it.")
    if st == "other" and ("duplicate" in cov.lower() or "alternate" in cov.lower()):
        return ("GOOGLE_PICKED_OTHER", flags, f"{cov} -> {r['google_canonical'] or '?'}",
                "Google treats this as a copy of another URL. Make it clearly different, or merge the two (owner approval; check both pages' Bing clicks first).")
    if st == "unknown":
        return ("UNKNOWN_TO_GOOGLE", flags, cov,
                "Google has never seen this URL. Make sure a sitemap Google reads lists it and that indexed pages link to it, then request indexing.")
    if st == "discovered":
        return ("DISCOVERED_NOT_INDEXED", flags, cov,
                "Google knows the URL but has not spent a crawl on it: it rates the URL (or the site) as low priority. "
                "Links from pages Google already indexes are the strongest lever; resubmitting is not.")
    if st == "crawled":
        changed = parse_ts(r["lastmod"]) and parse_ts(r["last_crawl"]) and parse_ts(r["lastmod"]) > parse_ts(r["last_crawl"])
        why = f"{cov} (crawled {(r['last_crawl'] or '?')[:10]}{', changed since' if changed else ''})"
        return ("CRAWLED_NOT_INDEXED", flags, why,
                "Google read it and decided it is not worth indexing. Resubmitting changes nothing until the page itself changes: "
                "add something only this page offers, merge it into a stronger page, or drop it.")
    if r["gerr"]:
        return "NOT_INSPECTED", flags, f"Inspection error: {r['gerr'][:100]}", "Retried on a later run."
    return "NOT_INSPECTED", flags, "No Google data yet", "Will be inspected on a later run (URL Inspection quota is 2,000/day per property)."


def detail(bucket, flags, r, dup, dup_title, inl):
    """Concrete extra instructions from the flags."""
    out = []
    if bucket in BLOCKERS:                            # link/content advice is moot until the block is resolved
        if "BING_EARNER" in flags:
            out.append(f"It earned {plural(r['bing_clicks'], 'Bing click')}: this block removes it from Bing too. Reconsider.")
        return " ".join(out)
    if "BING_EARNER" in flags:
        out.append(f"KEEP LIVE: earns Bing clicks ({r['bing_clicks']}). Never noindex, redirect or merge it away.")
    if "NOT_IN_SITEMAP" in flags:
        out.append("Published but missing from every sitemap: fix the sitemap plugin settings for this post type.")
    if "ORPHAN" in flags:
        out.append("No page on the site links to it: add 2-3 links from related indexed pages (internal_link_plan.csv).")
    elif "NO_BODY_LINKS" in flags:
        out.append("Linked only from menus/sidebars, never from article text: add contextual links (internal_link_plan.csv).")
    if "THIN" in flags:
        out.append(f"Only {r['words']} words of main content.")
    if "NEAR_DUPLICATE" in flags and dup:
        out.append(f"Main text ~{int(dup[1] * 100)}% the same as {dup[0]}: differentiate or merge.")
    if "DUPLICATE_TITLE" in flags:
        out.append(f"Same title as {dup_title}.")
    if "SLOW" in flags:
        out.append(f"Took {r['ms'] / 1000:.0f} s to load.")
    if "TRUST_RISK" in flags:
        hits = json.loads(r["trust"] or "[]")
        out.append(f"{len(hits)} phrasing(s) read as first-hand experience or statistics, e.g. \"{hits[0]['excerpt'][:140]}\": "
                   "give each a named, checkable source or remove it (portfolio guardrail 4).")
    if "HEAVY_PAGE" in flags:
        mb = (r["bytes"] or 0) / 1_000_000
        img = f", of which {(r['inline_b64'] or 0) / 1000:,.0f} KB is image data pasted into the HTML" if r["inline_b64"] else ""
        out.append(f"The server sends {mb:.1f} MB of HTML{img}. Move pictures to the media library and remove pasted base64 images "
                   "(a data: URI is also not a valid image URL in structured data); a normal article here is about 0.2 MB.")
    if "SCHEMA_ERROR" in flags:
        out.append(f"{plural(r['jsonld_errors'], 'structured-data block')} on this page {'does' if r['jsonld_errors'] == 1 else 'do'} not "
                   "parse as JSON, so search engines and AI answer engines ignore it: fix the markup (often a stray comma, an "
                   "unescaped quote or two blocks pasted into one).")
    if "SOFT_404" in flags:
        out.append("Looks like an error page (title says not found).")
    return " ".join(out)


def bing_state(r):
    if r["bing_clicks"]:
        return plural(r["bing_clicks"], "click")
    if r["bing_crawled"]:
        return f"crawled {r['bing_crawled']}"
    if r["submitted_at"]:
        return f"submitted {r['submitted_at'][:10]}" + (" - not crawled yet" if r["bing_checked"] else "")
    return ""


def link_plan(rows, buckets, inl_src, per_site=200):
    """For stuck pages, suggest related pages that are already indexed (or earn Bing clicks) as link sources."""
    by_url = {r["url"]: r for r in rows}
    toks = {u: tokens(clean_title(r["title"]) + " " + (r["h1"] or "")) for u, r in by_url.items()}
    df = Counter(t for ts in toks.values() for t in ts)
    common = {t for t, n in df.items() if n > max(5, 0.25 * len(toks))}     # brand/topic words on every page
    toks = {u: ts - common for u, ts in toks.items()}
    idf = {t: math.log((1 + len(toks)) / (1 + n)) + 1 for t, n in df.items()}  # rare shared words count for more

    def wsim(a, b):
        return sum(idf[t] for t in a & b) / max(1e-9, sum(idf[t] for t in a | b))
    # A source must serve its own content (not noindexed, redirected...) and be trusted: indexed, or earning Bing clicks.
    sources = [u for u, (b, f) in buckets.items()
               if b not in BLOCKERS and "IGNORED" not in f and (b == "INDEXED" or "BING_EARNER" in f)]
    inv = defaultdict(list)
    for u in sources:
        for t in toks[u]:
            inv[t].append(u)
    stuck = [u for u, (b, f) in buckets.items()
             if b in ("UNKNOWN_TO_GOOGLE", "DISCOVERED_NOT_INDEXED", "CRAWLED_NOT_INDEXED", "NOT_INSPECTED", "GOOGLE_STALE")
             and ("ORPHAN" in f or "NO_BODY_LINKS" in f or b != "NOT_INSPECTED") and "THIN" not in f and "IGNORED" not in f]
    stuck.sort(key=lambda u: -value_score(by_url[u]))
    plan = []
    for u in stuck[:per_site]:
        cand = Counter()
        for t in toks[u]:
            for s in inv[t]:
                if s != u:
                    cand[s] += 1
        scored = []
        for s, _n in cand.items():
            if u.rstrip("/") in inl_src.get(s, set()):
                continue                                       # already links to it
            if len(toks[u] & toks[s]) < 2:
                continue
            j = wsim(toks[u], toks[s])
            if j >= 0.25:
                src = by_url[s]
                scored.append((j * (1 + math.log1p(src["bing_clicks"] + src["gsc_clicks"])), j, s))
        for _score, j, s in sorted(scored, reverse=True)[:3]:
            plan.append({"target": u, "target_title": by_url[u]["title"], "bucket": buckets[u][0], "source": s,
                         "source_title": by_url[s]["title"], "shared_terms": " ".join(sorted(toks[u] & toks[s])),
                         "similarity": round(j, 2), "source_bing_clicks": by_url[s]["bing_clicks"],
                         "source_google_clicks": by_url[s]["gsc_clicks"]})
    return plan


FAILED_ANSWERS = {"BROKEN", "SERVER_ERROR", "FETCH_FAILED"}
OUTAGE_SHARE = 0.8          # this share of a site's sitemap conflicts failing on one day, ...
OUTAGE_LATER_MIN = 20       # ... with at least this many pages fetched on later days ...
OUTAGE_LATER_BAD = 0.05     # ... and at most this share of those failing, reads as a passing outage


def _failed(r):
    return r["status"] is None or r["status"] >= 400


def passing_outage(rows, buckets):
    """{"day", "n", "codes", "later"} when most of the site's sitemap conflicts are error answers from a single day and
    the pages fetched on later days answered normally: a passing fault of the site, not broken pages. None otherwise.
    tenderatlas.shop: 1,230 pages answered 404 on 25 Nov 2026 when its database read cap ran out, and every page fetched
    from 27 Nov on answered 200, yet the diagnosis told the owner to drop 1,326 pages from the sitemap."""
    listed = [r for r in rows if r["in_sitemap"] and buckets[r["url"]][0] in BLOCKERS]
    by_day = Counter((r["checked_at"] or "")[:10] for r in listed if buckets[r["url"]][0] in FAILED_ANSWERS and r["checked_at"])
    if not listed or not by_day:
        return None
    day, n = by_day.most_common(1)[0]
    if n < OUTAGE_SHARE * len(listed):
        return None
    later = [r for r in rows if r["checked_at"] and r["checked_at"][:10] > day]
    if len(later) < OUTAGE_LATER_MIN or sum(map(_failed, later)) > OUTAGE_LATER_BAD * len(later):
        return None
    codes = Counter("no answer" if r["status"] is None else f"HTTP {r['status']}" for r in listed
                    if (r["checked_at"] or "")[:10] == day and buckets[r["url"]][0] in FAILED_ANSWERS)
    return {"day": day, "n": n, "codes": dict(codes.most_common(3)), "later": len(later)}


KNOWN_BUCKETS = ("INDEXED", "CRAWLED_NOT_INDEXED", "DISCOVERED_NOT_INDEXED", "UNKNOWN_TO_GOOGLE", "GOOGLE_STALE",
                 "GOOGLE_PICKED_OTHER")


def fresh_sitemap_read(meta):
    """The site's sitemap Search Console read most recently, when that was within 30 days; else None."""
    reads = [sm for sm in meta.get("gsc_sitemaps") or [] if sm.get("lastDownloaded")]
    fresh = min(reads, key=lambda sm: days_since(sm["lastDownloaded"]) or 0) if reads else None
    return fresh if fresh and (days_since(fresh["lastDownloaded"]) or 99) <= 30 else None


def site_judgment(counts, meta):
    """True when Google's verdicts read as a judgment about the whole site, not a discovery problem: with at least 20
    pages Google has a verdict on, it indexes under half, and it passed over 30% or more (crawled or discovered, not
    indexed), or has not even queued 30% or more although it read a sitemap in the last 30 days."""
    known = sum(counts.get(b, 0) for b in KNOWN_BUCKETS)
    if known < 20:
        return False
    idx = counts.get("INDEXED", 0) / known
    quality = (counts.get("CRAWLED_NOT_INDEXED", 0) + counts.get("DISCOVERED_NOT_INDEXED", 0)) / known
    unknown = counts.get("UNKNOWN_TO_GOOGLE", 0) / known
    return idx < 0.5 and (quality >= 0.3 or (unknown >= 0.3 and bool(fresh_sitemap_read(meta))))


def site_diagnosis(counts, meta, missing=0, conflicts=0, excluded=None, blocked_earners=(0, 0), near_dup=(0, 0), thin=0,
                   trust=0, heavy=0, outage=None):
    """Plain-English verdict for the whole site. outage: passing_outage() for the site, or None."""
    excluded = excluded or Counter()
    indexable = sum(n for b, n in counts.items() if b not in BLOCKERS and b != "NOT_CHECKED")
    known = sum(counts.get(b, 0) for b in ("INDEXED", "CRAWLED_NOT_INDEXED", "DISCOVERED_NOT_INDEXED", "UNKNOWN_TO_GOOGLE",
                                           "GOOGLE_STALE", "GOOGLE_PICKED_OTHER"))
    msgs = []
    if outage:
        codes = ", ".join(f"{n:,} {code}" for code, n in outage["codes"].items())
        msgs.append(("info", f"{plural(outage['n'], 'URL')} listed in a sitemap answered an error on {outage['day']} ({codes}), "
                             f"and the {outage['later']:,} pages fetched since answered normally: probably a passing outage on "
                             f"{outage['day']}; the pages are being checked again."))
        conflicts -= outage["n"]
    if conflicts > 0:
        msgs.append(("fix", f"{plural(conflicts, 'URL')} listed in a sitemap but blocked (noindex, redirect, error, robots or canonical "
                            "elsewhere). Mixed signals: fix each page or drop it from the sitemap (fix_technical.csv)."))
    if missing:
        msgs.append(("fix", f"Indexable published posts/pages missing from every sitemap: {missing} (fix_technical.csv)."))
    if near_dup[0] >= 10:
        msgs.append(("site", f"{near_dup[0]} of {indexable} indexable pages share 50%+ of their main text with another page on the "
                             f"site (near_duplicates.csv); Bing clicks reach {near_dup[1]} of them. Templated near-copies are what "
                             "Google most often leaves 'crawled, not indexed', and at scale they weigh on how it rates the whole "
                             "site. Consolidate the ones with no clicks on either engine into fewer, distinct pages "
                             "(owner decision, one batch at a time)."))
    if trust >= 5:
        msgs.append(("site", f"{trust} indexable pages contain phrasings that read as invented first-hand experience, ratings or "
                             "statistics (flag TRUST_RISK; the sentences are on each URL). Google's quality systems weigh this "
                             "site-wide: source each claim or remove it, worst pages first."))
    if heavy:
        msgs.append(("fix", f"{plural(heavy, 'indexable page')} {'is' if heavy == 1 else 'are'} very heavy: over 1 MB of HTML, or carrying "
                            "whole images pasted in as base64, in the page or its schema (flag HEAVY_PAGE; the size is on each URL). "
                            "Heavy pages are slower for visitors and crawlers: remove the pasted image data."))
    if thin >= 10:
        msgs.append(("info", f"{thin} indexable pages have under {config.THIN_WORDS} words of main content in the HTML the server "
                             "sends (hub/listing pages can be fine; articles rarely are)."))
    if sum(excluded.values()):
        parts = ", ".join(f"{n} {LABELS.get(b, b).lower()}" for b, n in excluded.most_common())
        msgs.append(("info", f"Published posts kept out of the index and out of the sitemaps: {sum(excluded.values())} ({parts}). "
                             "Expected if that was the plan (e.g. a prune); they will never be indexed."))
    if blocked_earners[0]:
        msgs.append(("fix", f"Blocked or excluded pages that had earned Bing clicks: {blocked_earners[0]} "
                            f"({plural(blocked_earners[1], 'click')} in the Bing data). noindex and redirects remove them from Bing "
                            "too: review those first (fix_technical.csv)."))
    if known >= 20:
        idx = counts.get("INDEXED", 0) / known
        quality = (counts.get("CRAWLED_NOT_INDEXED", 0) + counts.get("DISCOVERED_NOT_INDEXED", 0)) / known
        unknown = counts.get("UNKNOWN_TO_GOOGLE", 0) / known
        fresh = fresh_sitemap_read(meta)
        if site_judgment(counts, meta):
            seen = (f" and has not even queued {unknown:.0%}, although it read {fresh['path'].rsplit('/', 1)[-1]} on "
                    f"{fresh['lastDownloaded'][:10]}" if unknown >= 0.2 and fresh else "")
            msgs.append(("site", f"Google indexes {idx:.0%} of the checked pages. It looked at, then passed over, {quality:.0%}{seen}. "
                                  "That pattern is a judgment about the whole site, not a discovery problem: re-submitting URLs, "
                                  "pinging, or any 'instant indexing' service will not change it. What does: fewer, better pages "
                                  "(merge or drop pages with no clicks on either engine), real, checkable substance on the pages "
                                  "that remain, and links from the pages Google already trusts."))
        elif unknown >= 0.2:
            msgs.append(("discovery", f"{unknown:.0%} of checked pages are unknown to Google and Search Console has not read a "
                                      "sitemap in the last 30 days. Resubmit the sitemap and link these pages from indexed ones."))
        if idx >= 0.8:
            msgs.append(("ok", f"Google indexes {idx:.0%} of checked pages. Keep new pages linked from day one."))
    from . import sitemaps
    msgs += sitemaps.lastmod_messages(meta) + sitemaps.bing_messages(meta) + sitemaps.feed_messages(meta)
    for sm in meta.get("gsc_sitemaps") or []:
        if sm.get("errors"):
            msgs.append(("fix", f"Search Console reports {sm['errors']} errors in sitemap {sm['path']}."))
        if sm.get("lastDownloaded") and (days_since(sm["lastDownloaded"]) or 0) > 30:
            msgs.append(("discovery", f"Google last read {sm['path']} {days_since(sm['lastDownloaded']):.0f} days ago."))
    if not indexable and not known:
        msgs.append(("info", "No audited URLs yet."))
    return msgs


def run(db, sites, with_manual=True):
    """Classify every URL of each site. with_manual=False leaves the request list to brain.analyze (ranked by odds)."""
    results = {}
    now = now_iso()
    for site in sites:
        rows = load_site(db, site)
        if not rows:
            continue
        audited = sum(1 for r in rows if r["checked_at"])
        coverage = audited / len(rows)
        inl, inl_src = link_graph(db, site, [r["url"] for r in rows])
        # Redirected and non-canonical URLs show another page's content; leave them out of duplicate checks.
        own = [r for r in rows if r["status"] == 200 and not r["noindex"] and not r["hops"] and r["canonical_state"] != "other"]
        dups = near_duplicates({r["url"]: json.loads(r["sketch"] or "[]") for r in own})
        title_groups = defaultdict(list)
        for r in own:
            if r["title"]:
                title_groups[clean_title(r["title"])].append(r["url"])
        dup_title = {u: next(x for x in us if x != u) for us in title_groups.values() if len(us) > 1 for u in us}

        owner = {o["url"]: o for o in db.execute("SELECT url, ignored, requested_at FROM owner_state")}
        buckets, counts, actions = {}, Counter(), {}
        db.execute("DELETE FROM triage WHERE site=?", (site,))
        for r in rows:
            bucket, flags, reason, action = classify(r, inl, coverage, dups.get(r["url"]), dup_title.get(r["url"]), site)
            if owner.get(r["url"]) and owner[r["url"]]["ignored"]:
                flags.append("IGNORED")
            if r["trust"] and bucket not in BLOCKERS:
                flags.append("TRUST_RISK")
            if bucket not in BLOCKERS and ((r["bytes"] or 0) >= config.HEAVY_PAGE_BYTES or (r["inline_b64"] or 0) >= config.HEAVY_B64_CHARS):
                flags.append("HEAVY_PAGE")
            if bucket not in BLOCKERS and (r["jsonld_errors"] or 0) > 0:
                flags.append("SCHEMA_ERROR")
            extra = detail(bucket, flags, r, dups.get(r["url"]), dup_title.get(r["url"]), inl)
            if r["inspected_at"] and r["coverage"] and bucket not in BLOCKERS and (not r["recent"] or bucket != "INDEXED"):
                reason += f" [Google checked {r['inspected_at'][:10]}]"
            if bucket == "INDEXED":
                action = ""
            elif extra:
                action = (action + " " + extra).strip()
            if "IGNORED" in flags:
                action = "Ignored by the owner (dashboard): never submitted, kept off the work lists. " + action
            buckets[r["url"]] = (bucket, flags)
            actions[r["url"]] = action
            counts[bucket] += 1
            db.execute("INSERT INTO triage(url, site, bucket, flags, reason, action, value, google, bing) VALUES(?,?,?,?,?,?,?,?,?)",
                       (r["url"], site, bucket, ",".join(flags), reason, action, value_score(r),
                        r["coverage"] or ("impressions" if r["recent"] else ""), bing_state(r)))
        graph = site_graph.build([r["url"] for r in rows], inl_src)
        site_graph.store(db, site, graph, now)
        try:
            cannibals = cannibal.find(db, site, rows, buckets)
        except Exception as e:                  # never at the cost of the triage: the pages are judged as before
            log(f"[triage] {site}: cannibalization check failed ({type(e).__name__}: {str(e)[:120]})")
            cannibals = {}
        for u, c in cannibals.items():
            buckets[u][1].append("CANNIBAL")
            actions[u] = (cannibal.action(c) + " " + actions[u]).strip()
            db.execute("UPDATE triage SET flags=?, action=? WHERE url=?", (",".join(buckets[u][1]), actions[u], u))
        meta = store.get_meta(db, site)
        blocked = [r for r in rows if buckets[r["url"]][0] in BLOCKERS]
        conflicts = sum(1 for r in blocked if r["in_sitemap"])
        excluded = Counter(buckets[r["url"]][0] for r in blocked if not r["in_sitemap"])
        earners = [r for r in blocked if r["bing_clicks"]]
        nd = [r for r in rows if "NEAR_DUPLICATE" in buckets[r["url"]][1] and buckets[r["url"]][0] not in BLOCKERS]
        thin = sum(1 for b, f in buckets.values() if "THIN" in f and b not in BLOCKERS)
        trust = sum(1 for b, f in buckets.values() if "TRUST_RISK" in f)
        heavy = sum(1 for b, f in buckets.values() if "HEAVY_PAGE" in f)
        diag = site_diagnosis(counts, meta, sum(1 for _, f in buckets.values() if "NOT_IN_SITEMAP" in f), conflicts, excluded,
                              (len(earners), sum(r["bing_clicks"] for r in earners)),
                              (len(nd), sum(1 for r in nd if r["bing_clicks"])), thin, trust, heavy,
                              outage=passing_outage(rows, buckets))
        plan = link_plan(rows, buckets, inl_src)
        manual = manual_queue(db, site, rows, buckets, owner) if with_manual else []
        snap = {"total": len(rows), "audited": audited, "buckets": dict(counts), "conflicts": conflicts,
                "excluded": sum(excluded.values()), "bing_earners": sum(1 for b, f in buckets.values() if "BING_EARNER" in f)}
        db.execute("INSERT INTO snapshots VALUES(?,?,?)", (now, site, json.dumps(snap)))
        db.commit()
        results[site] = {"counts": counts, "diagnosis": diag, "plan": plan, "manual": manual, "dups": dups,
                         "snapshot": snap, "meta": meta, "rows": rows, "buckets": buckets, "owner": owner,
                         "actions": actions,          # {url: the action stored in triage.action} (engine/diagnose.py)
                         "graph": graph,              # {url: depth, pagerank, out, in} (engine/graph.py)
                         "cannibal": cannibals}       # {url: peer, text, query_share, shared} (engine/cannibal.py)
    return results


def manual_queue(db, site, rows, buckets, owner=None, gain=None):
    """Today's short list for Search Console's 'Request indexing' button, where a request can help.
    gain: {url: expected gain from a request} from the odds model; it orders pages within each tier."""
    eligible = manual_candidates(db, site, rows, buckets, owner, gain)
    picked = [u for _, _, _, u in eligible[:config.MANUAL_QUEUE_PER_SITE]]
    return _queue_manual(db, picked, rows, buckets)


def _queue_manual(db, picked, rows, buckets):
    by_url = {r["url"]: r for r in rows}
    for u in picked:
        db.execute("INSERT INTO manual_queue VALUES(?,?) ON CONFLICT(url) DO UPDATE SET queued_at="
                   "CASE WHEN julianday('now') - julianday(manual_queue.queued_at) < 0.8 THEN manual_queue.queued_at "
                   "ELSE excluded.queued_at END", (u, now_iso()))
    return [{"url": u, "bucket": buckets[u][0], "value": value_score(by_url[u])} for u in picked]


def manual_portfolio(db, results, gain=None, skip=(), skip_urls=()):
    """One short list across every site, at most MANUAL_QUEUE_TOTAL in all and MANUAL_QUEUE_PER_SITE per site: each
    site's best page in turn (best first: today's picks, then a fixed problem, never seen, seen-not-crawled), so one
    site with many stale verdicts does not take every slot. Returns {site: [items]} for every site in results.

    Search Console takes about 10 manual requests a day per property, but the owner is one person: a list of 10 per
    site (220 a day over 22 sites) was never worked through (1,319 pages listed from 23 Oct to 27 Nov 2026, none
    marked done). skip: sites left out, for example ones Google has demoted as a whole, where a request cannot help.
    skip_urls: pages the prune queue wants to noindex or redirect (asking Google to index them says the opposite)."""
    pool = []
    for site, res in results.items():
        if site in skip:
            continue
        for rank, (sticky, odds, worth, url) in enumerate(manual_candidates(db, site, res["rows"], res["buckets"],
                                                                            res.get("owner"), gain, skip_urls)):
            pool.append(((sticky, rank, odds, worth, site), url, site))
    pool.sort()
    per_site, out, total = Counter(), {site: [] for site in results}, 0
    for _, url, site in pool:
        if total >= config.MANUAL_QUEUE_TOTAL:
            break
        if per_site[site] >= config.MANUAL_QUEUE_PER_SITE:
            continue
        per_site[site] += 1
        total += 1
        out[site].append(url)
    return {site: _queue_manual(db, urls, results[site]["rows"], results[site]["buckets"]) if urls else []
            for site, urls in out.items()}


def pruned_urls(db):
    """Pages the prune queue has set to noindex or redirected (still applied)."""
    try:
        return {r[0] for r in db.execute("SELECT url FROM prune_ops WHERE status='applied'")}
    except Exception:                                 # an older database without the table
        return set()


def crawled_after_listing(r, queued_at):
    """Google crawled the page after it went on the request list (and the page has not changed since): the request,
    made or not, has nothing left to do."""
    lc, q, lm = parse_ts(_g(r, "last_crawl", None)), parse_ts(queued_at), parse_ts(_g(r, "lastmod", None))
    return bool(lc and q and lc > q) and not (lm and lm > lc)


def manual_candidates(db, site, rows, buckets, owner=None, gain=None, skip_urls=()):
    """Pages of one site where a manual request can help, best first, as (sticky, odds, worth, url); writes nothing.
    Left out: pages the prune queue wants gone (skip_urls, or a prune applied) and pages Google crawled after they
    were listed (they retire from the list; listing_outcomes counts them)."""
    owner = owner or {}
    gain = gain or {}
    skip_urls = set(skip_urls) | pruned_urls(db)
    by_url = {r["url"]: r for r in rows}
    try:
        cause = {u: c for u, c in db.execute("SELECT url, cause FROM triage WHERE site=?", (site,)) if c}
    except Exception:                                 # a database from before the diagnosis columns
        cause = {}
    eligible = []
    for u, (b, f) in buckets.items():
        r = by_url[u]
        if "THIN" in f or "SOFT_404" in f or "NEAR_DUPLICATE" in f or "IGNORED" in f or "TEMPLATE_ARTIFACT" in f:
            continue                                  # a request cannot help until the page itself is fixed
        if u in skip_urls:
            continue                                  # the prune queue wants it noindexed or redirected
        if cause.get(u) in NO_REQUEST_CAUSES:
            continue                                  # Google already came back, or its verdict is re-read first (diagnose)
        done = owner.get(u) and owner[u]["requested_at"]
        if done and (days_since(done) or 0) < config.MANUAL_REQUEUE_DAYS:
            continue                                  # the owner requested it in Search Console recently
        ok = b in ("UNKNOWN_TO_GOOGLE", "GOOGLE_STALE", "DISCOVERED_NOT_INDEXED")
        if b == "CRAWLED_NOT_INDEXED":
            lm, lc = parse_ts(r["lastmod"]), parse_ts(r["last_crawl"])
            ok = bool(lm and lc and lm > lc)          # only if the page changed after Google's last look
        if not ok:
            continue
        q = db.execute("SELECT queued_at FROM manual_queue WHERE url=?", (u,)).fetchone()
        if q and crawled_after_listing(r, q["queued_at"]):
            continue                                  # retired: Google came by after it was listed
        age = days_since(q["queued_at"]) if q else None
        # Best odds first: a fixed problem, then never seen, then seen-not-crawled; a crawled page whose lastmod
        # moved goes last, because lastmod also moves on re-saves without real edits.
        odds = MANUAL_ORDER.index(b)
        # Rounded: the model's gains differ in their last digits from run to run, which must not reorder equal pages.
        worth = -(round(gain[u], 6) if u in gain else value_score(r))
        if age is not None and age < 0.8:
            eligible.append((0, odds, worth, u))     # already on today's list: keep it there on re-runs
        elif age is None or age >= config.MANUAL_REQUEUE_DAYS:
            eligible.append((1, odds, worth, u))
    eligible.sort()
    return eligible


def listing_outcomes(db, days=30):
    """What became of the pages put on the request list in the last `days` days: {"days", "listed",
    "crawled_after_listing"}. A page Google crawled after it was listed retires from the list (manual_candidates),
    whether or not the owner pressed the button: in Oct-Nov 2026 almost none were marked done."""
    rows = db.execute("""SELECT m.queued_at, g.last_crawl FROM manual_queue m LEFT JOIN gsc g ON g.url=m.url
                         WHERE julianday('now') - julianday(m.queued_at) < ?""", (days,)).fetchall()
    crawled = 0
    for r in rows:
        lc, q = parse_ts(r["last_crawl"]), parse_ts(r["queued_at"])
        crawled += bool(lc and q and lc > q)
    return {"days": days, "listed": len(rows), "crawled_after_listing": crawled}
