# -*- coding: utf-8 -*-
"""Internal-link autopilot: propose contextual links with natural anchors, apply the approved ones, undo on request.

Links from pages Google already indexes are the strongest lever this portfolio has for "discovered / unknown /
crawled, not indexed" pages. Rules that keep it safe:
  * the anchor is a phrase that ALREADY exists in the source page's own text, taken from the target's title or URL
    slug, and no other page on the site has it in its title or slug (so the link text names where it leads);
    nothing is written but the <a> tag around it - no new sentences, blocks or boxes;
  * sources are only pages Google indexes or that earn Bing clicks; at most 3 new links per target and 2 per source
    per run;
  * one wording links a target at most twice (MAX_SAME_ANCHOR) and never makes up more than half of its in-text links;
    a link the autopilot would add beyond that waits for the owner; existing links are never undone;
  * never inside headings, links, buttons, captions, quotes, tables, code, scripts or shortcodes;
  * only approved links are applied (approval in the dashboard), within the site's weekly touch budget shared with
    cleanups and prunes (engine/pacing.py: default 3 a week, 48 h apart) and at most `links_per_site_per_day`; the
    autopilot is off unless the owner switches it on, and never acts on a strict site (every site until the owner opts
    it out by name);
  * raw content is backed up before each save, the result is verified in WordPress and on the live page,
    the change is logged, and Undo removes exactly the link that was added.
"""
import datetime as dt
import functools
import hashlib
import html
import json
import math
import re
import subprocess
import sys
import time
import zlib
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import urlsplit

import requests

from . import config, memo, pacing, store, wp
from .triage import BLOCKERS, STOP as _STOP, clean_title
from .util import SECRETS, bare_host, days_since, fetched, get, log, norm, now_iso

STRICT_SITES = {"gearuptofit.com"}
MAX_PER_DAY = 10
FORBIDDEN = {"a", "h1", "h2", "h3", "h4", "h5", "h6", "script", "style", "code", "pre", "button", "figcaption", "select",
             "textarea", "label", "summary", "title", "nav", "header", "footer", "aside", "figure", "table", "iframe",
             "noscript", "svg", "blockquote", "cite", "q", "option"}
VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
TOKEN = re.compile(r"(<!--.*?-->|<![^>]*>|<[^>]+>|\[/?[A-Za-z][\w-]*[^\]\n]{0,300}\])", re.S)


def _backups():
    return config.OUT / "backups" / "links"


def segments(raw):
    """(start, end, safe) for every run of text in raw post content."""
    closing = set(m.group(1).lower() for m in re.finditer(r"\[/([A-Za-z][\w-]*)\]", raw))
    stack, pos, out = [], 0, []

    def safe():
        return not any(t in FORBIDDEN or t.startswith("sc:") for t in stack)

    for m in TOKEN.finditer(raw):
        if m.start() > pos:
            out.append((pos, m.start(), safe()))
        tok = m.group(0)
        if tok.startswith("[") and not tok.startswith("[/"):
            name = re.match(r"\[([A-Za-z][\w-]*)", tok).group(1).lower()
            if name in closing:
                stack.append("sc:" + name)
        elif tok.startswith("[/"):
            name = "sc:" + re.match(r"\[/([A-Za-z][\w-]*)", tok).group(1).lower()
            if name in stack:
                del stack[len(stack) - 1 - stack[::-1].index(name):]
        elif tok.startswith("<") and not tok.startswith("<!"):
            nm = re.match(r"</?\s*([A-Za-z][A-Za-z0-9]*)", tok)
            if nm:
                n = nm.group(1).lower()
                if tok.startswith("</"):
                    if n in stack:
                        del stack[len(stack) - 1 - stack[::-1].index(n):]
                elif not tok.rstrip().endswith("/>") and n not in VOID:
                    stack.append(n)
        pos = m.end()
    if pos < len(raw):
        out.append((pos, len(raw), safe()))
    return out


def links_to(html, target):
    """True when html contains an href to exactly this URL (with or without the trailing slash)."""
    return re.search(r"""href\s*=\s*["']""" + re.escape(target.rstrip("/")) + r"""/?["'#?]""", html or "") is not None


SENT_END = re.compile(r"[.!?:;](?:&#8221;|&#8217;|&rdquo;|&rsquo;|[\"'\u201d\u2019)\]])*\s+|\n")
MIN_SENTENCE_WORDS = 8      # an anchor sits inside a real sentence, not a label, caption or list entry


def natural(raw, s, e, a, b):
    """May the words raw[a:b] (inside the text run raw[s:e]) become a link? Not when the sentence around them is too
    short to be running text ("Fish Oil (Omega-3 Fatty Acids):"), is a lead-in ending in a colon, or when the words sit
    inside quotation marks (a quoted term or search query reads wrong as a link)."""
    before, after = raw[s:a], raw[b:e]
    start = max([m.end() for m in SENT_END.finditer(before)] or [0])
    m = SENT_END.search(after)
    end = m.start() + 1 if m else len(after)
    sentence = before[start:] + raw[a:b] + after[:end]
    if len(tokens(sentence)) < MIN_SENTENCE_WORDS or sentence.rstrip().endswith(":"):
        return False
    text = html.unescape(before[start:])
    return not (text.count("\u201c") > text.count("\u201d") or text.count('"') % 2 == 1)


def find(raw, phrase, target):
    """First safe, natural occurrence of phrase: (start, end, context) or None. Skips pages that already link to
    target. The context is plain text (HTML entities decoded)."""
    if links_to(raw, target):
        return None
    rx = re.compile(r"(?<![\w-])" + r"\s+".join(map(re.escape, phrase.split())) + r"(?![\w-])", re.I)
    for s, e, ok in segments(raw):
        if not ok:
            continue
        for m in rx.finditer(raw, s, e):
            if natural(raw, s, e, m.start(), m.end()):
                text = re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", raw[max(s, m.start() - 160):min(e, m.end() + 120)]))).strip()
                return m.start(), m.end(), text
    return None


def locate(db, wpc, url):
    """(post id, type) of the published post or page at this URL. The stored corpus knows every one of them, including
    the front page and pages whose permalink is not their slug; the slug lookup is the fallback."""
    row = db.execute("SELECT post_id, post_type FROM link_corpus WHERE url=?", (norm(url),)).fetchone()
    return (row["post_id"], row["post_type"]) if row else wpc.find(url)


def link_id(source, target):
    return hashlib.sha1(f"{source}|{target}".encode()).hexdigest()[:16]


