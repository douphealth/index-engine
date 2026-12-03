# -*- coding: utf-8 -*-
"""AI answer readiness: how easily an answer engine (Google AI Overviews, ChatGPT search, Perplexity, Copilot) could quote
a page, estimated from the HTML the audit already downloads. No page is requested for it.

Every number here is an ESTIMATE from page markup, not a measurement of AI citations: nothing the engine reads today
says when an AI answer quoted or linked a page, so observed AI activity reads 'not measured' and is never guessed.

extract() turns one page's HTML into per-signal evidence (the opening paragraph, a definition sentence, answered
question headings, lists and tables, outbound sources, sourced statistics, structured data, author, dates, images);
save() keeps it in aeo_pages and rewrites the row only when the evidence changed.
"""
import datetime as dt
import hashlib
import json
import re
import zlib
from html.parser import HTMLParser
from urllib.parse import urlsplit

from . import config, memo
from .util import norm as util_norm, now_iso, parse_ts

VERSION = "aeo-1"

WORD = re.compile(r"[^\W_]+(?:['’][^\W_]+)?", re.U)
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
BLOCK_TAGS = {"p", "h1", "h2", "h3", "h4", "h5", "h6", "li", "td", "th", "dt", "dd", "summary", "blockquote", "figcaption"}
HEADING = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6}
# Inline elements do not end a run of loose text (text that sits in a div rather than in a paragraph).
INLINE = {"a", "abbr", "b", "bdi", "bdo", "br", "cite", "code", "data", "dfn", "em", "font", "i", "img", "kbd", "mark", "q",
          "s", "samp", "small", "span", "strong", "sub", "sup", "time", "u", "var", "wbr"}

QWORD = re.compile(r"^\s*(?:what|how|why|when|where|which|who|whose|can|could|does|do|did|is|are|was|were|should|will|"
                   r"would|has|have|may|might)\b", re.I)
DEFN = re.compile(r"\b(?:is|are|refers to|means|describes|is defined as|stands for)\s+(?:a|an|the|one of|any|when|how)\b",
                  re.I)
# A statistic: a percentage, or a study/research/survey/trial with a number within 80 characters.
STAT = re.compile(r"\d+(?:\.\d+)?\s*(?:%|percent\b)|\b(?:study|studies|research|survey|trial|meta-analysis)\b[^.]{0,80}\d|"
                  r"\d[^.]{0,80}\b(?:study|studies|research|survey|trial|meta-analysis)\b", re.I)
ACCORDING = re.compile(r"\baccording to (?:the )?[A-Z]")
REFS = re.compile(r"^\s*(?:\d+\.\s*)?(?:sources?|references?|citations?|further reading|studies cited|bibliography|"
                  r"works cited|methodology)\b", re.I)
SENTENCE = re.compile(r"(?<=[.!?])\s+(?=[A-Z0-9\"“])")
# Not the page's opening answer: affiliate disclosures that themes and plugins put first.
DISCLOSURE = re.compile(r"\b(?:as an amazon associate|affiliate (?:links?|disclosure|commission)|earns? (?:a )?(?:small )?"
                        r"commission|from qualifying purchases|disclosure:|we may earn)\b", re.I)
ANSWER_BOX = re.compile(r"^\s*(?:quick|short|the) answer\b|^\s*(?:summary|tl;?\s*dr|key takeaways?|in short|at a glance|"
                        r"in a nutshell|bottom line)\b", re.I)
FAQ_BLOCK = re.compile(r"wp-block-yoast-faq-block|schema-faq-section|rank-math-faq|wp:(?:yoast/faq-block|rank-math/faq-block)",
                       re.I)
AUTH_TLD = re.compile(r"(?:\.gov|\.edu|\.mil|\.int|\.ac\.[a-z]{2}|\.gov\.[a-z]{2}|\.edu\.[a-z]{2}|\.nhs\.uk)$")
# Seeded from the authoritative domains the owner's posts link to most (measured 3 Dec 2026) plus standard references.
AUTH_HOSTS = {"wikipedia.org", "britannica.com", "nih.gov", "ncbi.nlm.nih.gov", "pubmed.ncbi.nlm.nih.gov",
              "pmc.ncbi.nlm.nih.gov", "cdc.gov", "who.int", "mayoclinic.org", "clevelandclinic.org", "hopkinsmedicine.org",
              "health.harvard.edu", "sciencedirect.com", "nature.com", "frontiersin.org", "mdpi.com", "springer.com",
              "link.springer.com", "thelancet.com", "bmj.com", "jamanetwork.com", "nejm.org", "plos.org", "cochranelibrary.com",
              "ahajournals.org", "developers.google.com", "support.google.com", "developer.mozilla.org", "w3.org",
              "docs.python.org", "arxiv.org", "acm.org", "ieee.org", "aspca.org", "avma.org", "acsm.org", "nsca.com",
              "eatright.org", "fda.gov", "usda.gov", "epa.gov", "rhs.org.uk", "statista.com", "pewresearch.org", "oecd.org",
              "worldbank.org", "europa.eu", "reuters.com", "apnews.com"}
AUTH_SUFFIX = re.compile(r"(?:^|\.)extension\.[a-z.]+$|^extension\.")      # university extension services
# Shops, affiliate networks, link shorteners and social sites: a link there is not a source.
COMMERCE = re.compile(r"(?:^|\.)(?:amazon\.[a-z.]+|amzn\.to|ebay\.[a-z.]+|walmart\.com|etsy\.com|shareasale\.com|clickbank\.net|"
                      r"awin1\.com|impact\.com|go\.skimresources\.com|skimresources\.com|linksynergy\.com|anrdoezrs\.net|"
                      r"jdoqocy\.com|tkqlhce\.com|dpbolvw\.net|kqzyfj\.com|bit\.ly|pinterest\.[a-z.]+|facebook\.com|"
                      r"instagram\.com|twitter\.com|x\.com|youtube\.com|youtu\.be|tiktok\.com|linkedin\.com|reddit\.com)$")
TEAM = re.compile(r"\bteam\b|\bstaff\b|\beditors?\b|\badmin\b|\b[a-z0-9-]+\.(?:com|org|net|io|co|shop|app|site|store|online|info)\b",
                  re.I)
CITED_KEYS = {"citation", "mentions", "sameAs", "about", "relatedLink", "significantLink", "isBasedOn"}
LD_DATES = ("datePublished", "dateModified", "dateCreated")
MAX_LD_DEPTH = 30


def bare(host):
    host = (host or "").lower().rstrip(".")
    return host[4:] if host.startswith("www.") else host


def host_of(url):
    try:
        return bare(urlsplit(url).hostname or "")
    except ValueError:
        return ""


def authoritative(host):
    return bool(AUTH_TLD.search(host)) or bool(AUTH_SUFFIX.search(host)) or any(host == a or host.endswith("." + a)
                                                                               for a in AUTH_HOSTS)


def own_host(host, site_host):
    return bool(host) and (host == site_host or host.endswith("." + site_host))


