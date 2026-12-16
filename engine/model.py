# -*- coding: utf-8 -*-
"""Indexation odds: a logistic model trained on this portfolio's own Google verdicts.

Every URL Google has judged (indexed vs crawled / discovered / unknown) is a training example. The model then:
  * scores every indexable page with P(indexed),
  * explains the score in plain words (the features pulling it down the most),
  * simulates actions (more links from indexed pages, de-duplication, more substance, sourcing claims, a manual
    request) and ranks them by expected gain = page value x rise in odds.
It is correlational, not causal, and reports its own held-out quality (AUC). When the data cannot support a model
(too few examples, or AUC < 0.6) it says so and falls back to conservative fixed estimates.
"""
import datetime as dt
import hashlib
import importlib.util
import json
import math
import sqlite3
from collections import defaultdict
from urllib.parse import urlsplit

import numpy as np

from .util import days_since, log, now_iso, parse_ts

POS = {"INDEXED"}
NEG = {"CRAWLED_NOT_INDEXED", "DISCOVERED_NOT_INDEXED", "UNKNOWN_TO_GOOGLE"}
SCORED = POS | NEG | {"GOOGLE_STALE", "GOOGLE_PICKED_OTHER", "NOT_INSPECTED"}

# name, phrase when it pulls the odds DOWN because it is low / because it is present
FEATURES = [
    ("site_rate", "the site as a whole is rarely indexed", None),
    ("inl_indexed", "few links from pages Google already indexes", None),
    ("inl_body", "few links from article text", None),
    ("inl_all", "few internal links overall", None),
    ("log_words", "little main content", None),
    ("near_dup", None, "near-duplicate of another page"),
    ("thin", None, "thin content"),
    ("trust", None, "unverified first-hand claims"),
    ("log_bing_impr", "no search demand seen on Bing", None),
    ("bing_click", "earns no Bing clicks", None),
    ("log_age", "very new", "old"),
    ("depth", "shallow URL", "deep URL"),
    ("in_sitemap", "missing from the sitemap", None),
    ("is_post", "not a blog post", "blog post"),
]
NAMES = [f[0] for f in FEATURES]

# Features a spec may add after the 14 (a spec's "extra"), from the site's internal link graph (engine/graph.py,
# page_graph). Neither depends on any page's Google verdict, unlike inl_indexed. name -> (transform of raw, phrase when
# it pulls the odds DOWN because it is low, because it is high).
PR_FLOOR = 0.05                      # internal PageRank (site mean 1.0) below this reads as this
UNREACHABLE = 10                     # click depth of a page the home page cannot reach (capped here too)
NEUTRAL_DEPTH = 3                    # click depth for every page of a site whose home page was not read
EXTRA = {
    "log_pagerank": (lambda raw: math.log(max(raw.get("pagerank", 1.0), PR_FLOOR)), "little internal link equity", None),
    "click_depth": (lambda raw: float(min(raw.get("click_depth", NEUTRAL_DEPTH), UNREACHABLE)), None,
                    "many clicks from the home page"),
}
# Crawl signals read as of a day (signals_asof): verified Googlebot fetches in the 30 days before it (Cloudflare,
# engine/crawl.py googlebot_days) and other sites' links to the page (Bing GetLinkCounts, the last weekly read before it).
# NaN where the engine has no reading: a site without Cloudflare analytics for most of the window, or never read by
# Bing. Only tree specs use them: scikit-learn's HistGradientBoostingClassifier sends NaN down a branch of its own.
NAN = float("nan")
CRAWL_WINDOW = 30                    # days of Googlebot fetches before the day
CRAWL_COVER_MIN = 21                 # days of the window that must have been read for the site to count as covered
EXTRA["log_googlebot_30d"] = (lambda raw: NAN if raw.get("g30") is None else math.log1p(raw["g30"]),
                              "Googlebot rarely fetches it", None)
EXTRA["days_since_googlebot"] = (lambda raw: NAN if raw.get("g_days") is None else float(raw["g_days"]), None,
                                 "Googlebot has not fetched it for a long time")
EXTRA["log_inbound_links"] = (lambda raw: NAN if raw.get("inbound") is None else math.log1p(raw["inbound"]),
                              "no links from other sites", None)
ASOF_EXTRAS = frozenset({"log_googlebot_30d", "days_since_googlebot", "log_inbound_links"})
MIN_CLASS = 20
MIN_AUC = 0.60

# Model specifications. A spec is never edited after registration: a change is a new name. engine/modeleval.daily
# judges each one only on Google verdicts given after the day it was registered, against the live spec on the same
# pages, and promotes one only by its fixed rule. inter: products of two features (vector order); calib
# "temporal_platt": odds through a calibrator fitted on the last 7 days of verdicts. The three registered on 3 Dec 2026
# came out of the study of that day (engine/modeleval.study): is_post x log_age helped at all five cut dates because
# log_age is a real publish date for posts but "first seen by the engine" for everything else.
SPECS = {
    "base-v1": {"inter": (), "calib": "", "registered_at": None},
    "calib-v1": {"inter": (), "calib": "temporal_platt", "registered_at": "2026-12-03"},
    "agepost-v1": {"inter": (("is_post", "log_age"),), "calib": "", "registered_at": "2026-12-03"},
    "agepost-calib-v1": {"inter": (("is_post", "log_age"),), "calib": "temporal_platt", "registered_at": "2026-12-03"},
    # 7 Dec 2026: agepost-v1 plus where the page sits in the site's link graph (true click depth, internal PageRank).
    "agepost-graph-v1": {"inter": (("is_post", "log_age"),), "extra": ("log_pagerank", "click_depth"), "calib": "",
                         "registered_at": "2026-12-07"},
    # 7 Dec 2026, scikit-learn approved as a runtime dependency: gradient-boosted trees with monotone constraints
    # (MONOTONE) on the same features plus the link graph. Trees find thresholds a straight line cannot (0 -> 3 body
    # links matters, 20 -> 23 does not); the constraints keep every learned effect in the direction it must have.
    "gbdt-v1": {"kind": "gbdt", "inter": (), "extra": ("log_pagerank", "click_depth"), "calib": "",
                "registered_at": "2026-12-07"},
    "gbdt-calib-v1": {"kind": "gbdt", "inter": (), "extra": ("log_pagerank", "click_depth"), "calib": "temporal_platt",
                      "registered_at": "2026-12-07"},
    # 9 Dec 2026: gbdt-v1 plus crawl demand and outside authority the engine already collects: verified Googlebot
    # fetches over 30 days, days since the last one, and Bing's count of links from other sites, each read as of the
    # cut in the shadow test (modeleval._Data.asof), never as of today.
    "gbdt-crawl-v1": {"kind": "gbdt", "inter": (),
                      "extra": ("log_pagerank", "click_depth", "log_googlebot_30d", "days_since_googlebot",
                                "log_inbound_links"),
                      "calib": "", "registered_at": "2026-12-09"},
}
# A PC that has not installed requirements.txt yet runs without the tree specs (engine/update.py holds the update for
# the owner, but a hand-copied engine must not fail): they are simply not registered there.
HAVE_SKLEARN = importlib.util.find_spec("sklearn") is not None
if not HAVE_SKLEARN:
    SPECS = {k: v for k, v in SPECS.items() if v.get("kind", "logistic") != "gbdt"}

