# -*- coding: utf-8 -*-
"""Search topics: a site's searches grouped into topics across its pages and both engines, and three kinds of advice
that only a topic (not a single search) can show. Read-only: nothing here changes a page.

  split_topic  two or more of the site's own articles each hold a real share of one topic's impressions (at least 20%,
               for two or more of its searches), all rank somewhere in the top 20 and none in the top 3. The single-
               search rule (opportunities.py "split") found 2 such cases on 3 Dec 2026; whole topics show the real ones.
  fan_out      the page that leads a topic (half of its impressions or more) is shown for words it never says, or says
               only in the body under no heading. Searchers' own words, at real volume (2+ searches and at least
               max(10, 10% of the topic's impressions)), so typos fall below the floor.
  topic_gap    a topic with real demand (50+ impressions) whose best page sits beyond position 10, and no page of the
               site is about it by name (title, main heading or address). Possibly a section covers it; otherwise no
               page does. Advice only: nothing is created automatically; a new page is the owner's decision.

Topics: the site's searches (both engines, brand searches and whole sentences left out) in order of impressions; each
joins the first earlier topic whose leading search shares at least half of its topic words and has the same numbers
("angel number 2222" and "angel number 999" are two topics), else it starts one. Chaining every pair that is alike
(union-find) put 1,635 of plantastichaven's 1,878 searches into one topic, which is why each search is compared with
the topic's leading search only. On sites with 100+ searches, words in more than 20% of them (the site's own
vocabulary, "mice" on a mouse site) are left out of the comparison. A topic needs 3+ searches and 30+ impressions.
Impressions are per about 4 weeks (Bing's windows differ slightly per page). Clicks are not estimated for the new
kinds: their gain is None, so they never enter the clicks totals.
"""
import hashlib
import html
import re
from collections import Counter, defaultdict
from collections.abc import Mapping
from urllib.parse import urlsplit

from . import links, memo, opportunities as opp, recovery
from .related import _DROP, _TAG
from .triage import BLOCKERS

IRREGULAR = {"mice": "mouse", "men": "man", "women": "woman", "feet": "foot", "teeth": "tooth", "geese": "goose",
             "people": "person", "children": "child", "leaves": "leaf", "knives": "knife", "lives": "life",
             "wolves": "wolf", "shelves": "shelf", "halves": "half", "calves": "calf"}
QWORDS = {"how", "what", "why", "can", "does", "do", "is", "are", "when", "where", "which", "who", "should", "will"}
MIN_QUERIES = 3             # a topic: at least this many searches ...
MIN_IMPR = opp.MIN_IMPR     # ... with at least this many impressions together (about 4 weeks)
VOCAB_SHARE = 0.20          # a word in more than this share of a site's searches is the site's vocabulary ...
VOCAB_MIN_QUERIES = 100     # ... on a site with at least this many searches
SPLIT_SHARE = 0.20          # split_topic: each page holds at least this share of the topic's impressions ...
SPLIT_MIN_QUERIES = 2       # ... for at least this many of its searches ...
SPLIT_MAX_POS = 20          # ... at an average position of 20 or better ...
SPLIT_TOP = 3               # ... and none of them is already in the top 3
FAN_LEAD_SHARE = 0.5        # fan_out: the leading page holds at least half of the topic's impressions
FAN_MIN_QUERIES = 2         # a modifier is used in 2+ of the topic's searches ...
FAN_FLOOR, FAN_FLOOR_SHARE = 10, 0.1   # ... with at least max(10, 10% of the topic's impressions)
QUESTION_MIN_IMPR = 5
GAP_MIN_IMPR = 50           # topic_gap: a topic with at least this much demand ...
GAP_MIN_POS = 10            # ... whose best page sits beyond this position
CAP_SPLIT, CAP_FAN, CAP_GAP = 10, 20, 10
SHOWN = 5                   # words or questions listed per fan_out item
CLUSTERS_SHOWN = 40         # topics carried in the published opportunities part
QUERIES_SHOWN = 8           # searches listed on a topic_gap item
TOPIC_QUERIES_SHOWN = 6     # ... and on a published topic
PAGES_SHOWN = 4
TOPIC_PAGE_SHARE = 0.05     # a published topic lists the pages holding at least this share of it
ENGINE = opp.ENGINE
GAP_LINE = "Nothing is created automatically; a new page is your decision."
# An irregular plural as a whole run of letters a-z: the same words a lookup of every [a-z]+ run would map, found
# without a Python call per word.
_IRREGULAR_WORD = re.compile(r"(?<![a-z])(?:" + "|".join(map(re.escape, IRREGULAR)) + r")(?![a-z])")
_SURFACE = re.compile(r"[A-Za-z0-9]+")


