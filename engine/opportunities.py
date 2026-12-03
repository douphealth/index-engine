# -*- coding: utf-8 -*-
"""Search opportunities: where a page already shows for a search and a specific, checkable change is most likely to pay.

Five kinds, all from the engines' own query data (engine/queries.py), never from guesses:
  close_to_top  the page ranks around 4-15 for a search with real impressions. The estimated gain is what the site's own
                click-through at position 3 would bring, minus what the page already gets.
  low_ctr       the page already ranks in the top ~5 but is clicked far less than the site's usual click-through at that
                position, and the shortfall is too large to be chance (binomial test). The search snippet (title, meta
                description) is the usual cause. One search rarely has the data for that test, so a page's searches at
                position 10 or better are also judged together (page_ctr, scope 'page'), and an engine whose searches
                on the site brought under 20 clicks is reported as not enough data to judge (totals ctr_insufficient).
  split         two or more of the site's own pages share one search's impressions, none of them in the top 3. Engines
                rotating between near-equal pages is a common reason none ranks well.
  engine_gap    Bing shows the page in its top 8 for a search, while Google has not indexed the page, or has it indexed
                and reports it far lower or not at all for that search. One engine already ranks the page, so the page
                can rank: this is evidence, where the other kinds are estimates. No click estimate is given, because
                Google's demand for a search it does not show the page for is not in the data.
  long_tail     the page shows around positions 4-20 for several related searches, each too small to count alone
                (under MIN_IMPR impressions) but with real demand together. On 26 Nov 2026, 58% of all impressions in the
                portfolio (23,895 of 41,273) were in page/search pairs below that threshold, which the other kinds never
                look at. The searches are grouped by the topic words they share; the gain is the sum over the group.
Topics across a site's pages and engines (split_topic, fan_out, topic_gap) come from engine/keywords.py and carry no
click estimate.
Click-through by position is learned per site and engine from its own data, shrunk toward the portfolio's (so a site with
little data borrows strength), and forced to never rise as the position gets worse. Estimates are per 4 weeks.
"""
import math
import re
from collections import Counter, defaultdict
from urllib.parse import urlsplit

from . import config, queries, store
from .triage import BLOCKERS, tokens
from .util import log

MAX_POS = 20
PRIOR_IMPR = 300            # how many impressions' worth of portfolio data a site's own curve starts from
MIN_IMPR = 30               # impressions in 4 weeks before a page/search pair is considered at all
MIN_IMPR_CTR = 80           # ... before a low click-through is judged
MIN_GAIN = 1.0              # estimated clicks per 4 weeks worth listing
CTR_SHORTFALL = 0.5         # low_ctr: clicked at less than half the usual rate for its position
P_CHANCE = 0.02             # ... and less than a 2% chance of doing that by luck
CTR_PAGE_MAX_POS = 10       # page-level low_ctr: the page's searches at position 10 or better, together ...
CTR_PAGE_MIN_EXPECTED = 3   # ... expected to bring at least this many clicks (fewer: no test has the power to judge)
CTR_MIN_SITE_CLICKS = 20    # an engine's searches on a site with fewer clicks than this cannot show a click-through problem
SPLIT_SHARE = 0.25          # split: every page counted holds at least a quarter of the search's impressions
SPLIT_MIN_IMPR = 50
TOP_ITEMS = 60
GAP_MAX_WORDS = 6           # close_to_top: the "title never says ..." note is for searches of at most this many words
GAP_MAX_MISSING = 3         # ... that the title misses at most this many topic words of (more: the page is about something else)
GAP_BING_POS = 8            # engine_gap: Bing shows the page at this position or better ...
GAP_MIN_IMPR = 20           # ... at least this often in 4 weeks ...
GAP_GOOGLE_POS = 12         # ... while Google reports it below this position for the same search, or not at all
GAP_ITEMS = 30
TAIL_MAX_POS = 20           # long_tail: searches shown at about positions 4 to this
TAIL_MIN_QUERIES = 3        # ... at least this many related searches for one page
TAIL_ALIKE = 0.5            # ... two searches are related when they share at least half of their topic words (Jaccard)
TAIL_MAX_WORDS = 8          # ... Bing also reports whole sentences as "searches": those are not topics
TAIL_SHOWN = 8              # searches listed per item
NOT_INDEXED = {"UNKNOWN_TO_GOOGLE": "does not know the page", "DISCOVERED_NOT_INDEXED": "knows the page but has not crawled it",
               "CRAWLED_NOT_INDEXED": "crawled the page and did not index it"}