# The direction each feature's effect must have in a tree model (1 raises the odds, -1 lowers them, 0 free).
MONOTONE = {"site_rate": 1, "inl_indexed": 1, "inl_body": 1, "inl_all": 1, "log_words": 1, "near_dup": -1, "thin": -1,
            "trust": -1, "log_bing_impr": 1, "bing_click": 1, "in_sitemap": 1, "log_pagerank": 1, "click_depth": -1,
            "log_googlebot_30d": 1, "days_since_googlebot": -1, "log_inbound_links": 1}
# Fixed in advance (a spec is never edited): shallow trees, many samples per leaf, a slow learning rate; deterministic.
GBDT_PARAMS = {"max_iter": 200, "learning_rate": 0.05, "max_leaf_nodes": 15, "min_samples_leaf": 40,
               "l2_regularization": 1.0, "early_stopping": False, "random_state": 0}
DEFAULT_SPEC = "base-v1"
# Calibrated odds mean something new (the chance Google's next look, about a week away, finds the page indexed) and
# are lower: a calibrated spec that passes the rule waits for the owner's approval ('passed_needs_owner') until this
# is True.
AUTO_PROMOTE_CALIBRATED = False


def _site_counts(sites, y):
    counts = defaultdict(lambda: [0.0, 0])
    for site, label in zip(sites, y):
        counts[site][0] += label
        counts[site][1] += 1
    return counts


def _site_rate(indexed, n):
    # Preserve the existing prior for sites with no known labels.
    return (indexed + 1) / (n + 4) if n else 0.2


def _site_rates(sites, counts, own_labels=None):
    """Rates from counts alone, optionally removing each row's own label."""
    rates = []
    for i, site in enumerate(sites):
        indexed, n = counts.get(site, (0, 0))
        if own_labels is not None:
            indexed -= own_labels[i]
            n -= 1
        rates.append(_site_rate(indexed, n))
    return rates


def _link_counts(db, sources=None):
    """{dst_without_slash: [all, body, from_indexed]} from pages that actually serve their own content. `sources`, a
    dict, receives {dst_without_slash: set of those source pages}, so the shadow test (modeleval.daily) can count the
    sources indexed at a cut without reading the links table again."""
    counts = defaultdict(lambda: [set(), set(), set()])
    q = """SELECT l.src, l.dst, l.in_content, ts.bucket AS sb FROM links l
           JOIN audits a ON a.url=l.src AND a.status=200 AND a.hops=0 LEFT JOIN triage ts ON ts.url=l.src"""
    for r in db.execute(q):
        d = r["dst"].rstrip("/")
        c = counts[d]
        c[0].add(r["src"])
        if r["in_content"]:
            c[1].add(r["src"])
        if r["sb"] == "INDEXED":
            c[2].add(r["src"])
    if sources is not None:
        sources.update((k, a) for k, (a, _, _) in counts.items())
    return {k: [len(a), len(b), len(c)] for k, (a, b, c) in counts.items()}


def frame(db, link_sources=None):
    """One record per scored URL: raw inputs plus the feature vector. `link_sources`, a dict, receives the link sources
    read for the counts (see _link_counts)."""
    graph = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='page_graph'").fetchone()
    rows = db.execute(f"""
        SELECT t.url, t.site, t.bucket, t.flags, t.value, a.words, a.title, u.in_sitemap, u.kind, u.published, u.first_seen,
               u.lastmod, COALESCE(p.bing_impr,0) AS bing_impr, COALESCE(p.bing_clicks,0) AS bing_clicks,
               g.last_crawl, {"pg.pagerank" if graph else "NULL"} AS pagerank, {"pg.depth" if graph else "NULL"} AS click_depth,
               {"pg.at" if graph else "NULL"} AS graph_at
        FROM triage t JOIN urls u ON u.url=t.url LEFT JOIN audits a ON a.url=t.url LEFT JOIN perf p ON p.url=t.url
        LEFT JOIN gsc g ON g.url=t.url {"LEFT JOIN page_graph pg ON pg.url=t.url" if graph else ""}""").fetchall()
    try:                                     # pages in an open noindex incident: no training on, no scoring of them (P0)
        from .incident import frozen_urls
        frozen = frozen_urls(db)
    except Exception:
        frozen = set()
    rows = [r for r in rows if r["url"] not in frozen]
    has_depth = {r["site"] for r in rows if r["click_depth"] is not None}     # sites whose home page was read
    sig = signals_asof(db)
    links = _link_counts(db, link_sources)
    labelled = [r for r in rows if r["bucket"] in POS | NEG]
    known = _site_counts([r["site"] for r in labelled], [int(r["bucket"] in POS) for r in labelled])
    out = []
    for r in rows:
        if r["bucket"] not in SCORED:
            continue
        flags = set((r["flags"] or "").split(","))
        inl = links.get(r["url"].rstrip("/"), [0, 0, 0])
        age = days_since(r["published"] or r["first_seen"])
        indexed, n = known.get(r["site"], (0, 0))
        if r["bucket"] in POS | NEG:
            indexed -= int(r["bucket"] in POS)
            n -= 1
        raw = {"site_rate": _site_rate(indexed, n), "inl_all": inl[0], "inl_body": inl[1], "inl_indexed": inl[2],
               "words": r["words"] or 0, "near_dup": int("NEAR_DUPLICATE" in flags), "thin": int("THIN" in flags),
               "trust": int("TRUST_RISK" in flags), "bing_impr": r["bing_impr"], "bing_click": int(r["bing_clicks"] > 0),
               "age": age if age is not None else 365, "depth": len([s for s in urlsplit(r["url"]).path.split("/") if s]),
               "in_sitemap": int(bool(r["in_sitemap"])), "is_post": int(r["kind"] == "post"),
               "pagerank": r["pagerank"] if r["pagerank"] is not None else 1.0,
               "click_depth": (r["click_depth"] if r["click_depth"] is not None
                               else UNREACHABLE if r["site"] in has_depth and r["graph_at"] else NEUTRAL_DEPTH),
               **signals_of(sig, r["site"], r["url"])}
        out.append({"url": r["url"], "site": r["site"], "bucket": r["bucket"], "flags": flags, "value": r["value"] or 0,
                    "title": r["title"] or "", "lastmod": r["lastmod"], "last_crawl": r["last_crawl"],
                    "ignored": "IGNORED" in flags, "raw": raw})
    return out