class Blocks(HTMLParser):
    """The page as ordered text blocks plus the facts answer-readiness needs. Self-contained, so the audit's PageParser
    stays as it is. The main region follows the audit's rule (audit.PageParser): text inside article/main or a content
    class when that holds 50 words or more, else the whole body; navigation, header, footer, sidebars, forms and
    scripts (audit.BOILER) never count."""

    def __init__(self, content_class, boiler):
        super().__init__(convert_charrefs=True)
        self.content_class, self.boiler_tags = content_class, boiler
        self.stack = []                 # [tag, is_content, is_boiler, block index or None]
        self.content = self.boiler = 0
        self.saw_content = False
        self.blocks = []                # [tag, [text], in_content]: p, h1-h6, li, td, th, dt, dd, ... and loose 'text'
        self.open_blocks = []           # indices of the block elements open right now
        self.loose = None               # the loose-text block being filled
        self.lists = []                 # open lists: [items, in_content, in_boiler]
        self.big_lists, self.tables, self.details = [], [], []      # in_content of each (outside boilerplate only)
        self.links = []                 # (href, rel, block index, in_content)
        self.imgs = []                  # (src, in_content)
        self.meta = {}                  # author, published, modified
        self.times = []                 # <time datetime> values in page order
        self.rel_author, self._author = None, None
        self.h1_total, self.h1_depth = 0, 0
        self.title, self.h1_text = [], []
        self.title_done = False

    def _block(self):
        if self.open_blocks:
            return self.open_blocks[-1]
        return self.loose

    def handle_starttag(self, tag, attrs):
        a = {k: (v or "") for k, v in attrs}
        if tag == "meta":
            name, prop, content = a.get("name", "").lower(), a.get("property", "").lower(), a.get("content", "").strip()
            if not content:
                return
            if name == "author":
                self.meta.setdefault("author", content)
            elif prop == "article:author" and not re.match(r"https?://", content, re.I):
                self.meta.setdefault("article_author", content)
            elif prop == "article:published_time":
                self.meta.setdefault("published", content)
            elif prop == "article:modified_time":
                self.meta.setdefault("modified", content)
            return
        if tag == "time" and a.get("datetime"):
            self.times.append(a["datetime"].strip())
        if tag in VOID:
            if self.boiler:
                return
            if tag == "img":
                src = a.get("src", "")
                if not src or src.startswith("data:"):              # lazy loading: the real address is in data-*src
                    src = next((v for k, v in a.items() if k.startswith("data-") and k.endswith("src") and v
                                and not v.startswith("data:")), src)
                self.imgs.append((src.strip(), self.content > 0))
            elif tag == "br":
                b = self._block()
                if b is not None:
                    self.blocks[b][1].append(" ")
            return
        if tag not in INLINE:
            self.loose = None
        is_content = tag in ("article", "main") or bool(self.content_class.search(a.get("class", "")))
        is_boiler = tag in self.boiler_tags
        self.content += is_content
        self.boiler += is_boiler
        self.saw_content |= is_content
        in_content, boiler = self.content > 0, self.boiler > 0
        bi = None
        if tag in BLOCK_TAGS and not boiler:
            self.blocks.append([tag, [], in_content])
            bi = len(self.blocks) - 1
            self.open_blocks.append(bi)
        self.stack.append((tag, is_content, is_boiler, bi))
        if tag == "h1":
            self.h1_total += 1
            self.h1_depth += 1
        elif tag in ("ul", "ol"):
            self.lists.append([0, in_content, boiler])
        elif tag == "li" and self.lists:
            self.lists[-1][0] += 1
        elif tag == "table" and not boiler:
            self.tables.append(in_content)
        elif tag == "details" and not boiler:
            self.details.append(in_content)
        elif tag == "a":
            rel = a.get("rel", "").lower()
            if "author" in rel.split() and self.rel_author is None and self._author is None:
                self._author = []
            if a.get("href") and not boiler:
                b = self._block()
                self.links.append((a["href"].strip(), rel, len(self.blocks) if b is None else b, in_content))

    def _close(self, tag, is_content, is_boiler, bi):
        self.content -= is_content
        self.boiler -= is_boiler
        if bi is not None and self.open_blocks and self.open_blocks[-1] == bi:
            self.open_blocks.pop()
        if tag == "h1":
            self.h1_depth -= 1
        elif tag in ("ul", "ol") and self.lists:
            n, in_content, boiler = self.lists.pop()
            if n >= 3 and not boiler:
                self.big_lists.append(in_content)
        elif tag == "a" and self._author is not None:
            name = re.sub(r"\s+", " ", "".join(self._author)).strip()
            self.rel_author, self._author = (name[:100] or None), None
        elif tag == "title" and self.title:
            self.title_done = True

    def handle_endtag(self, tag):
        if tag in VOID:
            return
        if tag not in INLINE:
            self.loose = None
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                for entry in reversed(self.stack[i:]):
                    self._close(*entry)
                del self.stack[i:]
                return

    def handle_data(self, data):
        if self._author is not None:
            self._author.append(data)
        top = self.stack[-1][0] if self.stack else ""
        if top == "title":
            if not self.title_done and not any(t == "svg" for t, _, _, _ in self.stack):
                self.title.append(data)
            return
        if self.h1_depth > 0:
            self.h1_text.append(data)
        if self.boiler:
            return
        b = self._block()
        if b is not None:
            self.blocks[b][1].append(data)
        elif data.strip():
            self.blocks.append(["text", [data], self.content > 0])
            self.loose = len(self.blocks) - 1


def sentences(text):
    return [s.strip() for s in SENTENCE.split(text) if s.strip()]


def _nwords(text):
    return len(WORD.findall(text))


def _walk(x, out, cited=False, depth=0):
    """Every JSON-LD object (dict) in document order, with whether it sits under a citation-like key."""
    if depth > MAX_LD_DEPTH:
        return
    if isinstance(x, dict):
        out.append((x, cited))
        for k, v in x.items():
            if isinstance(v, (dict, list)):
                _walk(v, out, cited or k in CITED_KEYS, depth + 1)
    elif isinstance(x, list):
        for v in x:
            _walk(v, out, cited, depth + 1)


def _strings(x, depth=0):
    if depth > MAX_LD_DEPTH:
        return
    if isinstance(x, str):
        yield x
    elif isinstance(x, dict):
        for v in x.values():
            yield from _strings(v, depth + 1)
    elif isinstance(x, list):
        for v in x:
            yield from _strings(v, depth + 1)


def _types(node):
    t = node.get("@type")
    return [str(x) for x in (t if isinstance(t, list) else [t]) if x]


def _future(value, now):
    d = parse_ts(value) if isinstance(value, str) else None
    return bool(d and d > now + dt.timedelta(days=1))


def team_like(name, site_host=""):
    """An author name that is a team, a desk or a website rather than a person."""
    if not name:
        return False
    flat = re.sub(r"[^a-z0-9]", "", name.lower())
    brand = re.sub(r"[^a-z0-9]", "", site_host.split(".")[0]) if site_host else ""
    return bool(TEAM.search(name)) or bool(brand and flat == brand) or "://" in name


def schema(html, ld_json, site_host, now=None):
    """What the page's structured data says, over every JSON-LD block (and @graph): types, author names, dates, and the
    accuracy problems the owner's guardrails care about (a date in the future, another of the owner's sites named as
    author/publisher/url, an author that is a team or a website)."""
    now = now or dt.datetime.now(dt.timezone.utc)
    nodes = []
    for raw in ld_json.findall(html):
        raw = re.sub(r"^\s*(?:<!--|<!\[CDATA\[)|(?:-->|\]\]>)\s*$", "", raw.strip())
        if not raw:
            continue
        try:
            _walk(json.loads(raw), nodes)
        except (ValueError, RecursionError):
            continue
    ids = {n["@id"]: n for n, _ in nodes if isinstance(n.get("@id"), str) and len(n) > 1}
    types, names, person = [], [], None
    dates = {"published": None, "modified": None}
    future = foreign = team = False
    others = [s for s in (bare(x) for x in config.SITES) if s and s != site_host]
    named = []                                  # strings in author/publisher/url values, for the other-site check
    for node, cited in nodes:
        for t in _types(node):
            if t not in types:
                types.append(t)
        for key, slot in (("datePublished", "published"), ("dateModified", "modified")):
            if dates[slot] is None and isinstance(node.get(key), str):
                dates[slot] = node[key].strip()
        future |= any(_future(node.get(k), now) for k in LD_DATES)
        if cited:
            continue
        if isinstance(node.get("url"), str):
            named.append(node["url"])
        for key in ("author", "publisher"):
            if key in node:
                named.extend(_strings(node[key]))
        authors = node.get("author")
        for a in authors if isinstance(authors, list) else [authors]:
            if isinstance(a, dict) and isinstance(a.get("@id"), str) and a["@id"] in ids:
                a = {**ids[a["@id"]], **a}
            name = a.get("name") if isinstance(a, dict) else a if isinstance(a, str) else None
            if not isinstance(name, str) or not name.strip():
                continue
            name = re.sub(r"\s+", " ", name).strip()[:100]
            if name not in names:
                names.append(name)
            team |= team_like(name, site_host)
            if person is None and isinstance(a, dict) and "Person" in _types(a):
                person = name
    low = [s.lower() for s in named]
    foreign = any(o in s for s in low for o in others)
    return {"types": sorted(types), "author_names": names[:5], "dates": dates, "date_future": future,
            "foreign_site": foreign, "team_author": team}, person


def _terms(text):
    """Every distinct word stem, as links.tokens() makes them (the same function reads the search queries). Each
    distinct whitespace-separated chunk is read once: the same stems, a quarter of the work on a long page."""
    from .links import tokens
    stems = sorted({t for t, _, _ in tokens(" ".join(set(text.split())))})
    return zlib.compress(" ".join(stems).encode("utf-8"), 6)


