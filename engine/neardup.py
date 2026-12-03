# -*- coding: utf-8 -*-
"""Near-duplicate pages from bottom-k content sketches, counted with numpy.

The answer is exactly the one the original pure-Python triage.near_duplicates gave, down to which page wins a tie:
every step keeps the order the original walked in, and only the counting moved to numpy.
  1. Sketches shorter than MIN_SKETCH are left out; with fewer than 2 pages left there is nothing to compare.
  2. Each hash's document frequency (df, sketch slots that carry it); a hash on more than cap = max(3, 2% of the pages)
     slots is template text and is skipped. Every other hash gets the list of pages that carry it, in the original's
     order: hashes in the order the walk over the pages first met them, pages in the order they were met.
  3. Every pair (i < j) of each list, made per list length with np.triu_indices, at the place the original's double
     loop would have counted it.
  4. A pair is keyed by URL order (the original's (min, max) of the two URLs) and encoded as lo * N + hi.
  5. Pairs are counted with np.unique in batches of at most BATCH_PAIRS, the batches merged by code (counts summed,
     the first place kept), so the memory stays bounded on a big templated site.
  6. Pairs sharing at least MIN_SHARED hashes are kept in the order of their first place: the original Counter's order.
  7. Their Jaccard estimate (hashes in both sketches among the k smallest of the union, k = the smaller set), in
     chunks of JACCARD_CHUNK pairs, from a padded matrix of each page's sorted distinct hashes.
  8. The original loop then picks each page's best match: only a strictly greater estimate replaces the one kept, and
     it is compared with the rounded value kept.
Hashes are compared through their rank among all the distinct hashes, which keeps their order and equality.
"""
from itertools import chain

import numpy as np

MIN_SKETCH = 30                      # hashes a sketch needs to be compared at all
MIN_SHARED = 5                       # shared countable hashes before a pair is estimated
BATCH_PAIRS = 4_000_000              # pairs per np.unique call
JACCARD_CHUNK = 20_000               # pairs per Jaccard step


def near_duplicates(pages, threshold=0.5):
    """pages: {url: sketch list}. Returns {url: (other_url, est_jaccard)} using bottom-k sketches."""
    pages = {u: sk for u, sk in pages.items() if len(sk) >= MIN_SKETCH}
    if len(pages) < 2:
        return {}
    urls = sorted(pages)                 # pages numbered in URL order, so a pair's (lo, hi) is the original's (min, max)
    n = len(urls)
    at = {u: r for r, u in enumerate(urls)}
    # every hash slot, page after page in the original's walk, and the page it is on
    owner = np.repeat(np.array([at[u] for u in pages], dtype=np.int64),
                      np.array([len(sk) for sk in pages.values()], dtype=np.int64))
    _, met, value, df = np.unique(_as_array(pages), return_index=True, return_inverse=True, return_counts=True)
    value = value.reshape(-1)
    cap = max(3, int(0.02 * n))
    kept = np.flatnonzero(df <= cap)
    kept = kept[np.argsort(met[kept], kind="stable")]               # the lists in the order the walk met their hash
    slots = np.flatnonzero(df[value] <= cap)
    slots = slots[np.argsort(met[value[slots]], kind="stable")]     # each list's pages in the order they were met
    codes = _shared_pairs(owner[slots], df[kept], n)
    if not len(codes):
        return {}
    pa, pb = codes // n, codes % n
    js = _jaccard(owner, value, len(df), n, pa, pb)
    hit = js >= threshold
    best = {}
    for a, b, j in zip(pa[hit].tolist(), pb[hit].tolist(), js[hit].tolist()):
        ua, ub = urls[a], urls[b]
        for x, y in ((ua, ub), (ub, ua)):
            if j > best.get(x, ("", 0))[1]:
                best[x] = (y, round(j, 2))
    return best


def _as_array(pages):
    """Every hash, page after page, as int64. Hashes int64 cannot hold exactly (not int, or too large) are replaced
    by their rank among all the hashes, which keeps their order and their equality."""
    flat = list(chain.from_iterable(pages.values()))
    if set(map(type, flat)) <= {int}:
        try:
            return np.array(flat, dtype=np.int64)
        except OverflowError:
            pass
    rank = {h: r for r, h in enumerate(sorted(set(flat)))}
    return np.array([rank[h] for h in flat], dtype=np.int64)


def _code(a, b, n):
    return np.minimum(a, b) * n + np.maximum(a, b)