# Point-in-time features (temporal-leakage repair, 2026-12-13). frame() reads every page's inputs as they are TODAY;
# an out-of-time evaluation that fits and scores with them sees words, flags, sitemap membership, internal links,
# graph position and Bing demand from after the cut (Bing impressions in particular accrue after a page is indexed).
# snapshot_features() records these inputs whenever they change (one row per page per change, so the table stays
# small inside the encrypted state snapshot), and features_asof() returns them as they were known before a day.
# site_rate (rebuilt per split), inl_indexed (inl_indexed_as_of), the crawl signals (signals_asof), depth (the URL)
# and age (deterministic from the publish date) are rebuilt as of the cut elsewhere and are not stored here.
PIT_KEYS = ("words", "near_dup", "thin", "trust", "bing_impr", "bing_click", "in_sitemap", "is_post", "inl_all",
            "inl_body", "pagerank", "click_depth")
# A page with no snapshot before the cut: these inputs are mostly CAUSED by being indexed, so their present value is
# never used for it; they read as "no evidence" (0). The others keep today's value (slow-moving, and flagged in the
# evaluation's point-in-time coverage).
PIT_NEUTRAL = {"bing_impr": 0, "bing_click": 0}
_FEATURE_HIST = """CREATE TABLE IF NOT EXISTS feature_hist(url TEXT NOT NULL, day TEXT NOT NULL, data TEXT NOT NULL,
                   PRIMARY KEY(url, day))"""


def snapshot_features(db, recs, day=None):
    """Record each scored page's point-in-time inputs when they differ from its last recorded ones. -> rows written."""
    day = _day(day)
    db.execute(_FEATURE_HIST)
    last = {r[0]: r[1] for r in db.execute(
        "SELECT f.url, f.data FROM feature_hist f JOIN (SELECT url, MAX(day) AS d FROM feature_hist GROUP BY url) m "
        "ON m.url = f.url AND m.d = f.day")}
    rows = []
    for r in recs:
        data = json.dumps({k: r["raw"].get(k) for k in PIT_KEYS}, sort_keys=True, separators=(",", ":"))
        if last.get(r["url"]) != data:
            rows.append((r["url"], day, data))
    if rows:
        db.executemany("INSERT OR REPLACE INTO feature_hist(url, day, data) VALUES(?,?,?)", rows)
    return len(rows)


def features_asof(db, cut):
    """{url: {PIT_KEYS...}} as last recorded strictly before the day of `cut` (nothing on or after it is read)."""
    day = _day(cut)
    try:
        cur = db.execute(
            "SELECT f.url, f.data FROM feature_hist f JOIN (SELECT url, MAX(day) AS d FROM feature_hist WHERE day < ? "
            "GROUP BY url) m ON m.url = f.url AND m.d = f.day", (day,))
    except sqlite3.OperationalError:
        return {}
    return {u: json.loads(d) for u, d in cur}


def pit_raw(raw, url, feats):
    """A frame() raw dict with its time-varying inputs as of the cut (feats from features_asof)."""
    got = feats.get(url)
    if got is not None:
        return dict(raw, **{k: v for k, v in got.items() if v is not None})
    return dict(raw, **PIT_NEUTRAL)


def _day(cut):
    """The day a cut stands for ('YYYY-MM-DD'): today (UTC) for None."""
    if cut is None:
        return dt.datetime.now(dt.timezone.utc).date().isoformat()
    return (cut.astimezone(dt.timezone.utc).date().isoformat() if isinstance(cut, dt.datetime) else str(cut)[:10])


def signals_asof(db, cut=None):
    """What the engine knew of each page's crawl signals before the day of `cut` (None: today), for signals_of():
    {"google": {site: {path: [hits, last day]}}, "covered": {site}, "day": cut day, "inbound": {site: {url: links}}}.
    Googlebot: fetches on the CRAWL_WINDOW days before the day, from sites with >= CRAWL_COVER_MIN of those days read.
    Inbound: the site's last Bing read before the day (inbound_links_hist; inbound_links for a read made before that
    table existed). Nothing on or after the day is read, so an out-of-time test sees only what was known at its cut."""
    day = _day(cut)
    start = (dt.date.fromisoformat(day) - dt.timedelta(days=CRAWL_WINDOW)).isoformat()
    out = {"google": defaultdict(dict), "covered": set(), "day": day, "inbound": defaultdict(dict)}
    have = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "googlebot_days" in have:
        read = defaultdict(int)
        for site, path, d, hits in db.execute("SELECT site, path, day, hits FROM googlebot_days WHERE day>=? AND day<?",
                                              (start, day)):
            if path == "":
                read[site] += 1
                continue
            p = path.rstrip("/") or "/"
            x = out["google"][site].setdefault(p, [0, None])
            x[0] += hits or 0
            x[1] = max(x[1] or "", d)
        out["covered"] = {site for site, n in read.items() if n >= CRAWL_COVER_MIN}
    if "inbound_links_hist" in have:
        last = dict(db.execute("SELECT site, MAX(at) FROM inbound_links_hist WHERE at<? GROUP BY site", (day,)).fetchall())
        for site, at in last.items():
            out["inbound"][site] = {}
            for url, n in db.execute("SELECT url, links FROM inbound_links_hist WHERE site=? AND at=?", (site, at)):
                if url:
                    out["inbound"][site][url.rstrip("/")] = n or 0
    if "inbound_links" in have:                    # a read made before inbound_links_hist existed
        hist = set(out["inbound"])
        for url, site, n in db.execute("SELECT url, site, links FROM inbound_links WHERE at<?", (day,)):
            if site not in hist:
                site_links = out["inbound"][site]
                if "#none" not in url:
                    site_links[url.rstrip("/")] = n or 0
    return out


def signals_of(sig, site, url):
    """{"g30", "g_days", "inbound"} of one page from signals_asof(); None where the engine has no reading."""
    out = {"g30": None, "g_days": None, "inbound": None}
    if site in sig["covered"]:
        p = (urlsplit(url).path or "/").rstrip("/") or "/"
        hits, last = sig["google"].get(site, {}).get(p, (0, None))
        out["g30"] = hits
        out["g_days"] = ((dt.date.fromisoformat(sig["day"]) - dt.date.fromisoformat(last)).days if last
                         else CRAWL_WINDOW + 1)
    if site in sig["inbound"]:
        out["inbound"] = sig["inbound"][site].get(url.rstrip("/"), 0)
    return out


def vector(raw, inter=(), extra=()):
    """The 14 transformed features, then one product per interaction (a, b) of two of them (a spec's 'inter'), then
    the spec's EXTRA features (its 'extra')."""
    v = [raw["site_rate"], math.log1p(raw["inl_indexed"]), math.log1p(raw["inl_body"]), math.log1p(raw["inl_all"]),
         math.log1p(raw["words"]), raw["near_dup"], raw["thin"], raw["trust"], math.log1p(raw["bing_impr"]),
         raw["bing_click"], math.log1p(max(0, raw["age"])), raw["depth"], raw["in_sitemap"], raw["is_post"]]
    return v + [v[NAMES.index(a)] * v[NAMES.index(b)] for a, b in inter] + [EXTRA[e][0](raw) for e in extra]


