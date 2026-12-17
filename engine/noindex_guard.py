# -*- coding: utf-8 -*-
"""Noindex guard: the gates every engine noindex (and prune redirect) must pass, at proposal, at apply time and in the
restore list (noindex incident of 7-14 Dec 2026).

What happened: the prune queue noindexed 197 pages on 5 sites, 90 of them in 8 minutes on 7 Dec (cap 25 a site a day),
including trust pages (about, author, corrections policy, terms, privacy, editorial and safety pages, review
methodology) and 8 pages Google reported "Submitted and indexed". The plan judged pages one by one on clicks and
impressions; nothing kept trust and navigation pages out, and nothing asked whether the site was one where pruning is
the lever at all.

The gates, modelled on the AEO engine's prune (douphealth/aeo-optimization engine v6):
  trust     never about, author, contact, privacy, terms, policy, legal, editorial, methodology, corrections,
            disclosure/disclaimer, safety, affiliate disclosure, cookie, accessibility pages (English and the common
            French/German/Spanish/Italian slugs), or the home page;
  nav       never a page the site's navigation links to: a link outside the content (menu, header, footer, sidebar) on
            the home page, even if the body links to it too, or on at least NAV_SHARE of the site's read pages;
  site      only on a site Google indexes under 50% of (at least MIN_KNOWN pages with a verdict);
  evidence  no Google click over the stored history (16-month equity, 90-day, previous period), under 20 impressions
            in 90 days on Google and Bing together, no Bing click, no GA4 session in 90 days (any channel), no known
            inbound link, never a page Google reports indexed with any click;
  age       published at least MIN_AGE_DAYS (180) ago and unedited for MIN_UNEDITED_DAYS (90): the sitemap lastmod, which
            moves with any save, the engines' own included (it cannot tell who saved).
A missing source blocks the whole site, never reads as 0: search data (Google, Bing, trend, 16-month history), Bing's
link report, GA4's 90-day landing pages, Google's verdicts and the navigation (home page read within NAV_FRESH_DAYS)
must all be known. A page whose age or last edit is unknown is held too.

Deviations from the AEO engine's prune, stated: AEO also requires the page to be thin; here the prune plan requires a
quality flag (thin, trust risk, soft 404, template artefact) or a Google not-indexed verdict instead. AEO reads its
inbound links from Bing's GetLinkCounts as here. AEO's AI-referral gate is covered by the GA4 gate (AI assistants are
GA4 referral sessions); this engine has no separate AI-referral source.
"""
import re
from urllib.parse import unquote, urlsplit

from .util import bare_host, days_since, parse_ts

MAX_IMPR_90D = 20               # impressions in 90 days on Google and Bing together: at or above, never noindexed
MAX_INDEXED_SHARE = 0.5         # only on sites Google indexes under half of
MIN_KNOWN = 20                  # pages with a Google verdict before the share means anything
NAV_SHARE = 0.5                 # a non-content link on this share of the site's read pages is site-wide navigation
NAV_MIN_SOURCES = 5
NAV_FRESH_DAYS = 14             # the home page must have been read this recently: else the navigation is unknown
MIN_AGE_DAYS = 180              # AEO engine v6: older than 180 days ...
MIN_UNEDITED_DAYS = 90          # ... and unedited for 90
GA4_FRESH_DAYS = 7              # GA4's landing-page report must have been read this recently ...
GA4_MIN_WINDOW_DAYS = 85        # ... over (about) 90 days

KNOWN_BUCKETS = ("INDEXED", "CRAWLED_NOT_INDEXED", "DISCOVERED_NOT_INDEXED", "UNKNOWN_TO_GOOGLE", "GOOGLE_STALE",
                 "GOOGLE_PICKED_OTHER")
