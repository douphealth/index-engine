# -*- coding: utf-8 -*-
"""Stage 2 - fetch every URL the way a crawler would and record what blocks indexing.

Per page: final status, redirect hops, noindex (meta or X-Robots-Tag), robots.txt rules for
Googlebot and bingbot, canonical target, main-content word count, a content sketch for
near-duplicate detection, and every internal link (to find orphans and plan internal links).
Read-only: plain GETs, a few per host at a time.
"""
import datetime as dt
import hashlib
import json
import re
import threading
import time
from collections import defaultdict, deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib import robotparser
from urllib.parse import urlsplit

import requests

from . import aeo, alerts, config, store
from .util import days_since, get, log, norm, now_iso, parse_ts, same_page, same_site

VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
BOILER = {"nav", "header", "footer", "aside", "form", "script", "style", "noscript", "svg", "template", "iframe", "select"}
CONTENT_CLASS = re.compile(r"\b(entry-content|post-content|article-content|td-post-content|single-content|post-body|"
                           r"entry__content|wp-block-post-content|article-body|blog-post)\b", re.I)
WORD = re.compile(r"[^\W_]+(?:['’][^\W_]+)?", re.U)
SKIP_LINK = re.compile(r"/(wp-admin|wp-login|wp-json|feed|xmlrpc|cdn-cgi)(/|$)|\.(jpe?g|png|webp|gif|svg|avif|pdf|zip|css|js|xml)$", re.I)
SKETCH_K = 96
MAX_BYTES = 4_000_000


class PageParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack = []                      # (tag, is_content, is_boiler)
        self.content = self.boiler = 0
        self.saw_content = False
        self.title, self.h1 = [], []
        self.title_done = self.h1_done = False
        self.meta_robots, self.canonical = [], None
        self.description = None              # <meta name="description">, for the click-through advice
        self.links = []                      # (href, in_content)
        self.words_content, self.words_body = [], []
        self.text_content, self.text_body = [], []   # raw text, for the trust scan

    def _in(self, tag):
        return any(t == tag for t, _, _ in self.stack)

    def handle_starttag(self, tag, attrs):
        a = {k: (v or "") for k, v in attrs}
        if tag == "meta":
            name = a.get("name", "").lower()
            if name in ("robots", "googlebot", "bingbot"):
                self.meta_robots.append((name, a.get("content", "").lower()))
            elif name == "description" and self.description is None:
                self.description = re.sub(r"\s+", " ", a.get("content", "")).strip()
            return
        if tag == "link":
            if "canonical" in a.get("rel", "").lower().split() and self.canonical is None:
                self.canonical = a.get("href", "").strip()
            return
        if tag in VOID:
            return
        if tag == "a" and a.get("href"):
            self.links.append((a["href"], self.content > 0 and self.boiler == 0))
        is_content = tag in ("article", "main") or bool(CONTENT_CLASS.search(a.get("class", "")))
        is_boiler = tag in BOILER
        self.stack.append((tag, is_content, is_boiler))
        self.content += is_content
        self.boiler += is_boiler
        self.saw_content |= is_content

    def handle_endtag(self, tag):
        if tag in VOID:
            return
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                for t, c, b in self.stack[i:]:
                    self.content -= c
                    self.boiler -= b
                    if t == "h1" and self.h1:
                        self.h1_done = True
                    if t == "title" and self.title:
                        self.title_done = True
                del self.stack[i:]
                return

    def handle_data(self, data):
        top = self.stack[-1][0] if self.stack else ""
        if top == "title":
            if not self.title_done and not self._in("svg"):    # the document title, not an SVG icon's <title>
                self.title.append(data)
            return
        if self.boiler:
            return
        if not self.h1_done and self._in("h1"):
            self.h1.append(data)
        words = WORD.findall(data)
        if not words:
            return
        (self.words_content if self.content > 0 else self.words_body).extend(words)
        (self.text_content if self.content > 0 else self.text_body).append(data)


# Phrasings that read as invented first-hand experience or statistics (portfolio guardrail 4). A match is a prompt
# to verify, not proof: each needs a named, checkable source next to it or should go.
TRUST_PATTERNS = [
    ("first-hand practice", r"\bin (?:my|our) (?:\d+ years of )?(?:practice|clinic|kennel|lab)\b"),
    ("own clients/patients", r"\b(?:my|our) (?:clients|patients)\b"),
    ("treated/tested N", r"\b(?:I|we)(?:'ve| have)? (?:personally )?(?:treated|coached|trained|tested|helped|reviewed) "
                         r"(?:over |more than |hundreds of |thousands of )?[\d,]{2,}"),
    ("certified first person", r"\bas an? (?:certified|licensed|registered|board-certified) "
                               r"(?:personal trainer|trainer|coach|nutritionist|dietitian|veterinarian|vet|exterminator|"
                               r"pest control (?:technician|professional)|physician|doctor|numerologist|astrologer)\b"),
    ("share of own clients", r"\b\d{2,3}% of (?:my|our) (?:clients|patients|readers|customers|users|members)\b"),
    ("rating with review count", r"\b[3-5]\.\d\s*(?:/\s*5|out of 5|stars?)?\s*\(?\s*(?:from |based on )?[\d,]{3,}\s+(?:reviews|ratings)\b"),
    ("named doctor + year", r"\bDr\.\s+[A-Z][\w'-]+(?:\s+[A-Z][\w'-]+)?,?\s*\(?20\d\d\)?"),
    ("study claim to verify", r"\b[Aa] (?:20\d\d|recent|new) (?:study|survey|trial) (?:by|from|at|of) (?:Dr\.|Professor|researchers at)"),
    # Added 28 Oct 2026 from what the patterns above missed on a real site: quotes credited to a named expert with a job title or
    # institution but no year, bylines nobody can check, placeholder names, invented experiments and invented testing panels.
    ("named expert quote", r"[—–-]\s*(?:\w+ ){0,8}by\s+(?:Dr\.|Prof\.|Professor)\s+[A-Z][\w'’-]+(?:\s+[A-Z][\w'’-]+)?"
                           r"|[—–-]\s*(?:Dr\.|Prof\.|Professor)\s+[A-Z][\w'’-]+(?:\s+[A-Z][\w'’-]+)?,"),
    ("named expert says", r"\b(?:says|said|according to|explains|notes)\s+(?:Dr\.|Prof\.|Professor)\s+[A-Z][\w'’-]+(?:\s+[A-Z][\w'’-]+)?,\s*[a-zA-Z]"),
    ("named expert in brackets", r"\(\s*(?:Dr\.|Prof\.)\s+[A-Z][\w'’-]+(?:\s+[A-Z][\w'’-]+)?,\s*[A-Za-z][^)]{2,60}\)"),
    ("author byline to verify", r"\b(?:Written|Reviewed|Medically reviewed|Fact[- ]checked) by:?\s*(?:Dr\.|Prof\.)\s+[A-Z]"),
    ("placeholder name", r"\b(?:By\s+)?(?:John|Jane) Doe\b"),
    ("invented experiment", r"\bI (?:split|recruited|enrolled|surveyed|tracked) \d+ (?:volunteers|participants|runners|people|clients|lifters)\b"),
    ("claimed testing panel", r"\b(?:our|my) (?:panel|team|lab|experts?|dietitians?|nutritionists?|testers?)\b[^.]{0,80}\b(?:blind-tested|tested|evaluated|rated)\b"),
    ("tested everything", r"\b(?:we|I)(?:'ve| have)? (?:personally )?(?:blind-tested|tested|reviewed) (?:every|each|all|dozens of|hundreds of)\b"),
]
# Patterns that name people are case-sensitive on purpose: a capital letter is part of the signal.
TRUST_RE = [(label, re.compile(rx, 0 if ("Dr\\." in rx or "[A-Z]" in rx) else re.I)) for label, rx in TRUST_PATTERNS]