ENGINE = {"bing": "Bing", "google": "Google"}


# ---------------------------------------------------------------- click-through by position

def _bucket(pos):
    return min(MAX_POS, max(1, int(round(pos or MAX_POS))))


def _pava_decreasing(values, weights):
    """Weighted least-squares fit that never increases (pool adjacent violators)."""
    blocks = [[v, w, 1] for v, w in zip(values, weights)]
    i = 0
    while i < len(blocks) - 1:
        if blocks[i][0] < blocks[i + 1][0]:
            v1, w1, n1 = blocks[i]
            v2, w2, n2 = blocks[i + 1]
            w = w1 + w2
            blocks[i] = [(v1 * w1 + v2 * w2) / w if w else (v1 + v2) / 2, w, n1 + n2]
            del blocks[i + 1]
            i = max(0, i - 1)
        else:
            i += 1
    out = []
    for v, _, n in blocks:
        out.extend([v] * n)
    return out


def ctr_curve(rows, prior=None, k=PRIOR_IMPR):
    """Click-through rate for positions 1..20 from (clicks, impressions, position) rows; index 0 is position 1."""
    clicks, impr = [0] * MAX_POS, [0] * MAX_POS
    for c, i, p in rows:
        b = _bucket(p) - 1
        clicks[b] += c or 0
        impr[b] += i or 0
    if prior:
        rate = [(clicks[b] + k * prior[b]) / (impr[b] + k) for b in range(MAX_POS)]
        weight = [impr[b] + k for b in range(MAX_POS)]
    else:
        known = [b for b in range(MAX_POS) if impr[b]]
        if not known:
            return [0.0] * MAX_POS
        rate = []
        for b in range(MAX_POS):
            if impr[b]:
                rate.append(clicks[b] / impr[b])
            else:                                            # no data at this position: borrow the nearest that has some
                rate.append(clicks[min(known, key=lambda x: abs(x - b))] / impr[min(known, key=lambda x: abs(x - b))])
        weight = [max(1, impr[b]) for b in range(MAX_POS)]
    return [round(max(0.0, v), 5) for v in _pava_decreasing(rate, weight)]


def at(curve, pos):
    return curve[_bucket(pos) - 1]


def p_pois_at_most(k, lam):
    """P(X <= k) for X ~ Poisson(lam), exact, summed in log space. For clicks that are a sum of independent searches,
    each with its own click-through, the count is Poisson-binomial; its lower tail is never above the Poisson one with
    the same mean (Hoeffding 1956), so a page this test flags would be flagged by the exact test too."""
    if k < 0:
        return 0.0
    if lam <= 0:
        return 1.0
    log_lam = math.log(lam)
    return min(1.0, math.fsum(math.exp(j * log_lam - lam - math.lgamma(j + 1)) for j in range(int(k) + 1)))


def p_at_most(k, n, p):
    """P(X <= k) for X ~ Binomial(n, p), computed in log space (exact; n is a few thousand at most here)."""
    if p <= 0:
        return 1.0
    if p >= 1:
        return 0.0 if k < n else 1.0
    lp, lq = math.log(p), math.log1p(-p)
    total = 0.0
    for j in range(0, min(k, n) + 1):
        total += math.exp(math.lgamma(n + 1) - math.lgamma(j + 1) - math.lgamma(n - j + 1) + j * lp + (n - j) * lq)
    return min(1.0, total)


# ---------------------------------------------------------------- analysis

def _squash(text):
    return "".join(ch for ch in (text or "").lower() if ch.isalnum())