# ---------------------------------------------------------------- finding natural anchors
# Every published post's stored content is kept locally (link_corpus, refreshed incrementally). For each page that
# needs links, its distinctive phrases (from its title, or a long one from its URL slug) are looked up in the article
# text of every page Google already indexes or that earns Bing clicks. A phrase qualifies only when it names that one
# page: no other title or slug on the site contains it, it is a whole phrase of the title (never a fragment across
# punctuation or a compound cut short), it carries the title's main topic, and it is not a stock phrase used all over
# the site's text.
YEAR = re.compile(r"^(19|20)\d\d$")
ENTITY = re.compile(r"&(?:#\d+|#x[0-9a-f]+|[a-z]+);", re.I)
WORD = re.compile(r"[A-Za-z0-9]+")
GAP = re.compile(r"^(?:\s|-|–|&nbsp;|&#160;|&#8211;|['’]s|&#8217;s|&#039;s|&#39;s)+$", re.I)   # allowed between anchor words
CHUNK = re.compile(r"\s*(?:[:|?!()\[\],;&—–]|\s-\s)\s*")           # title punctuation that ends a phrase
CORPUS_FULL_DAYS = 7
MAX_PER_TARGET = 3          # the model's "add links" estimate is for about 3 new links
MAX_PER_SOURCE = 2          # new links proposed into one page per run
MAX_PER_SITE = 60           # proposals per site per run (each one waits for the owner's approval)
# Anchor diversity. On 3 Dec 2026, 129 of the 357 links the engine had applied were the 3rd or later use of one wording
# for one target (18 pages linked /pythagorean-numerology-calculator-guide/ as "Pythagorean numerology", 18 of its 22
# in-text links). Natural links vary their wording, so new links are capped per (target, wording); with MAX_PER_TARGET
# = 3 a target's three links of one run use at least two wordings. Existing links are never undone.
MAX_SAME_ANCHOR = 2         # engine links per target with one wording: applied ones plus this run's proposals
ANCHOR_SHARE = 0.5          # a new link may not make one wording more than half of a target's in-text inbound anchors ...
ANCHOR_SHARE_MIN = 4        # ... once the target has at least this many
ANCHORS_VERSION = "anchors-1"   # change it whenever out_anchors() (or tokens()) changes: cached anchors are redone
STOCK_SHARE = 0.08          # a phrase found in the text of more than 8% of a site's pages is a stock phrase, not a name
# Growth anchors: an indexed page that ranks around 4-15 for a search (engine/opportunities.py "close_to_top", and
# "long_tail" for a topic of many small searches) gets links
# whose anchor is that search, from trusted pages whose text already says it. Ranked against indexing gains by this
# heuristic (estimated extra clicks per 4 weeks, compressed), not by a prediction of what one link is worth.
GROWTH_GAIN_SCALE = 0.1
# A page Bing ranks in its top 8 for a search that Google does not show it for ("engine_gap") is a target the same way.
# It has no click estimate, so it is ranked as if one Bing impression in this many were a click.
GAP_IMPR_PER_CLICK = 20


# stem() runs for every word the engine reads (about 2 million calls per analysis): its results are kept for the most
# recently used words, a bounded number so a long-running engine does not grow with every new word it meets.
STEM_CACHE = 1 << 16


@functools.lru_cache(maxsize=STEM_CACHE)
def stem(w):
    """Light, predictable normalisation so 'Shoes' in a title matches 'shoe' in text (never over-merges)."""
    w = w.lower()
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    if len(w) > 4 and w.endswith(("sses", "xes", "ches", "shes")):
        return w[:-2]
    if len(w) > 3 and w.endswith("s") and not w.endswith(("ss", "us", "is")):
        return w[:-1]
    return w


STOP = _STOP | {stem(w) for w in _STOP}
# Words an anchor may not start or end on: function words, filler and headline adjectives.
EDGE = STOP | {stem(w) for w in """through between across after before during over under against among around within like
based using via per while still also just even only much many some such very same other each both own first last next
real way step thing help work start now then fast proven essential surprising amazing effective practical honest full
free expert simple smart powerful perfect great good better right common key important definitive near me understanding
unlock unlocking discover explore exploring mastering decode decoding power importance significance safely quickly
naturally easily set boost improve""".split()}
ARTICLES = {"a", "an", "the"}
END_EDGE = EDGE | {stem(w) for w in "daily weekly monthly yearly today tonight often need".split()}
# What follows these in a title is what the page is NOT about ("Running Shoes Without a Carbon Plate").
NEGATION = {"without", "no", "not", "non", "never", "instead", "avoid"}
END_EDGE |= NEGATION
# A title word after the phrase that does not make the phrase a fragment ("habit tracker" in "Habit Tracker Apps").
# These category words never start an anchor ("tools for beginners" names no page).
TAIL_OK = {stem(w) for w in """app tool guide tip idea example review checklist plan list prompt question template
calculator chart meaning explained""".split()}
UTILITY = re.compile(r"(^|-)(disclosure|privacy|terms|cookie|cookies|contact|about|editorial|policy|disclaimer|"
                     r"sitemap|author|accessibility|imprint|legal)(-|$)")


def tokens(text):
    """[(stem, start, end)] of the words in a run of text; HTML entities count as gaps, a possessive 's is dropped."""
    masked = ENTITY.sub(lambda m: " " * len(m.group(0)), text)
    return [(stem(m.group(0)), m.start(), m.end()) for m in WORD.finditer(masked)
            if not (m.group(0).lower() == "s" and m.start() and masked[m.start() - 1] in " '’")]


def _topical(w):
    return w not in STOP and (len(w) > 2 or (w.isdigit() and len(w) > 1)) and not YEAR.match(w)


def title_words(url, title):
    """(title chunks split at punctuation, slug words), each a list of stems."""
    chunks = [[t for t, _, _ in tokens(c)] for c in CHUNK.split(clean_title(title or "")) if c.strip()]
    slug = [s for s in urlsplit(url).path.split("/") if s]
    return ([c for c in chunks if any(_topical(w) for w in c)],
            [t for t, _, _ in tokens(slug[-1].replace("-", " "))] if slug else [])


def page_names(url, title, h1=None):
    """title_words(), plus the phrases of the page's main heading when it is worded differently from the title. Running
    text names a page by its heading as often as by its (search-tuned) title. Heading chunks come after the title's, so
    the title's first chunk stays the main part and a heading phrase must share a topic word with it (see _usable); it
    must also be made of words the title or the address already has (see heading_only)."""
    chunks, slug = title_words(url, title)
    if h1 and clean_title(h1) != clean_title(title or ""):
        chunks = chunks + [c for c in title_words(url, h1)[0] if c not in chunks]
    return chunks, slug


# How much a source on the target's own subject outranks an unrelated one (see relatedness). A source's strength spans
# about 2 to 8 (indexed, plus the log of its clicks): a page whose name shares a third of the target's topic words is
# preferred over an unrelated page with several times its clicks, and a very strong page still wins. Where the engine
# has the posts' text, the names are only part of it: what the two posts say is compared too (engine/related.py).
RELATED_WEIGHT = 6.0
# Filler words a title phrase may drop from its start, but that belong to the name where the text says them too
# ("New Balance ...", "best time to run"). Function words ("the", "it", "to") never start an anchor.
LEAD_OK = {stem(w) for w in "new best top complete ultimate simple easy quick".split()}


def lead_word(chunks, key):
    """The filler word the title has right before this phrase (None when there is none). title_phrases() drops it ("New
    Balance Fresh Foam X" offers "balance fresh foam x"), but where the source text says it too, the anchor reads right
    only with it."""
    n = len(key)
    for words in chunks:
        for i in range(1, len(words) - n + 1):
            if tuple(words[i:i + n]) == key and words[i - 1] in LEAD_OK:
                return words[i - 1]
    return None