# Words that make a slug a trust or utility page. A page (or a URL of unknown kind: fail closed) matches on any word or
# phrase of its slug or title. A post matches when its slug starts with one (about-the-author, privacy-policy), ends
# with a trust ending (earnings-disclaimer, amazon-affiliate-disclosure, website-privacy-policy) or starts with "our-"
# followed by one (our-team, our-editorial-policy): a post about "what your numbers reveal about your soulmate" is not
# an about page.
TRUST_WORDS = frozenset({
    "about", "author", "authors", "contact", "privacy", "privacypolicy", "terms", "tos", "policy", "policies", "legal",
    "editorial", "editor", "editors", "methodology", "methodologies", "correction", "corrections", "disclosure",
    "disclosures", "disclaimer", "disclaimers", "safety", "affiliate-disclosure", "cookie", "cookies", "gdpr", "ccpa",
    "dmca", "imprint", "impressum", "accessibility", "home", "team", "fact-checking", "review-process", "how-we-test",
    "who-we-are", "meet-the-team", "our-story", "mission", "advertise", "transparency", "aboutus", "contactus",
    "termsofuse", "termsofservice",
    # French, German, Spanish, Italian, Dutch, Portuguese
    "mentions-legales", "politique-de-confidentialite", "confidentialite", "a-propos", "qui-sommes-nous",
    "conditions-generales", "cgu", "cgv", "datenschutz", "datenschutzerklarung", "datenschutzerklaerung", "uber-uns",
    "ueber-uns", "kontakt", "agb", "nutzungsbedingungen", "aviso-legal", "politica-de-privacidad", "privacidad",
    "sobre-nosotros", "contacto", "terminos", "chi-siamo", "contatti", "note-legali", "informativa-privacy",
    "over-ons", "sobre-nos", "politica-de-privacidade",
})
TRUST_ENDINGS = ("disclaimer", "disclaimers", "disclosure", "disclosures", "policy", "policies", "privacy", "terms",
                 "methodology", "terms-of-use", "terms-of-service", "terms-and-conditions", "impressum", "imprint")
TRUST_SECTIONS = frozenset({"author", "authors", "about", "contact", "legal", "policies", "policy", "team"})
INDEXED_COVERAGE = re.compile(r"^(submitted and indexed|indexed, not submitted in sitemap|indexed\b)", re.I)
SEARCH_SOURCES = ("perf_google", "perf_bing", "trend", "equity", "inbound")


def _bare(url):
    """The address without scheme, www., query or trailing slash, path unquoted and lower-cased: a menu link written
    http:// or with www. is the same page."""
    p = urlsplit(url or "")
    return f"{bare_host(p.hostname or '')}{unquote(p.path or '/').lower().rstrip('/')}"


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
    if kind == "post":
        rest = slug[4:] if slug.startswith("our-") else slug
        hit = next((w for w in sorted(TRUST_WORDS) if rest == w or rest.startswith(w + "-")), None) or \
            next((w for w in TRUST_ENDINGS if slug.endswith("-" + w)), None)
    else:                                   # pages, products, other, unknown: any trust word in the slug or the title
        hit = next((w for w in sorted(TRUST_WORDS) if w in phrases), None)
        if hit is None and title:
            tw = set(re.findall(r"[a-z]+", title.lower()))
            hit = next((w for w in sorted(TRUST_WORDS) if "-" not in w and w in tw), None)
    return f"a trust or utility page ('{hit}')" if hit else None


NAV = "COALESCE(in_nav, CASE WHEN in_content THEN 0 ELSE 1 END)"     # rows read before in_nav: the old flag


def nav_urls(db, site, now=None):
    """{bare url} the site's navigation links to, or None when the navigation is unknown (home page not read within
    NAV_FRESH_DAYS, or its links not stored). Navigation: a link outside the content on the home page (even if the
    body links there too), or on NAV_SHARE of the site's read pages."""
    home = db.execute("SELECT u.url, a.checked_at FROM urls u JOIN audits a ON a.url=u.url WHERE u.site=? AND a.status=200 "
                      "AND (u.url=? OR u.url=?)", (site, f"https://{site}/", f"https://www.{site}/")).fetchone()
    if home is None or (days_since(home["checked_at"]) is None) or days_since(home["checked_at"]) > NAV_FRESH_DAYS:
        return None
    links = db.execute(f"SELECT dst, {NAV} AS nav FROM links WHERE src=?", (home["url"],)).fetchall()
    if not links:
        return None
    out = {_bare(r["dst"]) for r in links if r["nav"]}
    sources = db.execute("SELECT COUNT(DISTINCT l.src) FROM links l JOIN urls u ON u.url=l.src WHERE u.site=?",
                         (site,)).fetchone()[0] or 0
    if sources >= NAV_MIN_SOURCES:
        need = max(NAV_MIN_SOURCES, int(sources * NAV_SHARE + 0.999))
        for r in db.execute("SELECT l.dst, COUNT(DISTINCT l.src) AS n FROM links l JOIN urls u ON u.url=l.src "
                            f"WHERE u.site=? AND {NAV.replace('in_', 'l.in_')}=1 GROUP BY l.dst HAVING n>=?",
                            (site, need)):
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
    ga4 = ga4_state(db, site)
    if ga4:
        missing.append(ga4)
    return missing, fails