def brands(db, site):
    """What people type when they search for the site itself: the domain's name and the name the site's titles end with
    ("... | GearUpToFit"), when most titles share one. Searches for a site by name are not ranking opportunities."""
    host = urlsplit(config.site_base(site)).hostname or ""
    out = {_squash(host.split(".")[0])} if not host.replace(".", "").isdigit() else set()
    titles = [r[0] for r in db.execute("SELECT a.title FROM audits a JOIN urls u ON u.url=a.url WHERE u.site=? AND a.title != ''",
                                       (site,))]
    tails = Counter(_squash(re.split(r"\s[|–—-]\s", t)[-1]) for t in titles if re.search(r"\s[|–—-]\s", t))
    if tails:
        tail, n = tails.most_common(1)[0]
        if n >= 0.3 * len(titles):
            out.add(tail)
    return {b for b in out if len(b) >= 5}


def _branded(query, brand_set):
    q = _squash(query)
    return any(b in q for b in brand_set)


def _skip(query, brand_set):
    """Searches that are not content opportunities: the site's own name, and searches with no letters at all
    ("17-8", "2+2"), which are almost always arithmetic or codes rather than a topic the page can answer better."""
    return _branded(query, brand_set) or not any(ch.isalpha() for ch in query)


def portfolio_curves(db):
    out = {}
    for src in ENGINE:
        rows = db.execute("SELECT clicks, impr, pos FROM page_queries WHERE src=? AND pos IS NOT NULL", (src,)).fetchall()
        out[src] = ctr_curve([(r[0], r[1], r[2]) for r in rows]) if rows else None
    return out


def missing_words(query, title, h1):
    """The topic words of a search that neither the page's title nor its main heading contains, as the searcher typed
    them (plural and singular count as the same word). The title is the strongest on-page signal for what a page is
    about, and the first thing a searcher reads, so a page shown for a search its title never mentions has a specific,
    checkable gap."""
    have = tokens(f"{title or ''} {h1 or ''}")
    out = []
    for w in re.findall(r"[a-z0-9]+", (query or "").lower()):
        t = tokens(w)
        if t and not t <= have and w not in out:
            out.append(w)
    return out


def _desc_state(desc):
    if desc is None or not desc.strip():
        return "missing"
    return f"{len(desc)} characters"