def refresh_inter(X, inter=()):
    """Recompute the product columns of X (in place, and returned) after a feature column changed, e.g. site_rate
    rebuilt per fold: a product must use the value the model actually sees."""
    for k, (a, b) in enumerate(inter):
        X[:, len(NAMES) + k] = X[:, NAMES.index(a)] * X[:, NAMES.index(b)]
    return X


def _sigmoid(z):
    return 1.0 / (1.0 + np.exp(-np.clip(z, -30, 30)))


def fit(X, y, l2=1.0, iters=25):
    """L2-regularised logistic regression by Newton's method on standardised features (intercept unpenalised)."""
    mu, sd = X.mean(0), X.std(0)
    sd[sd == 0] = 1.0
    Z = np.hstack([np.ones((len(X), 1)), (X - mu) / sd])
    w = np.zeros(Z.shape[1])
    reg = np.full(Z.shape[1], l2)
    reg[0] = 0.0
    for _ in range(iters):
        p = _sigmoid(Z @ w)
        g = Z.T @ (p - y) + reg * w
        H = (Z * (p * (1 - p))[:, None]).T @ Z + np.diag(reg) + 1e-9 * np.eye(len(w))
        step = np.linalg.solve(H, g)
        w -= step
        if np.abs(step).max() < 1e-6:
            break
    return {"w": w.tolist(), "mu": mu.tolist(), "sd": sd.tolist()}


def names_of(inter=(), extra=()):
    """Column names of vector(raw, inter, extra)."""
    return NAMES + ["x".join(p) for p in inter] + list(extra)


def fit_gbdt(X, y, names):
    """Gradient-boosted trees (scikit-learn's HistGradientBoostingClassifier) with each named feature's MONOTONE
    direction enforced, and the column medians kept as the reference explain() compares a page with."""
    from sklearn.ensemble import HistGradientBoostingClassifier
    X = np.array(X, float)
    # A feature with no reading on any training page (no Cloudflare analytics anywhere) becomes one constant, which
    # the trees never split on: scikit-learn cannot bin a column that is all NaN.
    X[:, np.isnan(X).all(axis=0)] = 0.0
    est = HistGradientBoostingClassifier(monotonic_cst=[MONOTONE.get(n, 0) for n in names], **GBDT_PARAMS)
    est.fit(X, np.asarray(y, float))
    ref = np.nanmedian(X, axis=0)                  # NaN (no reading) is left out of the reference page
    return {"kind": "gbdt", "est": est, "ref": ref.tolist(), "names": list(names)}


def fit_spec(X, y, kind="logistic", names=None):
    """The spec's model kind fitted on X, y: 'logistic' (fit) or 'gbdt' (fit_gbdt; names give its constraints)."""
    if kind == "gbdt":
        return fit_gbdt(X, y, names or NAMES[:np.asarray(X).shape[1]])
    return fit(X, y)


def predict(m, X):
    X = np.atleast_2d(np.asarray(X, dtype=float))
    if m.get("kind") == "gbdt":
        return m["est"].predict_proba(X)[:, 1]
    Z = np.hstack([np.ones((len(X), 1)), (X - np.array(m["mu"])) / np.array(m["sd"])])
    return _sigmoid(Z @ np.array(m["w"]))


def auc(y, p):
    """Probability a random indexed page scores above a random non-indexed one (ties count half)."""
    y, p = np.asarray(y), np.asarray(p)
    pos, neg = p[y == 1], p[y == 0]
    if not len(pos) or not len(neg):
        return None
    order = np.argsort(np.concatenate([pos, neg]), kind="mergesort")
    ranks = np.empty(len(order))
    vals = np.concatenate([pos, neg])[order]
    i = 0
    while i < len(vals):                         # average ranks for ties
        j = i
        while j + 1 < len(vals) and vals[j + 1] == vals[i]:
            j += 1
        ranks[order[i:j + 1]] = (i + j) / 2 + 1
        i = j + 1
    return float((ranks[:len(pos)].sum() - len(pos) * (len(pos) + 1) / 2) / (len(pos) * len(neg)))


def _fold(url, k=5):
    return int(hashlib.md5(url.encode()).hexdigest(), 16) % k


def cross_validate(X, y, sites, folds, return_oof=False, inter=(), kind="logistic", names=None):
    """Out-of-fold predictions; returns (pooled AUC, within-site AUC), plus the out-of-fold odds with return_oof.
    Within-site is what matters for choosing which pages of a site to work on: pooled AUC is flattered by big
    differences between sites. Site rates are rebuilt per fold: leave-one-out for training, training labels only for
    validation (and the products of a spec's interactions with them)."""
    X, y, sites, folds = np.asarray(X), np.asarray(y), np.asarray(sites), np.asarray(folds)
    oof = np.zeros(len(y))
    for f in sorted(set(folds)):
        test = folds == f
        if test.all() or len(set(y[~test])) < 2:
            return (None, None, None) if return_oof else (None, None)
        train_X, test_X = X[~test].astype(float, copy=True), X[test].astype(float, copy=True)
        counts = _site_counts(sites[~test], y[~test])
        train_X[:, NAMES.index("site_rate")] = _site_rates(sites[~test], counts, y[~test])
        test_X[:, NAMES.index("site_rate")] = _site_rates(sites[test], counts)
        refresh_inter(train_X, inter)
        refresh_inter(test_X, inter)
        oof[test] = predict(fit_spec(train_X, y[~test], kind, names), test_X)
    pooled = auc(y, oof)
    per, weight = [], []
    for s in sorted(set(sites)):
        idx = sites == s
        pos, n = int(y[idx].sum()), int(idx.sum())
        if pos >= 10 and n - pos >= 10:
            per.append(auc(y[idx], oof[idx]))
            weight.append(n)
    within = float(np.average(per, weights=weight)) if per else None
    return (pooled, within, oof) if return_oof else (pooled, within)


def spec_of(spec=None):
    """{"name", "inter", "calib", "registered_at"} for a SPECS name (default: base-v1) or a dict with a name."""
    if isinstance(spec, dict):
        d = dict(spec)
    else:
        name = spec or DEFAULT_SPEC
        d = dict(SPECS[name], name=name)
    d["inter"] = tuple(tuple(x) for x in d.get("inter") or ())
    d["extra"] = tuple(d.get("extra") or ())
    d["kind"] = d.get("kind") or "logistic"
    return d


