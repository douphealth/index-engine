# -*- coding: utf-8 -*-
"""Noindex guard: the gates every engine noindex (and prune redirect) must pass, at proposal, at apply time and in the
restore list (noindex incident of 7-14 Dec 2026).

What happened: the prune queue noindexed 197 pages on 5 sites, 90 of them in 8 minutes on 7 Dec (cap 25 a site a day),
including trust pages (about, author, corrections policy, terms, privacy, editorial and safety pages, review
methodology) and 8 pages Google reported "Submitted and indexed". The plan judged pages one by one on clicks and
impressions; nothing kept trust and navigation pages out, and nothing asked whether the site was one where pruning is
the lever at all.

The gates (the AEO engine's prune, douphealth/aeo-optimization engine v6, adopted here):
  trust     never about, author, contact, privacy, terms, policy, legal, editorial, methodology, corrections,
            disclosure/disclaimer, safety, affiliate disclosure, cookie, accessibility pages, or the home page;
  nav       never a page the site's navigation links to: a non-content link (menu, header, footer, sidebar) on the
            home page, or on at least NAV_SHARE of the site's read pages;
  site      only on a site Google indexes under 50% of (at least MIN_KNOWN pages with a verdict);
  evidence  no Google click over the stored history (16-month equity, 90-day, previous period), under 20 impressions
            in 90 days on Google and Bing together, no Bing click, no known inbound link, and never a page Google
            reports indexed with any click.
A missing source blocks the whole site, never reads as 0: search data (Google, Bing, trend, 16-month history), Bing's
link report, Google's verdicts and the navigation (home page read within NAV_FRESH_DAYS) must all be known.
"""
import re
from urllib.parse import unquote, urlsplit

from .util import days_since

MAX_IMPR_90D = 20               # impressions in 90 days on Google and Bing together: at or above, never noindexed
MAX_INDEXED_SHARE = 0.5         # only on sites Google indexes under half of
MIN_KNOWN = 20                  # pages with a Google verdict before the share means anything
NAV_SHARE = 0.5                 # a non-content link on this share of the site's read pages is site-wide navigation
NAV_MIN_SOURCES = 5
NAV_FRESH_DAYS = 14             # the home page must have been read this recently: else the navigation is unknown

KNOWN_BUCKETS = ("INDEXED", "CRAWLED_NOT_INDEXED", "DISCOVERED_NOT_INDEXED", "UNKNOWN_TO_GOOGLE", "GOOGLE_STALE",
                 "GOOGLE_PICKED_OTHER")
# Words that make a slug (any page) a trust or utility page. A post's slug must START with one (about-the-author,
# privacy-policy): a post about "what your numbers reveal about your soulmate" is not an about page.
TRUST_WORDS = frozenset({
    "about", "author", "authors", "contact", "privacy", "terms", "tos", "policy", "policies", "legal", "editorial",
    "editor", "editors", "methodology", "methodologies", "correction", "corrections", "disclosure", "disclosures",
    "disclaimer", "disclaimers", "safety", "affiliate-disclosure", "cookie", "cookies", "gdpr", "ccpa", "dmca",
    "imprint", "impressum", "accessibility", "home", "team", "fact-checking", "review-process", "how-we-test",
    "who-we-are", "meet-the-team", "our-story", "mission", "advertise", "transparency",
})
TRUST_SECTIONS = frozenset({"author", "authors", "about", "contact", "legal", "policies", "policy", "team"})
INDEXED_COVERAGE = re.compile(r"^(submitted and indexed|indexed, not submitted in sitemap|indexed\b)", re.I)
SEARCH_SOURCES = ("perf_google", "perf_bing", "trend", "equity", "inbound")


def _bare(url):
    p = urlsplit(url or "")
    return f"{p.scheme.lower()}://{(p.hostname or '').lower()}{(p.path or '/').rstrip('/')}"