def ga4_state(db, site):
    """None when GA4's 90-day landing-page report for the site is known (state ok, read within GA4_FRESH_DAYS, a window
    of about 90 days), else why not. A site without a GA4 property is unknown too: no visit data is not zero visits."""
    from . import store
    g = store.get_meta(db, site).get("ga4") or {}
    if g.get("state") != "ok" or not g.get("fetched_at"):
        why = g.get("state") or "never read"
        return f"source GA4 is unknown ({why}): a missing source blocks the site"
    age = days_since(g["fetched_at"])
    if age is None or age > GA4_FRESH_DAYS:
        return f"source GA4 is stale (read {str(g['fetched_at'])[:10]}): a missing source blocks the site"
    w = g.get("window") or {}
    a, b = parse_ts(str(w.get("start") or "")), parse_ts(str(w.get("end") or ""))
    if not a or not b or (b - a).days < GA4_MIN_WINDOW_DAYS:
        return "source GA4 covers less than 90 days: a missing source blocks the site"
    return None


def site_reasons(db, site, ctx=None):
    """Why no page of this site may be noindexed now ([] = the site passes). A missing source blocks the site."""
    missing, fails = site_checks(db, site, ctx)
    return missing + fails


def page_reasons(db, site, url, action="noindex", ctx=None, kind=None, title=None, at=None):
    """Why this page must not be noindexed (or, for trust/nav, redirected) ([] = it passes). Reads the database as it is."""
    missing, fails = page_checks(db, site, url, action, ctx, kind, title, at)
    return fails + missing


def _age(stamp, at):
    t = parse_ts(str(stamp or ""))
    if t is None:
        return None
    ref = parse_ts(at) if at else None
    if ref is None:
        return days_since(stamp)
    if t.tzinfo is None and ref.tzinfo is not None:
        t = t.replace(tzinfo=ref.tzinfo)
    if ref.tzinfo is None and t.tzinfo is not None:
        ref = ref.replace(tzinfo=t.tzinfo)
    return (ref - t).total_seconds() / 86400


def page_checks(db, site, url, action="noindex", ctx=None, kind=None, title=None, at=None):
    """(missing, fails) for one page. at: judge age and last edit as of this time (the restore list judges each rule
    as of when it was set); search evidence is always the stored one."""
    out, missing = [], []
    u = db.execute("SELECT kind, lastmod, published, first_seen FROM urls WHERE url=?", (url,)).fetchone()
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
        return missing, out
    age = _age((u["published"] or u["first_seen"]) if u else None, at)
    if age is None:
        missing.append("its publication date is unknown")
    elif age < MIN_AGE_DAYS:
        out.append(f"published {age:.0f} days {'before the rule' if at else 'ago'} (gate: {MIN_AGE_DAYS}+)")
    lastmod = u["lastmod"] if u else None
    if lastmod and at and (_age(lastmod, at) or 0) < 0:
        lastmod = _edit_before(db, url, at)                # edited since: the last save seen before the rule, if any
    edited = _age(lastmod, at)
    if edited is None:
        missing.append("its last edit date is unknown")
    elif edited < MIN_UNEDITED_DAYS:
        out.append(f"edited {edited:.0f} days {'before the rule' if at else 'ago'} (gate: unedited {MIN_UNEDITED_DAYS}+ days)")
    try:
        sessions = db.execute("SELECT COALESCE(SUM(sessions), 0) FROM ga4_pages WHERE url=? AND channel='all'",
                              (url,)).fetchone()[0] or 0
        if not sessions:
            sessions = db.execute("SELECT COALESCE(MAX(sessions), 0) FROM ga4_pages WHERE url=?", (url,)).fetchone()[0] or 0
    except Exception:
        sessions = 0
    if sessions:
        out.append(f"{sessions} GA4 sessions in 90 days")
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
    return missing, out


def _edit_before(db, url, at):
    """The newest modified date WordPress showed for the page before `at` (post_saves), or None."""
    try:
        r = db.execute("SELECT MAX(modified) FROM post_saves WHERE url=? AND modified<=?", (url, str(at)[:19])).fetchone()
        return r[0] if r else None
    except Exception:
        return None


def check(db, site, url, action="noindex", ctx=None, kind=None, title=None):
    """Every reason this noindex (or redirect) must not happen: site gates first, then the page's. [] = allowed."""
    ctx = ctx or Context(db)
    return list(ctx.site_reasons(site)) + page_reasons(db, site, url, action, ctx, kind, title)