# Whole images pasted into the HTML (an <img src> or a JSON-LD "url" holding base64): they make a page megabytes heavy, and a
# data: URI is not a valid structured-data image URL. Only payloads over 2,000 characters count (tiny inline icons are fine).
INLINE_B64 = re.compile(r"(?:data:)?image/[a-z0-9.+-]+;base64,([A-Za-z0-9+/=]{2000,})")


LD_JSON = re.compile(r"<script\b[^>]*type=[\"']application/ld\+json[\"'][^>]*>(.*?)</script>", re.S | re.I)


def jsonld_health(html):
    """(structured-data blocks, blocks that do not parse). Search engines and AI answer engines ignore a block they
    cannot parse, so a broken one is as good as none. HTML comments WordPress wraps around a block are tolerated."""
    blocks = LD_JSON.findall(html)
    bad = 0
    for b in blocks:
        b = re.sub(r"^\s*(?:<!--|<!\[CDATA\[)|(?:-->|\]\]>)\s*$", "", b.strip())
        if not b:
            continue
        try:
            json.loads(b)
        except ValueError:
            bad += 1
    return len(blocks), bad


def trust_scan(text, limit=8):
    hits, spans = [], []
    for label, rx in TRUST_RE:
        for m in rx.finditer(text):
            if any(m.start() < e and s < m.end() for s, e in spans):
                continue                                    # the same words were already matched by another pattern
            spans.append((m.start(), m.end()))
            a, b = max(0, m.start() - 90), min(len(text), m.end() + 60)
            hits.append({"kind": label, "excerpt": re.sub(r"\s+", " ", text[a:b]).strip()})
            if len(hits) >= limit:
                return hits
    return hits


def sketch(words):
    """Bottom-k sketch of 5-word shingles: compact, and comparable across pages for near-duplicates."""
    toks = [w.lower() for w in words[:6000]]
    hashes = set()
    for i in range(max(0, len(toks) - 4)):
        h = hashlib.blake2b(" ".join(toks[i:i + 5]).encode(), digest_size=8).digest()
        hashes.add(int.from_bytes(h, "big") >> 1)
    return sorted(hashes)[:SKETCH_K]


def robots_parser(robots_txt):
    rp = robotparser.RobotFileParser()
    rp.parse((robots_txt or "").splitlines())
    return rp


def _noindex(meta_robots, x_robots):
    for name, content in meta_robots:
        if name in ("robots", "googlebot") and re.search(r"\b(noindex|none)\b", content):
            return "meta"
    for part in (x_robots or "").lower().split(","):
        part = part.strip()
        if re.search(r"\b(noindex|none)\b", part) and (":" not in part or part.split(":")[0].strip() in ("googlebot", "all")):
            return "header"
    return None


TRANSIENT_STATUS = (429, 500, 502, 503, 504)
RETRY_WAIT_DEFAULT, RETRY_WAIT_MAX = 2.0, 10.0
RETRY_HOLD = 300            # a Retry-After this long (seconds) is not waited out: the site's audit ends for this run
# A longer Retry-After is taken as this (a day: the next daily run asks again). 'Retry-After: 1e12' had crashed every
# audit and fresh tick (OverflowError), and a maintenance page's year would have held the site's failed pages a year.
RETRY_AFTER_MAX = 86400


def _is_challenge(r, body):
    return r.status_code in (403, 429, 503) and (r.headers.get("cf-mitigated") == "challenge" or b"Just a moment" in body[:5000])


def retry_after(r):
    """Seconds the server asked us to stay away (its Retry-After, as a number or a date), or None when it did not say."""
    raw = (r.headers.get("Retry-After") or "").strip()
    if not raw:
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(raw)
        if when.tzinfo is None:
            when = when.replace(tzinfo=dt.timezone.utc)
        return max(0.0, (when - dt.datetime.now(dt.timezone.utc)).total_seconds())
    except (TypeError, ValueError):
        return None


def _retry_wait(r):
    """Seconds to wait before the one retry: Retry-After when the server gave one, capped."""
    asked = retry_after(r)
    return RETRY_WAIT_DEFAULT if asked is None else min(RETRY_WAIT_MAX, asked)


def asks_to_come_back_later(r, body):
    """Seconds, when an overloaded-server answer (429/5xx) says to stay away for RETRY_HOLD or longer; else 0.
    That is the site announcing an outage, not a page being slow: tenderatlas.shop answers 503 with Retry-After 3600
    while its database is down (seen 26 Nov 2026, when the audit then waited 10 s on each of 400 such pages). A retry
    seconds later cannot succeed, every further request loads a site that is already failing, and the answer says
    nothing about the page."""
    if r.status_code not in TRANSIENT_STATUS or _is_challenge(r, body):
        return 0
    asked = retry_after(r) or 0
    return int(min(asked, RETRY_AFTER_MAX)) if asked >= RETRY_HOLD else 0