def _triu_slice(size, p0, p1):
    """Pairs number p0..p1-1 of np.triu_indices(size, 1), without making the others."""
    i = np.arange(size - 1, dtype=np.int64)
    row_start = i * size - i * (i + 1) // 2
    pos = np.arange(p0, p1, dtype=np.int64)
    row = np.searchsorted(row_start, pos, side="right") - 1
    return row, pos - row_start[row] + row + 1


def _shared_pairs(members, sizes, n):
    """members: the lists' pages back to back; sizes: each list's length. Codes of the pairs counted at least
    MIN_SHARED times, in the order the original first counted them."""
    offset = np.cumsum(sizes) - sizes
    multi = sizes > 1
    offset, sizes = offset[multi], sizes[multi]
    if not len(sizes):
        return np.empty(0, dtype=np.int64)
    npairs = sizes * (sizes - 1) // 2
    ends = np.cumsum(npairs)
    starts = ends - npairs
    total = int(ends[-1])
    tri, parts = {}, []
    for s in range(0, total, BATCH_PAIRS):
        e = min(s + BATCH_PAIRS, total)
        buf = np.empty(e - s, dtype=np.int64)            # the codes at places s..e-1 of the original's walk
        t = np.arange(np.searchsorted(ends, s, side="right"), np.searchsorted(starts, e, side="left"))
        whole = (starts[t] >= s) & (ends[t] <= e)
        for c in t[~whole].tolist():                     # a list cut by the batch's edge: only its pairs inside it
            lo, hi = max(s, int(starts[c])), min(e, int(ends[c]))
            ii, jj = _triu_slice(int(sizes[c]), lo - int(starts[c]), hi - int(starts[c]))
            us = members[offset[c]:offset[c] + sizes[c]]
            buf[lo - s:hi - s] = _code(us[ii], us[jj], n)
        t = t[whole]
        for size in np.unique(sizes[t]).tolist():
            ts = t[sizes[t] == size]
            if size not in tri:
                tri[size] = np.triu_indices(size, 1)
            ii, jj = tri[size]
            m = members[offset[ts][:, None] + np.arange(size)]
            buf[(starts[ts] - s)[:, None] + np.arange(len(ii))] = _code(m[:, ii], m[:, jj], n)
        code, first, count = np.unique(buf, return_index=True, return_counts=True)
        parts.append((code, first + s, count))
    code, first, count = parts[0]
    if len(parts) > 1:
        code, first, count = (np.concatenate(x) for x in zip(*parts))
        order = np.argsort(code, kind="stable")
        code, first, count = code[order], first[order], count[order]
        head = np.flatnonzero(np.r_[True, code[1:] != code[:-1]])
        code, first, count = code[head], np.minimum.reduceat(first, head), np.add.reduceat(count, head)
    keep = count >= MIN_SHARED
    return code[keep][np.argsort(first[keep], kind="stable")]


def _jaccard(owner, value, distinct, n, pa, pb):
    """Estimated Jaccard of each pair (pa[i], pb[i]) of pages, as the original computed it from their sets."""
    pair = np.sort(owner * distinct + value)            # each page's hashes, page by page, in hash order
    pair = pair[np.r_[True, pair[1:] != pair[:-1]]]     # once each (np.unique's hash table is slower here)
    page, rank = pair // distinct, pair % distinct
    lens = np.bincount(page, minlength=n)
    pad = distinct                                       # sorts after every hash
    width = np.int32 if distinct < 2 ** 31 - 1 else np.int64      # narrower rows sort faster
    padded = np.full((n, int(lens.max())), pad, dtype=width)
    padded[page, np.arange(len(pair)) - (np.cumsum(lens) - lens)[page]] = rank
    js = np.empty(len(pa))
    for s in range(0, len(pa), JACCARD_CHUNK):
        x, y = pa[s:s + JACCARD_CHUNK], pb[s:s + JACCARD_CHUNK]
        c = np.sort(np.concatenate([padded[x], padded[y]], axis=1), axis=1)
        k = np.minimum(lens[x], lens[y])
        same = c[:, 1:] == c[:, :-1]
        in_both = np.zeros(c.shape, dtype=bool)
        in_both[:, :-1] = same                           # each set is distinct, so a repeat is a hash in both
        first = np.ones(c.shape, dtype=bool)
        first[:, 1:] = ~same                             # the first copy of each distinct value
        bottom = first & (np.cumsum(first, axis=1, dtype=np.int32) <= k[:, None]) & (c != pad)
        js[s:s + JACCARD_CHUNK] = (bottom & in_both).sum(axis=1) / k
    return js