def engine_gaps(live, buckets, brand):
    """Pages Bing ranks near the top for a search that Google does not: one item per page, most Bing impressions first.
    A page counts only when Google's verdict on it is known (indexed, or one of the three not-indexed states), when the
    search is short enough to be a topic, and when the page's own title, heading or address says at least one of the
    search's topic words (Bing also shows pages for searches they are not about)."""
    google = {(r["url"], r["query"]): r for r in live if r["src"] == "google"}
    by_url = defaultdict(list)
    for r in live:
        q, url = r["query"], r["url"]
        if r["src"] != "bing" or r["pos"] > GAP_BING_POS or r["impr"] < GAP_MIN_IMPR or _skip(q, brand):
            continue
        bucket = buckets[url][0]
        if bucket != "INDEXED" and bucket not in NOT_INDEXED:
            continue
        topic = tokens(q)
        if len(q.split()) > GAP_MAX_WORDS or not topic & tokens(f"{r['title'] or ''} {r['h1'] or ''} {urlsplit(url).path}"):
            continue
        g = google.get((url, q))
        if g and g["pos"] <= GAP_GOOGLE_POS:
            continue
        by_url[url].append({"query": q, "pos": round(r["pos"], 1), "impr": r["impr"], "clicks": r["clicks"],
                            "ctr": round(r["clicks"] / r["impr"], 4), "gain": None,
                            "google_pos": round(g["pos"], 1) if g else None, "title": r["title"], "h1": r["h1"]})
    out = []
    for url, xs in by_url.items():
        xs.sort(key=lambda x: -x["impr"])
        lead, bucket = xs[0], buckets[url][0]
        shown = (f"Bing shows this page at about position {lead['pos']:.0f} for “{lead['query']}” ({lead['impr']:,} times in 4 weeks, "
                 f"{lead['clicks']} clicks)")
        more = f" The same holds for {len(xs) - 1} more search{'es' if len(xs) > 2 else ''} listed here." if len(xs) > 1 else ""
        if bucket in NOT_INDEXED:
            # Google looked at a crawled page and declined it: a request alone rarely changes that verdict.
            todo = ("A request alone rarely changes that verdict: strengthen the page first (the subject is right, Bing "
                    "ranks it), link to it from indexed pages on the same subject, then request indexing in Search Console."
                    if bucket == "CRAWLED_NOT_INDEXED" else
                    "A page another engine already ranks is the strongest candidate to get indexed: request indexing in "
                    "Search Console, and link to it from indexed pages on the same subject.")
            advice = f"{shown}, so the page can rank for it. Google {NOT_INDEXED[bucket]}, so it cannot show it at all. {todo}{more}"
        else:
            where = (f"reports it at about position {lead['google_pos']:.0f}" if lead["google_pos"] is not None
                     else "reports no impressions for it")
            missing = missing_words(lead["query"], lead["title"], lead["h1"])
            gap = (f" Its title and main heading never say {', '.join('“' + w + '”' for w in missing[:4])}."
                   if missing and len(missing) <= GAP_MAX_MISSING else "")
            advice = (f"{shown}. Google has the page indexed but {where} on that search. One engine already ranks it, so the "
                      "page is relevant; on Google the usual differences are the links pointing to the page and how plainly "
                      "its title and opening answer the search. Link to it from related indexed pages with this wording, and "
                      "check the title says it." + gap + more)
        out.append({"kind": "engine_gap", "src": "bing", "url": url, "title": lead["title"], "query": lead["query"],
                    "pos": lead["pos"], "impr": lead["impr"], "clicks": lead["clicks"], "ctr": lead["ctr"], "gain": None,
                    "google": "not_indexed" if bucket in NOT_INDEXED else "indexed", "google_pos": lead["google_pos"],
                    "impr_total": sum(x["impr"] for x in xs), "advice": advice,
                    "queries": [{k: x[k] for k in ("query", "pos", "impr", "clicks", "ctr", "gain", "google_pos")} for x in xs[:8]]})
    return sorted(out, key=lambda x: (-x["impr_total"], x["url"]))