def trust_reason(url, kind="", title=""):
    """Why this is a trust or utility page that is never noindexed, or None. Pure."""
    path = unquote(urlsplit(url or "").path or "/").lower()
    parts = [x for x in path.strip("/").split("/") if x]
    if not parts:
        return "the home page"
    if parts[0] in TRUST_SECTIONS and len(parts) > 1:
        return f"a trust page (/{parts[0]}/ section)"
    slug = parts[-1]
    words = re.split(r"[-_.]+", slug)
    phrases = set(words) | {"-".join(words[i:i + n]) for n in (2, 3) for i in range(len(words) - n + 1)}
    if (kind or "post") == "post":
        hit = next((w for w in TRUST_WORDS if slug == w or slug.startswith(w + "-")), None)
    else:                                   # pages, products, other: any trust word in the slug or the title
        hit = next((w for w in sorted(TRUST_WORDS) if w in phrases), None)
        if hit is None and title:
            tw = set(re.findall(r"[a-z]+", title.lower()))
            hit = next((w for w in sorted(TRUST_WORDS) if "-" not in w and w in tw), None)
    return f"a trust or utility page ('{hit}')" if hit else None


def nav_urls(db, site, now=None):
    """{bare url} the site's navigation links to, or None when the navigation is unknown (home page not read within
    NAV_FRESH_DAYS, or its links not stored). Navigation: a non-content link on the home page, or on NAV_SHARE of the
    site's read pages."""
    home = db.execute("SELECT u.url, a.checked_at FROM urls u JOIN audits a ON a.url=u.url WHERE u.site=? AND a.status=200 "
                      "AND (u.url=? OR u.url=?)", (site, f"https://{site}/", f"https://www.{site}/")).fetchone()
    if home is None or (days_since(home["checked_at"]) is None) or days_since(home["checked_at"]) > NAV_FRESH_DAYS:
        return None
    links = db.execute("SELECT dst, in_content FROM links WHERE src=?", (home["url"],)).fetchall()
    if not links:
        return None
    out = {_bare(r["dst"]) for r in links if not r["in_content"]}
    sources = db.execute("SELECT COUNT(DISTINCT l.src) FROM links l JOIN urls u ON u.url=l.src WHERE u.site=?",
                         (site,)).fetchone()[0] or 0
    if sources >= NAV_MIN_SOURCES:
        need = max(NAV_MIN_SOURCES, int(sources * NAV_SHARE + 0.999))
        for r in db.execute("SELECT l.dst, COUNT(DISTINCT l.src) AS n FROM links l JOIN urls u ON u.url=l.src "
                            "WHERE u.site=? AND l.in_content=0 GROUP BY l.dst HAVING n>=?", (site, need)):
            out.add(_bare(r["dst"]))
    return out


def indexed_share(db, site):
    """(share or None, pages with a Google verdict) from the current triage verdicts."""
    c = {r[0]: r[1] for r in db.execute("SELECT bucket, COUNT(*) FROM triage WHERE site=? GROUP BY bucket", (site,))}
    known = sum(c.get(b, 0) for b in KNOWN_BUCKETS)
    return (c.get("INDEXED", 0) / known if known >= MIN_KNOWN else None), known


class Context:
    """Per-site facts the page gates need, read once per site (nav and the site gate are whole-site reads)."""

    def __init__(self, db):
        self.db, self._site, self._nav = db, {}, {}

    def nav(self, site):
        if site not in self._nav:
            self._nav[site] = nav_urls(self.db, site)
        return self._nav[site]

    def site_checks(self, site):
        if site not in self._site:
            self._site[site] = site_checks(self.db, site, self)
        return self._site[site]

    def site_reasons(self, site):
        missing, fails = self.site_checks(site)
        return missing + fails