# ---------------------------------------------------------------- words

def _plain(text):
    """text lowercased, each irregular plural (a whole run of letters a-z) replaced by its singular."""
    return _IRREGULAR_WORD.sub(lambda m: IRREGULAR[m.group(0)], (text or "").lower())


def words(text):
    """The topic words of a text as stems (links.tokens, so they match the link anchors), irregular plurals mapped to
    their singular first ("mice" -> "mouse")."""
    return [t for t, _, _ in links.tokens(_plain(text)) if links._topical(t)]


def name_words(text):
    """words(text) plus each pair of neighbouring words joined ("house plants" -> "houseplant", "chat gpt" ->
    "chatgpt"), as a set: what a title, heading or address says."""
    ws = [t for t, _, _ in links.tokens(_plain(text))]
    out = {w for w in ws if links._topical(w)}
    out |= {links.stem(a + b) for a, b in zip(ws, ws[1:])}
    return out


def match(w, have):
    """w is in have, or shares a long prefix with a word of have ("cooling" ~ "coolers")."""
    if w in have:
        return True
    k = max(4, len(w) - 3)
    return len(w) >= 5 and any(len(h) >= 5 and h[:k] == w[:k] for h in have)


def said(w, have, near=()):
    """match(), or w joined with a word next to it in the search says it ("open claw" -> "openclaw")."""
    return match(w, have) or any(links.stem(w + v) in have or links.stem(v + w) in have for v in near if v != w)


def covers(core, have):
    """Every word of core is said by have: as itself, by a long common prefix, or joined with another core word
    ("chat" + "gpt" -> "chatgpt" in the address /status/chatgpt)."""
    core = set(core)
    return bool(core) and all(said(w, have, core) for w in core)


def _page_name(url, title, h1):
    return name_words(f"{title or ''} {h1 or ''} {urlsplit(url).path.replace('-', ' ').replace('/', ' ')}")


def _surface(query, stem):
    """The word as the searcher typed it in this search."""
    for w in _SURFACE.findall(query):
        if words(w) == [stem]:
            return w.lower()
    return stem


def _home(url):
    return urlsplit(url).path.strip("/") == ""


# ---------------------------------------------------------------- topics

def _aggregate(live, brand):
    agg = {}
    for r in live:
        q = r["query"]
        if len(q.split()) > opp.TAIL_MAX_WORDS or opp._skip(q, brand) or not words(q):
            continue
        a = agg.get(q)
        if a is None:
            a = agg[q] = {"impr": 0, "clicks": 0, "rows": []}
        a["impr"] += r["impr"] or 0
        a["clicks"] += r["clicks"] or 0
        a["rows"].append((r["src"], r["url"], r["impr"] or 0, r["clicks"] or 0, r["pos"]))
    return agg


def _query_record(q, a):
    by_url, by_src = Counter(), Counter()
    for src, url, i, _c, _p in a["rows"]:
        by_url[url] += i
        by_src[src] += i
    impr = a["impr"]
    pos = sum(p * i for _s, _u, i, _c, p in a["rows"]) / impr if impr else min(p for *_x, p in a["rows"])
    url = min(by_url, key=lambda u: (-by_url[u], u))
    src = min(by_src, key=lambda s: (-by_src[s], s))
    return {"query": q, "impr": impr, "clicks": a["clicks"], "pos": round(pos, 1), "url": url, "src": src}