def _fetch(url, headers=None):
    """GET a page, retrying once on an overloaded-server answer (429/5xx) or a dropped connection.
    A single transient 503 must not be recorded as the page's state: regressions() would report an indexable page as
    'now HTTP 503' (seen on a Cloudflare-hosted site on 25 Nov 2026, where the error page even carried noindex).
    Firewall challenges and read timeouts are not retried (a retry cannot pass the first, and doubles the second).
    Returns (response, body, what the first attempt got if it was retried, start time of the attempt kept): the page's
    timing excludes the wait, and the pacing still learns that the site was overloaded."""
    retried = None
    for attempt in (1, 2):
        t0 = time.time()
        try:
            r = get(url, stream=True, allow_redirects=True, **({"headers": headers} if headers else {}))
            body = r.raw.read(MAX_BYTES, decode_content=True)
            r.close()
        except requests.exceptions.ConnectionError:
            if attempt == 2:
                raise
            retried = "connection"
            time.sleep(RETRY_WAIT_DEFAULT)
            continue
        if attempt == 1 and r.status_code in TRANSIENT_STATUS and not _is_challenge(r, body):
            if asks_to_come_back_later(r, body):
                return r, body, retried, t0          # the site said when to come back: no wait, no second request
            retried = str(r.status_code)
            time.sleep(_retry_wait(r))
            continue
        return r, body, retried, t0


_AEO_LOGGED = set()             # (site, UTC day) whose failed feature extraction was logged
_AEO_LOCK = threading.Lock()


def _aeo_failed(url, e):
    """Log a page whose answer-readiness evidence could not be read, once per site and day: the page is audited as
    usual and only counts as without features, so a systematic fault shows here rather than nowhere (EC9)."""
    site = (urlsplit(url).hostname or "").removeprefix("www.")
    key = (site, dt.datetime.now(dt.timezone.utc).date())
    with _AEO_LOCK:
        if key in _AEO_LOGGED:
            return
        _AEO_LOGGED.add(key)
    log(f"[aeo] {site}: answer-readiness evidence not read from {url} ({type(e).__name__}: {str(e)[:120]}); "
        "the page is audited as usual; further failures on this site today are not logged")


# Columns of the stored audit row a 304 carries forward unchanged (everything the page's body decided).
CARRIED = ("final_url", "ctype", "noindex", "noindex_src", "canonical", "canonical_state", "title", "h1", "words",
           "sketch", "out_links", "trust", "bytes", "inline_b64", "description", "jsonld", "jsonld_errors", "body_at")


def conditional_headers(prior):
    """If-None-Match / If-Modified-Since from the stored row, or None when the page must be read in full: the last
    answer was not a plain 200 of the page itself, it carried no validator, or its body is older than
    AUDIT_CONDITIONAL_MAX_DAYS (so a parser or feature change reaches every page within that time)."""
    if not prior or prior.get("status") != 200 or prior.get("hops") or prior.get("error"):
        return None
    age = days_since(prior.get("body_at"))
    if age is None or age > config.AUDIT_CONDITIONAL_MAX_DAYS:
        return None
    h = {}
    if prior.get("etag"):
        h["If-None-Match"] = prior["etag"]
    if prior.get("last_modified"):
        h["If-Modified-Since"] = prior["last_modified"]
    return h or None


def _not_modified(rec, r, prior):
    """The audit row of a page that answered 304 to a conditional request: the stored findings stand, with this
    answer's time and any new validator. links=None tells save() to keep the page's stored links."""
    for k in CARRIED:
        rec[k] = prior.get(k)
    rec["status"], rec["hops"], rec["final_url"] = 200, 0, rec["final_url"] or rec["url"]
    rec["etag"] = r.headers.get("ETag") or prior.get("etag")
    rec["last_modified"] = r.headers.get("Last-Modified") or prior.get("last_modified")
    rec["links"], rec["not_modified"] = None, True
    return rec


