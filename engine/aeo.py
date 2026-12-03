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
from .util import now_iso, parse_ts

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
    blob = json.dumps(feats, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.blake2b(VERSION.encode("utf-8") + blob + (terms or b""), digest_size=12).hexdigest()


def save(db, url, feats, terms):
    """Store one page's features. An unchanged page (same digest and version) only gets a new extracted_at, so
    changed_at says when the page's answer-readiness evidence last changed. Returns True when the row was rewritten."""
    d, now = digest(feats, terms), now_iso()
    row = db.execute("SELECT version, digest FROM aeo_pages WHERE url=?", (url,)).fetchone()
    if row and row[0] == VERSION and row[1] == d:
        db.execute("UPDATE aeo_pages SET extracted_at=? WHERE url=?", (now, url))
        return False
    db.execute("INSERT OR REPLACE INTO aeo_pages(url, version, digest, extracted_at, changed_at, data, terms) "
               "VALUES(?,?,?,?,?,?,?)", (url, VERSION, d, now, now, memo._pack(feats), terms))
    return True
