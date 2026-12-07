# -*- coding: utf-8 -*-
"""Cannibalization: a page Google has not indexed that competes with a page of the same site Google already indexes.

Such a page is usually left out because Google already has a page for its subject; links and more words only feed
the competition. The fix is a decision about the pair (merge the weaker page into the indexed one and redirect it, or
make it answer a different search), so the page is routed there instead of to link or expansion work.

Two kinds of evidence, either of which is enough:
  * text: the two pages' article text weighs the same words (TF-IDF cosine, engine/related.py) at least TEXT_MIN.
    For calibration: on the eight WordPress sites only one pair in ten that editors linked reaches 0.25
    (related.SAME_SUBJECT, 0.25), so TEXT_MIN is twice that bar. Only sites whose posts the engine keeps have this.
  * searches: at least QUERY_SHARE_MIN of the page's search impressions (either engine, its last 28-day window) come
    from searches for which the indexed page is shown as well, with at least QUERY_MIN_SHARED shared searches, and
    their text is at least on the same subject (SAME_SUBJECT) when the text is known.

The indexed peer must also be the stronger page (more clicks on either engine, or more impressions on a tie), so the
merge direction is never toward the weaker page. Nothing is changed on any site: this only routes the decision.
"""
from collections import defaultdict

UNINDEXED = ("CRAWLED_NOT_INDEXED", "DISCOVERED_NOT_INDEXED", "UNKNOWN_TO_GOOGLE")
KINDS = ("post", "page", "product")
TEXT_MIN = 0.50
QUERY_SHARE_MIN = 0.40
QUERY_MIN_SHARED = 3
QUERY_MIN_IMPR = 10
SAME_SUBJECT = 0.25           # related.SAME_SUBJECT (tests check they agree)
NEAREST = 5                  # indexed pages compared per candidate (best text matches)


def _strength(r):
    return ((r["gsc_clicks"] or 0) + (r["bing_clicks"] or 0), (r["gsc_impr"] or 0) + (r["bing_impr"] or 0))


def _queries(db, site):
    """{url: {query: impressions}} over both engines, and {query: {urls shown for it}}."""
    per_url, shown = defaultdict(dict), defaultdict(set)
    for url, query, impr in db.execute("SELECT url, query, impr FROM page_queries WHERE site=? AND impr > 0", (site,)):
        per_url[url][query] = per_url[url].get(query, 0) + impr
        shown[query].add(url)
    return per_url, shown


def find(db, site, rows, buckets, text=None):
    """{url: {"peer", "text", "query_share", "shared"}} for the site's unindexed pages that compete with an indexed one.
    rows: triage.load_site rows; buckets: {url: (bucket, flags)}. text: the site's related.Index (read when None)."""
    from . import related                       # imported here: related -> links -> triage -> this module
    by_url = {r["url"]: r for r in rows}
    eligible = {u for u, (b, f) in buckets.items() if (by_url.get(u) or {"kind": None})["kind"] in KINDS and "IGNORED" not in f}
    cands = [u for u in eligible if buckets[u][0] in UNINDEXED]
    indexed = {u for u in eligible if buckets[u][0] == "INDEXED"}
    if not cands or not indexed:
        return {}
    if text is None:
        try:
            text = related.site_index(db, site)
        except Exception:                    # a site without stored posts, or an older database: searches only
            text = None
    per_url, shown = _queries(db, site)
    out = {}
    for u in sorted(cands):
        best = None
        peers = {}
        if text is not None and u in text:
            for cos, v in text.nearest(u, among=indexed, k=NEAREST):
                peers[v] = cos
        qs = per_url.get(u) or {}
        total = sum(qs.values())
        if total >= QUERY_MIN_IMPR:
            overlap = defaultdict(lambda: [0, 0])
            for q, impr in qs.items():
                for v in shown.get(q, ()):
                    if v != u and v in indexed:
                        overlap[v][0] += impr
                        overlap[v][1] += 1
            for v in overlap:
                peers.setdefault(v, text.cosine(u, v) if text is not None and u in text and v in text else None)
        else:
            overlap = {}
        for v, cos in peers.items():
            share, n_shared = (overlap[v][0] / total, overlap[v][1]) if v in overlap else (0.0, 0)
            by_text = cos is not None and cos >= TEXT_MIN
            by_query = (share >= QUERY_SHARE_MIN and n_shared >= QUERY_MIN_SHARED
                        and (cos is None or cos >= SAME_SUBJECT))
            if not (by_text or by_query) or _strength(by_url[v]) < _strength(by_url[u]):
                continue
            key = (by_text and by_query, share, cos or 0.0)
            if best is None or key > best[0]:
                best = (key, {"peer": v, "text": round(cos, 3) if cos is not None else None,
                              "query_share": round(share, 3), "shared": n_shared})
        if best:
            out[u] = best[1]
    return out


def action(c):
    """The owner-facing next step for one cannibalized page."""
    why = []
    if c["text"] is not None and c["text"] >= TEXT_MIN:
        why.append(f"its text covers the same subject (similarity {c['text']:.2f})")
    if c["shared"]:
        why.append(f"{c['query_share']:.0%} of its search impressions are on {c['shared']} searches that page is also shown for")
    return (f"Competes with {c['peer']}, which Google already indexes: " + " and ".join(why) + ". Merge its unique parts "
            "into that page and redirect it there (301), or rewrite it for a different search (owner decision). "
            "More links or more words would only feed the competition.")