def clusters(live, brand, site="", curves=None, titles=None):
    """The site's topics, most impressions first: [{id, head, queries, impr, clicks, core, pages, lead, lead_pos,
    gain, ...}] with 3+ searches and 30+ impressions each. live: the site's page/search rows of pages that are not
    blocked or ignored (both engines). The same rows in any order give the same topics and ids."""
    curves, titles = curves or {}, titles or {}
    agg = _aggregate(live, brand)
    qs = sorted(agg, key=lambda q: (-agg[q]["impr"], q))
    tok = {q: frozenset(words(q)) for q in qs}
    if len(qs) >= VOCAB_MIN_QUERIES:
        df = Counter(w for q in qs for w in tok[q])
        common = {w for w, n in df.items() if n > VOCAB_SHARE * len(qs)}
        if common:
            tok = {q: (t - common) or t for q, t in tok.items()}
    heads, members, index = [], [], defaultdict(list)
    for q in qs:
        t = tok[q]
        digits = {w for w in t if w.isdigit()}
        for k in sorted({k for w in t for k in index[w]}):
            h = tok[heads[k]]
            if {w for w in h if w.isdigit()} == digits and len(t & h) >= opp.TAIL_ALIKE * len(t | h):
                members[k].append(q)
                break
        else:
            for w in t:
                index[w].append(len(heads))
            heads.append(q)
            members.append([q])
    out = []
    for head, qset in zip(heads, members):
        impr = sum(agg[q]["impr"] for q in qset)
        if len(qset) < MIN_QUERIES or impr < MIN_IMPR:
            continue
        share, posw, nq, clicks_u = Counter(), Counter(), Counter(), Counter()
        by_src = Counter()
        for q in qset:
            seen = set()
            for src, url, i, c, p in agg[q]["rows"]:
                share[url] += i
                posw[url] += p * i
                clicks_u[url] += c
                by_src[src] += i
                if url not in seen:
                    nq[url] += 1
                    seen.add(url)
        page_pos = {u: (posw[u] / share[u] if share[u] else 0.0) for u in share}
        lead = min(share, key=lambda u: (-share[u], u))
        cnt = Counter(w for q in qset for w in tok[q])
        core = sorted(w for w, n in cnt.items() if n >= 0.5 * len(qset)) or [min(cnt, key=lambda w: (-cnt[w], w))]
        gain = 0.0
        for q in qset:
            for src, url, i, c, p in agg[q]["rows"]:
                if url == lead and src in curves and i and 3.5 < p <= opp.TAIL_MAX_POS:
                    curve = curves[src]
                    gain += i * max(0.0, curve[2] - max(c / i, opp.at(curve, p)))
        pages = [{"url": u, "title": titles.get(u) or "", "impr": share[u], "share": round(share[u] / impr, 3) if impr else 0.0,
                  "pos": round(page_pos[u], 1), "n_queries": nq[u], "clicks": clicks_u[u]}
                 for u in sorted(share, key=lambda u: (-share[u], u))]
        led = defaultdict(list)
        queries = [_query_record(q, agg[q]) for q in sorted(qset, key=lambda q: (-agg[q]["impr"], q))]
        for x in queries:
            led[x["url"]].append(x["query"])
        out.append({"id": hashlib.blake2b((site + head).encode("utf-8")).hexdigest()[:10], "head": head,
                    "queries": queries, "impr": impr, "clicks": sum(agg[q]["clicks"] for q in qset), "core": core,
                    "tok": {q: sorted(tok[q]) for q in qset}, "pages": pages, "lead": lead,
                    "lead_title": titles.get(lead) or "", "lead_pos": round(page_pos[lead], 1),
                    "lead_share": round(share[lead] / impr, 3) if impr else 0.0, "gain": round(gain, 1),
                    "engines": {s: by_src[s] for s in sorted(by_src) if by_src[s]}, "led": dict(led)})
    out.sort(key=lambda c: (-c["impr"], c["id"]))
    return out


def compact(c):
    """One topic as published in the opportunities part, kept small (40 topics of plantastichaven: about 45 KB): pages
    with at least 5% of the topic (the leading page always), without their titles (lead_title names the leading one);
    a search's page only when it is not the leading page; the 6 biggest searches."""
    pages = [{k: p[k] for k in ("url", "impr", "share", "pos", "n_queries", "clicks")}
             for p in c["pages"] if p["url"] == c["lead"] or p["share"] >= TOPIC_PAGE_SHARE][:PAGES_SHOWN]
    return {"id": c["id"], "head": c["head"], "impr": c["impr"], "clicks": c["clicks"], "n_queries": len(c["queries"]),
            "n_pages": len(c["pages"]), "core": c["core"], "lead": c["lead"], "lead_title": c["lead_title"],
            "lead_pos": c["lead_pos"], "gain": c["gain"], "pages": pages,
            "queries": [{k: v for k, v in x.items() if k != "url" or v != c["lead"]} for x in c["queries"][:TOPIC_QUERIES_SHOWN]]}