def long_tail(live, curves, brand):
    """Pages shown for a group of related small searches. One item per page, engine and topic.

    A search counts when the pair has fewer than MIN_IMPR impressions (the larger ones are close_to_top's) and sits at
    about positions 4 to TAIL_MAX_POS. A page's searches are grouped when they share at least half of their topic words,
    transitively, so "can mice climb", "can a mouse climb a wall" and "can mice climb walls vertically" are one topic and
    "do mice eat peanuts" on the same page is another. A group is listed with at least TAIL_MIN_QUERIES searches, MIN_IMPR
    impressions together and MIN_GAIN estimated clicks; the estimate is close_to_top's, summed over the group."""
    per_page = defaultdict(list)
    for r in live:
        q = r["query"]
        if (r["src"] in curves and 0 < r["impr"] < MIN_IMPR and 3.5 < r["pos"] <= TAIL_MAX_POS and not _skip(q, brand)
                and len(q.split()) <= TAIL_MAX_WORDS and tokens(q)):
            per_page[(r["src"], r["url"])].append(r)
    out = []
    for (src, url), rs in per_page.items():
        if len(rs) < TAIL_MIN_QUERIES:
            continue
        rs.sort(key=lambda r: (-r["impr"], r["query"]))            # a stable order: the same data gives the same groups
        topic = [tokens(r["query"]) for r in rs]
        parent = list(range(len(rs)))

        def root(i):
            while parent[i] != i:
                parent[i] = parent[parent[i]]
                i = parent[i]
            return i
        for i in range(len(rs)):
            for j in range(i):
                if len(topic[i] & topic[j]) >= TAIL_ALIKE * len(topic[i] | topic[j]):
                    parent[root(i)] = root(j)
        groups = defaultdict(list)
        for i, r in enumerate(rs):
            groups[root(i)].append(r)
        curve = curves[src]
        for xs in groups.values():
            impr = sum(x["impr"] for x in xs)
            if len(xs) < TAIL_MIN_QUERIES or impr < MIN_IMPR:
                continue
            gains = [x["impr"] * max(0.0, curve[2] - max(x["clicks"] / x["impr"], at(curve, x["pos"]))) for x in xs]
            gain = sum(gains)
            if gain < MIN_GAIN:
                continue
            lead, clicks = xs[0], sum(x["clicks"] for x in xs)
            pos = sum(x["pos"] * x["impr"] for x in xs) / impr
            # Words the searchers keep using that the title and main heading never say.
            lacking = Counter()
            if lead["title"] or lead["h1"]:
                for x in xs:
                    lacking.update(missing_words(x["query"], lead["title"], lead["h1"]))
            missing = [w for w, n in lacking.most_common() if n >= max(2, len(xs) / 3)][:3]
            gap = (f" The searches keep saying {', '.join('“' + w + '”' for w in missing)}, which the title and main heading "
                   "never do: if the page covers that, say so in a heading.") if missing else ""
            out.append({"kind": "long_tail", "src": src, "url": url, "title": lead["title"], "query": lead["query"],
                        "pos": round(pos, 1), "impr": lead["impr"], "clicks": clicks, "ctr": round(clicks / impr, 4),
                        "gain": round(gain, 1), "impr_total": impr, "searches": len(xs), "missing": missing,
                        "advice": (f"Shown on {ENGINE[src]} for {len(xs)} related searches at about position {pos:.0f} "
                                   f"({impr:,} times in 4 weeks together, {clicks} click{'' if clicks == 1 else 's'}). Each is too small to notice alone; "
                                   f"in the top 3 they would bring an estimated +{gain:.0f} clicks per 4 weeks, judging by your "
                                   "own site's click-through by position. The list is in the searchers' own words: answer the "
                                   "most common ones plainly, each under its own heading, and link to the page from related "
                                   "pages that already rank." + gap),
                        "queries": [{"query": x["query"], "pos": round(x["pos"], 1), "impr": x["impr"], "clicks": x["clicks"],
                                     "ctr": round(x["clicks"] / x["impr"], 4), "gain": round(g, 1)}
                                    for x, g in list(zip(xs, gains))[:TAIL_SHOWN]]})
    return sorted(out, key=lambda x: (-x["gain"], x["url"], x["query"]))


def page_ctr(live, curves, brand):
    """Page-level click-through: (low_ctr items with scope 'page', {src: pages testable}).

    One search rarely has the impressions to judge its click-through (13 pairs portfolio-wide qualified for the pair
    rule on 3 Dec 2026). A page's searches at position 10 or better together often do: the clicks expected from the
    site's own click-through at each search's position (lam) against the clicks it got. A page is testable when lam >= 3,
    and flagged when it got under half of that and the shortfall has less than a 2% chance (Poisson lower tail)."""
    per = defaultdict(list)
    for r in live:
        if r["src"] in curves and r["impr"] and r["pos"] <= CTR_PAGE_MAX_POS and not _skip(r["query"], brand):
            per[(r["src"], r["url"])].append(r)
    items, testable = [], Counter()
    for (src, url), rs in per.items():
        curve = curves[src]
        lam = sum(r["impr"] * at(curve, r["pos"]) for r in rs)
        if lam < CTR_PAGE_MIN_EXPECTED:
            continue
        testable[src] += 1
        obs = sum(r["clicks"] or 0 for r in rs)
        if obs >= CTR_SHORTFALL * lam:
            continue
        chance = p_pois_at_most(obs, lam)
        if chance >= P_CHANCE:
            continue
        rs.sort(key=lambda r: (-r["impr"], r["query"]))
        lead, impr = rs[0], sum(r["impr"] for r in rs)
        pos = sum(r["pos"] * r["impr"] for r in rs) / impr
        gain = lam - obs
        title = (lead["title"] or "").strip()
        items.append({"kind": "low_ctr", "scope": "page", "src": src, "url": url, "title": lead["title"], "query": lead["query"],
                      "pos": round(pos, 1), "impr": lead["impr"], "clicks": lead["clicks"], "ctr": round(lead["clicks"] / lead["impr"], 4),
                      "expected_ctr": round(lam / impr, 4), "expected_clicks": round(lam, 1), "clicks_total": obs,
                      "chance": round(chance, 5), "title_len": len(title), "description": _desc_state(lead["description"]),
                      "gain": round(gain, 1), "impr_total": impr,
                      "advice": (f"On {ENGINE[src]} this page shows at about position {pos:.0f} for {len(rs)} search"
                                 f"{'' if len(rs) == 1 else 'es'} ({impr:,} times in 4 weeks) and was clicked {obs} time"
                                 f"{'' if obs == 1 else 's'}, where your site's usual click-through at those positions would "
                                 f"give about {lam:.0f}. A shortfall this large has less than a 2% chance of being luck. The "
                                 f"search snippet is the likely problem: rewrite the title (now “{title[:90]}”, {len(title)} "
                                 f"characters) and the meta description ({_desc_state(lead['description'])}) so they say plainly "
                                 f"what the page gives these searchers. Estimated +{gain:.0f} clicks per 4 weeks."),
                      "queries": [{"query": r["query"], "pos": round(r["pos"], 1), "impr": r["impr"], "clicks": r["clicks"],
                                   "ctr": round(r["clicks"] / r["impr"], 4),
                                   "gain": round(max(0.0, r["impr"] * at(curve, r["pos"]) - r["clicks"]), 1)} for r in rs[:8]]})
    return items, testable