def fetch_page(url, rp, keep_terms=False, prior=None):
    """One crawler-like GET of url and what it says about indexing. prior (optional): the page's stored audit row; when
    it allows (conditional_headers), the request is conditional and a 304 keeps that row (_not_modified)."""
    rec = {"url": url, "checked_at": now_iso(), "status": None, "final_url": None, "hops": 0, "ctype": "",
           "ms": None, "noindex": 0, "noindex_src": None, "canonical": None, "canonical_state": None,
           "title": "", "h1": "", "words": 0, "sketch": "[]", "out_links": 0, "error": None, "trust": None, "links": [],
           "bytes": None, "inline_b64": None, "description": None, "jsonld": None, "jsonld_errors": None,
           "etag": None, "last_modified": None, "body_at": None}
    rec["robots_google"] = int(rp.can_fetch("Googlebot", url))
    rec["robots_bing"] = int(rp.can_fetch("bingbot", url))
    t0 = time.time()
    cond = conditional_headers(prior)
    try:
        r, body, rec["retried"], t0 = _fetch(url, cond)   # "retried" is for the pacing only; save() drops it
        if cond and r.status_code == 304:
            # A 304 after a redirect, or one that names a robots rule, is not trusted to stand for the stored page.
            if not r.history and not r.headers.get("X-Robots-Tag"):
                rec["ms"] = int((time.time() - t0) * 1000)
                return _not_modified(rec, r, prior)
            r, body, rec["retried"], t0 = _fetch(url)
    except Exception as e:
        rec["ms"] = int((time.time() - t0) * 1000)
        rec["error"] = type(e).__name__ + ": " + str(e)[:200]
        return rec
    rec["ms"] = int((time.time() - t0) * 1000)
    rec["bytes"] = len(body)
    rec["status"], rec["final_url"], rec["hops"] = r.status_code, norm(r.url), len(r.history)
    rec["ctype"] = r.headers.get("Content-Type", "").split(";")[0].strip()
    if r.status_code == 200 and not r.history:
        rec["etag"], rec["last_modified"] = r.headers.get("ETag"), r.headers.get("Last-Modified")
        rec["body_at"] = rec["checked_at"]
    x_robots = r.headers.get("X-Robots-Tag", "")
    link_hdr = r.headers.get("Link", "")
    if _is_challenge(r, body):
        rec["error"] = "bot challenge"           # a firewall answered, not the page; do not report it as broken
        return rec
    hold = asks_to_come_back_later(r, body)
    if hold:
        rec["hold"], rec["error"] = hold, "asked to come back later"     # run() ends the site's audit; never stored
        return rec
    if "html" not in rec["ctype"]:
        src = _noindex([], x_robots)
        rec["noindex"], rec["noindex_src"] = int(bool(src)), src
        return rec

    enc = r.encoding if r.encoding and "charset" in r.headers.get("Content-Type", "").lower() else "utf-8"
    try:
        html = body.decode(enc, errors="replace")
    except LookupError:
        html = body.decode("utf-8", errors="replace")
    rec["inline_b64"] = sum(len(m) for m in INLINE_B64.findall(html))
    rec["jsonld"], rec["jsonld_errors"] = jsonld_health(html)
    p = PageParser()
    try:
        p.feed(html)
        p.close()
    except Exception as e:
        rec["error"] = "parse: " + str(e)[:150]

    src = _noindex(p.meta_robots, x_robots)
    rec["noindex"], rec["noindex_src"] = int(bool(src)), src
    canonical = p.canonical
    if not canonical:
        m = re.search(r'<([^>]+)>\s*;\s*rel="?canonical"?', link_hdr, re.I)
        canonical = m.group(1) if m else None
    if canonical:
        rec["canonical"] = norm(canonical, base=r.url)
        rec["canonical_state"] = "self" if same_page(rec["canonical"], r.url) else "other"
    else:
        rec["canonical_state"] = "missing"
    rec["title"] = re.sub(r"\s+", " ", "".join(p.title)).strip()[:300]
    rec["h1"] = re.sub(r"\s+", " ", "".join(p.h1)).strip()[:300]
    rec["description"] = p.description[:400] if p.description is not None else None
    use_content = p.saw_content and len(p.words_content) >= 50
    main = p.words_content if use_content else p.words_body + p.words_content
    rec["words"] = len(main)
    rec["sketch"] = json.dumps(sketch(main))
    text = " ".join(p.text_content if use_content else p.text_body + p.text_content)[:300_000]
    hits = trust_scan(text)
    rec["trust"] = json.dumps(hits) if hits else None
    if not rec["error"]:
        # AI answer readiness evidence from the same HTML (engine/aeo.py); stored apart from audits by save()
        try:
            rec["aeo"] = aeo.extract(html, r.url, keep_terms)
        except Exception as e:                  # never at the cost of the audit: the page just has no features
            rec["aeo"] = None
            _aeo_failed(r.url, e)

    links, site_host = {}, urlsplit(r.url).netloc
    for href, in_content in p.links:
        dst = norm(href, base=r.url)
        if not dst or not same_site(dst, site_host) or SKIP_LINK.search(urlsplit(dst).path) or same_page(dst, r.url):
            continue
        # Two flags per destination: linked from the content anywhere, and linked outside it anywhere (menu, header,
        # footer, sidebar). A page in the header menu AND in the body text is both; merging them into one flag made it
        # look like a content-only link and hid it from the noindex guard's navigation gate.
        c, nav = links.get(dst, (False, False))
        links[dst] = (c or bool(in_content), nav or not in_content)
    rec["links"] = [(d, c, nav) for d, (c, nav) in links.items()]
    rec["out_links"] = len(links)
    return rec


FAILED, NEW, AGAIN = 0, 1, 2       # due_rows priorities: a failed answer read again, a never-fetched page, any other re-read


def note_come_back(db, site, seconds):
    """Remember that the site answered "come back in `seconds`" (a Retry-After of RETRY_HOLD or more, at most
    RETRY_AFTER_MAX): due_rows does not read its failed pages again before then (meta audit_back_at). An audit that
    reads the site to its end, or a fresh tick whose pages all answer, clears it (site_answers_again)."""
    try:
        wait = min(max(0.0, float(seconds or 0)), RETRY_AFTER_MAX)
    except (TypeError, ValueError):
        wait = 0.0
    if wait != wait:                                    # NaN
        wait = 0.0
    when = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=int(wait))
    store.set_meta(db, site, audit_back_at=when.replace(microsecond=0).isoformat())


def site_answers_again(db, site):
    """The site answered normally again: its failed pages need not wait for an earlier Retry-After any longer."""
    if store.get_meta(db, site).get("audit_back_at"):
        store.set_meta(db, site, audit_back_at=None)


def _failed_answer(status, error):
    """True when the stored answer was not the page's own: no answer, a 429, a 5xx, or a fetch error (a firewall
    challenge, a parse failure). Such a page is read again after AUDIT_RECHECK_FAILED_MINUTES."""
    return bool(error) or status is None or status == 429 or status >= 500


def _failure_kind(status, error):
    """'failed' (no answer of the page's own: _failed_answer), '4xx' (not found, gone, forbidden ...) or None."""
    if _failed_answer(status, error):
        return "failed"
    return "4xx" if 400 <= status < 500 else None


def _failed_since(db, rec):
    """When the page's current run of failed answers of this kind began (audits.failed_since): this fetch's own time
    when it is the first, the earlier start when the previous answer failed the same way, None when it answered."""
    kind = _failure_kind(rec.get("status"), rec.get("error"))
    if not kind:
        return None
    prev = db.execute("SELECT checked_at, status, error, failed_since FROM audits WHERE url=?", (rec["url"],)).fetchone()
    if prev is None or _failure_kind(prev["status"], prev["error"]) != kind:
        return rec.get("checked_at")
    return prev["failed_since"] or prev["checked_at"]


def _first_failure(failed_since, checked_at):
    """True when the stored failed answer is the start of its run of failures, or was read within
    AUDIT_FAILED_FIRST_HOURS of that start (a row from before 1 Dec 2026, without failed_since, counts as one)."""
    since, read = parse_ts(failed_since), parse_ts(checked_at)
    return not (since and read) or (read - since).total_seconds() < config.AUDIT_FAILED_FIRST_HOURS * 3600