# ---------------------------------------------------------------- the three kinds

def split_topic(c, kinds):
    """Two or more of the site's articles share the topic and none reaches the top 3 (kinds: {url: urls.kind})."""
    pages = [p for p in c["pages"] if p["share"] >= SPLIT_SHARE and p["n_queries"] >= SPLIT_MIN_QUERIES
             and p["pos"] <= SPLIT_MAX_POS and not _home(p["url"]) and kinds.get(p["url"]) != "taxonomy"]
    if len(pages) < 2 or min(p["pos"] for p in pages) <= SPLIT_TOP:
        return None
    named = ", ".join(f"{p['share']:.0%} at about position {p['pos']:.0f}" for p in pages)
    advice = (f"{len(pages)} of your pages share the topic “{c['head']}” ({c['impr']:,} impressions in about 4 weeks, "
              f"{len(c['queries'])} searches): {named}. Engines often rotate between near-equal pages instead of ranking "
              "one well. Pick one main page for the topic (the one with the most clicks, then the best position); make "
              "the other clearly about something else, or merge it into the main page after checking both engines. A "
              "merge or redirect goes through the prune approvals; nothing is changed automatically.")
    urls = {p["url"] for p in pages}
    return {"kind": "split_topic", "topic": c["id"], "head": c["head"], "impr": c["impr"], "gain": None,
            "engines": c["engines"], "pages": pages[:PAGES_SHOWN],
            "led": {u: qs[:QUERIES_SHOWN] for u, qs in c["led"].items() if u in urls}, "advice": advice}


def fan_out(c, name, text, heads):
    """Words of the topic's searches that the leading page never says (missing) or says only in the body, under no
    heading (unheaded); and question searches about them. text: the page's words, or None when its text is not stored
    (then only the title and main heading are compared). heads: the words of its h2-h4 headings."""
    if c["lead_share"] < FAN_LEAD_SHARE:
        return None
    qimpr, qn = Counter(), Counter()
    by_q = {x["query"]: x for x in c["queries"]}
    for q, ws in c["tok"].items():
        for w in ws:
            qimpr[w] += by_q[q]["impr"]
            qn[w] += 1
    near = defaultdict(set)                     # the words each word is typed with ("open" for "claw")
    for q, ws in c["tok"].items():
        full = set(words(q))
        for w in ws:
            near[w] |= full
    core = set(c["core"])
    floor = max(FAN_FLOOR, FAN_FLOOR_SHARE * c["impr"])
    mods = sorted((w for w in qimpr if w not in core and not said(w, name, near[w]) and qn[w] >= FAN_MIN_QUERIES
                   and qimpr[w] >= floor), key=lambda w: (-qimpr[w], w))
    seen = (heads or set()) | name

    def entry(w):
        ex = next(x for x in c["queries"] if w in c["tok"][x["query"]])       # queries are biggest first
        return {"word": _surface(ex["query"], w), "example_query": ex["query"], "impr": qimpr[w]}
    if text is None:
        missing, unheaded = [entry(w) for w in mods], []
    else:
        missing = [entry(w) for w in mods if not said(w, text, near[w])]
        unheaded = [entry(w) for w in mods if said(w, text, near[w]) and not said(w, seen, near[w])]
    vocab = {w for w in qn if qn[w] >= FAN_MIN_QUERIES}
    questions = [{"query": x["query"], "impr": x["impr"], "pos": x["pos"]} for x in c["queries"]
                 if x["query"].split()[0].lower() in QWORDS and x["impr"] >= QUESTION_MIN_IMPR
                 and any(w in vocab and w not in core and not said(w, seen, near[w]) for w in c["tok"][x["query"]])]
    # Without the page's text its headings are unknown too: questions alone are no finding there.
    if not (missing or unheaded or (questions and text is not None)):
        return None
    missing, unheaded, questions = missing[:SHOWN], unheaded[:SHOWN], questions[:SHOWN]
    say = lambda xs: ", ".join(f"“{x['word']}”" for x in xs)       # noqa: E731
    parts = [f"Searches on “{c['head']}” ({c['impr']:,} impressions in about 4 weeks, {len(c['queries'])} searches) mostly "
             f"show this page, at about position {c['lead_pos']:.0f}."]
    if text is None:
        if missing:
            parts.append(f"They keep using {say(missing)}, which its title and main heading never say. Its text was not "
                         "read (only WordPress sites have their text stored here), so check whether the page answers that; "
                         "if it does, say so in a heading, and if not, add a short section.")
    else:
        if missing:
            parts.append(f"They keep using {say(missing)}, which the page never says: if the page should answer that, add "
                         "a short section with its own heading.")
        if unheaded:
            parts.append(f"The page says {say(unheaded)} in its text but under no heading: give each its own heading so "
                         "searchers and engines see it.")
    if questions:
        parts.append(("Questions searchers ask that no heading answers: " if text is not None else
                      "Questions searchers ask that the title and main heading do not answer: ")
                     + "; ".join(f"“{x['query']}”" for x in questions[:3]) + ".")
    return {"kind": "fan_out", "url": c["lead"], "title": c["lead_title"], "topic": c["id"], "head": c["head"],
            "impr": c["impr"], "pos": c["lead_pos"], "gain": None, "missing": missing, "unheaded": unheaded,
            "questions": questions, "text_read": text is not None, "advice": " ".join(parts)}