def analyze(db, site, buckets, prior=None):
    """Opportunities for one site. buckets: {url: (bucket, flags)} from triage, so blocked or ignored pages are skipped."""
    prior = prior if prior is not None else portfolio_curves(db)
    brand = brands(db, site)
    rows = db.execute("""SELECT q.src, q.url, q.query, q.clicks, q.impr, q.pos, a.title, a.description, a.h1
                         FROM page_queries q LEFT JOIN audits a ON a.url=q.url
                         WHERE q.site=? AND q.pos IS NOT NULL""", (site,)).fetchall()
    live = [r for r in rows if r["url"] in buckets and buckets[r["url"]][0] not in BLOCKERS
            and "IGNORED" not in buckets[r["url"]][1]]
    curves, curve_n = {}, {}
    for src in ENGINE:
        own = [(r["clicks"], r["impr"], r["pos"]) for r in live if r["src"] == src]
        if own:
            curves[src] = ctr_curve(own, prior=prior.get(src))
            # The impressions behind each position's click-through (the prior's weight included when there is one).
            n = [PRIOR_IMPR if prior.get(src) else 0] * MAX_POS
            for _c, i, p in own:
                n[_bucket(p) - 1] += i or 0
            curve_n[src] = n
    items = []
    for r in live:
        q, i, c, pos, src = r["query"], r["impr"], r["clicks"], r["pos"], r["src"]
        if i < MIN_IMPR or _skip(q, brand) or src not in curves:
            continue
        curve, ctr = curves[src], c / i
        here = at(curve, pos)
        base = {"src": src, "url": r["url"], "title": r["title"], "query": q, "pos": round(pos, 1), "impr": i, "clicks": c,
                "ctr": round(ctr, 4)}
        if 3.5 < pos <= 15:
            target = curve[2]
            gain = i * max(0.0, target - max(ctr, here))
            if gain >= MIN_GAIN:
                # Only for a search short enough to be a topic (Bing also reports whole sentences as "searches").
                missing = missing_words(q, r["title"], r["h1"]) if (r["title"] or r["h1"]) and len(q.split()) <= GAP_MAX_WORDS else []
                missing = missing if len(missing) <= GAP_MAX_MISSING else []
                gap = (f" Its title and main heading never say {', '.join('“' + w + '”' for w in missing[:4])}: if the page does "
                       "cover that, say so in the title or heading.") if missing else ""
                items.append({**base, "kind": "close_to_top", "expected_ctr": round(here, 4), "target_ctr": round(target, 4),
                              "gain": round(gain, 1), "missing": missing,
                              "advice": (f"Shown on {ENGINE[src]} for “{q}” at about position {pos:.0f} ({i:,} times in 4 weeks, "
                                         f"{c} clicks). In the top 3 it would get an estimated +{gain:.0f} clicks per 4 weeks, judging by "
                                         "your own site's click-through by position. Make the page answer this search plainly near the "
                                         "top, cover what the searcher needs that it lacks (with named, checkable sources), and link to "
                                         "it from related pages that already rank." + gap)})
        elif pos <= 5.5 and i >= MIN_IMPR_CTR and ctr < CTR_SHORTFALL * here:
            chance = p_at_most(c, i, here)
            if chance < P_CHANCE:
                gain = i * (here - ctr)
                if gain >= MIN_GAIN:
                    title = (r["title"] or "").strip()
                    items.append({**base, "kind": "low_ctr", "expected_ctr": round(here, 4), "gain": round(gain, 1),
                                  "chance": round(chance, 5), "title_len": len(title), "description": _desc_state(r["description"]),
                                  "advice": (f"Already near the top on {ENGINE[src]} for “{q}” (position {pos:.1f}) but clicked "
                                             f"{ctr:.1%} of the time, against {here:.1%} usual at that position on your site. The search "
                                             f"snippet is the likely problem: rewrite the title (now “{title[:90]}”, {len(title)} "
                                             f"characters) and the meta description ({_desc_state(r['description'])}) so they say plainly "
                                             f"what the page gives this searcher. Estimated +{gain:.0f} clicks per 4 weeks.")})
    by_query = defaultdict(list)
    for r in live:
        if r["impr"] >= 15 and not _skip(r["query"], brand):
            by_query[(r["src"], r["query"])].append(r)
    for (src, q), rs in by_query.items():
        total = sum(x["impr"] for x in rs)
        shared = [x for x in rs if x["impr"] >= SPLIT_SHARE * total]
        if len(shared) >= 2 and total >= SPLIT_MIN_IMPR and min(x["pos"] for x in shared) > 3:
            shared.sort(key=lambda x: -x["impr"])
            items.append({"kind": "split", "src": src, "query": q, "impr": total, "gain": None,
                          "pages": [{"url": x["url"], "title": x["title"], "impr": x["impr"], "pos": round(x["pos"], 1),
                                     "clicks": x["clicks"]} for x in shared],
                          "advice": (f"{len(shared)} of your pages share the {ENGINE[src]} impressions for “{q}” ({total:,} in 4 weeks) "
                                     "and none ranks in the top 3. Engines often rotate between near-equal pages instead of ranking one "
                                     "well. Pick one main page for this search; make the others clearly about something else, or merge "
                                     "them into it after checking clicks on both engines.")})
    tails = long_tail(live, curves, brand)
    page_low, testable = page_ctr(live, curves, brand)
    # One item per page for the searches the search-level rules already list: a page with a close_to_top or low_ctr item
    # on that engine keeps it (it names the search). long_tail items are made of searches under MIN_IMPR only, which
    # those rules never look at, so a page-level finding stands next to one.
    listed = {(x["src"], x["url"]) for x in items if x["gain"] is not None}
    page_low = [x for x in page_low if (x["src"], x["url"]) not in listed]
    pages = sorted(by_page([x for x in items if x["gain"] is not None] + page_low) + tails, key=lambda x: -x["gain"])
    splits = sorted([x for x in items if x["kind"] == "split"], key=lambda x: -x["impr"])
    totals = {k: sum(1 for x in pages if x["kind"] == k) for k in ("close_to_top", "low_ctr", "long_tail")}
    totals["long_tail_searches"] = sum(x["searches"] for x in tails)
    totals["split"] = len(splits)
    # Only where Google reports on the site at all: without a property, "Google does not show it" would mean nothing.
    gaps = engine_gaps(live, buckets, brand) if store.get_meta(db, site).get("gsc_property") else []
    totals["engine_gap"] = len(gaps)
    totals["engine_gap_unindexed"] = sum(1 for x in gaps if x["google"] == "not_indexed")
    totals["searches"] = (sum(x.get("searches") or len(x["queries"]) for x in pages)
                          + sum(len(x["queries"]) for x in gaps[:GAP_ITEMS]))
    totals["gain"] = round(sum(x["gain"] for x in pages), 1)
    # Whether the click data can judge click-through at all: pages with enough expected clicks, and the engines whose
    # searches on this site brought too few clicks (on 3 Dec 2026 most Google-only sites had under 20 in 4 weeks).
    totals["ctr_testable"] = {src: testable.get(src, 0) for src in ENGINE}
    clicks = {src: sum(r["clicks"] or 0 for r in rows if r["src"] == src) for src in ENGINE if any(r["src"] == src for r in rows)}
    totals["ctr_clicks"] = clicks
    totals["ctr_insufficient"] = [src for src in ENGINE if src in clicks and clicks[src] < CTR_MIN_SITE_CLICKS]
    # Topics across pages and engines (engine/keywords.py): split_topic, fan_out and topic_gap carry no click estimate
    # (gain None), so they stay out of the pages list and totals["gain"].
    topics, clusters = [], []
    try:
        from . import keywords
        kw = keywords.analyze(db, site, buckets, curves, brand, live=live)
        topics, clusters = kw["items"], [keywords.compact(c) for c in kw["clusters"][:keywords.CLUSTERS_SHOWN]]
        totals.update(kw["totals"])
    except Exception as e:                       # never at the cost of the other opportunities
        log(f"[keywords] {site}: topics could not be built ({type(e).__name__}: {str(e)[:160]})")
    return {"items": pages[:TOP_ITEMS] + splits[:20] + topics + gaps[:GAP_ITEMS], "totals": totals, "curves": curves,
            "coverage": queries.coverage(db, site), "pairs": len(live), "curve_n": curve_n, "clusters": clusters}