def due_rows(db, sites, force=False, max_per_site=None, held=None):
    """{site: [(priority, url, site, lastmod)]}: the pages to fetch this run. A page is due when it was never fetched,
    its last fetch failed at least AUDIT_RECHECK_FAILED_MINUTES ago (no answer, 429, 5xx or a fetch error; never before
    the site's stored Retry-After, meta audit_back_at), the sitemap lists it although it answered 4xx at least
    AUDIT_RECHECK_BROKEN_DAYS ago (a listed page that is "not found" is a contradiction, and usually a passing fault of
    the site: it is not left standing for a week), its sitemap lastmod moved, or it is older than AUDIT_MAX_AGE_DAYS.
    A page whose server-side failure is still within that wait is not read again yet, whatever else makes it due.

    Since 30 Nov 2026 a capped run (AUDIT_MAX_PER_SITE, or the site's AUDIT_SITE_MAX) takes those failed pages FIRST
    (priority FAILED, oldest first), then never-fetched pages (NEW), then the longest unchecked (AGAIN). Until a failed
    answer is read again it shows as a current block: tenderatlas.shop's 1,296 404/503 answers of 25-26 Nov 2026 stayed
    "broken" on Today for five days while 2,500 newer pages of the site were read without one failure.
    Since 1 Dec 2026 only a failure's first re-read goes first (_first_failure): a page that failed the same way again
    on a later day is the page's own state, such as a deleted post the sitemap keeps listing, and is re-read among the
    AGAIN pages. And the failed pages never take the share of the run (AUDIT_RECHECK_SHARE of it) that never-fetched
    pages need: 1,100 listed 404s on a site with a cap of 500 had filled every run, and its new pages were never read.
    Of what is left, a third (AUDIT_RECHECK_SHARE) is kept for the re-reads when new pages would fill it: a site that
    publishes more new pages each day than one run takes would otherwise never have a stale page read again. `held`,
    when given, receives {site: pages left for later runs}."""
    rows = db.execute(f"""SELECT u.url, u.site, u.lastmod, u.in_sitemap, a.checked_at, a.lastmod_at_check, a.error, a.status,
                                 a.failed_since, a.noindex, a.hops,
                                 (COALESCE(e.clicks,0) + COALESCE(e.impr,0) + COALESCE(p.gsc_impr,0) + COALESCE(p.bing_impr,0)) > 0
                                     OR NOT EXISTS (SELECT 1 FROM submissions s WHERE s.url=u.url
                                                    AND s.http_status BETWEEN 200 AND 299) AS worth
                          FROM urls u LEFT JOIN audits a ON a.url=u.url LEFT JOIN page_equity e ON e.url=u.url
                          LEFT JOIN perf p ON p.url=u.url
                          WHERE (u.in_sitemap=1 OR u.in_wp=1) AND u.site IN ({','.join('?' * len(sites))})""",
                      list(sites)).fetchall()
    now = dt.datetime.now(dt.timezone.utc)
    from .submit import lastmod_state
    uncertain_left = defaultdict(lambda: config.AUDIT_UNCERTAIN_PER_RUN)
    back_at = {s: parse_ts(store.get_meta(db, s).get("audit_back_at")) for s in sites}
    per_site = defaultdict(list)
    for r in rows:
        age = days_since(r["checked_at"])
        changed = r["lastmod"] and r["lastmod"] != r["lastmod_at_check"]
        status = r["status"]
        failed = age is not None and _failed_answer(status, r["error"])
        if failed:
            back = back_at.get(r["site"])
            waited = age * 1440 >= config.AUDIT_RECHECK_FAILED_MINUTES and not (back and back > now)
            if not (waited or force):
                continue                                    # too soon: the site gets its time to recover
        broken_listed = (r["in_sitemap"] and not failed and age is not None and status is not None
                         and 400 <= status < 500 and age >= config.AUDIT_RECHECK_BROKEN_DAYS)
        # Recovery P0: a page that looks indexable but whose lastmod cannot date the version (missing, unparseable, in
        # the future) is submitted only on a read within SUBMIT_NO_LASTMOD_DAYS; the valuable or never-accepted ones
        # are read that often, AUDIT_UNCERTAIN_PER_RUN a site per run at most.
        uncertain = (not failed and age is not None and age > config.SUBMIT_NO_LASTMOD_DAYS and status == 200
                     and not r["noindex"] and not r["hops"] and r["worth"]
                     and lastmod_state(r["lastmod"], now) != "ok" and uncertain_left[r["site"]] > 0)
        if uncertain and not (force or broken_listed or age > config.AUDIT_MAX_AGE_DAYS or changed):
            uncertain_left[r["site"]] -= 1
        if force or failed or broken_listed or age is None or age > config.AUDIT_MAX_AGE_DAYS or changed or uncertain:
            first = (failed or broken_listed) and _first_failure(r["failed_since"], r["checked_at"])
            prio = FAILED if first else NEW if age is None else AGAIN
            per_site[r["site"]].append((prio, r["checked_at"] or "", r["url"], r["site"], r["lastmod"]))
    out = {}
    for site, items in per_site.items():
        items.sort()
        cap = max_per_site or (None if force else config.AUDIT_SITE_MAX.get(site, config.AUDIT_MAX_PER_SITE))
        if cap and len(items) > cap:
            if held is not None:
                held[site] = len(items) - cap
            fail, new, again = ([x for x in items if x[0] == p] for p in (FAILED, NEW, AGAIN))
            fail = fail[:cap - min(len(new), int(cap * config.AUDIT_RECHECK_SHARE))]    # new pages keep their share
            room = cap - len(fail)
            n_again = min(len(again), max(int(room * config.AUDIT_RECHECK_SHARE), room - len(new)))
            items = fail + new[:room - n_again] + again[:n_again]
        out[site] = [(p, url, s, lastmod) for p, _, url, s, lastmod in items]
    return out


def _indexable(status, hops, noindex, canonical_state, robots_google):
    return status == 200 and not hops and not noindex and canonical_state != "other" and bool(robots_google)