def relatedness(target, source, df, pages):
    """0..1: how much of their subject two pages share, judged by the topic words both of their names have. Rare words
    count for more (a word on few pages says more about a page than one on many), and two words that only a page or
    two have make the pair fully related. A link from a page about the same subject is the one a reader follows and the
    one engines read as a recommendation, so it is preferred over a stronger but unrelated page that merely contains
    the phrase."""
    shared = target & source
    if not shared:
        return 0.0
    rarest = math.log(1 + pages) + 1
    return min(1.0, sum(math.log((1 + pages) / (1 + df.get(w, 0))) + 1 for w in shared) / (2 * rarest))


def heading_only(key, title_keys, known):
    """True for a heading phrase that says something the page's title and address do not: one of its topic words is in
    neither. The heading may word the page's name differently ("Burnout Symptoms" for a page titled "Burnout at Work"
    at /burnout-symptoms/), but a word only the heading has is its phrasing, not the page's name ("turn goals" from
    "How to Turn Goals Into Finished Results")."""
    return key not in title_keys and any(_topical(w) and w not in known for w in key)


def all_grams(chunks, slug):
    """Every 2-5 word run of a page's title chunks and slug: what the page's name contains."""
    out = set()
    for words in chunks + [slug]:
        for n in (2, 3, 4, 5):
            out.update(tuple(words[i:i + n]) for i in range(len(words) - n + 1))
    return out


def title_phrases(chunks, common):
    """{key: from_main_chunk} for the WHOLE phrases a title offers as anchors. A run may drop leading words only when
    they are function or site-wide words ("French Bulldog Tail Pocket" -> "tail pocket", but "Rodent Control
    Strategies" -/-> "control strategies"), and trailing words only when they are function or category words
    ("Habit Tracker Apps" -> "habit tracker", but "Runner's Weight Loss" -/-> "runner weight"). Slugs only count
    against other pages (uniqueness), never as anchors: their runs cross what the title separates."""
    out = {}
    for ci, words in enumerate(chunks):
        for n in (5, 4, 3, 2):
            for i in range(len(words) - n + 1):
                key = tuple(words[i:i + n])
                before, after = words[i - 1] if i else None, words[i + n] if i + n < len(words) else None
                if key[0] in EDGE or key[0] in TAIL_OK or key[-1] in END_EDGE or NEGATION & set(words[:i]):
                    continue
                if after in ARTICLES:                    # "take to run" | "a mile": cut in the middle of what it says
                    continue
                if (before and before not in STOP and before not in common) or (after and after not in STOP and after not in TAIL_OK):
                    continue
                out[key] = out.get(key, False) or ci == 0
    return out


def _usable(key, common, is_main, main_words, core):
    """At least two topic words, one of them neither a site-wide word nor a short number, and the title's subject:
    a phrase from the main part must contain its rarest word (the one that names this page: "Perplexity" in "How to
    Use Perplexity AI to Boost Your Affiliate Earnings"); one from a subtitle must share a word with the main part."""
    if any(YEAR.match(w) for w in key):
        return False
    topical = [w for w in key if _topical(w)]
    naming = [w for w in topical if w not in common and not (w.isdigit() and len(w) < 3)]
    if len(topical) < 2 or not naming:
        return False
    return bool(set(topical) & core) if is_main else bool(set(topical) & main_words)


def corpus_window(db, site):
    """(full, after): whether every post is due a re-read, else the time after which changed posts are read."""
    meta = store.get_meta(db, site)
    age = days_since(meta.get("corpus_full_at"))
    full = age is None or age >= CORPUS_FULL_DAYS
    return full, (None if full else meta.get("corpus_watermark"))


class CorpusRows(list):
    """read_corpus's rows, plus `live`: every URL WordPress listed (a full check), or None (rows are the whole truth
    for a full read, or only the changes for a window read)."""
    live = None


def stored_index(db, site):
    """{(type, id): (modified, url)} of the posts stored for a site: what a full check compares the listing with."""
    return {(r[0], r[1]): (r[2], r[3]) for r in db.execute(
        "SELECT post_type, post_id, modified, url FROM link_corpus WHERE site=?", (site,))}


def read_corpus(wpc, after, known=None):
    """CorpusRows of (url, id, type, modified, compressed content) from WordPress: network and compression only, no
    database, so several sites can be read at once (propose) while each is stored in turn.

    A full check with `known` (stored_index) lists every post without content and downloads only the posts that are
    new or changed (date or address); posts that disappeared are dropped by refresh_corpus. Before, the weekly check
    downloaded every post's content, and on 28 Nov 2026 two sites cut that read off part-way, so it failed on every
    run after."""
    pack = lambda it: (it["url"], it["id"], it["type"], it["modified"], zlib.compress(it["raw"].encode("utf-8")))  # noqa: E731
    if after is None and known is not None and hasattr(wpc, "listing"):
        live = list(wpc.listing())
        todo = {}
        for it in live:
            if known.get((it["type"], it["id"])) != (it["modified"], it["url"]):
                todo.setdefault(it["type"], []).append(it["id"])
        out = CorpusRows(pack(it) for typ, ids in todo.items() for it in wpc.contents(typ, ids))
        out.live = {it["url"] for it in live}
        return out
    return CorpusRows(pack(it) for it in wpc.corpus(after=after))


def refresh_corpus(db, site, wpc, rows=None):
    """Keep the stored content of every published post/page; only what changed since the last look is re-read.
    `rows` is what read_corpus returned for this site's window, when the caller has already read it."""
    full, after = corpus_window(db, site)
    meta = store.get_meta(db, site)
    n, newest = 0, meta.get("corpus_watermark") or ""
    # set_meta commits independently, so write the metadata here as part of the
    # same savepoint as the corpus. A failed fetch must also undo earlier pages.
    db.execute("SAVEPOINT refresh_link_corpus")
    try:
        if rows is None:
            rows = read_corpus(wpc, after)
        live = getattr(rows, "live", None)
        if full and live is None:
            db.execute("DELETE FROM link_corpus WHERE site=?", (site,))
        elif full:                                       # a listing-based check: drop only what is gone
            gone = [r[0] for r in db.execute("SELECT url FROM link_corpus WHERE site=?", (site,)) if r[0] not in live]
            for url in gone:
                db.execute("DELETE FROM link_corpus WHERE site=? AND url=?", (site, url))
        for url, pid, typ, modified, blob in rows:
            db.execute("INSERT OR REPLACE INTO link_corpus VALUES(?,?,?,?,?,?)", (url, site, pid, typ, modified, blob))
            newest = max(newest, modified or "")
            n += 1
        meta = store.get_meta(db, site)
        meta["corpus_watermark"] = newest
        if full:
            meta["corpus_full_at"] = now_iso()
        db.execute("INSERT INTO site_meta(site, data) VALUES(?, ?) "
                   "ON CONFLICT(site) DO UPDATE SET data=excluded.data", (site, json.dumps(meta)))
        # Commit while the savepoint still exists, so even a commit error can
        # roll back just this refresh without discarding the caller's work.
        db.commit()
    except BaseException:
        # SQLite can already have rolled back the entire transaction on some
        # errors; don't mask the original exception if the savepoint is gone.
        if db.in_transaction:
            db.execute("ROLLBACK TO SAVEPOINT refresh_link_corpus")
            db.execute("RELEASE SAVEPOINT refresh_link_corpus")
        raise
    return n