def by_page(found):
    """One item per page and kind: the owner improves a page once, not once per wording of the same search. The page's
    gain is the sum over its searches; its advice is built on the biggest one. A page-level item (scope 'page') is kept
    only for a page no search-level item of its kind lists already: that one names the search and stays as it was."""
    groups = defaultdict(list)
    whole = [x for x in found if x.get("scope") == "page"]
    for x in found:
        if x.get("scope") != "page":
            groups[(x["kind"], x["src"], x["url"])].append(x)
    out = []
    for (kind, src, url), xs in groups.items():
        xs.sort(key=lambda x: -x["gain"])
        lead = xs[0]
        gain = round(sum(x["gain"] for x in xs), 1)
        more = f" It also shows for {len(xs) - 1} related search{'es' if len(xs) > 2 else ''} listed here." if len(xs) > 1 else ""
        advice = lead["advice"].replace(f"+{lead['gain']:.0f} clicks", f"+{gain:.0f} clicks (all its searches together)") if len(xs) > 1 else lead["advice"]
        out.append({**{k: lead.get(k) for k in ("kind", "src", "url", "title", "query", "pos", "impr", "clicks", "ctr", "expected_ctr",
                                                 "target_ctr", "title_len", "description", "missing")},
                    "gain": gain, "impr_total": sum(x["impr"] for x in xs), "advice": advice + more,
                    "queries": [{k: x[k] for k in ("query", "pos", "impr", "clicks", "ctr", "gain")} for x in xs[:8]]})
    out.extend(x for x in whole if (x["kind"], x["src"], x["url"]) not in groups)
    return sorted(out, key=lambda x: -x["gain"])


def site_summary(opp):
    """The compact per-site view for the dashboard summary."""
    if not opp:
        return None
    top = [dict({k: x.get(k) for k in ("kind", "src", "url", "query", "pos", "impr", "gain")},
                **{k: x[k] for k in ("clicks_lo", "clicks_hi", "effort_min", "risk", "list", "money", "money_lo", "money_hi",
                                     "currency") if k in x}) for x in opp["items"][:3]]
    return {**opp["totals"], "coverage": opp.get("coverage"), "pairs": opp.get("pairs", 0), "top": top}