def topic_gap(c, names, heading_words):
    """A topic with demand whose best page sits beyond position 10 and no page is named for it. names: {url: words of
    its title, main heading and address} of the site's live pages; heading_words: {url: [(heading, words)]}."""
    if c["impr"] < GAP_MIN_IMPR or c["lead_pos"] <= GAP_MIN_POS:
        return None
    core = c["core"]
    if any(covers(core, nm) for nm in names.values()):
        return None
    share = {p["url"]: p["impr"] for p in c["pages"]}
    section = None
    for u in sorted(heading_words, key=lambda u: (-share.get(u, 0), u)):
        if u not in names:
            continue
        for heading, hw in heading_words[u]:
            if covers(core, hw | names[u]):
                section = {"url": u, "heading": heading}
                break
        if section:
            break
    where = f"your best page for it ({urlsplit(c['lead']).path or '/'}) sits at about position {c['lead_pos']:.0f}"
    if section:
        advice = (f"Searchers look for “{c['head']}” ({c['impr']:,} impressions in about 4 weeks, {len(c['queries'])} "
                  f"searches) and {where}. No page is about it by name, but one section is: “{section['heading']}” on "
                  f"{urlsplit(section['url']).path or '/'}. Strengthen that section and link to it with the topic's own "
                  f"wording. {GAP_LINE}")
    else:
        advice = (f"Searchers look for “{c['head']}” ({c['impr']:,} impressions in about 4 weeks, {len(c['queries'])} "
                  f"searches) and {where}. No page or heading of yours is about it by name (a page using other words "
                  f"for it is possible). Decide between a section on the closest page and a new page. {GAP_LINE}")
    return {"kind": "topic_gap", "topic": c["id"], "head": c["head"], "impr": c["impr"], "pos": c["lead_pos"],
            "state": "section_only" if section else "no_page", "engines": c["engines"],
            "closest": {"url": c["lead"], "title": c["lead_title"], "pos": c["lead_pos"]}, "section": section,
            "queries": [{k: x[k] for k in ("query", "impr", "clicks", "pos")} for x in c["queries"][:QUERIES_SHOWN]],
            "gain": None, "advice": advice}


# ---------------------------------------------------------------- one site

class _Lazy(Mapping):
    """A read-only {key: make(key)} over the given keys, in their order, each value made on first use and then kept.
    analyze() uses these in place of full dicts (topic_gap reads them as dicts): the same values, order and short-cuts,
    but a page's or heading's words are only worked out when a topic needs them (most never are)."""

    def __init__(self, keys, make):
        self._keys, self._make, self._made = dict.fromkeys(keys), make, {}

    def __getitem__(self, key):
        if key not in self._made:
            if key not in self._keys:
                raise KeyError(key)
            self._made[key] = self._make(key)
        return self._made[key]

    def __contains__(self, key):
        return key in self._keys

    def __iter__(self):
        return iter(self._keys)

    def __len__(self):
        return len(self._keys)