def corpus(db, site):
    return {r["url"]: zlib.decompress(r["raw"]).decode("utf-8") for r in db.execute(
        "SELECT url, raw FROM link_corpus WHERE site=?", (site,))}


A_TAG = re.compile(r"<a\b([^>]*)>(.*?)</a\s*>", re.I | re.S)
HREF = re.compile(r"""\bhref\s*=\s*(["'])(.*?)\1""", re.I | re.S)


# Addresses and wordings repeat across a site's posts (77,891 links in 3,316 stored posts on 3 Dec 2026): their keys
# are kept for the most recently used ones, a bounded number, which speeds up building the anchor lists of posts that
# are new or changed (every post at once on a fresh database).
KEY_CACHE = 1 << 12


@functools.lru_cache(maxsize=KEY_CACHE)
def anchor_key(text):
    """An anchor's wording as its stems, the keys candidates() uses: "Pythagorean Numerology" and "pythagorean
    numerology" are one wording."""
    return tuple(t for t, _, _ in tokens(text or ""))


@functools.lru_cache(maxsize=KEY_CACHE)
def _target_key(url):
    return norm(url).rstrip("/")


def out_anchors(raw):
    """[[href, wording]] for every link in a post's text: the address normalised without its trailing slash, the
    wording as " ".join(anchor_key). Depends only on the content, so engine/memo.py keeps it until the post changes."""
    out = []
    for m in A_TAG.finditer(raw):
        h = HREF.search(m.group(1))
        if not h:
            continue
        href, key = _target_key(html.unescape(h.group(2))), anchor_key(re.sub(r"<[^>]+>", " ", m.group(2)))
        if href and key:
            out.append([href, " ".join(key)])
    return out


def anchor_use(db, site):
    """({target: Counter(wording)} of the links the engine applied on the site, {target: Counter(wording)} of every
    in-text link in the site's stored posts but the target's own), targets keyed by _target_key."""
    applied = defaultdict(Counter)
    for r in db.execute("SELECT target, anchor FROM link_ops WHERE site=? AND status='applied'", (site,)):
        applied[_target_key(r["target"])][anchor_key(r["anchor"])] += 1
    profile = defaultdict(Counter)
    for src, found in memo.per_post(db, site, "out_anchors", ANCHORS_VERSION, out_anchors).items():
        own = _target_key(src)
        for href, key in found:
            if href != own:
                profile[href][tuple(key.split(" "))] += 1
    return applied, profile


def worn(applied, profile, picked, key):
    """True when one more link with this wording would over-use it for a target: MAX_SAME_ANCHOR engine links with it
    already (applied, plus picked this run), or it would be more than ANCHOR_SHARE of the target's in-text inbound
    anchors once there are ANCHOR_SHARE_MIN of them."""
    if applied[key] + picked[key] >= MAX_SAME_ANCHOR:
        return True
    total = sum(profile.values())
    return total >= ANCHOR_SHARE_MIN and (profile[key] + 1) / (total + 1) > ANCHOR_SHARE


def applied_with_wording(db, target, anchor):
    """How many applied links to this target (with or without the trailing slash) use this anchor's wording."""
    key, base = anchor_key(anchor), (target or "").rstrip("/")
    return sum(1 for r in db.execute("SELECT anchor FROM link_ops WHERE status='applied' AND target IN (?, ?)",
                                     (base, base + "/")) if anchor_key(r["anchor"]) == key)


def candidate_starts(keys):
    """Index possible first words by phrase length; reusable across a site's pages."""
    starts = {n: set() for n in (5, 4, 3, 2)}
    for key in keys:
        if len(key) in starts:
            starts[len(key)].add(key[0])
    return starts


def candidates(raw, keys, starts=None, runs=None):
    """{key: (start, end)} for the first safe occurrence in raw of each phrase key. runs: the (start, end) of the safe
    text runs to read, in order, when the caller knows which ones can hold a key (possible_runs); every safe run
    otherwise."""
    found = {}
    if starts is None:
        starts = candidate_starts(keys)
    if not any(starts.values()):
        return found
    for s, e in (runs if runs is not None else [(s, e) for s, e, ok in segments(raw) if ok]):
        toks = tokens(raw[s:e])
        for n in (5, 4, 3, 2):
            if not starts[n] or len(toks) < n + 3:       # inside a sentence, not a bare label or list entry
                continue
            for i in range(len(toks) - n + 1):
                if toks[i][0] not in starts[n]:
                    continue
                key = tuple(t for t, _, _ in toks[i:i + n])
                if key not in keys or key in found:
                    continue
                if all(GAP.match(raw[s + toks[j][2]:s + toks[j + 1][1]]) for j in range(i, i + n - 1)):
                    found[key] = (s + toks[i][1], s + toks[i + n - 1][2])
    return found


STEMS_VERSION = "stems-2"     # change it whenever segments(), tokens() or stem() change: cached word streams are redone


def stem_stream(raw):
    """[[start, end, "stemmed words"]] for every safe run of text in a post that is long enough to hold an anchor (5
    words or more). Depends only on the content, so engine/memo.py keeps it until the post changes: reading it back is
    what replaces parsing every post on every run."""
    out = []
    for s, e, ok in segments(raw):
        if ok:
            toks = tokens(raw[s:e])
            if len(toks) >= 5:
                out.append([s, e, " ".join(t for t, _, _ in toks)])
    return out


def possible_runs(stream, keys, starts):
    """The (start, end) of the runs of a post's stem_stream in which some phrase key occurs as consecutive words. The
    stream holds the same words in the same runs as the post, so candidates() finds in these runs exactly what it would
    find reading the whole post."""
    first = starts[2] | starts[3] | starts[4] | starts[5]
    out = []
    if not first:
        return out
    for s, e, text in stream:
        words = text.split(" ")
        size = len(words)
        for i, w in enumerate(words):
            if w in first and any(size >= n + 3 and i + n <= size and w in starts[n] and tuple(words[i:i + n]) in keys
                                  for n in (5, 4, 3, 2)):
                out.append((s, e))
                break
    return out


def query_phrases(query, own=frozenset()):
    """Anchor keys a search offers: the whole search, and the part that runs from the first to the last word the
    target's own title uses ("how often to water philodendron" -> also "water philodendron" for a page titled
    "Philodendron Watering Tips"). Each keeps at least two topic words."""
    words = [t for t, _, _ in tokens(query)]
    out = []
    named = [i for i, w in enumerate(words) if w in own and _topical(w)]
    lo, hi = (named[0], named[-1] + 1) if named else (0, 0)
    for key in (tuple(words), tuple(words[lo:hi])):
        if 2 <= len(key) <= 5 and sum(_topical(w) for w in key) >= 2 and not any(YEAR.match(w) for w in key) \
                and key not in out:
            out.append(key)
    return out