def extract(html, page_url, keep_terms=False):
    """(features, terms or None) for one page. terms (zlib, space-joined word stems of the page's main text, title and
    main heading) are kept only for pages with search queries (keep_terms), to check that the page uses the words
    people search with."""
    from . import audit                         # imported here: audit imports this module
    now = dt.datetime.now(dt.timezone.utc)
    site_host = host_of(page_url)
    p = Blocks(audit.CONTENT_CLASS, audit.BOILER)
    try:
        p.feed(html)
        p.close()
    except Exception:                            # broken markup: keep what was read up to there
        pass
    blocks = [(tag, re.sub(r"\s+", " ", "".join(parts)).strip(), c) for tag, parts, c in p.blocks]
    use_content = p.saw_content and sum(_nwords(t) for _, t, c in blocks if c) >= 50
    in_main = (lambda c: c) if use_content else (lambda c: True)
    main = [(i, tag, t) for i, (tag, t, c) in enumerate(blocks) if t and in_main(c)]
    seq = [(tag, t) for _, tag, t in main]

    words = sum(_nwords(t) for _, t in seq)
    para = "p" if any(tag == "p" for tag, _ in seq) else "text"     # rendered apps without <p>: their loose text
    paras = [t for tag, t in seq if tag == para and not DISCLOSURE.search(t)]
    lead_pos, first = next(((k, t) for k, (tag, t) in enumerate(seq)
                            if tag == para and _nwords(t) >= 8 and not DISCLOSURE.search(t)), (None, ""))
    # The first section heading, unless it only announces the answer itself ("Quick answer", "Key takeaways")
    h2_pos = next((k for k, (tag, t) in enumerate(seq) if tag == "h2" and not ANSWER_BOX.match(t)), None)
    lead = {"first_para_words": _nwords(first), "before_h2": bool(first) and (h2_pos is None or lead_pos < h2_pos),
            "text": first[:300]}
    definition = next((s for s in sentences(" ".join(paras[:3])) if DEFN.search(s) and _nwords(s) <= 45), None)

    is_q = lambda t: t.rstrip().endswith("?") or bool(QWORD.match(t))           # noqa: E731
    q_heads = [t for tag, t in seq if tag in ("h2", "h3") and is_q(t)]
    answered = 0
    for k, (tag, t) in enumerate(seq):
        if tag in ("h2", "h3", "h4", "summary", "dt") and is_q(t):
            nxt = next((tt for kk, tt in seq[k + 1:k + 4] if kk in ("p", "text", "dd", "li")), "")
            answered += _nwords(nxt) >= 12
    levels = [HEADING[tag] for tag, _ in seq if tag in HEADING]

    ext, auth, commerce, sourced_blocks = set(), set(), 0, set()
    for href, rel, bi, c in p.links:
        if not in_main(c) or not re.match(r"(?:https?:)?//", href, re.I):
            continue
        h = host_of(href if not href.startswith("//") else "https:" + href)
        if not h or own_host(h, site_host):
            continue
        if COMMERCE.search(h) or "sponsored" in rel.split():
            commerce += 1
            continue
        ext.add(h)
        sourced_blocks.add(bi)
        if authoritative(h):
            auth.add(h)
    refs = any(tag in ("h2", "h3", "h4") and REFS.match(t) for tag, t in seq)

    n_stats = attributed = 0
    unattributed = []
    for i, tag, t in main:
        if tag not in ("p", "text", "li", "td"):
            continue
        for s in sentences(t):
            if not STAT.search(s):
                continue
            n_stats += 1
            if i in sourced_blocks or ACCORDING.search(s):
                attributed += 1
            elif len(unattributed) < 3:
                unattributed.append(s[:160])

    sch, person = schema(html, audit.LD_JSON, site_host, now)
    meta_author = p.meta.get("author") or p.meta.get("article_author")
    published = p.meta.get("published") or sch["dates"]["published"] or (p.times[0] if p.times else None)
    modified = p.meta.get("modified") or sch["dates"]["modified"]
    own_imgs = [s for s, c in p.imgs if in_main(c) and s and not s.startswith("data:")
                and (not re.match(r"(?:https?:)?//", s, re.I) or own_host(host_of(s if not s.startswith("//") else "https:" + s),
                                                                        site_host))]
    feats = {
        "words": words,
        "lead": lead,
        "definition": definition[:200] if definition else None,
        "questions": {"headings": len(q_heads), "answered": answered, "examples": [t[:120] for t in q_heads[:3]]},
        "faq": {"schema": "FAQPage" in sch["types"] or bool(FAQ_BLOCK.search(html)),
                "details": sum(1 for c in p.details if in_main(c))},
        "lists": sum(1 for c in p.big_lists if in_main(c)),
        "tables": sum(1 for c in p.tables if in_main(c)),
        "headings": {"h2": levels.count(2), "h3": levels.count(3), "h1_total": p.h1_total,
                     "skipped": sum(1 for a, b in zip(levels, levels[1:]) if b > a + 1)},
        "sources": {"ext_domains": len(ext), "auth_domains": sorted(auth)[:10], "commerce_links": commerce,
                    "refs_heading": refs},
        "stats": {"sentences": n_stats, "attributed": attributed, "unattributed_examples": unattributed},
        "schema": sch,
        "author": {"meta": meta_author[:100] if meta_author else None, "rel_author": p.rel_author, "person": person},
        "dates": {"published": published[:40] if published else None, "modified": modified[:40] if modified else None},
        "images": {"total": sum(1 for _, c in p.imgs if in_main(c)), "own": len(own_imgs)},
    }
    terms = None
    if keep_terms:
        text = " ".join(t for i, _, t in main) + " " + "".join(p.title) + " " + "".join(p.h1_text)
        terms = _terms(text)
    return feats, terms