def train(records, spec=None):
    """Fit the spec (a SPECS name or dict; default base-v1) on every Google verdict. m["spec"] = {name, inter};
    meta.oof = Brier and ECE of the out-of-fold odds of the same 5-fold check that gives the AUC."""
    spec = spec_of(spec)
    inter, extra = spec["inter"], spec["extra"]
    lab = [r for r in records if r["bucket"] in POS | NEG]
    y = np.array([1.0 if r["bucket"] in POS else 0.0 for r in lab])
    meta = {"trained_at": now_iso(), "n": len(lab), "indexed": int(y.sum()), "features": NAMES, "spec": spec["name"]}
    if y.sum() < MIN_CLASS or (len(y) - y.sum()) < MIN_CLASS:
        meta.update(quality="insufficient", note=f"needs at least {MIN_CLASS} indexed and {MIN_CLASS} non-indexed pages with Google verdicts")
        return None, meta
    X = np.array([vector(r["raw"], inter, extra) for r in lab])
    sites = np.array([r["site"] for r in lab])
    names, kind = names_of(inter, extra), spec["kind"]
    cv = cross_validate(X, y, sites, np.array([_fold(r["url"]) for r in lab]), return_oof=True, inter=inter,
                        kind=kind, names=names)
    pooled, within, oof = cv[0], cv[1], (cv[2] if len(cv) > 2 else None)
    X[:, NAMES.index("site_rate")] = _site_rates(sites, _site_counts(sites, y), y)
    refresh_inter(X, inter)
    m = fit_spec(X, y, kind, names)
    meta["auc"] = round(pooled, 3) if pooled is not None else None
    meta["auc_within_site"] = round(within, 3) if within is not None else None
    meta["oof"] = None
    if oof is not None and pooled is not None:
        from .modeleval import brier, ece
        meta["oof"] = {"brier": round(brier(y, oof), 4), "ece": round(ece(y, oof)[0], 4)}
    judge = within if within is not None else pooled
    meta["quality"] = "good" if judge and judge >= 0.75 else "fair" if judge and judge >= MIN_AUC else "weak"
    m["names"] = names
    m["spec"] = {"name": spec["name"], "inter": [list(p) for p in inter]}
    if extra:                                    # stored models of specs without extras stay exactly as before
        m["spec"]["extra"] = list(extra)
    if kind == "gbdt":
        m["spec"]["kind"] = kind
        # What drives indexing on THESE sites: each feature's mean pull on a sample of pages (contributions()).
        sample = X[np.random.default_rng(0).permutation(len(X))[:2000]]
        C = contributions(m, sample)
        def sign(n, c):                          # the constraint's direction, else how value and pull move together
            x = sample[:, names.index(n)]
            return MONOTONE.get(n, 0) or (1 if np.mean((x - x.mean()) * (c - c.mean())) >= 0 else -1)
        coef = sorted(((n, float(np.mean(np.abs(C[:, i]))) * sign(n, C[:, i])) for i, n in enumerate(NAMES + list(extra))),
                      key=lambda kv: -abs(kv[1]))
    else:
        # What drives indexing on THESE sites: standardised coefficients, strongest first.
        coef = sorted(zip(NAMES + list(extra), m["w"][1:1 + len(NAMES)] + m["w"][1 + len(NAMES) + len(inter):]),
                      key=lambda kv: -abs(kv[1]))
    meta["drivers"] = [{"feature": k, "weight": round(v, 3), "direction": "raises" if v > 0 else "lowers"} for k, v in coef[:8]]
    if meta["quality"] == "weak":
        meta["note"] = "held-out AUC below 0.60: odds are shown as rough estimates only"
    return m, meta


def _logit(p):
    p = np.clip(np.asarray(p, float), 1e-6, 1 - 1e-6)
    return np.log(p / (1 - p))


def contributions(m, X):
    """Tree model: per page and described feature (the 14, then the spec's extras), how far that feature's value moves
    the log-odds against the training median (positive raises them). One batched prediction for all pages."""
    X = np.atleast_2d(np.asarray(X, float))
    inter = (m.get("spec") or {}).get("inter") or ()
    cols = list(range(len(NAMES))) + list(range(len(NAMES) + len(inter), X.shape[1]))
    ref = np.asarray(m["ref"], float)
    stacked = [X]
    for j in cols:
        Xj = X.copy()
        Xj[:, j] = ref[j]
        stacked.append(refresh_inter(Xj, inter) if inter else Xj)
    lo = _logit(predict(m, np.vstack(stacked))).reshape(len(cols) + 1, len(X))
    return (lo[0] - lo[1:]).T


def explain_many(m, X):
    """explain() for every row of X (a tree model's contributions in one batch)."""
    if m is None:
        return [[] for _ in range(len(X))]
    if m.get("kind") != "gbdt":
        return [explain(m, x) for x in X]
    if not len(X):
        return []
    C = contributions(m, X)
    extra = (m.get("spec") or {}).get("extra") or ()
    described = FEATURES + [(e, EXTRA[e][1], EXTRA[e][2]) for e in extra]
    inter = (m.get("spec") or {}).get("inter") or ()
    cols = list(range(len(NAMES))) + list(range(len(NAMES) + len(inter), np.asarray(X).shape[1]))
    ref = np.asarray(m["ref"], float)
    out = []
    for x, c in zip(np.asarray(X, float), C):
        words = []
        for i in np.argsort(c):
            if c[i] > -0.15 or len(words) == 3:
                break
            name, low, present = described[i]
            above = x[cols[i]] > ref[cols[i]]
            phrase = (present if above else low) or (low if not above else present)
            if phrase:
                words.append(phrase)
        out.append(words)
    return out


def explain(m, x):
    """The (up to) three features pulling this page's odds down the most, in words. An interaction's contribution is
    split equally between its two features, so only the 14 named features and a spec's EXTRA ones are ever described."""
    if m.get("kind") == "gbdt":
        return explain_many(m, [x])[0]
    z = (np.asarray(x, float) - np.array(m["mu"])) / np.array(m["sd"])
    full = np.array(m["w"][1:]) * z
    inter = (m.get("spec") or {}).get("inter") or ()
    extra = (m.get("spec") or {}).get("extra") or ()
    contrib = full[:len(NAMES)].copy()
    for k, (a, b) in enumerate(inter):
        contrib[NAMES.index(a)] += full[len(NAMES) + k] / 2
        contrib[NAMES.index(b)] += full[len(NAMES) + k] / 2
    contrib = np.concatenate([contrib, full[len(NAMES) + len(inter):]])
    zs = np.concatenate([z[:len(NAMES)], z[len(NAMES) + len(inter):]])
    described = FEATURES + [(e, EXTRA[e][1], EXTRA[e][2]) for e in extra]
    out = []
    for i in np.argsort(contrib):
        if contrib[i] > -0.15 or len(out) == 3:
            break
        z_i = zs[i]
        name, low, present = described[i]
        phrase = (present if z_i > 0 else low) or (low if z_i <= 0 else present)
        if phrase:
            out.append(phrase)
    return out


ACTIONS = {
    "add_links": "Add 3 contextual links from related pages Google already indexes",
    "differentiate": "Make it clearly different from its near-duplicate, or merge the two (check Bing first)",
    "expand": "Add real substance (named sources, facts you can verify; never invented first-hand claims): the main content is short",
    "fix_trust": "Source or remove the flagged first-hand or statistical claims",
    "request": "Request indexing in Search Console",
}