def growth_targets(db, site, opportunities, buckets, names, owners, taken, scale=1.0):
    """{phrase: (target, why)} and {target: gain} for pages that already rank close to the top for a search, and for
    pages Bing ranks near the top for a search that Google does not show them for.

    A search becomes an anchor only when: it names the target (shares a topic word with its title), no other page's
    title or slug contains it, no other page of the site ranks better for it (an anchor must not feed a competitor),
    and it is not already some other page's title anchor."""
    best = {}
    for r in db.execute("SELECT url, query, pos FROM page_queries WHERE site=? AND pos IS NOT NULL", (site,)):
        cur = best.get(r["query"])
        if cur is None or r["pos"] < cur[1]:
            best[r["query"]] = (r["url"], r["pos"])
    keys, gains = {}, {}
    for item in (opportunities or {}).get("items") or []:
        t = item.get("url")
        kind = item.get("kind")
        if (kind not in ("close_to_top", "long_tail", "engine_gap") or t not in buckets or "IGNORED" in buckets[t][1]
                or "CANNIBAL" in buckets[t][1]):        # a merge decision first: links would feed its indexed competitor
            continue
        # A Google ranking needs a page Google has indexed (anything else is a stale ranking). A Bing ranking stands on
        # its own: a page Google has not indexed yet but Bing already ranks only has to serve its own content.
        if buckets[t][0] in BLOCKERS or (item.get("src") == "google" and buckets[t][0] != "INDEXED"):
            continue
        own = {w for c in names.get(t, ([], []))[0] for w in c if _topical(w)}
        engine = "Google" if item.get("src") == "google" else "Bing"
        for q in item.get("queries") or []:
            leader = best.get(q["query"])
            if leader and leader[0] != t and leader[1] < q["pos"]:
                continue
            for key in query_phrases(q["query"], own):
                if not own & set(key) or owners.get(key, {t}) - {t} or key in taken or key in keys:
                    continue
                if kind == "engine_gap":
                    keys[key] = (t, f"Bing shows it at about #{q['pos']:.0f} for “{q['query']}” ({q['impr']:,} impressions in 4 "
                                    "weeks) and Google does not: links with that wording from pages Google already trusts "
                                    "are the signal it lacks there.")
                    worth = (item.get("impr_total") or q["impr"]) / GAP_IMPR_PER_CLICK
                else:
                    keys[key] = (t, f"Ranks about #{q['pos']:.0f} on {engine} for “{q['query']}” ({q['impr']:,} impressions in "
                                    f"4 weeks): links with that wording from pages that already rank help it toward the top 3.")
                    worth = item.get("gain") or 0
                gains[t] = max(gains.get(t, 0.0), GROWTH_GAIN_SCALE * scale * math.log1p(worth))
    return keys, gains


# Donor authority (engine/graph.py): what one more link from a source passes on is its internal PageRank split over its
# links. Relative to the site's median source it adds DONOR_WEIGHT * ln(ratio), held within DONOR_RANGE, to the source's
# strength: a hub with ten times the median equity gains about +1.15 (as much as ~2 extra clicks' worth of log1p), a
# link-stuffed page with a tenth of it loses about the same. Sites without a graph keep the old ranking (0 for all).
DONOR_WEIGHT = 0.5
DONOR_RANGE = (-1.0, 1.5)