def _why_blocked(rec):
    if rec["status"] != 200:
        return f"HTTP {rec['status']}"
    if rec["hops"]:
        return f"redirecting to {rec['final_url']}"
    if rec["noindex"]:
        return f"noindex ({rec['noindex_src']})"
    if rec["canonical_state"] == "other":
        return f"canonical pointing to {rec['canonical']}"
    return "blocked by robots.txt"


_path = alerts.path_of
_group_message = alerts.group_message

BLOCKED_GROUP = _group_message(
    f"with little search traffic (under {alerts.STAKES_CLICKS} clicks) stopped being indexable",
    "Usually a deliberate cleanup. If not, check the theme or SEO plugin settings; the Site page lists every page.")
UNBLOCKED_GROUP = _group_message("became indexable again", "They go out with the next submission.", reasons=False)
REDIRECTED_GROUP = _group_message(
    "now redirect to another live page on the same site",
    "That is how pages are merged: the target keeps their links and search value. Nothing to do if it was planned.",
    details=True)
SITEWIDE_SHARE = 0.2        # a group reaching this share of a site's indexable pages (and at least 20) is raised to high


def _site_indexable(db, site):
    return db.execute("""SELECT COUNT(*) FROM audits a JOIN urls u ON u.url=a.url WHERE u.site=? AND a.status=200
                         AND COALESCE(a.hops,0)=0 AND COALESCE(a.noindex,0)=0 AND COALESCE(a.canonical_state,'') != 'other'
                         AND COALESCE(a.robots_google,1)=1""", (site,)).fetchone()[0]


def _engine_cleaned(db, url, days=14):
    """True when the engine's own cleanup changed this page recently: a shorter page is then the intended result."""
    return db.execute("SELECT 1 FROM cleanup_ops WHERE url=? AND status='applied' AND julianday('now') - julianday(applied_at) < ?",
                      (url, days)).fetchone() is not None


def _engine_pruned(db, url):
    """True when the prune queue set this page to noindex or redirect (owner-approved, still applied): no alert for it."""
    try:
        return db.execute("SELECT 1 FROM prune_ops WHERE url=? AND status='applied'", (url,)).fetchone() is not None
    except Exception:                                   # an older database without the table
        return False


def _consolidated(rec):
    """True when the page now redirects to another live, indexable page of the same site: a merge, not a loss. A
    redirect to the home page is not one (it is how a broken page is often hidden)."""
    final = rec.get("final_url") or ""
    return (bool(rec["hops"]) and rec["status"] == 200 and not rec["noindex"] and rec["canonical_state"] != "other"
            and bool(rec["robots_google"]) and same_site(final, urlsplit(rec["url"]).netloc)
            and not same_page(final, rec["url"]) and _path(final) != "/")


def regressions(db, rec):
    """Compare a fresh fetch with the previous one and raise alerts for changes that matter."""
    prev = db.execute("SELECT status, hops, noindex, canonical_state, robots_google, words FROM audits WHERE url=?",
                      (rec["url"],)).fetchone()
    if prev is None or rec["status"] is None:          # first sight, or a transient fetch failure
        return
    site = (db.execute("SELECT site FROM urls WHERE url=?", (rec["url"],)).fetchone() or {"site": None})["site"]
    was = _indexable(prev["status"], prev["hops"], prev["noindex"], prev["canonical_state"], prev["robots_google"])
    now = _indexable(rec["status"], rec["hops"], rec["noindex"], rec["canonical_state"], rec["robots_google"])
    if was and not now and _engine_pruned(db, rec["url"]):
        return                                          # the owner approved this noindex/redirect in the prune queue
    if was and not now:
        _became_blocked(db, site, rec)
    elif now and not was:
        alerts.add_to_group(db, site, "pages_unblocked", "good", rec["url"], "indexable", UNBLOCKED_GROUP)
    if now and (prev["words"] or 0) >= 300 and (rec["words"] or 0) < 0.4 * prev["words"] and not _engine_cleaned(db, rec["url"]):
        alerts.add_to_group(db, site, "content_shrank", "warn", rec["url"], f"{prev['words']:,} to {rec['words'] or 0:,} words",
                            alerts.SHRANK_GROUP, extra={"was": prev["words"]})


def _became_blocked(db, site, rec):
    """A page that stopped being indexable: its own urgent alert when it earns real traffic, else one line in the site's
    group. A merge into another live page is grouped apart and never urgent."""
    if _consolidated(rec):
        alerts.add_to_group(db, site, "pages_redirected", "warn", rec["url"], f"to {_path(rec['final_url'])}", REDIRECTED_GROUP)
        return
    from .incident import rules_note
    note = rules_note(db, site)                     # every wave alert says how many noindex rules are the engine's own
    if alerts.page_stakes(db, rec["url"]) == "high":
        alerts.add(db, site, rec["url"], "became_blocked", "high",
                   f"Was indexable, now {_why_blocked(rec)}. {alerts.click_note(db, rec['url'])} {note}")
        return
    why = _why_blocked(rec)
    why = why if not why.startswith(("redirecting to", "canonical pointing to")) else why.split(" to ")[0]
    alerts.add_to_group(db, site, "pages_blocked", "warn", rec["url"], why,
                        lambda items, n: BLOCKED_GROUP(items, n) + " " + note)
    n, earlier = _blocked_this_week(db, site)
    if n >= 20 and n >= SITEWIDE_SHARE * (_site_indexable(db, site) + n):
        # So many looks site-wide (a theme or plugin switch), not a page-by-page cleanup. Counted over the week's open
        # groups since 1 Dec 2026: each run pushes its group, and a noindex that reaches 7 pages a day in 7-day re-reads
        # arrived as one warning a day (on Today, folded as routine) and none of them reached the share alone.
        row = db.execute("SELECT id, data FROM alerts WHERE site=? AND kind='pages_blocked' AND url IS NULL AND pushed=0"
                         + alerts.open_only(db) + " ORDER BY id DESC LIMIT 1", (site,)).fetchone()
        if row:
            data = json.loads(row["data"] or "{}")
            message = BLOCKED_GROUP(data.get("items") or [], data.get("n") or 0) + " " + note
            if earlier:
                message += (f" With the {earlier:,} reported in the last 7 days, {n:,} pages of this site stopped being "
                            "indexable: that looks site-wide (a theme or SEO plugin change), not a page-by-page cleanup.")
            db.execute("UPDATE alerts SET severity='high', message=? WHERE id=?", (message[:1000], row["id"]))