DONORS_MAX = 3                       # links.MAX_PER_TARGET: the links one proposal run gives a page at most
DAMPING = 0.85                       # graph.DAMPING


def simulate(raw, action, donors=None):
    """raw as it would be after the action. add_links: donors (link_donors) is the link equity of the related pages
    that could link to it, best first; the page gains one link from each (at most DONORS_MAX) and the PageRank they
    pass on. donors=None (the engine does not keep the site's text) assumes DONORS_MAX ordinary links, as before;
    donors=[] (no page on the subject could link to it) changes nothing, so the model predicts no rise."""
    r = dict(raw)
    if action == "add_links":
        k = DONORS_MAX if donors is None else min(DONORS_MAX, len(donors))
        r["inl_indexed"] += k
        r["inl_body"] += k
        r["inl_all"] += k
        if donors:
            r["pagerank"] = r.get("pagerank", 1.0) + DAMPING * sum(donors[:DONORS_MAX])
    elif action == "differentiate":
        r["near_dup"] = 0
    elif action == "expand":
        r["words"], r["thin"] = max(r["words"], 1200), 0
    elif action == "fix_trust":
        r["trust"] = 0
    return r


# Conservative fixed rises when no trustworthy model exists (or for requests, before outcomes are measured).
FALLBACK_RISE = {"add_links": 0.08, "differentiate": 0.06, "expand": 0.05, "fix_trust": 0.04}


def link_donors(db, recs):
    """{url: [link equity of each page that could link to it, best first, at most DONORS_MAX]} for the pages not
    indexed yet on sites whose posts the engine keeps (related.site_index). A source must be on the page's subject
    (text similarity at least related.SAME_SUBJECT) and trusted the way links.propose trusts one (indexed, or earning
    Bing clicks); its equity is graph.donor_equity. A page left out: its sources are unknown (simulate assumes
    DONORS_MAX links); an empty list: the site has no page that could link to it."""
    from . import graph, related                 # imported here: related reads links, which reads triage
    eq = {u: graph.donor_equity({"pagerank": pr, "out": n or 0})
          for u, pr, n in db.execute("SELECT url, pagerank, out_links FROM page_graph WHERE pagerank IS NOT NULL")}
    by_site = defaultdict(list)
    for r in recs:
        by_site[r["site"]].append(r)
    out = {}
    for site, rs in by_site.items():
        targets = [r["url"] for r in rs if r["bucket"] not in POS and not r["ignored"]]
        if not targets:
            continue
        try:
            text = related.site_index(db, site)
        except Exception:                        # no stored posts (or an older database): sources unknown
            text = None
        if text is None:
            continue
        trusted = {r["url"] for r in rs if (r["bucket"] in POS or "BING_EARNER" in r["flags"]) and not r["ignored"]}
        near = text.related_among([t for t in targets if t in text], trusted, related.SAME_SUBJECT)
        for t in targets:
            if t in text:
                out[t] = sorted((eq.get(u, 0.0) for _, u in near.get(t, ())), reverse=True)[:DONORS_MAX]
    return out


ANCHORS = "__link_anchors__"        # site_meta row: the last natural-anchor search ({"at", "sites", "proposed"})
ANCHOR_KEEP_DAYS = 7                # an older search says nothing about today's proposals


def _applied_targets(db):
    try:
        return {r[0] for r in db.execute("SELECT DISTINCT target FROM link_ops WHERE status='applied'")}
    except Exception:                   # an older database without the table
        return set()


def _anchor_found(db):
    """Pages a natural anchor was ever found for: links.propose enrols each one in the link experiment (holdout.py)."""
    try:
        return {r[0] for r in db.execute("SELECT url FROM experiment WHERE kind='link'")}
    except Exception:
        return set()


def _last_search(db):
    """The last anchor search, as {"sites": set, "proposed": set}; empty when there was none lately."""
    from . import store
    last = store.get_meta(db, ANCHORS)
    age = days_since(last.get("at"))
    if age is None or age > ANCHOR_KEEP_DAYS:
        return {}
    return {"sites": set(last.get("sites") or ()), "proposed": set(last.get("proposed") or ())}


def anchor_status(url, site, applied, search, found):
    """'applied' (the engine linked it), 'proposed' (a link with a natural anchor waits for approval), 'no_anchor' (the
    search read the site and no page's text names it), else 'unknown' (not searched, or an anchor exists but no link
    was proposed this time: held back as the control group or past the day's cap)."""
    if url in applied:
        return "applied"
    if site in search.get("sites", ()):
        if url in search.get("proposed", ()):
            return "proposed"
        if url not in found:
            return "no_anchor"
    return "unknown"


def mark_anchors(db, actions, proposals, scanned=None):
    """Record this run's natural-anchor search and set anchor_status on the add_links actions from it. Call it right
    after links.propose. scanned: the sites the search read (default: the sites that got a proposal)."""
    from . import store
    proposals = proposals or []
    search = {"sites": set(scanned) if scanned is not None else {p["site"] for p in proposals},
              "proposed": {p["target"] for p in proposals}}
    store.set_meta(db, ANCHORS, at=now_iso(), sites=sorted(search["sites"]), proposed=sorted(search["proposed"]))
    applied, found = _applied_targets(db), _anchor_found(db)
    for a in actions:
        if a["action"] == "add_links":
            a["anchor_status"] = anchor_status(a["url"], a["site"], applied, search, found)
    return actions


LIVE_META = "__model_live__"         # site_meta row: {spec, since, why, previous, calibrator, calibrated_on, calibrator_spec}
CAL_MAX_DAYS = 3                    # an older calibrator says too little about Google's current week: raw odds instead
STANDARD_WHY = "The model the engine has always used; no other model has forecast Google's later verdicts better yet."


FLAT = "a flat guess"                # the forecast check's baseline: ONE rate for every page of every site


def forecast_quality(skill):
    """Plain words for the live model's forecast skill (1 - Brier / baseline Brier). The baseline is one flat guess for
    every page of every site, the share of all training pages indexed before the cut (modeleval.daily's 'baseline'
    row), not each site's own share: the words must not say 'site average'."""
    if skill is None:
        return "not checked yet"
    if skill > 0.02:
        return f"better than {FLAT}"
    if skill <= 0:
        return f"no better than {FLAT}"
    return f"about the same as {FLAT}"


DRIFT_RECENT, DRIFT_REF = 7, 21          # evaluations: the last week against the three weeks before it
DRIFT_DROP = 0.05                         # skill points the recent median may fall below the reference median