def donor_equities(graph, buckets, texts):
    """{source url: strength bonus} from graph.donor_equity, relative to the median of the site's possible sources."""
    from . import graph as site_graph               # imported here: graph is a leaf, kept out of the import cycle
    eq = {u: site_graph.donor_equity(graph.get(u)) for u in buckets if u in texts and graph.get(u)}
    pos = sorted(v for v in eq.values() if v > 0)
    if not pos:
        return {}
    med = pos[len(pos) // 2]
    lo, hi = DONOR_RANGE
    return {u: max(lo, min(hi, DONOR_WEIGHT * math.log(v / med))) if v > 0 else lo for u, v in eq.items()}


def propose(db, results, link_gain, clients, per_site=MAX_PER_SITE):
    """Natural-anchor proposals: for each page where links should help (best expected gain first), up to
    MAX_PER_TARGET links from different trusted pages whose article text already names it. Two kinds of target:
    pages not indexed yet (anchor: a whole phrase of the title) and indexed pages close to the top for a search
    (anchor: that search, see growth_targets)."""
    titles, headings = {}, {}
    for r in db.execute("SELECT url, title, h1 FROM audits"):
        titles[r["url"]], headings[r["url"]] = r["title"] or "", r["h1"] or ""
    from . import holdout
    from . import related as subject                # imported here: related.py reads this module's tokens()
    from . import results as measured
    learned = measured.calibration(db)              # what the engine's own measured links say about each kind
    link_gain = {u: g * learned["index"] for u, g in link_gain.items()}
    out = []
    # The posts that changed are read from every site at once (the slow, waiting part); each site is then stored and
    # scanned in turn. A site whose reading failed is scanned from its stored copy, as before.
    due = [(site, wpc) for site, wpc in clients.items() if (results.get(site) or {}).get("buckets") and getattr(wpc, "ok", False)]
    after = {site: corpus_window(db, site)[1] for site, _ in due}
    known = {site: stored_index(db, site) for site, _ in due if after[site] is None}   # full checks compare with these
    read = {site: (rows, err) for (site, _), rows, err in
            fetched(due, lambda it: read_corpus(it[1], after[it[0]], known.get(it[0])), config.WP_WORKERS)}
    for site, wpc in clients.items():
        res = results.get(site) or {}
        buckets, rows = res.get("buckets") or {}, {r["url"]: r for r in res.get("rows") or []}
        if not buckets or not getattr(wpc, "ok", False):
            continue
        try:
            fresh, err = read[site]
            if err:
                raise err
            changed = refresh_corpus(db, site, wpc, rows=fresh)
        except Exception as e:
            log(f"[links] {site}: could not read post content ({str(e)[:120]}); using the stored copy")
            changed = 0
        texts = corpus(db, site)
        text = subject.site_index(db, site)              # what each post says, to tell who is on whose subject
        names = {u: page_names(u, titles.get(u), headings.get(u)) for u in buckets}
        df = defaultdict(int)
        for chunks, _slug in names.values():
            for w in {w for c in chunks for w in c}:
                df[w] += 1
        common = {w for w, k in df.items() if k > 0.25 * max(1, len(buckets))}
        topic = {u: {w for c in chunks for w in c if _topical(w) and w not in common} for u, (chunks, _slug) in names.items()}
        owners = defaultdict(set)                        # phrase -> pages whose title/slug has it (2 = not unique)
        for u, (chunks, slug) in names.items():
            for k in all_grams(chunks, slug):
                if len(owners[k]) < 2:
                    owners[k].add(u)
        targets = sorted((u for u, (b, f) in buckets.items() if link_gain.get(u, 0) > 0 and b not in BLOCKERS
                          and "IGNORED" not in f and "CANNIBAL" not in f and (rows[u]["kind"] if u in rows else "") != "taxonomy"
                          and not UTILITY.search(([x for x in urlsplit(u).path.split("/") if x] or [""])[-1])),
                         key=lambda u: -link_gain[u])
        keys = {}                                        # phrase -> target
        for t in targets:
            chunks, slug = names[t]
            main = [w for w in chunks[0] if _topical(w)] if chunks else []
            ranked = [w for w in main if (len(w) >= 4 and not w.isdigit()) or (w.isdigit() and len(w) >= 3)] or main
            low = min((df[w] for w in ranked), default=0)
            core = {w for w in ranked if df[w] == low}
            own = title_words(t, titles.get(t))[0]
            title_keys, known = title_phrases(own, common), {w for c in own for w in c} | set(slug)
            for k, is_main in title_phrases(chunks, common).items():
                if owners[k] == {t} and _usable(k, common, is_main, set(main), core) and not heading_only(k, title_keys, known):
                    keys[k] = t
        why = {k: "Not indexed yet: links from pages Google already indexes raise the odds it gets indexed." for k in keys}
        gains = dict(link_gain)
        qkeys, qgains = growth_targets(db, site, res.get("opportunities"), buckets, names, owners, set(keys),
                                       scale=learned["growth"])
        for k, (t, reason) in qkeys.items():
            keys[k], why[k] = t, reason
        for t, g in qgains.items():
            gains[t] = max(gains.get(t, 0.0), g)
        targets = sorted(set(targets) | set(qgains), key=lambda u: -gains.get(u, 0))
        strength = {}
        equity = donor_equities(res.get("graph") or {}, buckets, texts)
        for u, (b, f) in buckets.items():
            if b in BLOCKERS or "IGNORED" in f or u not in texts or not (b == "INDEXED" or "BING_EARNER" in f):
                continue
            r = rows.get(u)
            strength[u] = ((2.0 if b == "INDEXED" else 1.0) + math.log1p((r["gsc_clicks"] + r["bing_clicks"]) if r else 0)
                           + equity.get(u, 0.0))
        hits, used = defaultdict(list), defaultdict(int)     # target -> [(rank, source, start, end)]; phrase -> pages
        starts = candidate_starts(keys)
        streams = memo.per_post(db, site, "stem_stream", STEMS_VERSION, stem_stream) if keys else {}
        for src, raw in texts.items():
            runs = possible_runs(streams[src], keys, starts) if src in streams else None
            if runs is not None and not runs:
                continue                                 # no phrase in this post: nothing to read
            for key, (s, e) in candidates(raw, keys, starts, runs).items():
                used[key] += 1
                t = keys[key]
                if src in strength and t != src and not links_to(raw, t):
                    related = relatedness(topic.get(t, set()), topic.get(src, set()), df, len(buckets))
                    if text is not None and t in text:
                        related = subject.blend(related, text.cosine(t, src))
                    hits[t].append((len(key) + strength[src] + RELATED_WEIGHT * related, key, src, s, e))
        stock = {k for k, n in used.items() if n > max(3, STOCK_SHARE * len(texts))}
        # Randomized holdout: a fixed hash holds a share of the targets back for 31 days, so engine/holdout.py can measure
        # what links do against a true control group. Only the targets this run actually reaches (best first, within
        # per_site) are enrolled: enrolling every page a link could be proposed for put hundreds of pages in the treat
        # arm while the daily cap linked a few, so too few offered pages got the change for any effect to be read.
        # Whether a target is reached depends only on the targets before it, never on its own arm, so the arms stay
        # comparable.
        held = set()
        per_source, made, paired = defaultdict(int), 0, set()
        applied, profile = anchor_use(db, site) if hits else ({}, {})
        picked_run, worn_out = defaultdict(Counter), 0
        for t in targets:
            if made >= per_site:
                break
            if not any(h[1] not in stock for h in hits.get(t, [])):
                continue                                 # nothing to propose: not offered, not enrolled
            if holdout.assign(db, "link", site, [t], holdout.states(buckets, [t])):
                held.add(t)
                continue
            picked = 0
            for rank, key, src, s, e in sorted(hits.get(t, []), key=lambda h: (-h[0], h[2])):
                if picked >= MAX_PER_TARGET or made >= per_site:
                    break
                if key in stock or per_source[src] >= MAX_PER_SOURCE or (src, t) in paired:
                    continue                             # one link per source and target, whichever wording ranks first
                raw = texts[src]
                hit = find(raw, raw[s:e], t)             # the occurrence apply() will link: the first safe one
                if not hit:
                    continue
                a, b, context = hit
                prev = re.search(r"([A-Za-z0-9]+)[\s-]+$", raw[max(0, a - 40):a])
                if prev and _topical(stem(prev.group(1))) and stem(prev.group(1)) in {w for c in names[t][0] for w in c}:
                    continue
                if prev and stem(prev.group(1)) == lead_word(names[t][0], key):
                    # The text has the title's own word in front of the phrase: link the full name, when that is as safe.
                    longer = find(raw, raw[a - len(prev.group(0)):b], t)
                    if longer and longer[1] == b:
                        a, b, context = longer
                tk, wording = _target_key(t), anchor_key(raw[a:b])
                if worn(applied.get(tk, Counter()), profile.get(tk, Counter()), picked_run[tk], wording):
                    worn_out += 1                        # this wording is used enough for this page: try the next one
                    continue
                both = sorted(topic.get(t, set()) & topic.get(src, set()), key=lambda w: (df.get(w, 0), w))[:3]
                same = f" The linking page is on the same subject (both are about {', '.join(both)})." if both else ""
                if not both and text is not None and text.cosine(t, src) >= subject.SAME_SUBJECT:
                    said = text.shared(t, src)
                    same = f" The linking page covers the same subject in its text (both write about {', '.join(said)})."
                out.append({"id": link_id(src, t), "site": site, "source": src, "source_title": titles.get(src, ""),
                            "target": t, "target_title": titles.get(t, ""), "anchor": raw[a:b], "context": context,
                            "score": round(rank, 2), "gain": round(gains.get(t, 0), 4), "why": (why.get(key) or "") + same})
                per_source[src] += 1
                paired.add((src, t))
                picked_run[tk][wording] += 1
                picked += 1
                made += 1
        n_targets = len({p["target"] for p in out if p["site"] == site})
        n_growth = len({p["target"] for p in out if p["site"] == site and p["target"] in qgains})
        log(f"[links] {site}: {made} link proposals with natural anchors for {n_targets} pages ({n_growth} of them ranking "
            f"close to the top: anchors from their searches; {len(held)} pages held back as the control group) "
            f"({len(strength)} trusted source pages scanned, {len(stock)} stock phrases skipped, {worn_out} repeated wording"
            f"{'' if worn_out == 1 else 's'} skipped, {changed} posts re-read)")
    return out


def _log_change(site, line):
    """gearuptofit: newest-first entry under today's heading in CHANGELOG-AGENTS.md (its rules require it)."""
    if site == "gearuptofit.com":
        p = config.PORTFOLIO / "01-gearuptofit" / "CHANGELOG-AGENTS.md"
        if p.exists():
            txt = p.read_text(encoding="utf-8")
            head = f"## {dt.datetime.now(dt.timezone.utc).date().isoformat()} (Index Engine link autopilot)\n\n"
            marker = "Read this before you start: it is how the next agent learns what the last one did.\n"
            if head in txt:
                txt = txt.replace(head, head + line + "\n", 1)
            elif marker in txt:
                txt = txt.replace(marker, marker + "\n" + head + line + "\n", 1)
            else:
                txt = None
            if txt is not None:
                p.write_text(txt, encoding="utf-8")
                return
    p = config.OUT / "changes.md"
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "a", encoding="utf-8") as fh:
        fh.write(line + "\n")


CF_API = "https://api.cloudflare.com/client/v4"
EDGE_HOURS = 4          # longest edge-cache lifetime seen on these sites (gearuptofit AGENTS.md: about 4 h)


PURGE_COOLDOWN_MIN = 20