def _blocked_this_week(db, site):
    """(pages, of them in earlier groups): the pages the site's open pages_blocked groups of the last 7 days hold,
    pushed or not, and how many of those are in groups the dashboard already has."""
    n = earlier = 0
    for r in db.execute("SELECT pushed, data FROM alerts WHERE site=? AND kind='pages_blocked' AND url IS NULL "
                        "AND julianday('now') - julianday(at) < 7" + alerts.open_only(db), (site,)):
        k = int((json.loads(r["data"] or "{}") or {}).get("n") or 0)
        n += k
        earlier += k if r["pushed"] else 0
    return n, earlier


def save(db, rec, lastmod):
    regressions(db, rec)
    links = rec.pop("links", [])
    rec.pop("retried", None)
    rec.pop("not_modified", None)
    feats = rec.pop("aeo", None)                # not an audits column: kept in aeo_pages
    rec["lastmod_at_check"] = lastmod
    since = _failed_since(db, rec)
    if since:                                   # INSERT OR REPLACE leaves a column it does not name NULL: an answer clears it
        rec["failed_since"] = since
    cols = list(rec)
    db.execute(f"INSERT OR REPLACE INTO audits({','.join(cols)}) VALUES({','.join('?' * len(cols))})", [rec[c] for c in cols])
    if links is not None:                       # None: a 304 (_not_modified), the stored links stand
        db.execute("DELETE FROM links WHERE src=?", (rec["url"],))
        if links:                               # nothing to insert: never name a column an old table may lack
            db.executemany("INSERT OR IGNORE INTO links(src, dst, in_content, in_nav) VALUES(?,?,?,?)",
                           [(rec["url"], d, int(c), int(x[0]) if x else int(not c)) for d, c, *x in links])
    if feats:
        try:
            aeo.save(db, rec["url"], *feats)
        except Exception as e:                  # never at the cost of the audit row
            log(f"[aeo] {rec['url']}: features not saved ({type(e).__name__}: {str(e)[:120]})")