def analyze(db, site, buckets, curves, brand, live=None):
    """{clusters (every topic, in memory), items (split_topic, fan_out, topic_gap; gain None), totals}. live: the rows
    opportunities.analyze already read (read here when not given)."""
    if live is None:
        rows = db.execute("""SELECT q.src, q.url, q.query, q.clicks, q.impr, q.pos, a.title, a.description, a.h1
                             FROM page_queries q LEFT JOIN audits a ON a.url=q.url
                             WHERE q.site=? AND q.pos IS NOT NULL""", (site,)).fetchall()
        live = [r for r in rows if r["url"] in buckets and buckets[r["url"]][0] not in BLOCKERS
                and "IGNORED" not in buckets[r["url"]][1]]
    pages, kinds = {}, {}
    for r in db.execute("SELECT u.url, u.kind, a.title, a.h1 FROM urls u LEFT JOIN audits a ON a.url=u.url WHERE u.site=?",
                        (site,)):
        kinds[r["url"]] = r["kind"]
        b = buckets.get(r["url"])
        if b is not None and b[0] not in BLOCKERS and "IGNORED" not in b[1]:
            pages[r["url"]] = (r["title"], r["h1"])
    for r in live:                                       # a page shown in search but not in urls (rare): its row's name
        pages.setdefault(r["url"], (r["title"], r["h1"]))
    titles = {u: (t or "").strip() for u, (t, _h) in pages.items()}
    found = clusters(live, brand, site=site, curves=curves, titles=titles)
    # Words are worked out once per page, heading and lead text in this call, and only when a topic asks for them.
    names = _Lazy(pages, lambda u: _page_name(u, *pages[u]))
    text_read = db.execute("SELECT 1 FROM link_corpus WHERE site=? LIMIT 1", (site,)).fetchone() is not None
    heads = {}
    if text_read and found:
        heads = {u: scan.get("heads") or [] for u, scan in
                 memo.per_post(db, site, "post_scan", recovery.POST_SCAN_VERSION, recovery.post_scan).items()}
    head_words = {}                                      # heading text -> its words (headings repeat across posts)

    def heading(h):
        if h not in head_words:
            head_words[h] = name_words(h)
        return head_words[h]
    heading_words = _Lazy([u for u, hs in heads.items() if hs], lambda u: [(h, heading(h)) for h in heads[u]])
    texts = {}

    def lead_text(url):                                  # several topics can share a leading page
        if url not in texts:
            row = db.execute("SELECT raw FROM link_corpus WHERE url=?", (url,)).fetchone()
            raw = memo._text(row["raw"]) if row and row["raw"] is not None else None
            texts[url] = None if raw is None else name_words(html.unescape(_TAG.sub(" ", _DROP.sub(" ", raw))))
        return texts[url]
    splits, fans, gaps = [], [], []
    for c in found:
        x = split_topic(c, kinds)
        if x:
            splits.append(x)
        if c["lead_share"] >= FAN_LEAD_SHARE:
            text = lead_text(c["lead"]) if text_read else None
            hw = set().union(*(heading(h) for h in heads.get(c["lead"], []))) if heads.get(c["lead"]) else set()
            x = fan_out(c, names.get(c["lead"]) or _page_name(c["lead"], c["lead_title"], None), text, hw)
            if x:
                fans.append(x)
        if c["impr"] >= GAP_MIN_IMPR and c["lead_pos"] > GAP_MIN_POS:
            x = topic_gap(c, names, heading_words)
            if x:
                gaps.append(x)
    order = lambda x: (-x["impr"], x["topic"])          # noqa: E731
    splits, fans, gaps = sorted(splits, key=order), sorted(fans, key=order), sorted(gaps, key=order)
    totals = {"topics": len(found), "topics_impr": sum(c["impr"] for c in found), "split_topic": min(len(splits), CAP_SPLIT),
              "fan_out": min(len(fans), CAP_FAN), "topic_gap": min(len(gaps), CAP_GAP), "text_read": text_read}
    ends = {r[0]: r[1] for r in db.execute("SELECT src, MAX(win_end) FROM page_queries WHERE site=? AND win_end IS NOT NULL "
                                           "GROUP BY src", (site,))}
    if ends:
        totals["window_end"] = ends
    return {"clusters": found, "items": splits[:CAP_SPLIT] + fans[:CAP_FAN] + gaps[:CAP_GAP], "totals": totals}