def purge(db, site, urls):
    """Clear Cloudflare's cached copy of these URLs, with the app's own token only (never other credentials).
    Returns 'purged' or why not. Needs the token to carry Zone > Cache Purge. After a refusal the same answer is
    returned for 20 minutes without asking again, so unseen links are not re-tried on every 10-minute tick."""
    held = store.get_meta(db, site).get("cf_purge_denied")
    if held and (days_since(held["at"]) or 1) * 1440 < PURGE_COOLDOWN_MIN:
        return held["why"]
    result = _purge_call(db, site, urls)
    refused = result not in ("purged", "no app token")          # a missing token file costs nothing to re-check
    store.set_meta(db, site, cf_purge_denied={"at": now_iso(), "why": result} if refused else None)
    return result


def _purge_call(db, site, urls):
    try:
        tok = config.CF_TOKEN_FILE.read_text(encoding="utf-8").split()[-1]
    except (OSError, IndexError):
        return "no app token"
    SECRETS.append(tok)
    h = {"Authorization": f"Bearer {tok}"}
    try:
        zid = store.get_meta(db, site).get("cf_zone")
        if not zid:
            z = requests.get(f"{CF_API}/zones", headers=h, params={"name": bare_host(urlsplit(config.site_base(site)).netloc)},
                             timeout=30).json().get("result") or []
            if not z:
                return "the site is not on this Cloudflare account"
            zid = z[0]["id"]
            store.set_meta(db, site, cf_zone=zid)
        r = requests.post(f"{CF_API}/zones/{zid}/purge_cache", headers=h, json={"files": urls}, timeout=30).json()
        if r.get("success"):
            return "purged"
        msg = str((r.get("errors") or [{}])[0].get("message", ""))[:80]
        return "not permitted (add Cache Purge to the app token)" if "auth" in msg.lower() or "permission" in msg.lower() else f"failed: {msg}"
    except Exception as e:
        return f"failed ({type(e).__name__})"


def visible_to_visitors(source, target):
    """Is the link on the page visitors and crawlers get (the plain URL, through any edge cache)?"""
    try:
        r = get(source, timeout=(10, 60))
        return links_to(r.text, target), r.headers.get("cf-cache-status"), r.headers.get("age")
    except Exception as e:
        return False, f"error {type(e).__name__}", None


def cached_msg(cache, age, purged=None):
    """Honest status for a link that is in WordPress but not yet in the copy Cloudflare serves."""
    try:
        cached_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=int(age))
    except (TypeError, ValueError):
        cached_at = dt.datetime.now(dt.timezone.utc)
    eta = (cached_at + dt.timedelta(hours=EDGE_HOURS)).astimezone().strftime("%H:%M")      # the PC's (owner's) local time
    return (f"applied; live in WordPress, but Cloudflare still serves an older cached copy (cache {cache}). "
            f"Visitors and Google see it by about {eta}" + (f". Cache purge: {purged}" if purged else ""))


def recheck(db, report):
    """Links applied in the last 2 days but not yet seen by visitors: look again, and say so when they are."""
    rows = db.execute("""SELECT *, julianday('now') - julianday(applied_at) AS days FROM link_ops
                         WHERE status='applied' AND COALESCE(result,'') NOT LIKE '%visible to visitors%'
                         AND julianday('now') - julianday(applied_at) < 3""").fetchall()
    for op in rows:
        seen, cache, age = visible_to_visitors(op["source"], op["target"])
        if not seen and cache in ("HIT", "STALE", "UPDATING", "REVALIDATED") and purge(db, op["site"], [op["source"]]) == "purged":
            time.sleep(2)                                # e.g. Cache Purge was added to the token since the link went in
            seen, cache, age = visible_to_visitors(op["source"], op["target"])
        if seen:
            msg = f"applied; visible to visitors (checked {dt.datetime.now().strftime('%d %b %H:%M')})"
            log(f"[links] now visible to visitors: {op['source']} -> {op['target']}")
        elif op["days"] >= 2:
            msg = "applied in WordPress, but still not on the page visitors get after 2 days: open the post and check it"
        elif cache in ("HIT", "STALE", "UPDATING", "REVALIDATED"):
            msg = cached_msg(cache, age)
        else:
            continue
        if msg[:40] != (op["result"] or "")[:40]:          # report changes of state, not a re-estimated minute
            db.execute("UPDATE link_ops SET result=? WHERE id=?", (msg, op["id"]))
            report(op["id"], "applied", msg, op["applied_at"])
    db.commit()


def _site_guard_check():
    gate = config.SITE_GATES.get("gearuptofit.com")
    if not gate or not Path(gate).exists():
        return "site_guard not found"
    try:
        r = subprocess.run([sys.executable, str(gate), "check"], cwd=str(Path(gate).parent.parent), capture_output=True,
                           text=True, encoding="utf-8", errors="replace", timeout=1800,
                           creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0)   # no console flash
        return {0: "CLEAN", 1: "ALERT", 2: "BLOCK"}.get(r.returncode, f"exit {r.returncode}")
    except Exception as e:
        return f"not run ({type(e).__name__})"


def _resync(db, lk, report):
    """A link this PC already added whose report did not arrive: report it again instead of adding it twice."""
    op = db.execute("SELECT status, result, applied_at FROM link_ops WHERE id=?", (lk["id"],)).fetchone()
    if not op or op["status"] != "applied":
        return False
    report(lk["id"], "applied", op["result"], op["applied_at"])
    log(f"[links] {lk['source']} -> {lk['target']}: already applied on this PC; the result was reported again")
    return True


def apply(db, links, settings, clients, report, undo_only=False):
    """Apply approved links and undo requested ones. report(id, status, result, applied_at) mirrors to the dashboard.
    undo_only: process the undo requests and nothing else (changes are paused, but taking one back only lowers the risk)."""
    cap = max(0, min(MAX_PER_DAY, int(settings.get("links_per_site_per_day", 5) or 0)))
    # Off unless the owner switched it on (P0, 16 Dec 2026: it was on by default). Autonomous mode implies it.
    autopilot = settings.get("link_autopilot") is True or bool(settings.get("autonomous"))
    pace = pacing.Gate(db, settings, "links")
    from . import incident
    frozen = incident.frozen_urls(db)                # pages in an open noindex incident: no link to or from them
    done = defaultdict(int)
    for r in db.execute("SELECT site FROM link_ops WHERE status='applied' AND julianday('now') - julianday(applied_at) < 1"):
        done[r["site"]] += 1
    touched = set()
    for lk in links:
        site, status = lk["site"], lk["status"]
        if undo_only and status != "undo":
            continue
        wpc = clients.get(site)
        if status == "undo":
            _undo(db, lk, wpc, report)
            continue
        if status in ("approved", "proposed") and _resync(db, lk, report):
            continue
        auto = status == "proposed"
        if auto and (not autopilot or pacing.strict(site, settings)):
            continue                                 # every site is strict until the owner opts it out by name
        if status not in ("approved", "proposed") or done[site] >= cap:
            continue
        if lk["source"] in frozen or lk["target"] in frozen:
            log(f"[links] held: {lk['source']} -> {lk['target']} touches a page in an open noindex incident")
            continue
        if not pace.allow(site):                     # one weekly touch budget per site, 48 h apart (engine/pacing.py)
            continue
        if auto:                                     # the owner's approval stands; the autopilot never over-uses a wording
            n = applied_with_wording(db, lk["target"], lk["anchor"])
            if n >= MAX_SAME_ANCHOR:
                log(f"[links] left for the owner: this wording already links to {lk['target']} {n} times")
                continue
        if not wpc:
            report(lk["id"], "failed", "no WordPress login for this site", None)
            continue
        ok, msg = _apply_one(db, lk, wpc, auto=auto)
        report(lk["id"], "applied" if ok else "failed", msg, now_iso() if ok else None)
        if ok:
            done[site] += 1
            pace.note(site)
            touched.add(site)
            _log_change(site, f"- {now_iso()[:16]}Z | Index Engine link autopilot, {'auto-approved' if auto else 'owner-approved in the dashboard'} | "
                              f"internal link on {lk['source']} -> {lk['target']} (anchor \"{lk['anchor']}\") | "
                              f"backup out/backups/links/{lk['id']}*.json; Undo in the dashboard | {msg}")
    if "gearuptofit.com" in touched:
        res = _site_guard_check()
        _log_change("gearuptofit.com", f"- {now_iso()[:16]}Z | Index Engine | site_guard.py check after the link batch: {res}")
        log(f"[links] gearuptofit site_guard check: {res}")
    db.commit()
    return touched


