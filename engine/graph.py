# -*- coding: utf-8 -*-
"""A site's internal link graph read as a crawler reads it: click depth from the home page and internal PageRank.

triage.link_graph already reads every internal link of a site once per run ({src: {dst without slash}}); this module
turns that map into two numbers per page, with no further database reads:

  * depth: the fewest clicks from the home page (breadth-first over every internal link, menus included), or None
    when the home page was not audited or the page cannot be reached from it. URL slashes say nothing about this: a
    /2026/05/slug/ post linked from the home page is one click deep.
  * pagerank: the page's share of the site's internal PageRank (damping 0.85, the mass of pages without links spread
    over all pages), scaled so the site's mean is 1.0. A page at 3.0 collects three times the average page's link
    equity; what one link from it passes on is pagerank / out-degree (donor_equity).

Both are stored per page in page_graph (one row per listed URL, replaced every run) for the model and the dashboard.
"""
from urllib.parse import urlsplit

import numpy as np

DAMPING = 0.85
ITERATIONS = 60
TOL = 1e-9


def _home(urls):
    """The site's home page among its listed URLs (path '/'), preferring https and no 'www.'."""
    homes = [u for u in urls if (urlsplit(u).path or "/") == "/" and not urlsplit(u).query]
    if not homes:
        return None
    return sorted(homes, key=lambda u: (not u.startswith("https://"), "://www." in u, u))[0]


def build(urls, out_of):
    """{url: {"depth", "pagerank", "out", "in"}} for the site's listed urls. out_of: {src url: {dst without slash}}
    from triage.link_graph (sources are audited pages; destinations may be any internal URL)."""
    urls = list(dict.fromkeys(urls))
    n = len(urls)
    if not n:
        return {}
    idx = {u.rstrip("/"): i for i, u in enumerate(urls)}
    src_idx, dst_idx = [], []
    for src, dsts in out_of.items():
        i = idx.get(src.rstrip("/"))
        if i is None:
            continue
        for d in dsts:
            j = idx.get(d)
            if j is not None and j != i:
                src_idx.append(i)
                dst_idx.append(j)
    src_a, dst_a = np.array(src_idx, dtype=np.int64), np.array(dst_idx, dtype=np.int64)
    outdeg = np.bincount(src_a, minlength=n).astype(float)
    indeg = np.bincount(dst_a, minlength=n)

    pr = np.full(n, 1.0 / n)
    dangling = outdeg == 0
    weight = np.where(dangling, 0.0, 1.0 / np.maximum(outdeg, 1))
    for _ in range(ITERATIONS):
        flow = np.bincount(dst_a, weights=pr[src_a] * weight[src_a], minlength=n)
        new = (1 - DAMPING) / n + DAMPING * (flow + pr[dangling].sum() / n)
        done = np.abs(new - pr).sum() < TOL
        pr = new
        if done:
            break
    pr = pr / pr.sum() * n                          # mean 1.0

    depth = [None] * n
    home = _home(urls)
    if home is not None:
        adj = [[] for _ in range(n)]
        for i, j in zip(src_idx, dst_idx):
            adj[i].append(j)
        start = idx[home.rstrip("/")]
        depth[start] = 0
        frontier = [start]
        while frontier:
            nxt = []
            for i in frontier:
                for j in adj[i]:
                    if depth[j] is None:
                        depth[j] = depth[i] + 1
                        nxt.append(j)
            frontier = nxt
    return {u: {"depth": depth[i], "pagerank": round(float(pr[i]), 4), "out": int(outdeg[i]), "in": int(indeg[i])}
            for i, u in enumerate(urls)}


def donor_equity(node):
    """What one more link from this page passes on: its PageRank split over its links (plus the new one)."""
    if not node:
        return 0.0
    return node["pagerank"] / (1 + node["out"])


def store(db, site, graph, at):
    db.execute("DELETE FROM page_graph WHERE site=?", (site,))
    db.executemany("INSERT OR REPLACE INTO page_graph(url, site, depth, pagerank, out_links, in_links, at) VALUES(?,?,?,?,?,?,?)",
                   [(u, site, g["depth"], g["pagerank"], g["out"], g["in"], at) for u, g in graph.items()])