# ---------------------------------------------------------------- decisions for the owner

SOURCE = {"google": "gsc_search", "bing": "bing"}


def _evidence(x, ends):
    out = []
    for src, impr in sorted((x.get("engines") or {}).items(), key=lambda kv: (-kv[1], kv[0])):
        if src in SOURCE:
            out.append({"label": f"Searches on this topic, {ENGINE.get(src, src)}", "value": f"{impr:,} impressions in about 4 weeks",
                        "source": SOURCE[src], "at": ends.get(src), "href": None})
    return out


def decisions(site, opp_result):
    """What the owner may decide on the topics (engine/actioncards.py contract): a page split (tier 2) and a topic
    without its own page (tier 3). Advice only (execution manual); impact in impressions, clicks are not estimated."""
    opp_result = opp_result or {}
    ends = (opp_result.get("totals") or {}).get("window_end") or {}
    src_main = lambda x: max((x.get("engines") or {"google": 0}).items(), key=lambda kv: (kv[1], kv[0]))[0]   # noqa: E731
    out = []
    for x in opp_result.get("items") or []:
        kind = x.get("kind")
        if kind not in ("split_topic", "topic_gap"):
            continue
        evidence = _evidence(x, ends)
        if not evidence:
            continue
        head = x["head"] if len(x["head"]) <= 70 else x["head"][:69] + "…"
        impact = {"value": x["impr"], "unit": "impressions_28d", "confidence": "low",
                  "basis": "impressions on the topic in about 4 weeks; clicks not estimated"}
        main = src_main(x)
        if kind == "split_topic":
            pages = x.get("pages") or []
            for p in pages[:8 - len(evidence)]:
                evidence.append({"label": f"{p['share']:.0%} of the topic, position {p['pos']:.0f}",
                                 "value": (urlsplit(p["url"]).path or "/")[:120], "source": SOURCE.get(main, "gsc_search"),
                                 "at": ends.get(main), "href": p["url"]})
            out.append({"id": f"keywords:{site}:split:{x['topic']}", "producer": "keywords", "kind": "keyword", "tier": 2,
                        "site": site, "url": pages[0]["url"] if pages else None,
                        "title": f"{len(pages)} of your pages compete for “{head}”",
                        "why": (f"They share {x['impr']:,} impressions in about 4 weeks and none ranks in the top 3. Pick one "
                                "main page for the topic; make the other clearly about something else, or merge after "
                                "checking both engines (a merge goes through the prune approvals)."),
                        "evidence": evidence, "impact": impact, "risk": "medium", "reversible": False,
                        "execution": "manual", "href": f"#/growth?site={site}&kind=split_topic"})
        else:
            closest = x.get("closest") or {}
            section = x.get("section")
            if section:
                evidence.append({"label": "Covered by one section only", "value": section["heading"][:120],
                                 "source": "audit", "at": None, "href": section["url"]})
                why = (f"Searchers look for it at real volume and your best page sits at about position {x['pos']:.0f}. "
                       "Only one section covers it: strengthen that section and link to it with the topic's wording. " + GAP_LINE)
            else:
                why = (f"Searchers look for it at real volume and your best page sits at about position {x['pos']:.0f}; no "
                       "page or heading of yours is about it by name. Decide between a section on the closest page and a "
                       "new page. " + GAP_LINE)
            if closest.get("url"):
                evidence.append({"label": f"Closest page, position {closest.get('pos', 0):.0f}",
                                 "value": (urlsplit(closest["url"]).path or "/")[:120], "source": SOURCE.get(main, "gsc_search"),
                                 "at": ends.get(main), "href": closest["url"]})
            out.append({"id": f"keywords:{site}:gap:{x['topic']}", "producer": "keywords", "kind": "keyword", "tier": 3,
                        "site": site, "url": section["url"] if section else None,
                        "title": f"Topic without its own page: “{head}”", "why": why[:400], "evidence": evidence[:8],
                        "impact": impact, "risk": "low", "reversible": True, "execution": "manual",
                        "href": f"#/growth?site={site}&kind=topic_gap"})
    return out