def drift(db, live_name):
    """Has the live model's out-of-time forecast skill (1 - Brier / flat-guess Brier, one value per daily evaluation)
    fallen? -> {"state": "ok" | "drift" | "insufficient", "recent", "reference", "n_recent", "n_reference", "why"}.
    drift: the median of the last DRIFT_RECENT evaluations is DRIFT_DROP below the median of the DRIFT_REF before them,
    or it no longer beats the flat guess while it did before. Medians, so one odd day does not trip it. A drift never
    changes the model by itself: the shadow test's promotion rule stays the only way a spec changes."""
    try:
        rows = db.execute(
            "SELECT l.evaluated_at, l.brier AS b, base.brier AS bb FROM model_eval l JOIN model_eval base "
            "ON base.evaluated_at = l.evaluated_at AND base.role = 'baseline' AND base.cut = l.cut "
            "WHERE l.role = 'live' AND l.spec = ? AND l.brier IS NOT NULL AND base.brier > 0 "
            "ORDER BY l.evaluated_at DESC LIMIT ?", (live_name, DRIFT_RECENT + DRIFT_REF)).fetchall()
    except Exception:
        rows = []
    skills = [1 - r[1] / r[2] for r in rows]
    recent, ref = skills[:DRIFT_RECENT], skills[DRIFT_RECENT:]
    out = {"state": "insufficient", "recent": None, "reference": None, "n_recent": len(recent), "n_reference": len(ref),
           "why": None}
    if len(recent) < DRIFT_RECENT or len(ref) < DRIFT_RECENT:
        out["why"] = f"needs {DRIFT_RECENT} recent and {DRIFT_RECENT}+ earlier daily evaluations"
        return out
    r, f = float(np.median(recent)), float(np.median(ref))
    out.update(recent=round(r, 4), reference=round(f, 4), state="ok")
    if r < f - DRIFT_DROP:
        out.update(state="drift", why=f"forecast skill fell from {f:+.3f} to {r:+.3f} (median of daily evaluations)")
    elif r <= 0 < f - 0.02:
        out.update(state="drift", why=f"no longer beats {FLAT} (skill {r:+.3f}, was {f:+.3f})")
    return out


def _eval_rows(db, live_name):
    """(forecast, shadow) for meta from the stored daily evaluations, so both stay visible on days without one."""
    from .modeleval import ONE_SITE, _r
    try:
        row = db.execute("SELECT * FROM model_eval WHERE role='live' AND spec=? AND brier IS NOT NULL "
                         "ORDER BY evaluated_at DESC LIMIT 1", (live_name,)).fetchone()
        last = db.execute("SELECT MAX(evaluated_at) FROM model_eval WHERE role='candidate'").fetchone()[0]
        cands = db.execute("SELECT * FROM model_eval WHERE role='candidate' AND evaluated_at=? ORDER BY spec",
                           (last,)).fetchall() if last else []
    except Exception:                   # an older database without the table
        return None, []
    forecast = None
    if row:
        base = db.execute("SELECT brier FROM model_eval WHERE evaluated_at=? AND role='baseline' AND cut=?",
                          (row["evaluated_at"], row["cut"])).fetchone()
        b = base["brier"] if base else None
        forecast = {"evaluated_at": row["evaluated_at"], "cut": row["cut"], "n": row["n_test"], "indexed": row["test_indexed"],
                    "brier": row["brier"], "ece": row["ece"], "auc": row["auc"], "auc_within_site": row["auc_within"],
                    "transition_auc": row["transition_auc"], "base_rate_brier": b,
                    "skill": _r(1 - row["brier"] / b) if b else None, "drift": drift(db, live_name)}
    shadow = [{"name": c["spec"], "registered_at": c["registered_at"], "cut": c["cut"], "decision": c["decision"],
               "reason": c["reason"], "brier": c["brier"], "ece": c["ece"], "auc": c["auc"], "auc_within_site": c["auc_within"],
               "diff": c["diff"], "lo": c["diff_lo"], "hi": c["diff_hi"], "n": c["n_test"], "indexed": c["test_indexed"],
               "clusters": c["clusters"], "evaluated_at": c["evaluated_at"],
               "one_site": c["decision"] == "waiting" and ONE_SITE in (c["reason"] or "")} for c in cands]
    return forecast, shadow


def _live_model(db, recs, now, link_sources=None):
    """The live spec after today's shadow test (modeleval.daily, at most once per UTC day) and its calibrator.
    `link_sources`: what frame() read from the links table. Returns (spec name, __model_live__ data, calibrator or
    None)."""
    from . import modeleval, store
    live = store.get_meta(db, LIVE_META)
    name = live.get("spec") if live.get("spec") in SPECS else DEFAULT_SPEC
    ev = None
    try:
        ev = modeleval.daily(db, [r for r in recs if r["bucket"] in POS | NEG], name, SPECS, now,
                             since=live.get("since") if live.get("spec") == name else None, link_sources=link_sources)
    except Exception as e:              # the odds never depend on the shadow test working
        log(f"[model] shadow test failed: {type(e).__name__}: {str(e)[:200]}")
    if ev and ev.get("promote"):
        new = ev["promote"]
        c = next((x for x in ev.get("candidates") or () if x.get("name") == new), {})
        why = (f"It forecast Google's later verdicts better than the model it replaces twice in a row, on separate "
               f"stretches of days (the second time on {c.get('n')} pages judged from {str(c.get('cut'))[:10]} on), by the "
               "rule fixed in advance." if c else "It passed the rule fixed in advance twice in a row.")
        live = store.set_meta(db, LIVE_META, spec=new, since=ev["evaluated_at"], why=why, detail=ev["promote_reason"],
                              previous=name, calibrator=None, calibrated_on=None, calibrator_spec=None)
        log(f"[model] {new} replaces {name}: {ev['promote_reason']}")
        name = new
    if ev and ev.get("calibrator"):
        live = store.set_meta(db, LIVE_META, calibrator=ev["calibrator"], calibrated_on=ev["evaluated_at"],
                              calibrator_spec=name)
    cal = None
    if SPECS[name]["calib"] == "temporal_platt" and live.get("calibrator") and live.get("calibrator_spec") == name:
        t, at = parse_ts(live.get("calibrated_on")), now.astimezone(dt.timezone.utc)
        if t and (at - t).total_seconds() < CAL_MAX_DAYS * 86400:
            cal = live["calibrator"]
    return name, live, cal


def _eligible_simulations(r, donors):
    """The original policy's eligible counterfactuals, in the original order."""
    cannibal = "CANNIBAL" in r["flags"]
    for a in ("add_links", "differentiate", "expand", "fix_trust"):
        if cannibal and a in ("add_links", "expand"):
            continue
        if a == "add_links" and donors.get(r["url"]) == []:
            continue
        if a == "differentiate" and not r["raw"]["near_dup"]:
            continue
        if a == "expand" and not (r["raw"]["thin"] or r["raw"]["words"] < 600):
            continue
        if a == "fix_trust" and not r["raw"]["trust"]:
            continue
        yield a