class Pace:
    """How many requests may be in flight to one site, decided by how the site answers. It starts at the polite default.
    A run of fast answers earns one more at a time, up to PER_HOST_MAX. A failed fetch, a 429 or 5xx or a bot challenge
    halves it at once (down to 1) and makes the level below the one that hurt the ceiling for the rest of the run. A
    slow answer does the same but never takes it below the default: a site that is simply slow is read as before.
    Sites listed in SLOW_HOSTS keep their fixed number."""

    def __init__(self, site):
        fixed = config.SLOW_HOSTS.get(site)
        self.base = self.limit = fixed or config.PER_HOST_CONCURRENCY
        self.ceiling = fixed or max(config.PER_HOST_MAX, self.limit)
        self.peak, self.fast = self.limit, 0

    def saw(self, rec):
        status, ms = rec["status"], rec["ms"] or 0
        if (status is None or status == 429 or status >= 500 or rec["error"] == "bot challenge"
                or rec.get("retried")):           # answered on the retry: the site was still overloaded
            self.ceiling = max(1, min(self.ceiling, self.limit - 1))
            self.limit = max(1, self.limit // 2)
            self.fast = 0
        elif ms > config.AUDIT_SLOW_MS:
            if self.limit > self.base:
                self.ceiling = max(self.base, self.limit - 1)
                self.limit = max(self.base, self.limit // 2)
            self.fast = 0
        elif ms <= config.AUDIT_FAST_MS:
            self.fast += 1
            if self.fast >= config.AUDIT_RAMP_AFTER and self.limit < self.ceiling:
                self.limit += 1
                self.peak = max(self.peak, self.limit)
                self.fast = 0
        else:
            self.fast = 0


class Breaker:
    """Stops one site's audit when it starts failing part-way through: AUDIT_STOP_AFTER failed answers in a row (404,
    410, 429, 5xx or none) after at least AUDIT_STOP_MIN_OK normal ones in the same run. A site that answered and then
    stopped is overloaded or its database gave out; a block of dead URLs at the start of a queue is not that, and is
    read to the end.

    The same number of server-side failures in a row (429, 5xx, or no answer) stops it even when nothing answered
    normally first: dead URLs answer 404 or 410, so a run that opens with nothing but server errors is a site that is
    down, and every further request only adds to its load. A firewall challenge is neither: the page was not asked."""

    def __init__(self):
        self.ok = self.streak = self.down = 0
        self.stopped = False

    def saw(self, rec):
        status = rec["status"]
        server = (status is None or status == 429 or status >= 500) and rec.get("error") != "bot challenge"
        if status is None or status in (404, 410, 429) or status >= 500:
            self.streak += 1
            self.down = self.down + 1 if server else 0
        else:
            self.ok += 1
            self.streak = self.down = 0
        if not self.stopped and ((self.streak >= config.AUDIT_STOP_AFTER and self.ok >= config.AUDIT_STOP_MIN_OK)
                                 or self.down >= config.AUDIT_STOP_AFTER):
            self.stopped = True
            return True
        return False


def _priors(db, work, qurls):
    """{url: stored audit row} for the due pages whose re-read can be conditional (conditional_headers). Left out:
    pages whose answer-readiness features were computed by another aeo.VERSION or, for pages with search queries
    (qurls), without the words aeo keeps for them: those need the body read again."""
    urls = [u for items in work.values() for _, u, _, _ in items]
    out = {}
    for i in range(0, len(urls), 500):
        chunk = urls[i:i + 500]
        rows = db.execute(f"""SELECT a.*, ap.version AS aeo_version, ap.terms IS NOT NULL AS has_terms
                              FROM audits a LEFT JOIN aeo_pages ap ON ap.url=a.url
                              WHERE a.url IN ({','.join('?' * len(chunk))}) AND a.status=200 AND a.hops=0
                                AND a.error IS NULL AND a.body_at IS NOT NULL
                                AND (a.etag IS NOT NULL OR a.last_modified IS NOT NULL)""", chunk).fetchall()
        for r in rows:
            r = dict(r)
            if r.pop("aeo_version") != aeo.VERSION:
                continue
            if r.pop("has_terms") == 0 and r["url"] in qurls:
                continue
            if conditional_headers(r):
                out[r["url"]] = r
    return out


def run(db, sites, force=False, max_per_site=None):
    """Audits the pages that are due. Returns {site: seconds} for the sites that answered "come back later" (see
    asks_to_come_back_later): their audit ended there, nothing was recorded against their pages, and the caller
    submits nothing for them in this run."""
    held = {}
    work = due_rows(db, sites, force, max_per_site, held)
    total = sum(len(v) for v in work.values())
    away = {}
    if not total:
        log("[audit] nothing due")
        return away
    log(f"[audit] {total} pages due across {len(work)} sites")
    for site, left in held.items():
        log(f"  {site}: {len(work[site])} pages this run, {left} more in later runs (at most "
            f"{len(work[site])} per run from this site)")
    breaker = {s: Breaker() for s in work}
    qurls = {r[0] for r in db.execute("SELECT DISTINCT url FROM page_queries")}   # pages whose words aeo keeps
    priors = {} if force else _priors(db, work, qurls)     # a forced audit reads every body in full
    unchanged = 0
    parsers = {s: robots_parser(store.get_meta(db, s).get("robots", "")) for s in work}
    queues = {s: deque(items) for s, items in work.items()}
    pace = {s: Pace(s) for s in work}
    active = defaultdict(int)
    inflight = {}
    done_n, t0 = 0, time.time()
    fetched, failed = defaultdict(int), defaultdict(int)
    with ThreadPoolExecutor(max_workers=max(1, min(total, sum(p.ceiling for p in pace.values())))) as ex:
        while queues or inflight:
            for s in list(queues):
                q = queues[s]
                while q and active[s] < pace[s].limit:
                    _, url, site, lastmod = q.popleft()
                    # keep_terms only when needed, so a stand-in fetch_page(url, rp) keeps working
                    kw = {"keep_terms": True} if url in qurls else {}
                    if url in priors:                   # likewise prior: a conditional request (a 304 skips the body)
                        kw["prior"] = priors[url]
                    inflight[ex.submit(fetch_page, url, parsers[site], **kw)] = (site, lastmod)
                    active[s] += 1
                if not q:
                    del queues[s]
            if not inflight:
                break
            finished, _ = wait(inflight, return_when=FIRST_COMPLETED)
            for f in finished:
                site, lastmod = inflight.pop(f)
                active[site] -= 1
                rec = f.result()
                if rec.get("hold"):
                    # Not stored: the page's last known state stands. Requests already in flight to the site come
                    # back the same way and are dropped here too.
                    total -= 1
                    if site not in away:
                        away[site] = rec["hold"]
                        note_come_back(db, site, rec["hold"])
                        left = len(queues.pop(site, ()))
                        total -= left
                        mins = max(1, round(rec["hold"] / 60))
                        log(f"  {site}: answered HTTP {rec['status']} and asked to come back in {mins} min; its audit ends "
                            f"here for this run ({left + 1 + active[site]} pages wait for the next), nothing is recorded "
                            "against its pages and nothing is submitted for it")
                        alerts.add(db, site, None, "site_unavailable", "high",
                                   f"The site answered HTTP {rec['status']} and asked crawlers to come back in {mins} minutes "
                                   "(Retry-After). That is the site saying it is temporarily down, for example because "
                                   f"its database stopped answering. The engine stopped reading it after {fetched[site]} "
                                   "pages in this run, recorded nothing against its pages, and submitted none of its URLs: "
                                   "inviting a search engine to a page that answers 503 teaches it the page is unreliable. "
                                   "Search engines that crawl the site meanwhile get the same 503.")
                    continue
                unchanged += bool(rec.get("not_modified"))
                pace[site].saw(rec)
                fetched[site] += 1
                failed[site] += rec["status"] is None
                save(db, rec, lastmod)
                done_n += 1
                if breaker[site].saw(rec):
                    left = len(queues.pop(site, ()))
                    total -= left
                    b = breaker[site]
                    log(f"  {site}: {b.streak} failed answers in a row after {b.ok} normal ones; stopped for this run, "
                        f"{left} pages left for the next")
                    if b.ok:
                        what = (f"{b.streak} pages in a row answered 404 or an error after {b.ok} had answered normally, so "
                                f"the audit of this site stopped for this run ({left} pages wait for the next one). A site "
                                "that starts failing part-way through a crawl is usually overloaded, or its database "
                                "stopped answering; the pages themselves are probably fine and are fetched again tomorrow.")
                    else:
                        what = (f"{b.streak} pages in a row answered a server error or did not answer, and none answered "
                                f"normally, so the audit of this site stopped for this run ({left} pages wait for the next "
                                "one). The site looks down or overloaded right now; its pages are fetched again tomorrow.")
                    alerts.add(db, site, None, "site_failing", "high", what)
                if done_n % 100 == 0 or done_n == total:
                    db.commit()
                    rate = done_n / max(1e-6, time.time() - t0)
                    log(f"  audited {done_n}/{total}  ({rate:.1f}/s, ~{(total - done_n) / max(rate, 1e-6) / 60:.0f} min left)")
    if unchanged:
        log(f"  {unchanged} pages answered 304 Not Modified: their stored audit stands, nothing was downloaded or parsed")
    raised = [f"{s} {p.peak}" for s, p in pace.items() if p.peak > config.PER_HOST_CONCURRENCY]
    if raised:
        log(f"  fast sites were read with more requests in flight (up to): {', '.join(raised)}")
    for site, n in fetched.items():
        if n >= 10 and failed[site] / n > 0.2:
            alerts.add(db, site, None, "fetch_errors", "high",
                       f"{failed[site]} of {n} pages did not answer (timeouts or connection errors). Crawlers slow down on sites that do this.")
    db.commit()
    clean_at = now_iso()
    for site, n in fetched.items():
        # Read to its end without the breaker or a 'come back later': what closes a site_failing alert (alerts._site_check).
        if n and site not in away and not breaker[site].stopped:
            store.set_meta(db, site, last_clean_audit_at=clean_at)
            site_answers_again(db, site)
    return away