def _apply_one(db, lk, wpc, auto=False):
    try:
        loc = locate(db, wpc, lk["source"])
        if not loc:
            return False, "source is not a published post/page"
        raw, _ = wpc.raw(*loc)
        if links_to(raw, lk["target"]):
            return False, "the source already links to the target"
        hit = find(raw, lk["anchor"], lk["target"])
        if not hit:
            return False, "the anchor text is no longer in a safe place on the source page"
        s, e, _ = hit
        new = raw[:s] + f'<a href="{lk["target"]}">' + raw[s:e] + "</a>" + raw[e:]
        _backups().mkdir(parents=True, exist_ok=True)
        bk = _backups() / f"{lk['id']}-{dt.datetime.now():%Y%m%d-%H%M%S}.json"
        bk.write_text(json.dumps({"link": lk, "post": loc, "raw_before": raw}, ensure_ascii=False), encoding="utf-8")
        try:
            wpc.update(loc[0], loc[1], new, expect=raw, keep_modified=True, url=lk["source"])
        except wp.DateWouldMove:
            return False, ("not applied: this site has no helper that keeps the post's modified date, and one link is not "
                           "a reason to re-date a post (sitemap lastmod churn); nothing was saved")
        except wp.DateMoved as e:
            from . import alerts
            alerts.add(db, lk["site"], lk["source"], "redate_detected", "high",
                       f"Adding one internal link moved the post's modified date although the helper was asked to keep it. "
                       f"{'The link was taken out again' if e.rolled_back else 'The link could NOT be taken out: check the post'}. "
                       "Link saves on this site should stop until the helper's keep_modified works.")
            return False, f"the modified date moved; {'rolled back' if e.rolled_back else 'NOT rolled back'} (alert raised)"
        except wp.WriteConflict:
            return False, "the post changed while the link was being added (another editor or engine); nothing was saved"
        after, _ = wpc.raw(*loc)
        if f'<a href="{lk["target"]}">{raw[s:e]}</a>' not in after:
            return False, "saved, but the link is not in the stored content (check the post)"
        _store_saved(db, lk["source"], after)
        fresh = False
        for _ in range(2):                       # the server's own copy (cache bypassed)
            try:
                fresh = links_to(get(f"{lk['source']}?nc={int(time.time())}", timeout=(10, 60)).text, lk["target"])
                if fresh:
                    break
            except Exception:
                pass
            time.sleep(3)
        purged = purge(db, lk["site"], [lk["source"]])
        time.sleep(2)
        seen, cache, age = visible_to_visitors(lk["source"], lk["target"])
        if seen:
            msg = "applied; visible to visitors"
        elif fresh:
            msg = cached_msg(cache, age, purged)
        else:
            msg = "applied in WordPress; the page has not picked it up yet (page cache). Re-checked every tick"
        db.execute("INSERT OR REPLACE INTO link_ops(id, site, source, target, anchor, post_id, post_type, status, "
                   "applied_at, backup, result) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                   (lk["id"], lk["site"], lk["source"], lk["target"], raw[s:e], loc[0], loc[1], "applied", now_iso(),
                    str(bk), msg))
        db.execute("INSERT OR REPLACE INTO link_auto(id, auto) VALUES(?,?)", (lk["id"], int(bool(auto))))
        return True, msg
    except Exception as e:
        return False, f"{type(e).__name__}: {str(e)[:160]}"


def _store_saved(db, url, raw):
    """Keep the stored copy of a post (link_corpus) in step with a save this engine made. The corpus is refreshed by
    modified date, and a save that keeps the date (keep_modified) would otherwise stay invisible to it until the next
    full check: proposals would be made from the text as it was before the link."""
    try:
        db.execute("UPDATE link_corpus SET raw=? WHERE url=?", (zlib.compress(raw.encode("utf-8")), norm(url)))
    except Exception as e:                       # a stale corpus copy is re-read by the weekly full check
        log(f"[links] could not update the stored copy of {url}: {type(e).__name__}")


def _undo(db, lk, wpc, report):
    """Remove the link. 'failed' only when this PC has nothing to undo; when the link is recorded but could not be taken
    out, 'undo_failed': it is still live, and link_ops keeps it as 'applied'."""
    op = db.execute("SELECT * FROM link_ops WHERE id=?", (lk["id"],)).fetchone()
    if not op:
        report(lk["id"], "failed", "nothing recorded to undo on this PC", None)
        return
    if op["status"] == "undone":                    # undone earlier, but that report did not arrive
        report(lk["id"], "undone", "already undone on this PC; the link was removed", None)
        return
    if not wpc:
        report(lk["id"], "undo_failed", "no WordPress login for this site; the link is still live", None)
        return
    try:
        raw, _ = wpc.raw(op["post_id"], op["post_type"])
        added = f'<a href="{op["target"]}">{op["anchor"]}</a>'
        if added not in raw:
            report(lk["id"], "undone", "the link was already gone", None)
        else:
            new = raw.replace(added, op["anchor"], 1)
            # Taking a link back is the owner's request and only lowers risk: it keeps the date where the helper can,
            # and is not refused where it cannot.
            keep = "keep_modified" in (getattr(wpc, "helper_features", lambda: frozenset())() or ())
            wpc.update(op["post_id"], op["post_type"], new, expect=raw, keep_modified=keep, url=op["source"])
            _store_saved(db, op["source"], new)
            purged = purge(db, lk["site"], [op["source"]])
            report(lk["id"], "undone", f"link removed (cache purge: {purged})", None)
        db.execute("UPDATE link_ops SET status='undone' WHERE id=?", (lk["id"],))
        _log_change(lk["site"], f"- {now_iso()[:16]}Z | Index Engine link autopilot | UNDO: removed the link {op['source']} -> {op['target']}")
    except Exception as e:
        report(lk["id"], "undo_failed", f"undo failed, the link is still live: {type(e).__name__}: {str(e)[:120]}", None)