def _simulated_odds(records, donors, skip_urls, inter, extra, odds, batch_size=256):
    """Bounded batched inference instead of one estimator call per possible intervention.

    Keep record/action ordering, eligibility and calibrated probabilities unchanged; no full-portfolio
    counterfactual matrix is retained. Yield a mapping for every input record, including skipped records.
    """
    for start in range(0, len(records), batch_size):
        batch = records[start:start + batch_size]
        rows, positions = [], []
        out = [{} for _ in batch]
        for i, r in enumerate(batch):
            if r["bucket"] in POS or r["ignored"] or r["url"] in skip_urls:
                continue
            for a in _eligible_simulations(r, donors):
                rows.append(vector(simulate(r["raw"], a, donors.get(r["url"])), inter, extra))
                positions.append((i, a))
        if rows:
            for (i, a), p in zip(positions, odds(rows)):
                out[i][a] = float(p)
        yield from out


def score(db, request_rate=0.1, max_actions=80, per_site=12, skip_urls=(), no_request_sites=(), calibration=None, now=None):
    """Train, write odds/why into triage, and return (model meta, best actions, {action: {url: gain}} for
    "request" and "add_links" on every candidate page,
    potential {site: {action: {"n": pages, "pages": expected extra indexed pages}}} over ALL candidates, not just the best).
    skip_urls: pages that get no action at all (the prune queue wants them noindexed or redirected).
    no_request_sites: sites where a manual request cannot help (Google demoted the site as a whole).
    calibration: results.calibration() of this run; its 'index' multiplier scales the add_links actions' gains, as
    links.propose scales its link proposals (the returned add_links map stays unscaled: links.propose applies the same
    multiplier itself, so a proposal is not scaled twice).
    The live spec (model.SPECS) and its calibrator come from the daily shadow test (engine/modeleval.py). A calibrated
    spec's odds, p_now, p_after, gains and potential are all on the calibrated scale.
    add_links actions carry anchor_status (anchor_status()) and sources (filled in by brain.analyze from link_gaps)."""
    from .modeleval import apply_calibrator
    now = now or dt.datetime.now(dt.timezone.utc)
    skip_urls, no_request_sites = set(skip_urls), set(no_request_sites)
    link_scale = float((calibration or {}).get("index", 1.0) or 1.0)
    applied, search, found = _applied_targets(db), _last_search(db), _anchor_found(db)
    sources = {}
    recs = frame(db, link_sources=sources)
    try:                                             # point-in-time inputs for future out-of-time evaluations
        snapshot_features(db, recs, now)
    except sqlite3.Error as e:
        log(f"[model] feature snapshot not recorded ({type(e).__name__}); evaluations fall back to neutral inputs")
    live_name, live, cal = _live_model(db, recs, now, sources)
    del sources                                      # the link sets were only for the shadow test
    spec = spec_of(live_name)
    inter, extra = spec["inter"], spec["extra"]
    m, meta = train(recs, live_name)
    usable = m is not None and meta.get("quality") in ("good", "fair")
    X = (np.array([vector(r["raw"], inter, extra) for r in recs]) if recs
         else np.zeros((0, len(NAMES) + len(inter) + len(extra))))
    try:
        donors = link_donors(db, recs)
    except Exception as e:                       # the odds never depend on it: sources unknown, as before
        log(f"[model] link sources not read: {type(e).__name__}: {str(e)[:160]}")
        donors = {}

    def odds(rows):
        return apply_calibrator(cal, predict(m, rows))
    if m is not None:
        P = odds(X)
    else:
        P = np.array([r["raw"]["site_rate"] for r in recs])
    actions, request_gain, link_gain = [], {}, {}
    whys = explain_many(m, X)
    counterfactuals = (_simulated_odds(recs, donors, skip_urls, inter, extra, odds) if usable
                       else ({} for _ in recs))
    for r, p, why, simulated in zip(recs, P, whys, counterfactuals):
        db.execute("UPDATE triage SET odds=?, why=? WHERE url=?", (round(float(p), 4), json.dumps(why), r["url"]))
        if r["bucket"] in POS or r["ignored"] or r["url"] in skip_urls:
            continue
        weight = 1 + math.log1p(max(0.0, r["value"]))
        opts = []
        for a in _eligible_simulations(r, donors):
            after = simulated[a] if usable else min(0.99, p + FALLBACK_RISE[a] * (1 - p))
            if after - p > 0.01:
                opts.append((a, after))
                if a == "add_links":
                    link_gain[r["url"]] = weight * (after - float(p))
        lm, lc = parse_ts(r["lastmod"]), parse_ts(r["last_crawl"])
        eligible_request = r["bucket"] in ("UNKNOWN_TO_GOOGLE", "DISCOVERED_NOT_INDEXED", "GOOGLE_STALE") or (
            r["bucket"] == "CRAWLED_NOT_INDEXED" and lm and lc and lm > lc)
        if eligible_request and r["site"] not in no_request_sites and not ({"THIN", "NEAR_DUPLICATE", "SOFT_404", "CANNIBAL"} & r["flags"]):
            after = p + request_rate * (1 - p)
            request_gain[r["url"]] = weight * (after - p)
            opts.append(("request", after))
        for a, after in opts:
            gain = weight * (after - float(p)) * (link_scale if a == "add_links" else 1.0)
            act = {"site": r["site"], "url": r["url"], "title": r["title"], "bucket": r["bucket"], "action": a,
                   "label": ACTIONS[a], "p_now": round(float(p), 3), "p_after": round(after, 3),
                   "gain": round(gain, 4),
                   "estimate_basis": ("request_heuristic" if a == "request" else
                                      "model_counterfactual" if usable else "heuristic_fallback"),
                   "causal": False}
            if a == "add_links":
                act.update(anchor_status=anchor_status(r["url"], r["site"], applied, search, found), sources=[])
            actions.append(act)
    db.commit()
    actions.sort(key=lambda a: -a["gain"])
    potential = defaultdict(lambda: defaultdict(lambda: {"n": 0, "pages": 0.0}))
    for a in actions:
        t = potential[a["site"]][a["action"]]
        t["n"] += 1
        t["pages"] = round(float(t["pages"] + a["p_after"] - a["p_now"]), 3)
    picked, n_site, seen = [], defaultdict(int), set()
    for a in actions:
        key = (a["url"], a["action"])
        if n_site[a["site"]] >= per_site or key in seen:
            continue
        seen.add(key)
        n_site[a["site"]] += 1
        picked.append(a)
        if len(picked) >= max_actions:
            break
    meta["used_for_actions"] = usable
    meta["live"] = {"name": live_name, "since": live.get("since"),
                    "why": live.get("why") or (STANDARD_WHY if live_name == DEFAULT_SPEC else None),
                    "calibrated": cal is not None, "calibrator": cal}
    meta["forecast"], meta["shadow"] = _eval_rows(db, live_name)
    meta["forecast_quality"] = forecast_quality((meta["forecast"] or {}).get("skill"))
    db.execute("DELETE FROM model")
    stored = {k: v for k, v in m.items() if k != "est"} if m else m     # a tree model is kept by its spec, not its trees
    db.execute("INSERT INTO model VALUES(?,?)", (meta["trained_at"], json.dumps({"meta": meta, "model": stored})))
    db.commit()
    return meta, picked, {"request": request_gain, "add_links": link_gain}, {s: dict(v) for s, v in potential.items()}