def digest(feats, terms):
    # surrogatepass: a lone surrogate (half of an escaped pair in a page's JSON-LD) cannot be encoded as UTF-8 (EC9)
    blob = json.dumps(feats, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8", "surrogatepass")
    return hashlib.blake2b(VERSION.encode("utf-8") + blob + (terms or b""), digest_size=12).hexdigest()


def scrub(feats):
    """feats with every lone surrogate replaced by '?': json.loads accepts an escaped half pair ("\\ud83d") from a
    page's JSON-LD, which cannot be stored as UTF-8, so the page was never saved and never scored (EC9)."""
    blob = json.dumps(feats, ensure_ascii=False)
    try:
        blob.encode("utf-8")
    except UnicodeEncodeError:
        return json.loads(blob.encode("utf-8", "replace").decode("utf-8"))
    return feats


def save(db, url, feats, terms):
    """Store one page's features. An unchanged page (same digest and version) only gets a new extracted_at, so
    changed_at says when the page's answer-readiness evidence last changed. Returns True when the row was rewritten."""
    feats = scrub(feats)
    d, now = digest(feats, terms), now_iso()
    row = db.execute("SELECT version, digest FROM aeo_pages WHERE url=?", (url,)).fetchone()
    if row and row[0] == VERSION and row[1] == d:
        db.execute("UPDATE aeo_pages SET extracted_at=? WHERE url=?", (now, url))
        return False
    db.execute("INSERT OR REPLACE INTO aeo_pages(url, version, digest, extracted_at, changed_at, data, terms) "
               "VALUES(?,?,?,?,?,?,?)", (url, VERSION, d, now, now, memo._pack(feats), terms))
    return True


# ---------------------------------------------------------------- the readiness estimate, offline, per site

LABEL = "Estimate from page HTML, not a measurement of AI citations"
OBSERVED_WHY = "No AI crawler or referral data is read yet"
SIGNALS = ("A1", "A2", "A3", "A4", "B1", "B2", "B3", "C", "D1", "D2", "D3", "E1", "E2", "E3")
POINTS = {"A1": 12, "A2": 6, "A3": 8, "A4": 4, "B1": 12, "B2": 8, "B3": 5, "C": 15, "D1": 5, "D2": 5, "D3": 5,
          "E1": 5, "E2": 5, "E3": 5}
B_SIGNALS = ("B1", "B2", "B3")
B_CAP = 0.5                     # claims to verify: sourcing earns at most half its points
WEAK, STRONG = 40, 70           # bands: below 40 weak, 40-69 partial, 70 and up strong
WORTH_SCORE, WORTH_MIN_IMPR, WORTH_MAX, PAGES_MAX = 50, 100, 50, 300
ENTITY_MIN_IMPR, ENTITY_SHARE, ENTITY_MAX_QUERIES, TYPO_RATIO = 20, 0.8, 30, 0.85
MISSING_MIN_IMPR, MISSING_SHARE, MISSING_ALONE_IMPR, MISSING_MAX = 20, 0.05, 50, 10
UNSOURCED_SHARE = 0.1           # below this share of sourced statistics a page earns nothing for them
UNSOURCED_DECISION = 10         # pages with unsourced statistics before the owner is asked to look
PRIMARY_TYPES = {"Article", "BlogPosting", "NewsArticle", "HowTo", "FAQPage", "QAPage", "Product", "Review", "Recipe",
                 "DefinedTerm", "Dataset", "SoftwareApplication", "WebApplication", "Service", "Course", "Event",
                 "LocalBusiness"}
# Queries that name a search operator, a website or a platform say nothing about the page's subject.
OPERATOR = re.compile(r"\b(?:site|filetype|inurl|intitle|intext|related|cache):|\.(?:com|org|net|io|shop)\b|"
                      r"\b(?:reddit|quora|youtube|wikipedia|facebook|instagram|tiktok|pinterest)\b", re.I)
GENERIC_WORDS = """would could should getting get got lot lots good best better much many give gave out his her their them
they old new having make made way thing things really need want like using use used does doing done say said something
anything everything someone people person year years day days time times tell know"""
CLAIM_TEXT = {"date_future": "structured data gives a date in the future",
              "foreign_site": "structured data names another of your sites",
              "team_author": "structured data names a team or a website as the author"}
_generic = None


def generic():
    global _generic
    if _generic is None:
        from .links import stem
        _generic = frozenset(stem(w) for w in GENERIC_WORDS.split())
    return _generic


def observed(db, site):
    """Observed AI activity (crawler fetches, visits from AI answers). Nothing reads it yet: say so, never guess."""
    return {"measured": False, "why": OBSERVED_WHY}


def _plural(n, one, many=None):
    return f"{n:,} {one if n == 1 else many or one + 's'}"


def _clip(text, n):
    text = text or ""
    if "\n" in text or "  " in text or "\t" in text:
        text = re.sub(r"\s+", " ", text).strip()
    return text if len(text) <= n else text[:n - 1].rstrip() + "…"


def person_name(f, site_host=""):
    """(name, why not) for the page's author: a person's name from structured data, the author meta or the byline."""
    a = f.get("author") or {}
    names = [n for n in (a.get("person"), a.get("meta"), a.get("rel_author")) if n]
    for n in names:
        if not team_like(n, site_host) and re.search(r"[^\W\d_]", n) and len(n) <= 80:
            return n, None
    return None, (names[0] if names else None)


def _claims(f, a):
    sch = f.get("schema") or {}
    claims = []
    if a.get("trust"):
        try:
            kinds = sorted({h.get("kind") for h in json.loads(a["trust"]) if isinstance(h, dict) and h.get("kind")})
        except (ValueError, TypeError):
            kinds = []
        claims.append("phrases to verify: " + (", ".join(kinds) if kinds else "see the page"))
    return claims + [CLAIM_TEXT[k] for k in ("date_future", "foreign_site", "team_author") if sch.get(k)]


def score_page(f, a, ent, site_host="", now=None, explain=True):
    """One page's estimate: {score 0-100, got {signal: points earned or None without data}, failed [signals], evidence
    {signal: plain words} (only with explain), claims [what to verify]}. Signals without data are left out of the 100,
    so the score is a share of what could be judged. a: the page's audit facts {trust, jsonld, jsonld_errors}."""
    now = now or dt.datetime.now(dt.timezone.utc)
    lead, src, st = f.get("lead") or {}, f.get("sources") or {}, f.get("stats") or {}
    sch, hd, dates = f.get("schema") or {}, f.get("headings") or {}, f.get("dates") or {}
    n_lead = lead.get("first_para_words") or 0
    answered = (f.get("questions") or {}).get("answered") or 0
    lists, tables = f.get("lists") or 0, f.get("tables") or 0
    auth = src.get("auth_domains") or []
    s_n, s_ok = st.get("sentences") or 0, st.get("attributed") or 0
    name, other = person_name(f, site_host)
    shown = [x for x in (dates.get("published"), dates.get("modified")) if x]
    future = [x for x in shown if _future(x, now)]
    own = (f.get("images") or {}).get("own") or 0
    blocks, bad = a.get("jsonld"), a.get("jsonld_errors") or 0
    primary = [t for t in sch.get("types") or [] if t in PRIMARY_TYPES]
    h2, skipped, h1 = hd.get("h2") or 0, hd.get("skipped") or 0, hd.get("h1_total") or 0
    got = {
        "A1": POINTS["A1"] if lead.get("before_h2") and 20 <= n_lead <= 80 else 0,
        "A2": POINTS["A2"] if f.get("definition") else 0,
        "A3": 8 if answered >= 3 else 4 if answered >= 1 else 0,
        "A4": POINTS["A4"] if lists or tables else 0,
        "B1": 12 if len(auth) >= 2 else 8 if auth else 0,
        "B2": None if s_n < 3 else 8 if s_ok / s_n >= 0.5 else 4 if s_ok / s_n >= UNSOURCED_SHARE else 0,
        "B3": POINTS["B3"] if src.get("refs_heading") else 0,
        "C": None if ent is None else POINTS["C"] * ent["coverage"],
        "D1": POINTS["D1"] if name else 0,
        "D2": POINTS["D2"] if shown and not future else 0,
        "D3": POINTS["D3"] if own else 0,
        "E1": None if blocks is None else POINTS["E1"] if blocks and not bad else 0,
        "E2": POINTS["E2"] if primary else 0,
        "E3": POINTS["E3"] if h2 >= 2 and not skipped and h1 <= 1 else 0,
    }
    claims = _claims(f, a)
    earned = sum(v for k, v in got.items() if v is not None and k not in B_SIGNALS)
    b_avail = sum(POINTS[k] for k in B_SIGNALS if got[k] is not None)
    b_earned = sum(got[k] for k in B_SIGNALS if got[k] is not None)
    if claims:
        b_earned = min(b_earned, B_CAP * b_avail)
    available = sum(POINTS[k] for k in SIGNALS if got[k] is not None)
    score = round(100 * (earned + b_earned) / available) if available else 0
    failed = [k for k in SIGNALS if got[k] is not None and got[k] < POINTS[k] - 1e-9] + (["claims"] if claims else [])
    out = {"score": score, "got": got, "failed": failed, "evidence": None, "claims": claims}
    if not explain:
        return out

    d, ext = f.get("definition"), src.get("ext_domains") or 0
    ex = (st.get("unattributed_examples") or [None])[0]
    miss = ", ".join(f"{w} ({i:,})" for w, i in (ent or {}).get("missing_terms", [])[:3])
    ev = {
        "A1": (f"Opening paragraph of {n_lead} words before the first section" if got["A1"] else
               "No opening paragraph" if not n_lead else
               f"The first paragraph ({n_lead} words) comes after the first section heading" if not lead.get("before_h2")
               else f"Opening paragraph has {n_lead} words (20 to 80 is easiest to quote)"),
        "A2": f'Says what it is: "{_clip(d, 100)}"' if d else 'No sentence near the top says what the topic is ("X is a ...")',
        "A3": (f"{_plural(answered, 'question heading')} answered right below"
               + ("" if answered >= 3 else " (3 or more earn full points)") if answered else
               "No question headings answered right below them"),
        "A4": f"{_plural(lists, 'list')}, {_plural(tables, 'table')}" if got["A4"] else "No list or table",
        "B1": (_clip("Links to trusted sources: " + ", ".join(auth), 120) if len(auth) >= 2 else
               f"Links to one trusted source, {auth[0]} (two or more earn full points)" if auth else
               "No links to trusted sources (government, university, medical or reference sites)"
               + (f"; {_plural(ext, 'other site')} linked" if ext else "")),
        "B2": (f"{_plural(s_n, 'statistic')}: fewer than 3, not scored" if got["B2"] is None else
               _clip(f"{s_ok} of {s_n} statistics name or link a source"
                     + (f', for example not: "{ex}"' if ex and got["B2"] < 8 else ""), 160)),
        "B3": "Has a Sources or References section" if got["B3"] else "No Sources or References section",
        "C": ("Fewer than 20 search impressions: not scored" if ent is None else
              _clip(f"Uses the words of {round(ent['coverage'] * 100)}% of its search impressions"
                    + (f"; missing: {miss}" if miss else ""), 160)),
        "D1": (_clip(f"Author: {name}", 120) if name else
               _clip(f"The author shown is a team or a website, not a person: {other}", 120) if other else
               "No named author"),
        "D2": (f"The page's date is in the future: {future[0][:10]}" if future else
               "No publish or update date" if not shown else
               "Dated " + dates["published"][:10] + (f", updated {dates['modified'][:10]}" if dates.get("modified") else "")
               if dates.get("published") else f"Updated {dates['modified'][:10]}"),
        "D3": f"{_plural(own, 'image')} hosted on the site" if own else "No image hosted on the site",
        "E1": ("Structured data not checked yet" if blocks is None else
               f"{_plural(blocks, 'structured-data block')}, all readable" if got["E1"] else
               "No structured data" if not blocks else f"{bad} of {blocks} structured-data blocks cannot be read"),
        "E2": (f"Page type: {', '.join(primary[:3])}" if primary else
               "No main page type in the structured data (Article, FAQ, How-to, Product ...)"),
        "E3": (f"{h2} section headings, in order, one main title" if got["E3"] else
               "Fewer than 2 section headings" if h2 < 2 else
               "Heading levels skip a step (for example H2 to H4)" if skipped else
               f"{h1} main titles (H1); one is clearer"),
    }
    if claims:
        ev["claims"] = _clip("Claims to verify: " + "; ".join(claims), 160)
    out["evidence"] = ev
    return out


def band(score):
    return "weak" if score < WEAK else "partial" if score < STRONG else "strong"


_LETTERS = "abcdefghijklmnopqrstuvwxyz0123456789"
_LETTER = {c: i for i, c in enumerate(_LETTERS)}      # anything else shares bucket 36
_LUT = None


class Vocab:
    """A page's word stems, and whether a query word is on the page: the same stem, a longer word holding it ('house'
    in 'houseplant', at least 3 characters longer), or a typo of a page word ('pinterst' for 'pinterest'; difflib
    ratio >= TYPO_RATIO). The typo test is the one difflib.get_close_matches makes. Only page words of a near length
    with enough letters in common (an upper bound on the ratio, computed for them all at once with numpy) reach the
    slow comparison."""

    def __init__(self, have):
        self.have = have if isinstance(have, (set, frozenset)) else set(have)
        self.cache = {}
        self.words = self.mat = self.lens = None
        self.joined = {}                         # min length -> the page words that long, joined by newlines

    def __contains__(self, t):
        if t in self.have:
            return True
        hit = self.cache.get(t)
        if hit is None:
            hit = self.cache[t] = self._longer(t) or self._typo(t)
        return hit

    def _sorted(self):
        import numpy as np
        if self.words is None:
            self.words = sorted(self.have, key=len)          # order within a length does not change the answer
            self.lens = np.array([len(w) for w in self.words], dtype=np.int64)
        return self.words

    def _longer(self, t):
        import numpy as np
        need = len(t) + 3
        text = self.joined.get(need)
        if text is None:
            words = self._sorted()
            text = self.joined[need] = "\n".join(words[int(np.searchsorted(self.lens, need, "left")):])
        return t in text                         # stems hold no newline, so a hit lies inside one long enough word

    @staticmethod
    def _counts(words):
        """Letter counts, letter-major: row c holds each word's count of letter c (a-z, 0-9, 36 for anything else)."""
        import numpy as np
        global _LUT
        if _LUT is None:
            _LUT = np.full(256, 36, dtype=np.int64)
            _LUT[np.frombuffer(_LETTERS.encode(), dtype=np.uint8)] = np.arange(36)
        data = _LUT[np.frombuffer("".join(words).encode("ascii", "replace"), dtype=np.uint8)]
        cols = np.repeat(np.arange(len(words)), [len(w) for w in words])
        counts = np.bincount(data * len(words) + cols, minlength=37 * len(words)).reshape(37, len(words))
        return np.minimum(counts, 255).astype(np.uint8)

    def _typo(self, t):
        import difflib
        import numpy as np
        if not self.have:
            return False
        words = self._sorted()
        if self.mat is None:
            self.mat = self._counts(words)
        # ratio = 2 * matches / (len(a) + len(b)) <= 2 * min(len) / (len(a) + len(b)): only words of a near length can
        # reach TYPO_RATIO, and they sit together in the length-sorted columns.
        n, r = len(t), TYPO_RATIO
        lo = int(np.searchsorted(self.lens, r * n / (2 - r) - 1e-9, "left"))
        hi = int(np.searchsorted(self.lens, (2 - r) * n / r + 1e-9, "right"))
        if lo >= hi:
            return False
        mine = {}
        for ch in t:
            k = _LETTER.get(ch, 36)
            mine[k] = mine.get(k, 0) + 1
        rows = list(mine)
        common = np.minimum(self.mat[rows, lo:hi], np.array([min(mine[k], 255) for k in rows], np.uint8)[:, None])
        near = np.nonzero(2.0 * common.sum(axis=0, dtype=np.int64) >= r * (self.lens[lo:hi] + n))[0] + lo
        if not len(near):
            return False
        sm = difflib.SequenceMatcher()
        sm.set_seq2(t)
        for i in near:
            sm.set_seq1(words[i])
            if sm.ratio() >= TYPO_RATIO:
                return True
        return False


def entity(queries, have):
    """How much of a page's search demand its words cover. queries: {query: impressions} (Google and Bing merged);
    have: the page's word stems. None below ENTITY_MIN_IMPR impressions of real queries; else {coverage (share of the
    chosen queries' impressions whose topic words are all on the page), missing_terms [[word, impressions]], impr,
    queries (how many were read)}."""
    from .links import _topical, tokens
    qs = {q: i for q, i in queries.items() if i and i > 0 and not OPERATOR.search(q)}
    tot = sum(qs.values())
    if tot < ENTITY_MIN_IMPR:
        return None
    chosen, acc = [], 0
    for q, i in sorted(qs.items(), key=lambda kv: (-kv[1], kv[0])):
        chosen.append((q, i))
        acc += i
        if acc >= ENTITY_SHARE * tot or len(chosen) >= ENTITY_MAX_QUERIES:
            break
    gen, vocab = generic(), have if isinstance(have, Vocab) else Vocab(have)
    covered, missing, qcount = 0, {}, {}
    for q, i in chosen:
        words = list(dict.fromkeys(t for t, _, _ in tokens(q) if _topical(t) and t not in gen))
        absent = [t for t in words if t not in vocab]
        if not absent:
            covered += i
        for t in absent:
            missing[t] = missing.get(t, 0) + i
            qcount[t] = qcount.get(t, 0) + 1
    bar = max(MISSING_MIN_IMPR, MISSING_SHARE * tot)
    material = sorted(((t, n) for t, n in missing.items() if n >= bar and (qcount[t] >= 2 or n >= MISSING_ALONE_IMPR)),
                      key=lambda x: (-x[1], x[0]))
    return {"coverage": covered / sum(i for _, i in chosen), "missing_terms": [[t, n] for t, n in material[:MISSING_MAX]],
            "impr": tot, "queries": len(chosen)}


def site_queries(db, site):
    """{url: {query: impressions}} for a site, Google and Bing rows of the same (lower-cased) query added up."""
    out = {}
    for url, q, impr in db.execute("SELECT url, query, impr FROM page_queries WHERE site=?", (site,)):
        if not q or not impr:
            continue
        key = re.sub(r"\s+", " ", q).strip().lower()
        page = out.setdefault(url, {})
        page[key] = page.get(key, 0) + impr
    return out


def entity_for(db, site, url, have):
    return entity(site_queries(db, site).get(url) or {}, have)


_DROP = re.compile(r"<(script|style)\b.*?</\1\s*>|<!--.*?-->", re.S | re.I)
_TAG = re.compile(r"<[^>]+>|\[/?[A-Za-z][\w-]*[^\]\n]{0,300}\]")


def post_terms(raw):
    """Word stems of a stored WordPress post (raw content), for pages read before the audit kept their words."""
    import html as htmlmod
    from .links import tokens
    text = htmlmod.unescape(_TAG.sub(" ", _DROP.sub(" ", raw)))
    return sorted({t for t, _, _ in tokens(" ".join(set(text.split())))})


def _search_bot_groups(rp):
    """[(crawler names, their robots.txt group)] for the search crawlers, grouped by the group that applies to them and
    leaving out Googlebot's group: every scored page passed the audit's Googlebot check against the same file, so that
    group blocks none of them. One check per remaining group and page."""
    from .aiaccess import BOTS

    def group(name):
        try:
            k = next((k for k, e in enumerate(rp.entries) if e.applies_to(name)), None)
            return (k, rp.entries[k]) if k is not None else ("*", rp.default_entry)
        except Exception:                        # a robotparser without these internals: one check per crawler
            return name, None
    google = group("Googlebot")[0]
    groups = {}
    for name, role, _ua in BOTS:
        key, entry = group(name)
        if role == "search" and key != google:
            groups.setdefault(key, ([], entry))[0].append(name)
    return list(groups.values())


def _blocked(rp, name, entry, urls):
    """How many urls robots.txt blocks for crawler name. A url can only be blocked by a Disallow line whose path (up
    to its first %-escape) appears in it, so only those urls, and urls robotparser would re-encode, reach its check."""
    keys = None
    try:
        if entry is not None and not rp.disallow_all and not rp.allow_all:
            keys = [line.path.split("%")[0] for line in entry.rulelines if not line.allowance]
            if "*" in keys:
                keys = None
        elif entry is None and rp.default_entry is None and not rp.disallow_all:
            return 0
    except AttributeError:
        keys = None
    n = 0
    for u in urls:
        if keys is not None and u.isascii() and "%" not in u and not any(k in u for k in keys):
            continue
        n += not rp.can_fetch(name, u)
    return n


def access(db, site, urls):
    """Can search and AI-answer crawlers read the pages? Shown beside the estimate, never mixed into it: the home-page
    evidence (aiaccess.summary) and, per indexable page, the stored robots.txt for each search crawler."""
    from . import aiaccess, audit, store
    s = aiaccess.summary(db, site) or {}
    out = {"checked_at": s.get("checked_at"), "search_blocked": s.get("search_blocked") or [],
           "search_unknown": s.get("search_unknown") or [], "search_robots_only": s.get("search_robots_only") or [],
           "training_blocked": s.get("training_blocked") or [], "robots_read": False, "pages_checked": 0,
           "pages_blocked": {}}
    robots = store.get_meta(db, site).get("robots")
    if robots is None:
        return out
    rp = audit.robots_parser(robots)
    blocked = {}
    for names, entry in _search_bot_groups(rp):
        n = _blocked(rp, names[0], entry, urls)
        for name in names:
            if n:
                blocked[name] = n
    out.update(robots_read=True, pages_checked=len(urls), pages_blocked=blocked)
    return out


ELIGIBLE_SQL = """
SELECT u.url, a.title, a.h1, a.trust, a.jsonld, a.jsonld_errors,
       COALESCE(p.gsc_impr, 0) + COALESCE(p.bing_impr, 0) AS impr, e.version, e.data, e.extracted_at,
       e.terms IS NOT NULL AS has_terms
  FROM urls u JOIN audits a ON a.url = u.url LEFT JOIN aeo_pages e ON e.url = u.url LEFT JOIN perf p ON p.url = u.url
 WHERE u.site = ? AND a.status = 200 AND a.noindex = 0 AND COALESCE(a.canonical_state, '') != 'other'
   AND a.robots_google = 1 AND a.ctype LIKE '%html%'"""


def _page_stems(db, site, url, row, has_terms, posts):
    from .links import tokens
    have = set()
    if has_terms:
        blob = db.execute("SELECT terms FROM aeo_pages WHERE url=?", (url,)).fetchone()[0]
        try:
            have = set(zlib.decompress(blob).decode("utf-8").split())
        except (zlib.error, TypeError, UnicodeDecodeError):
            have = set()
    if not have:
        have = set(posts().get(url) or ())
    if not have:
        return None
    have.update(t for t, _, _ in tokens(f"{row['title'] or ''} {row['h1'] or ''}"))
    return have


def analyze(db, site):
    """The site's answer-readiness estimate (contract: the 'aeo' part). Indexable pages only: a page that is noindexed,
    canonical to another page, blocked for Google or not HTML is never scored, which respects intentional noindex.
    Indexable pages the audit has not read since this started count as pages_without_features."""
    now = dt.datetime.now(dt.timezone.utc)
    site_host = bare(site.split("://")[-1].split("/")[0])
    rows = db.execute(ELIGIBLE_SQL, (site,)).fetchall()
    queries = None
    post_cache = {}

    def posts():                                # stored WordPress posts' stems, computed once per changed post
        if "v" not in post_cache:
            post_cache["v"] = memo.per_post(db, site, "aeo_terms", VERSION, post_terms)
        return post_cache["v"]

    pages, without, pass_n, avail_n = [], 0, dict.fromkeys(SIGNALS, 0), dict.fromkeys(SIGNALS, 0)
    flags = {"unsourced_stats": 0, "future_schema_dates": 0, "foreign_site_schema": 0, "team_author": 0, "trust_claims": 0}
    flag_pages = {k: [] for k in flags}
    features_at = None
    for r in rows:
        if r["data"] is None or r["version"] != VERSION:
            without += 1
            continue
        try:
            f = memo._unpack(r["data"])
        except (zlib.error, ValueError, TypeError):
            without += 1
            continue
        if queries is None:
            queries = site_queries(db, site)
        ent = None
        q = queries.get(r["url"])
        if q and sum(q.values()) >= ENTITY_MIN_IMPR:
            have = _page_stems(db, site, r["url"], r, r["has_terms"], posts)
            ent = entity(q, have) if have else None
        facts = {"trust": r["trust"], "jsonld": r["jsonld"], "jsonld_errors": r["jsonld_errors"]}
        s = score_page(f, facts, ent, site_host, now, explain=False)
        for k in SIGNALS:
            if s["got"][k] is not None:
                avail_n[k] += 1
                pass_n[k] += s["got"][k] >= POINTS[k] - 1e-9
        st, sch = f.get("stats") or {}, f.get("schema") or {}
        hits = {"unsourced_stats": (st.get("sentences") or 0) >= 3
                and (st.get("attributed") or 0) / st["sentences"] < UNSOURCED_SHARE,
                "future_schema_dates": bool(sch.get("date_future")), "foreign_site_schema": bool(sch.get("foreign_site")),
                "team_author": bool(sch.get("team_author")), "trust_claims": bool(r["trust"])}
        for k, hit in hits.items():
            if hit:
                flags[k] += 1
                if len(flag_pages[k]) < 5:
                    flag_pages[k].append(r["url"])
        features_at = max(features_at or "", r["extracted_at"] or "") or None
        page = {"url": r["url"], "title": r["title"] or "", "impr": r["impr"], "score": s["score"], "failed": s["failed"],
                "evidence": None, "missing_terms": (ent or {}).get("missing_terms") or []}
        if page["score"] < WORTH_SCORE and page["impr"] >= WORTH_MIN_IMPR:
            page["evidence"] = score_page(f, facts, ent, site_host, now)["evidence"]     # in words, for the owner
        pages.append(page)
    scores = sorted(p["score"] for p in pages)
    median = None
    if scores:
        mid = len(scores) // 2
        median = round(scores[mid] if len(scores) % 2 else (scores[mid - 1] + scores[mid]) / 2)
    bands = {"weak": 0, "partial": 0, "strong": 0}
    for sc in scores:
        bands[band(sc)] += 1
    worth = sorted((p for p in pages if p["score"] < WORTH_SCORE and p["impr"] >= WORTH_MIN_IMPR),
                   key=lambda p: (-p["impr"], p["score"], p["url"]))
    listed = sorted(pages, key=lambda p: (-p["impr"], p["score"], p["url"]))[:PAGES_MAX]
    obs = observed(db, site)
    # No run time in the result: the part is dated by its table's generated_at, and a result that only differs in the
    # time it was computed would be uploaded again on every run (dashboard.put skips an unchanged body).
    out = {"version": VERSION, "estimate": True, "label": LABEL,
           "pages_scored": len(pages), "pages_without_features": without, "median": median, "bands": bands,
           "points": dict(POINTS),
           "signal_pass_rates": {k: (round(pass_n[k] / avail_n[k], 3) if avail_n[k] else None) for k in SIGNALS},
           "flags": flags, "flag_pages": flag_pages, "features_at": features_at,
           "access": access(db, site, [r["url"] for r in rows]),
           "worth_a_look": worth[:WORTH_MAX],
           "pages": [{"url": p["url"], "score": p["score"], "failed": p["failed"]} for p in listed],
           "llms": llms_block(db, site), "observed": obs}
    out["summary"] = {"version": VERSION, "estimate": True, "pages_scored": len(pages), "pages_without_features": without,
                      "median": median, "bands": dict(bands), "worth_a_look_n": len(worth), "flags": dict(flags),
                      "llms": llms_summary(out["llms"]), "observed": dict(obs)}
    return out


# ---------------------------------------------------------------- llms.txt: read once a run, checked, previewed, never published

LLMS_MIN_CLICKS = 10            # an indexable page with this many search clicks belongs in llms.txt
LLMS_MISSING_MAX, LLMS_SCRATCH_MAX, LLMS_LIST_MAX = 20, 30, 100
LLMS_MAX_CHARS = 200_000        # largest measured file: 56,362 characters
LLMS_TIMEOUT_S = 30
LLMS_NOTE = ("Preview only: the engine never publishes llms.txt. It is an optional, proposed convention; no search "
             "engine has said it uses it for ranking. A noindexed page listed here may be noindexed on purpose: remove "
             "it from llms.txt or reconsider the noindex yourself.")
LLMS_DROP = ("noindex", "broken", "canonical_other")
_MD_LINK = re.compile(r"\[[^\]\n]*\]\((https?://[^)\s]+)\)")
_BARE_URL = re.compile(r"https?://[^\s<>\[\]()\"'`]+")
_URL_END = r"(?![^\s<>\[\]()\"'`])"        # the whole url, not the start of a longer one


def _llms_get(site, session):
    """(status, content type, text) of the site's /llms.txt; at most LLMS_MAX_CHARS characters are read."""
    url = config.site_base(site).rstrip("/") + "/llms.txt"
    r = session.get(url, headers={"User-Agent": config.UA}, timeout=LLMS_TIMEOUT_S, stream=True)
    try:
        body, size = [], 0
        for chunk in r.iter_content(65536):
            body.append(chunk)
            size += len(chunk)
            if size >= 4 * LLMS_MAX_CHARS:
                break
        text = b"".join(body).decode("utf-8", "replace")[:LLMS_MAX_CHARS]
        return r.status_code, r.headers.get("Content-Type") or "", text
    finally:
        r.close()


def llms_kind(status, ctype, text):
    """'file' | 'html' (a page instead of the file, a soft 404) | 'missing' | 'error'."""
    if status == 200:
        return "html" if (text or "").lstrip().startswith("<") or "text/html" in (ctype or "").lower() else "file"
    return "missing" if status in (404, 410) else "error"


def fetch_llms(db, sites, session=None):
    """One GET of /llms.txt per site, stored in llms_txt. A failed read keeps the previous row and its time, so the
    dashboard shows the file as stale rather than gone. Reads only: nothing is ever written to a site."""
    from .util import fetched, log
    if session is None:
        import requests
        session = requests.Session()
    for site, got, err in fetched(sites, lambda s: _llms_get(s, session)):
        status, ctype, text = got if got else (None, "", "")
        kind = "error" if err else llms_kind(status, ctype, text)
        if kind == "error":
            had = db.execute("SELECT 1 FROM llms_txt WHERE site=?", (site,)).fetchone()
            log(f"[aeo] {site}: llms.txt not read ({type(err).__name__ if err else f'HTTP {status}'})"
                + ("; the last copy is kept" if had else ""))
            if had:
                continue
        keep = text if kind == "file" else None
        sha = hashlib.sha256(keep.encode("utf-8")).hexdigest()[:16] if keep is not None else None
        db.execute("INSERT OR REPLACE INTO llms_txt(site, fetched_at, status, kind, sha, text) VALUES(?,?,?,?,?,?)",
                   (site, now_iso(), status, kind, sha, keep))
    db.commit()


def _key(url):
    """A page's identity for matching listed links: host without www, path without its trailing slash."""
    p = urlsplit(url)
    return bare((p.hostname or "").lower()), (p.path or "/").rstrip("/") or "/"


def _own_links(text, site_host):
    """[(raw url as written, normalised url)] of the site's own pages in a piece of llms.txt, in order, once each."""
    out, seen = [], set()
    for raw in _MD_LINK.findall(text) + [u.rstrip(".,;:!?*_") for u in _BARE_URL.findall(text)]:
        n = util_norm(raw)
        if n and bare((urlsplit(n).hostname or "").lower()) == site_host and raw not in seen:
            seen.add(raw)
            out.append((raw, n))
    return out


LLMS_PAGES_SQL = """
SELECT u.url, a.status, a.noindex, a.canonical_state, a.final_url, a.hops, a.error, a.title, a.description,
       a.robots_google, a.ctype, COALESCE(p.gsc_clicks, 0) + COALESCE(p.bing_clicks, 0) AS clicks,
       COALESCE(p.gsc_impr, 0) + COALESCE(p.bing_impr, 0) AS impr
  FROM urls u LEFT JOIN audits a ON a.url = u.url LEFT JOIN perf p ON p.url = u.url
 WHERE u.site = ?"""
# Indexable, as for the estimate, and not a redirect: a list points at the address a reader lands on.
INDEXABLE_SQL = (" AND a.status = 200 AND a.noindex = 0 AND COALESCE(a.canonical_state, '') != 'other'"
                 " AND a.robots_google = 1 AND a.ctype LIKE '%html%' AND (COALESCE(a.hops, 0) = 0 OR a.final_url = u.url)")


def _state(r):
    """What a listed page is, from the engine's own audit: ok | noindex | broken | canonical_other | redirected |
    unknown. A redirect to a page that is noindexed or broken counts as that, since following it lands there."""
    if r is None or (r["status"] is None and not r["error"]):
        return "unknown"
    if r["error"] or r["status"] is None or r["status"] >= 400:
        return "broken"
    if r["noindex"]:
        return "noindex"
    if (r["canonical_state"] or "") == "other":
        return "canonical_other"
    if (r["hops"] or 0) > 0 and r["final_url"] and _key(r["final_url"]) != _key(r["url"]):
        return "redirected"
    return "ok" if r["status"] == 200 else "unknown"


def _variants(url):
    """The ways a page's address may be stored: http or https, with or without www, with or without the end slash."""
    from urllib.parse import urlunsplit
    p = urlsplit(url)
    host, path = bare((p.hostname or "").lower()), (p.path or "/")
    paths = {path, path.rstrip("/") or "/", path.rstrip("/") + "/"}
    return [urlunsplit((sch, h, pa, "", "")) for sch in ("https", "http") for h in (host, "www." + host) for pa in paths]


def _pages_by_key(db, site, urls):
    """{page key: audit row} for the stored pages any of these urls may name. Only those rows are read."""
    want = sorted({v for u in urls for v in _variants(u)})
    out = {}
    for i in range(0, len(want), 400):
        chunk = want[i:i + 400]
        for r in db.execute(LLMS_PAGES_SQL + f" AND u.url IN ({','.join('?' * len(chunk))})", (site, *chunk)):
            k = _key(r["url"])
            if k not in out or r["url"] in urls:  # the exact address wins over a variant of it
                out[k] = r
    return out


def _top_pages(db, site, n, min_clicks=0):
    """The n most clicked indexable pages (then most seen), with at least min_clicks search clicks."""
    return db.execute(LLMS_PAGES_SQL + INDEXABLE_SQL + " AND COALESCE(p.gsc_clicks, 0) + COALESCE(p.bing_clicks, 0) >= ?"
                      " ORDER BY clicks DESC, impr DESC, u.url LIMIT ?", (site, min_clicks, n)).fetchall()


def llms_check(db, site, text):
    """What a live llms.txt lists, judged by the engine's audit (reads only): {links, states {norm url: state},
    issues {noindex[], broken[], redirected [[url, final url]], canonical_other[], unknown n}, missing [{url, title,
    clicks}]: of the LLMS_MISSING_MAX most clicked indexable pages (LLMS_MIN_CLICKS+ search clicks), those it does
    not list}."""
    site_host = bare(site.split("://")[-1].split("/")[0].lower())
    links = _own_links(text or "", site_host)
    by_key = _pages_by_key(db, site, {n for _, n in links})
    states, finals = {}, {}
    for _raw, n in links:
        if n in states:
            continue
        r = by_key.get(_key(n))
        states[n] = _state(r)
        if states[n] == "redirected":
            finals[n] = r["final_url"]
    issues = {k: [] for k in ("noindex", "broken", "redirected", "canonical_other")}
    for n, st in states.items():
        if st in issues and len(issues[st]) < LLMS_LIST_MAX:
            issues[st].append([n, finals[n]] if st == "redirected" else n)
    issues["unknown"] = sum(1 for st in states.values() if st == "unknown")
    listed = {_key(n) for n in states}
    missing = [{"url": r["url"], "title": r["title"] or "", "clicks": r["clicks"]}
               for r in _top_pages(db, site, LLMS_MISSING_MAX, LLMS_MIN_CLICKS) if _key(r["url"]) not in listed]
    return {"links": len(states), "states": states, "finals": finals, "issues": issues, "missing": missing}


def _entry(r):
    """'- [title](url): description' from the audit's own title and description only (no description, no suffix)."""
    title = re.sub(r"\s+", " ", (r["title"] or "").replace("[", "(").replace("]", ")")).strip()
    line = f"- [{title}]({r['url']})" if title else f"- {r['url']}"
    desc = _clip(r["description"] or "", 160)
    return line + (f": {desc}" if desc else "") + "\n"


def llms_preview(db, site, text, check):
    """A corrected llms.txt to copy by hand: {text, removed [{url, state, line}], rewritten [{from, to}], added [url]}.
    With a live file its text is kept verbatim except: lines whose only own links are noindexed, broken or canonical
    elsewhere are dropped; redirected links point at where they land; well-visited pages it misses are appended.
    Without one, a file is drafted from the home page's title and description and the most visited indexable pages.
    Reads only: nothing here is ever sent to a site."""
    site_host = bare(site.split("://")[-1].split("/")[0].lower())
    states, finals = check.get("states") or {}, check.get("finals") or {}
    removed, rewritten, added = [], [], []
    if text:
        out = []
        for line in text.splitlines(keepends=True):
            own = _own_links(line, site_host)
            if own and all(states.get(n) in LLMS_DROP for _, n in own):
                removed.append({"url": own[0][1], "state": states.get(own[0][1]), "line": _clip(line, 200)})
                continue
            for raw, n in own:
                if states.get(n) == "redirected":
                    line, hits = re.subn(re.escape(raw) + _URL_END, lambda _m, to=finals[n]: to, line)
                    if hits and {"from": raw, "to": finals[n]} not in rewritten:
                        rewritten.append({"from": raw, "to": finals[n]})
            out.append(line)
        body = "".join(out)
        urls = [m["url"] for m in check.get("missing") or []]
        rows = _pages_by_key(db, site, set(urls))
        extra = [r for r in (rows.get(_key(u)) for u in urls) if r is not None]
        if extra:
            body = (body if body.endswith("\n") or not body else body + "\n") + "\n## Most visited pages\n\n"
            body += "".join(_entry(r) for r in extra)
            added = [r["url"] for r in extra]
        return {"text": body, "removed": removed, "rewritten": rewritten, "added": added}
    home_url = util_norm(config.site_base(site) + "/")
    home = _pages_by_key(db, site, {home_url}).get(_key(home_url))
    title = re.sub(r"\s+", " ", (home["title"] if home is not None else "") or "").strip() or site_host
    desc = _clip((home["description"] if home is not None else "") or "", 300)
    top = _top_pages(db, site, LLMS_SCRATCH_MAX)
    body = f"# {title}\n\n" + (f"> {desc}\n\n" if desc else "") + "## Main pages\n\n" + "".join(_entry(r) for r in top)
    return {"text": body, "removed": [], "rewritten": [], "added": [r["url"] for r in top]}


def llms_block(db, site):
    """The 'llms' part of the analysis: the stored live file, what is wrong with it, and the preview. None before the
    first read."""
    import difflib
    row = db.execute("SELECT fetched_at, status, kind, sha, text FROM llms_txt WHERE site=?", (site,)).fetchone()
    if row is None:
        return None
    text = row["text"] if row["kind"] == "file" else None
    check = llms_check(db, site, text or "")
    prev = llms_preview(db, site, text, check)
    if row["kind"] == "error":                  # never read: say so rather than draft a file the site may already have
        prev = {"text": "", "removed": [], "rewritten": [], "added": []}
    diff = "" if text is None else "\n".join(difflib.unified_diff(
        text.splitlines(), prev["text"].splitlines(), "live llms.txt", "preview", n=0, lineterm=""))
    return {"live": {"kind": row["kind"], "status": row["status"], "fetched_at": row["fetched_at"],
                     "links": check["links"], "sha": row["sha"]},
            "issues": check["issues"], "missing": check["missing"], "preview": prev["text"],
            "removed": prev["removed"][:LLMS_LIST_MAX], "rewritten": prev["rewritten"][:LLMS_LIST_MAX],
            "added": prev["added"], "diff": diff[:50_000], "note": LLMS_NOTE}


def llms_summary(block):
    if not block:
        return None
    i = block["issues"]
    return {"kind": block["live"]["kind"], "fetched_at": block["live"]["fetched_at"], "noindex_listed": len(i["noindex"]),
            "broken_listed": len(i["broken"]), "missing_top": len(block["missing"])}


IMPACT_NONE = {"value": None, "unit": None, "low": None, "high": None, "confidence": "low",
               "basis": "estimate only; no AI citation data"}


def _decision(site, slug, title, why, evidence, url=None):
    from .links import STRICT_SITES
    return {"id": f"aeo:{site}:{slug}", "producer": "aeo", "kind": "aeo", "tier": 3, "site": site, "url": url,
            "title": title, "why": why, "evidence": evidence, "impact": dict(IMPACT_NONE), "effort_minutes": None,
            "risk": "low", "reversible": True, "execution": "manual", "queue_ids": [], "href": f"#/site/{site}",
            "owner_only": site in STRICT_SITES}


def _example(urls):
    return urlsplit(urls[0]).path if urls else ""


def decisions(site, analysis):
    """What the estimate asks the owner to decide (contract section 5). Advice only: nothing here changes a page, and
    no decision claims an effect on AI citations, which nothing measures."""
    if not analysis:
        return []
    out, flags, at = [], analysis.get("flags") or {}, analysis.get("features_at")
    examples = analysis.get("flag_pages") or {}
    n = flags.get("future_schema_dates") or 0
    if n > 0:
        urls = examples.get("future_schema_dates") or []
        out.append(_decision(
            site, "schema_dates", f"Structured data on {_plural(n, 'page')} gives a date in the future",
            "Search engines and AI answer engines read a page's publish and update dates from its structured data. "
            "A date that has not happened yet looks wrong and can cost the page trust. Correct the date in the page's "
            "settings or SEO plugin.",
            [{"label": "Pages with a future date", "value": _clip(f"{n:,}, for example {_example(urls)}", 120),
              "source": "audit", "at": at, "href": urls[0] if urls else None}]))
    n = flags.get("unsourced_stats") or 0
    if n >= UNSOURCED_DECISION:
        urls = examples.get("unsourced_stats") or []
        out.append(_decision(
            site, "unsourced_stats", f"{n:,} pages give statistics without naming a source",
            "These pages state three or more numbers (percentages, study results) and almost none has a source next "
            "to it. Answer engines prefer figures they can attribute. Link the study or data behind each number, or "
            "remove figures that cannot be sourced.",
            [{"label": "Pages with unsourced statistics", "value": _clip(f"{n:,}, for example {_example(urls)}", 120),
              "source": "audit", "at": at, "href": urls[0] if urls else None}]))
    llms = analysis.get("llms") or {}
    issues = llms.get("issues") or {}
    bad_n, broken_n = len(issues.get("noindex") or []), len(issues.get("broken") or [])
    if bad_n or broken_n:
        live = llms.get("live") or {}
        href = config.site_base(site).rstrip("/") + "/llms.txt"
        evidence = [{"label": label, "value": _clip(f"{len(urls):,}, for example {_example(urls)}", 120),
                     "source": "llms_txt", "at": live.get("fetched_at"), "href": href}
                    for label, urls in (("Listed pages set to noindex", issues.get("noindex") or []),
                                        ("Listed pages that do not open", issues.get("broken") or [])) if urls]
        out.append(_decision(
            site, "llms", f"llms.txt lists {_plural(bad_n + broken_n, 'page')} that search engines skip or cannot open",
            "llms.txt is a short list of a site's main pages that some AI tools read. Yours lists pages that are set "
            "to noindex or that return an error. A noindexed page may be noindexed on purpose: remove it from "
            "llms.txt or reconsider the noindex. The site page has a corrected copy to paste in; the engine never "
            "changes llms.txt itself.", evidence))
    return out