def site_checks(db, site, ctx=None):
    """(missing, fails): the site's sources that are unknown, stale or partial (each blocks the site: unknown is never
    0), and the site gates it fails on known data."""
    from .recovery import site_evidence
    missing, fails = [], []
    ev = site_evidence(db, site)
    for k in SEARCH_SOURCES:
        if ev.get(k) != "known":
            missing.append(f"source {k.replace('_', ' ')} is {ev.get(k)}: a missing source blocks the site, it never reads as 0")
    share, known = indexed_share(db, site)
    if share is None:
        missing.append(f"Google's index coverage is unknown ({known} pages with a verdict, need {MIN_KNOWN})")
    elif share >= MAX_INDEXED_SHARE:
        fails.append(f"the site is {share:.0%} indexed: pruning runs only on sites under {MAX_INDEXED_SHARE:.0%} indexed")
    if (ctx.nav(site) if ctx else nav_urls(db, site)) is None:
        missing.append(f"the site navigation is unknown (home page not read in the last {NAV_FRESH_DAYS} days)")
    return missing, fails


def site_reasons(db, site, ctx=None):
    """Why no page of this site may be noindexed now ([] = the site passes). A missing source blocks the site."""
    missing, fails = site_checks(db, site, ctx)
    return missing + fails


def page_reasons(db, site, url, action="noindex", ctx=None, kind=None, title=None):
    """Why this page must not be noindexed (or, for trust/nav, redirected) ([] = it passes). Reads the database as it is."""
    out = []
    u = db.execute("SELECT kind FROM urls WHERE url=?", (url,)).fetchone()
    a = db.execute("SELECT title FROM audits WHERE url=?", (url,)).fetchone()
    kind = kind if kind is not None else (u["kind"] if u else "")
    title = title if title is not None else (a["title"] if a else "")
    why = trust_reason(url, kind, title or "")
    if why:
        out.append(f"{why}: trust and utility pages are never noindexed")
    nav = ctx.nav(site) if ctx else nav_urls(db, site)
    if nav is not None and _bare(url) in nav:
        out.append("linked from the site navigation (menu, header or footer)")
    if action != "noindex":
        return out
    p = db.execute("SELECT gsc_clicks, gsc_impr, bing_clicks, bing_impr FROM perf WHERE url=?", (url,)).fetchone()
    gc, gi = (p["gsc_clicks"] or 0, p["gsc_impr"] or 0) if p else (0, 0)
    bc, bi = (p["bing_clicks"] or 0, p["bing_impr"] or 0) if p else (0, 0)
    e = db.execute("SELECT clicks, impr FROM page_equity WHERE url=?", (url,)).fetchone()
    hist = (e["clicks"] or 0) if e else 0
    t = db.execute("SELECT COALESCE(g_prev,0) AS g, COALESCE(b_prev,0) AS b FROM page_trend WHERE url=?", (url,)).fetchone()
    prev_g, prev_b = (t["g"], t["b"]) if t else (0, 0)
    if hist or gc or prev_g:
        out.append(f"Google clicks in the stored history ({hist} over 16 months, {gc} in 90 days)")
    if gi + bi >= MAX_IMPR_90D:
        out.append(f"{gi + bi} impressions in 90 days (Google {gi}, Bing {bi}; gate: under {MAX_IMPR_90D})")
    if bc or prev_b:
        out.append(f"Bing clicks ({bc} in 90 days)")
    links = db.execute("SELECT links FROM inbound_links WHERE url=?", (url,)).fetchone()
    if links is not None and links["links"]:
        out.append(f"{links['links']} inbound links from other sites (Bing's link report)")
    g = db.execute("SELECT coverage, verdict FROM gsc WHERE url=?", (url,)).fetchone()
    tr = db.execute("SELECT bucket FROM triage WHERE url=?", (url,)).fetchone()
    indexed = (g is not None and (INDEXED_COVERAGE.match(g["coverage"] or "") or g["verdict"] == "PASS")) or \
              (tr is not None and tr["bucket"] == "INDEXED")
    if indexed and (hist or gc or bc or prev_g or prev_b):
        out.append("Google reports it indexed and it has clicks")
    return out


def check(db, site, url, action="noindex", ctx=None, kind=None, title=None):
    """Every reason this noindex (or redirect) must not happen: site gates first, then the page's. [] = allowed."""
    ctx = ctx or Context(db)
    return list(ctx.site_reasons(site)) + page_reasons(db, site, url, action, ctx, kind, title)
