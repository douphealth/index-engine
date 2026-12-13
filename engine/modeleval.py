# -*- coding: utf-8 -*-
"""How good are the indexation odds, and should a new model replace the live one?

Calibration (Brier score, 10-bin expected calibration error), a forecast split (fit on what Google had said before a
cut date, test on the verdicts it gave after it), a calibrator fitted on the week of verdicts before the cut (temporal
Platt) and a shadow test with a rule fixed in advance: a candidate replaces the live model only when, on the same
later verdicts, its Brier score is at least MIN_GAIN lower with a 95% interval (bootstrap over site x verdict-day
clusters) that excludes 0, its ECE is not higher, and its AUC (pooled and within-site) is no more than AUC_SLACK lower,
and it does so twice in a row, on separate stretches of verdicts each worth at least MIN_EFFECTIVE independent site-days
(one pass of a candidate re-tested every day on overlapping weeks came by chance on 4.3% of days, in 33% of simulated
30-day runs of an equal-skill candidate).
MIN_GAIN = 0.001: on 3 Dec 2026 the out-of-fold Platt calibrator moved Brier by 0.0003 to 0.0007 at five cut dates with
no visible change in the odds; the feature and calibration changes worth making moved it by 0.004 to 0.033.

The engine runs daily() from model.score, at most once per UTC day: the live model's forecast of the last week's
verdicts, and every registered candidate (model.SPECS) judged only on verdicts given after the day it was registered.
Isotonic, the out-of-fold calibrate(), paired_bootstrap() and study() are diagnostics only; the engine never calls them.

Study on a copy of the database:  python -m engine.modeleval <copy-of-index_engine.db> [bootstrap draws] [cut date]
"""
import datetime as dt
import json
import sys
from collections import defaultdict

import numpy as np

from . import config, model
from .google import state_of
from .util import days_since, log, parse_ts

BINS = 10
AUC_SLACK = 0.01
# Products of the model's transformed features (model.vector order): hypotheses tested by study().
INTERACTIONS = [("site_rate", "inl_indexed"), ("near_dup", "log_words"), ("log_age", "in_sitemap"),
                ("is_post", "log_age"), ("site_rate", "log_age"), ("inl_indexed", "log_age"), ("is_post", "site_rate"),
                ("site_rate", "log_bing_impr")]


# ---------------------------------------------------------------- metrics
def brier(y, p):
    y, p = np.asarray(y, float), np.asarray(p, float)
    return float(np.mean((p - y) ** 2)) if len(y) else None


def ece(y, p, bins=BINS):
    """Expected calibration error over equal-width probability bins: sum over bins of share x |mean p - share indexed|.
    Returns (ece, [[lo, hi, n, mean_p, rate], ...])."""
    y, p = np.asarray(y, float), np.asarray(p, float)
    if not len(y):
        return None, []
    idx = np.minimum((p * bins).astype(int), bins - 1)
    out, table = 0.0, []
    for b in range(bins):
        m = idx == b
        n = int(m.sum())
        if not n:
            continue
        mp, rate = float(p[m].mean()), float(y[m].mean())
        out += n / len(y) * abs(mp - rate)
        table.append([b / bins, (b + 1) / bins, n, round(mp, 4), round(rate, 4)])
    return float(out), table


def within_site_auc(y, p, sites, min_class=10):
    """model.cross_validate's within-site AUC: sites with >= min_class of each class, weighted by size."""
    y, p, sites = np.asarray(y), np.asarray(p), np.asarray(sites)
    per, weight = [], []
    for s in sorted(set(sites)):
        m = sites == s
        pos, n = int(y[m].sum()), int(m.sum())
        if pos >= min_class and n - pos >= min_class:
            per.append(model.auc(y[m], p[m]))
            weight.append(n)
    return float(np.average(per, weights=weight)) if per else None


def metrics(y, p, sites):
    e, table = ece(y, p)
    a, w = model.auc(y, p), within_site_auc(y, p, sites)
    return {"n": int(len(y)), "indexed": int(np.sum(y)), "auc": _r(a), "auc_within_site": _r(w), "brier": _r(brier(y, p)),
            "ece": _r(e), "mean_p": _r(float(np.mean(p))) if len(p) else None,
            "rate": _r(float(np.mean(y))) if len(y) else None, "reliability": table}


def _r(v, k=4):
    return round(v, k) if v is not None else None


# ---------------------------------------------------------------- calibration
def _logit(p):
    p = np.clip(np.asarray(p, float), 1e-6, 1 - 1e-6)
    return np.log(p / (1 - p))


def platt_fit(p, y):
    """Logistic regression of the outcome on logit(p): returns (a, b) for p' = sigmoid(a * logit(p) + b)."""
    m = model.fit(_logit(p)[:, None], np.asarray(y, float), l2=1e-3, iters=50)
    a = m["w"][1] / m["sd"][0]
    return float(a), float(m["w"][0] - a * m["mu"][0])


def platt_apply(c, p):
    a, b = c
    return 1.0 / (1.0 + np.exp(-np.clip(a * _logit(p) + b, -30, 30)))


def isotonic_fit(p, y):
    """Pool-adjacent-violators on (p, y): returns (x, fitted) breakpoints for np.interp. Diagnostic only."""
    order = np.argsort(p, kind="mergesort")
    xs, ys = np.asarray(p, float)[order], np.asarray(y, float)[order]
    blocks = []                                     # [sum_y, n, min_x, max_x]
    for x, v in zip(xs, ys):
        blocks.append([v, 1, x, x])
        while len(blocks) > 1 and blocks[-2][0] / blocks[-2][1] >= blocks[-1][0] / blocks[-1][1]:
            s, n, lo, hi = blocks.pop()
            blocks[-1][0] += s
            blocks[-1][1] += n
            blocks[-1][3] = hi
    bx, by = [], []
    for s, n, lo, hi in blocks:
        bx += [lo, hi]
        by += [s / n, s / n]
    return np.array(bx), np.clip(np.array(by), 0.001, 0.999)


def isotonic_apply(c, p):
    return np.interp(np.asarray(p, float), c[0], c[1])


# ---------------------------------------------------------------- bootstraps
def paired_bootstrap(y, p_live, p_cand, B=2000, seed=7):
    """Brier(candidate) - Brier(live) on the same rows, with a 95% percentile interval from B resamples of rows.
    Negative = the candidate is better. Diagnostic only: rows of one Google batch are not independent."""
    y = np.asarray(y, float)
    d = (np.asarray(p_cand) - y) ** 2 - (np.asarray(p_live) - y) ** 2
    rng = np.random.default_rng(seed)
    means = np.empty(B)
    for i in range(0, B, 200):                      # chunks keep memory flat on big test sets
        k = min(200, B - i)
        means[i:i + k] = d[rng.integers(0, len(d), size=(k, len(d)))].mean(1)
    lo, hi = np.percentile(means, [2.5, 97.5])
    return {"diff": float(d.mean()), "lo": float(lo), "hi": float(hi)}


def cluster_bootstrap(y, p_live, p_cand, clusters, B=2000, seed=7):
    """paired_bootstrap resampling whole clusters (site x verdict day: Google answers a site's pages in batches, so rows
    of one batch are not independent)."""
    y = np.asarray(y, float)
    d = (np.asarray(p_cand) - y) ** 2 - (np.asarray(p_live) - y) ** 2
    keys, inv = np.unique(np.asarray(clusters), return_inverse=True)
    sums, ns = np.bincount(inv, weights=d), np.bincount(inv).astype(float)
    rng = np.random.default_rng(seed)
    pick = rng.integers(0, len(keys), size=(B, len(keys)))
    means = sums[pick].sum(1) / ns[pick].sum(1)
    lo, hi = np.percentile(means, [2.5, 97.5])
    return {"diff": float(d.mean()), "lo": float(lo), "hi": float(hi), "clusters": int(len(keys)),
            "effective": _kish(ns)}


def _kish(sizes):
    sizes = np.asarray(sizes, float)
    return float(sizes.sum() ** 2 / (sizes ** 2).sum()) if len(sizes) else 0.0


def effective_clusters(clusters):
    """Kish's effective number of clusters, (sum of sizes)^2 / sum of squared sizes: as many as there are when they are
    equal, far fewer when a few hold most rows (one site with 70% of a week's verdicts: about 14 of 140 site-days)."""
    return _kish(np.unique(np.asarray(clusters), return_counts=True)[1]) if len(clusters) else 0.0


# ---------------------------------------------------------------- the promotion rule
MIN_GAIN = 0.001                     # Brier gain below this is not worth a model change (see the module docstring)
MIN_TEST_ROWS, MIN_TEST_CLASS, MIN_CLUSTERS = 1000, 50, 20
# Site-days count as independent only as far as their sizes allow (Kish): one site with 70% of the verdicts makes 140
# site-days of a week worth about 14. Below MIN_EFFECTIVE the interval is too optimistic and one site's luck decides.
MIN_EFFECTIVE = 20
ONE_SITE = "most of the later verdicts come from one site"      # model._eval_rows flags a waiting candidate by it


def too_small(n, pos, clusters, effective=None, top=None):
    """Why a test of n later verdicts (pos indexed, in `clusters` site-days worth `effective` independent ones; top:
    (site, share) of the largest site) cannot decide yet, or None."""
    if n < MIN_TEST_ROWS or pos < MIN_TEST_CLASS or n - pos < MIN_TEST_CLASS or clusters < MIN_CLUSTERS:
        return (f"not enough later verdicts yet ({n}, {pos} indexed, {clusters} site-days; "
                f"needs {MIN_TEST_ROWS}, {MIN_TEST_CLASS} of each, {MIN_CLUSTERS} site-days)")
    if effective is not None and effective < MIN_EFFECTIVE:
        head = (f"{ONE_SITE} ({top[0]}: {top[1]:.0%}), so one site's luck could decide the test" if top and top[1] > 0.5
                else "the later verdicts come from too few days and sites to count as a fair test")
        return (f"{head}; waiting for more days of verdicts ({effective:.1f} independent site-days so far, "
                f"needs {MIN_EFFECTIVE})")
    return None


def decide(live, cand, boot):
    """The pre-registered rule for one test. boot: cluster_bootstrap() of Brier(candidate) - Brier(live) on the same
    temporal test rows. Returns (passed, reason). daily() promotes only on a second pass on later, separate verdicts."""
    small = too_small(cand["n"], cand["indexed"], boot.get("clusters", MIN_CLUSTERS), boot.get("effective"))
    if small:
        return False, small
    fails = []
    if not (boot["hi"] < 0 and boot["diff"] <= -MIN_GAIN):
        fails.append(f"Brier not lower by {MIN_GAIN} beyond noise (diff {boot['diff']:+.4f}, 95% CI {boot['lo']:+.4f} "
                     f"to {boot['hi']:+.4f})")
    if cand["ece"] > live["ece"]:
        fails.append(f"ECE worse ({cand['ece']:.4f} vs {live['ece']:.4f})")
    for k in ("auc", "auc_within_site"):
        if live.get(k) is not None and (cand.get(k) is None or cand[k] < live[k] - AUC_SLACK):
            fails.append(f"{k} worse by more than {AUC_SLACK} ({cand.get(k)} vs {live[k]})")
    if fails:
        return False, "; ".join(fails)
    return True, (f"Brier {cand['brier']:.4f} vs {live['brier']:.4f} (95% CI of the difference {boot['lo']:+.4f} to "
                  f"{boot['hi']:+.4f}), ECE {cand['ece']:.4f} vs {live['ece']:.4f}, AUC {cand['auc']} vs {live['auc']}")


# ---------------------------------------------------------------- the temporal split
# Google re-inspects a non-indexed page every 7-14 days and an indexed one every 45 (config.REINSPECT_DAYS), and never
# one with Search impressions (google.inspect_due). So the date of a page's LATEST verdict depends on its label, and a
# split on it is biased (measured 3 Dec 2026: borderwise.online's 159 indexed pages kept their 25 Nov verdict, its 393
# unknown ones were re-read on 3 Dec, so that split trained on "all indexed" and tested on "none indexed").
# The forecast split instead fits on what was known at the cut (each page's last verdict before it) and tests on the
# verdicts Google gave after it: pages first judged after the cut ("new") and pages not indexed at the cut that were
# judged again ("transition"). Which pages get a later verdict depends on what was known at the cut, with one exception:
# a page that starts getting Search impressions is never inspected again, so its positive transition had no verdict
# (on 3 Dec 2026, 83 of the 224 pages not re-read after the 26 Nov cut had impressions, against 184 indexed transitions
# that were read). Such a page counts as indexed on the day Google would have looked again (its last verdict + the
# re-inspection interval for its state, config.REINSPECT_DAYS), when that day falls inside the window and inside the
# 16 days the impressions were read over (the engine's latest Search read: perf.gsc_recent_impr, gsc_at).
LABEL = {"indexed": 1.0, "crawled": 0.0, "discovered": 0.0, "unknown": 0.0}
SPLIT_SHARE = 0.40                   # the cut leaves the newest 40% of first verdicts after it
IMPR_SPAN = config.EVIDENCE_DAYS + 2    # Search impressions are read over the 14 days ending 2 days before the read


def impressions(db):
    """{url: when the engine last read Search impressions for it} for pages that had some in that read."""
    try:
        cur = db.execute("SELECT url, gsc_at FROM perf WHERE gsc_recent_impr > 0 AND gsc_at IS NOT NULL")
    except Exception:                   # an older database without the table
        return {}
    return {r[0]: r[1] for r in cur}


def _impr_look(h, read_at, cut, end):
    """The day a page not indexed at its last verdict (all before the cut) would have been looked at again, when its
    Search impressions (read at read_at) stood in for that look inside [cut, end), else None."""
    t_v, state = h[-1]
    due = parse_ts(t_v) + dt.timedelta(days=config.REINSPECT_DAYS.get(state, 10))
    read = parse_ts(read_at)
    if read is None or not (read - dt.timedelta(days=IMPR_SPAN) <= due <= read):
        return None
    at = _ts(due)
    return at if at >= cut and (end is None or at < end) else None


def history(db):
    """{url: [(inspected_at, state), ...]} oldest first."""
    out = defaultdict(list)
    for r in db.execute("SELECT url, inspected_at, coverage FROM gsc_history ORDER BY inspected_at"):
        out[r["url"]].append((r["inspected_at"], state_of(r["coverage"])))
    return out


def cut_date(stamps, share=SPLIT_SHARE):
    """Midnight UTC of the day where the newest `share` of the stamps starts."""
    ts = sorted(stamps)
    return ts[min(len(ts) - 1, int(len(ts) * (1 - share)))][:10]


def forecast_split(recs, hist, cut, end=None, impr=None):
    """train: [(rec, label, at)] each page's last verdict before the cut. test: [(rec, label, at, kind)] each page's last
    verdict in [cut, end) for pages first judged in it (kind "new") or not indexed at the cut ("transition"); impr
    (impressions()): a page not indexed at the cut with no verdict since and Search impressions is a "transition"
    labelled indexed on the day Google would have looked again (_impr_look), when that day is in [cut, end)."""
    cut, end = _ts(cut), (None if end is None else _ts(end))
    train, test = [], []
    for r in recs:
        h = hist.get(r["url"])
        if not h:
            continue                                 # labelled from Search impressions only: no verdict date
        before = [x for x in h if x[0] < cut and x[1] in LABEL]
        after = [x for x in h if x[0] >= cut and (end is None or x[0] < end) and x[1] in LABEL]
        if before:
            train.append((r, LABEL[before[-1][1]], before[-1][0]))
        if after and (not before or before[-1][1] != "indexed"):
            test.append((r, LABEL[after[-1][1]], after[-1][0], "transition" if before else "new"))
        elif (impr and before and before[-1][1] != "indexed" and r["url"] in impr and h[-1] == before[-1]
              and (at := _impr_look(before, impr[r["url"]], cut, end))):
            test.append((r, 1.0, at, "transition"))
    return train, test


def indexed_as_of(hist, cut):
    out = set()
    for url, h in hist.items():
        before = [s for t, s in h if t < cut and s is not None]
        if before and before[-1] == "indexed":
            out.add(url)
    return out


def _link_pairs(db):
    """(src, dst without trailing slash) for every link from a page that serves its own content (model._link_counts'
    join)."""
    cur = db.execute("SELECT l.src, l.dst FROM links l JOIN audits a ON a.url=l.src AND a.status=200 AND a.hops=0")
    cur.row_factory = None
    return [(src, dst.rstrip("/")) for src, dst in cur]


def inl_indexed_as_of(db, idx, pairs=None, sources=None):
    """model._link_counts' third count, with the source pages' labels as of the cut (`idx`) instead of today's.
    `sources` ({dst without trailing slash: set of source pages}, from model.frame(link_sources=...)) or `pairs` (from
    _link_pairs) saves reading the links table again; the result is the same."""
    if sources is not None:
        idx = idx if isinstance(idx, (set, frozenset)) else set(idx)
        return {k: n for k, s in sources.items() if (n := len(s & idx))}
    counts = defaultdict(set)
    for src, dst in (pairs if pairs is not None else _link_pairs(db)):
        if src in idx:
            counts[dst].add(src)
    return {k: len(v) for k, v in counts.items()}


class Spec:
    """A model specification: extra interaction products, age at the verdict, features left out, and a calibrator.
    calib: "" (raw odds), "temporal_platt" (Platt fitted on the week of verdicts before the cut: applied by the caller,
    see temporal_platt) or, diagnostics only, "platt" | "isotonic" fitted out of fold. Every spec is scored with links
    counted from pages indexed at the cut (inl): today's labels would leak verdicts given after it."""
    def __init__(self, name, inter=(), age=False, drop=(), calib="", registered_at=None, extra=(), kind="logistic"):
        self.name, self.inter, self.age, self.drop, self.calib = name, tuple(tuple(x) for x in inter), age, tuple(drop), calib
        self.registered_at, self.extra, self.kind = registered_at, tuple(extra), kind or "logistic"

    def names(self):
        return model.names_of(self.inter, self.extra)

    @classmethod
    def of(cls, name, d):
        """A Spec from a model.SPECS entry."""
        return cls(name, d.get("inter") or (), calib=d.get("calib") or "", registered_at=d.get("registered_at"),
                   extra=d.get("extra") or (), kind=d.get("kind") or "logistic")

    def raw(self):
        """The same model without its calibrator (two specs that differ only in calibration share their fit)."""
        return Spec(self.name + ":raw", self.inter, self.age, self.drop, "", extra=self.extra, kind=self.kind)

    def key(self):
        return (self.inter, self.age, self.drop, self.extra, self.kind)

    def asof(self):
        """Does the spec use features that must be read as of the cut (model.ASOF_EXTRAS)?"""
        return bool(model.ASOF_EXTRAS & set(self.extra))

    def X(self, rows, inl, asof=None, pit=None):
        """asof: model.signals_asof() at the cut, for a spec that uses those features (else today's frame values).
        pit: {"cut": the cut, "feats": model.features_asof(cut)}: the out-of-time evaluation's point-in-time view. Every
        row's time-varying inputs are then read as recorded before the cut (model.pit_raw), and its age is the age at
        the moment it is predicted for: the verdict day for a training row, the cut for a test row (never today)."""
        out = []
        cut = _ts(pit["cut"]) if pit else None
        for row in rows:
            r, at = row[0], row[2]
            raw = r["raw"]
            if pit is not None:
                raw = model.pit_raw(raw, r["url"], pit["feats"])
                if not self.age:
                    when = min(_ts(at), cut) if at else cut
                    raw = dict(raw, age=max(0.0, raw["age"] - (days_since(when) or 0.0)))
            if self.age:
                raw = dict(raw, age=max(0.0, raw["age"] - (days_since(at) or 0.0)))
            if inl is not None:
                raw = dict(raw, inl_indexed=inl.get(r["url"].rstrip("/"), 0))
            if asof is not None:
                raw = dict(raw, **model.signals_of(asof, r["site"], r["url"]))
            out.append(model.vector(raw, self.inter, self.extra))
        return np.array(out, float).reshape(len(rows), len(model.NAMES) + len(self.inter) + len(self.extra))


def _rates(train_sites, train_y, sites, own=None):
    counts = model._site_counts(train_sites, train_y)
    return np.array(model._site_rates(sites, counts, own), float)


def _prep(spec, X, rate):
    X = X.copy()
    X[:, model.NAMES.index("site_rate")] = rate
    for d in spec.drop:
        X[:, model.NAMES.index(d)] = 0.0
    return model.refresh_inter(X, spec.inter)      # products of site_rate follow the rate actually used


def fit_and_score(spec, train, test, inl=None, asof=None, pit=None):
    """Fit on the training rows (site_rate leave-one-out) and score the test rows: a test page that is also a training
    page keeps its leave-one-out rate (as model.frame does in production); a new page gets the training counts.
    Returns (raw odds, or out-of-fold calibrated for the diagnostic "platt" | "isotonic" specs; the fitted model)."""
    ytr = np.array([y for _, y, _ in train])
    s_tr = np.array([r["site"] for r, _, _ in train])
    Xtr = _prep(spec, spec.X(train, inl, asof, pit), _rates(s_tr, ytr, s_tr, ytr))
    m = model.fit_spec(Xtr, ytr, spec.kind, spec.names())
    own = {r["url"]: y for r, y, _ in train}
    counts = model._site_counts(s_tr, ytr)
    rate = []
    for row in test:
        r = row[0]
        i, n = counts.get(r["site"], (0, 0))
        if r["url"] in own:
            i, n = i - own[r["url"]], n - 1
        rate.append(model._site_rate(i, n))
    p = model.predict(m, _prep(spec, spec.X(test, inl, asof, pit), np.array(rate))) if test else np.zeros(0)
    if spec.calib in ("platt", "isotonic"):
        p = calibrate(spec, train, Xtr, ytr, s_tr, p)
    return p, m


def calibrate(spec, train, Xtr, ytr, s_tr, p, k=5):
    """Diagnostic: out-of-fold predictions on the training rows (folds by URL hash, site_rate rebuilt per fold as in
    model.cross_validate), a calibrator fitted on them, applied to p. Platt with a slope <= 0 would invert the ranking:
    then p is returned unchanged."""
    folds = np.array([model._fold(r["url"], k) for r, _, _ in train])
    oof = np.zeros(len(ytr))
    for f in range(k):
        te = folds == f
        a = Xtr[~te].copy()
        b = Xtr[te].copy()
        a[:, 0] = _rates(s_tr[~te], ytr[~te], s_tr[~te], ytr[~te])
        b[:, 0] = _rates(s_tr[~te], ytr[~te], s_tr[te])
        oof[te] = model.predict(model.fit_spec(model.refresh_inter(a, spec.inter), ytr[~te], spec.kind, spec.names()),
                                model.refresh_inter(b, spec.inter))
    if spec.calib == "platt":
        c = platt_fit(oof, ytr)
        return platt_apply(c, p) if c[0] > 0 else p
    return isotonic_apply(isotonic_fit(oof, ytr), p)


def evaluate(spec, train, test, inl=None):
    p, m = fit_and_score(spec, train, test, inl)
    y = np.array([row[1] for row in test])
    s = np.array([row[0]["site"] for row in test])
    kind = np.array([row[3] for row in test])
    out = metrics(y, p, s)
    for k in ("new", "transition"):
        mk = kind == k
        out[k] = {"n": int(mk.sum()), "indexed": int(y[mk].sum()), "auc": _r(model.auc(y[mk], p[mk])),
                  "auc_within_site": _r(within_site_auc(y[mk], p[mk], s[mk], min_class=5)),
                  "brier": _r(brier(y[mk], p[mk])), "mean_p": _r(float(p[mk].mean())) if mk.any() else None,
                  "rate": _r(float(y[mk].mean())) if mk.any() else None}
    return p, y, out


# ---------------------------------------------------------------- temporal calibration and the daily shadow test
WINDOW_DAYS = 7                      # the calibrator's window, and how far back the daily forecast check starts
CAL_MIN_ROWS, CAL_MIN_INDEXED = 500, 30
KEEP_DAYS = 180                      # model_eval rows older than this are deleted


def _ts(x):
    """A cut as the string forecast_split compares with inspected_at: 'YYYY-MM-DD' (midnight UTC) or a UTC timestamp."""
    if isinstance(x, dt.datetime):
        return x.astimezone(dt.timezone.utc).isoformat(timespec="seconds")
    if isinstance(x, dt.date):
        return x.isoformat()
    return str(x)


def _shift(cut, days):
    """cut moved by `days`, in the same form (a date stays a date)."""
    s = _ts(cut)
    t = parse_ts(s) + dt.timedelta(days=days)
    return t.date().isoformat() if len(s) == 10 else _ts(t)


def first_judging_day(registered_at):
    """The first day whose verdicts may judge a spec registered on `registered_at`: the day after. The specs registered
    on 3 Dec 2026 were chosen on data that included that day's verdicts, so judging them on it would be circular."""
    t = parse_ts(registered_at)
    return (t.date() + dt.timedelta(days=1)).isoformat() if t else None


class _Data:
    """What daily() and temporal_platt() compute once per call: splits, link counts as of each cut, raw scores."""
    def __init__(self, db, lab, hist, link_sources=None):
        self.db, self.lab, self.hist, self.sources = db, lab, hist, link_sources
        self.impr = impressions(db)
        self._pairs, self._inl, self._split, self._raw, self._cal, self._asof = None, {}, {}, {}, {}, {}
        self._pit = {}

    def pit(self, cut):
        """The point-in-time view at the cut (Spec.X): inputs recorded before its day."""
        day = model._day(cut)
        if day not in self._pit:
            self._pit[day] = {"cut": cut, "feats": model.features_asof(self.db, day)}
        return self._pit[day]

    def pit_coverage(self, cut, end=None):
        """Share of the split's rows whose time-varying inputs were recorded before the cut (the rest use neutral
        Bing inputs and today's slow-moving inputs). 0.0 until feature snapshots have accumulated."""
        train, test = self.split(cut, end)
        rows = train + test
        feats = self.pit(cut)["feats"]
        return round(sum(1 for r in rows if r[0]["url"] in feats) / len(rows), 3) if rows else 0.0

    def inl(self, cut):
        if cut not in self._inl:
            if self._pairs is None and self.sources is None:
                self._pairs = _link_pairs(self.db)
            self._inl[cut] = inl_indexed_as_of(self.db, indexed_as_of(self.hist, cut), self._pairs, self.sources)
        return self._inl[cut]

    def asof(self, cut):
        """model.signals_asof at the cut: crawl signals as they were known before its day."""
        day = model._day(cut)
        if day not in self._asof:
            self._asof[day] = model.signals_asof(self.db, day)
        return self._asof[day]

    def split(self, cut, end=None):
        key = (cut, end)
        if key not in self._split:
            self._split[key] = forecast_split(self.lab, self.hist, cut, end, self.impr)
        return self._split[key]

    def raw(self, spec, cut, end=None):
        """Raw odds of spec (fitted before the cut) for the split's test rows."""
        key = (spec.key(), cut, end)
        if key not in self._raw:
            train, test = self.split(cut, end)
            asof = self.asof(cut) if spec.asof() else None
            self._raw[key] = (fit_and_score(spec.raw(), train, test, self.inl(cut), asof, self.pit(cut))[0] if train and test
                              else np.zeros(len(test)))
        return self._raw[key]

    def calibrator(self, spec, end):
        key = (spec.key(), _ts(end))
        if key not in self._cal:
            self._cal[key] = temporal_platt(self.db, self.lab, self.hist, spec, end, data=self)
        return self._cal[key]


def temporal_platt(db, lab, hist, spec, end, days=WINDOW_DAYS, data=None):
    """A Platt calibrator for spec fitted on the forecasts of the window [end - days, end): the spec fitted on what was
    known at the window's start, scored on the verdicts Google gave in it. {a, b, from, to, n, indexed}, or None unless
    the window has >= 500 verdicts with >= 30 indexed and the slope a > 0 (a <= 0 would invert the ranking)."""
    data = data or _Data(db, lab, hist)
    end_s = _ts(end)
    start = _shift(end_s, -days)
    train, test = data.split(start, end_s)
    y = np.array([row[1] for row in test])
    if len(test) < CAL_MIN_ROWS or y.sum() < CAL_MIN_INDEXED or not train:
        return None
    a, b = platt_fit(data.raw(spec, start, end_s), y)
    if not a > 0:
        return None
    return {"a": round(a, 6), "b": round(b, 6), "from": start[:10], "to": end_s[:10], "n": int(len(test)),
            "indexed": int(y.sum())}


def apply_calibrator(cal, p):
    """p through a temporal_platt calibrator dict (None: p unchanged)."""
    return platt_apply((cal["a"], cal["b"]), p) if cal else p


def _scored(data, spec, cut, end, live=False):
    """(odds, calibrator) of spec on the split [cut, end), as the spec would have forecast them: raw odds, through the
    calibrator fitted on the week before the cut for a calibrated spec. A calibrated candidate without a calibrator is
    (None, None); the live model then falls back to its raw odds, as score() does."""
    p = data.raw(spec, cut, end)
    if spec.calib != "temporal_platt":
        return p, None
    cal = data.calibrator(spec, cut)
    if cal is None:
        return (p, None) if live else (None, None)
    return apply_calibrator(cal, p), cal


def _summary(y, p, sites, test):
    m = metrics(y, p, sites)
    kinds = np.array([row[3] for row in test])
    tr = kinds == "transition"
    return {"n": m["n"], "indexed": m["indexed"], "brier": m["brier"], "ece": m["ece"], "auc": m["auc"],
            "auc_within_site": m["auc_within_site"], "transition_auc": _r(model.auc(y[tr], p[tr])) if tr.any() else None}


def _row(stamp, spec, role, cut, n_train, test, m=None, boot=None, decision=None, reason=None, cal=None, clusters=None):
    m = m or {}
    return (stamp, spec, role, None, cut, n_train, len(test), int(sum(r[1] for r in test)), clusters,
            m.get("brier"), m.get("ece"), m.get("auc"), m.get("auc_within_site"), m.get("transition_auc"),
            _r((boot or {}).get("diff"), 5), _r((boot or {}).get("lo"), 5), _r((boot or {}).get("hi"), 5),
            decision, reason, json.dumps(cal) if cal else None)


PASSES = ("confirming", "passed_needs_owner")                 # a candidate's test that passed decide()
DECIDED = PASSES + ("rejected", "promoted")                    # a test that closed its stretch of verdicts


def last_decided(db, spec, since=None):
    """(evaluated_at, decision) of the spec's latest decided test under its current registration and against the model
    that is live now (evaluated after `since`, when it went live), or None."""
    q = (f"SELECT evaluated_at, decision FROM model_eval WHERE spec=? AND role='candidate' AND registered_at IS ? "
         f"AND decision IN ({','.join('?' * len(DECIDED))})")
    args = [spec.name, spec.registered_at, *DECIDED]
    if since:
        q, args = q + " AND evaluated_at > ?", args + [_ts(since)]
    row = db.execute(q + " ORDER BY evaluated_at DESC LIMIT 1", args).fetchone()
    return (row[0], row[1]) if row else None


def judge(ok, why, passed_before, calibrated, cut, end):
    """(decision, reason) of a test that was big enough. A candidate replaces the live model only when it passes twice
    in a row, on separate stretches of verdicts: one pass of several candidates re-tested every day happens by chance
    far more often than the rule's nominal 2.5%."""
    if not ok:
        return "rejected", why
    if not passed_before:
        return "confirming", (f"passed on the verdicts from {cut[:10]} to {end[:10]}: {why}. It must pass again on the "
                              "verdicts after these before it can replace the live model")
    if calibrated and not model.AUTO_PROMOTE_CALIBRATED:
        return "passed_needs_owner", (f"passed twice, the second time on the verdicts from {cut[:10]}: {why}. Calibrated "
                                      "odds mean something new, so it waits for the owner's approval")
    return "passed", f"passed twice, the second time on the verdicts from {cut[:10]}: {why}"


def evaluated_today(db, now):
    day = now.astimezone(dt.timezone.utc).date()
    return db.execute("SELECT 1 FROM model_eval WHERE evaluated_at >= ? AND evaluated_at < ? LIMIT 1",
                      (day.isoformat(), (day + dt.timedelta(days=1)).isoformat())).fetchone() is not None


def daily(db, lab, live_name, specs, now=None, B=2000, since=None, link_sources=None):
    """The daily shadow test. None when model_eval already has a row for today (UTC). Otherwise:
      * the live model's forecast of the verdicts Google gave since midnight UTC WINDOW_DAYS ago, against a constant
        at the training base rate (one 'baseline' row per cut);
      * every other registered spec (base-v1 too when it is not live, so a demotion is possible), judged in separate
        stretches of verdicts: a stretch starts at the latest of the day after its registration, `since` (when the
        live model went live) and the end of its last decided test (last_decided), and grows day by day until it is
        big enough (too_small: rows, both classes, site-days and their effective number). Then decide() rules once
        and the stretch closes: 'rejected', 'confirming' on a first pass, and only on a second pass in a row
        'passed_needs_owner' for a calibrated spec while model.AUTO_PROMOTE_CALIBRATED is False, else 'promoted' (of
        several, the lowest Brier). The same rows score the live model and the candidate; a calibrated spec uses the
        calibrator fitted on [cut - 7d, cut);
      * the live calibrator fitted on the last 7 days (for the spec that is live after this test), if it has one.
    `link_sources`: the link sources model.frame read (model.score passes them), so the links table is read once.
    Writes the model_eval rows, deletes rows older than KEEP_DAYS and returns {evaluated_at, live, candidates, promote,
    promote_reason, calibrator}."""
    now = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    if evaluated_today(db, now):
        return None
    stamp = end = _ts(now)                         # verdicts up to now: the same rows on every machine
    reg = {name: Spec.of(name, d) for name, d in specs.items()}
    live = reg[live_name]
    data = _Data(db, lab, history(db), link_sources)
    week_ago = (now.date() - dt.timedelta(days=WINDOW_DAYS)).isoformat()
    rows, baselines = [], {}

    def baseline(cut):
        """Brier and ECE of a constant at the training base rate, on the cut's test rows (one row per cut)."""
        if cut not in baselines:
            train, test = data.split(cut, end)
            y = np.array([r[1] for r in test])
            rate = float(np.mean([r[1] for r in train])) if train else None
            out = None
            if len(test) and rate is not None:
                const = np.full(len(y), rate)
                out = {"brier": _r(brier(y, const)), "ece": _r(ece(y, const)[0]), "rate": _r(rate)}
                rows.append(_row(stamp, "baseline" if cut == week_ago else f"baseline@{cut}", "baseline", cut, len(train),
                                 test, out, decision="baseline",
                                 reason=f"one constant {rate:.4f} for every page of every site (the share of all "
                                        "training pages indexed before the cut)"))
            baselines[cut] = out
        return baselines[cut]

    # 1. the live model's forecast of the last week
    train, test = data.split(week_ago, end)
    live_m = None
    if train or test:
        log(f"[model] out-of-time evaluation at {week_ago}: point-in-time input coverage "
            f"{data.pit_coverage(week_ago, end):.0%} (pages without a snapshot before the cut read Bing demand as none)")
    if train and test:
        p, _ = _scored(data, live, week_ago, end, live=True)
        y = np.array([r[1] for r in test])
        live_m = _summary(y, p, np.array([r[0]["site"] for r in test]), test)
    base = baseline(week_ago) if test else None
    clusters = len({(r[0]["site"], r[2][:10]) for r in test})
    live_out = dict(live_m or {"n": len(test), "indexed": int(sum(r[1] for r in test))}, name=live_name, cut=week_ago,
                    clusters=clusters, base_rate_brier=(base or {}).get("brier"))
    live_out["skill"] = (_r(1 - live_out["brier"] / base["brier"]) if live_m and base and base.get("brier") else None)

    # 2. the candidates
    cands = []
    for name, spec in reg.items():
        if name == live_name:
            continue
        prior = last_decided(db, spec, since)
        starts = [x for x in (first_judging_day(spec.registered_at), _ts(since) if since else None, prior and prior[0]) if x]
        cut = max(starts) if starts else week_ago
        passed_before = bool(prior and prior[1] in PASSES)
        train, test = data.split(cut, end)
        y = np.array([r[1] for r in test])
        sites = np.array([r[0]["site"] for r in test])
        cl = np.array([f"{r[0]['site']}|{r[2][:10]}" for r in test])
        c = {"name": name, "registered_at": spec.registered_at, "cut": cut, "n": len(test), "indexed": int(y.sum()),
             "clusters": int(len(set(cl.tolist()))), "effective": round(effective_clusters(cl), 1), "brier": None,
             "ece": None, "auc": None, "auc_within_site": None, "transition_auc": None, "diff": None, "lo": None, "hi": None,
             "calibrator": None, "n_train": len(train)}
        top = None
        if len(test):
            u, k = np.unique(sites, return_counts=True)
            top = (str(u[k.argmax()]), float(k.max() / k.sum()))
        small = (too_small(c["n"], c["indexed"], c["clusters"], c["effective"], top) if train
                 else "no verdicts before the cut to learn from")
        if small:
            if passed_before:
                small = (f"passed on the verdicts up to {prior[0][:10]}; waiting for enough later verdicts to check it "
                         f"again: {small}")
            c.update(decision="waiting", reason=small)
            cands.append(c)
            continue
        p_live, _ = _scored(data, live, cut, end, live=True)
        p_cand, cal = _scored(data, spec, cut, end)
        if p_cand is None:
            c.update(decision="waiting", reason="not enough verdicts in the week before the cut to calibrate it "
                                                f"(needs {CAL_MIN_ROWS}, {CAL_MIN_INDEXED} indexed)")
            cands.append(c)
            continue
        m_live, m_cand = _summary(y, p_live, sites, test), _summary(y, p_cand, sites, test)
        boot = cluster_bootstrap(y, p_live, p_cand, cl, B=B)
        ok, why = decide(m_live, m_cand, boot)
        c.update({k: m_cand[k] for k in ("brier", "ece", "auc", "auc_within_site", "transition_auc")},
                 diff=_r(boot["diff"], 5), lo=_r(boot["lo"], 5), hi=_r(boot["hi"], 5), calibrator=cal,
                 live_brier=m_live["brier"], boot=boot)
        decision, reason = judge(ok, why, passed_before, spec.calib, cut, end)
        c.update(decision=decision, reason=reason)
        baseline(cut)
        cands.append(c)
    passing = sorted((c for c in cands if c["decision"] == "passed"), key=lambda c: (c["brier"], c["name"]))
    promote = passing[0] if passing else None
    for c in passing:
        if c is promote:
            c["decision"] = "promoted"
        else:
            c.update(decision="rejected", reason=f"passed, but {promote['name']} forecast better "
                                                 f"(Brier {promote['brier']:.4f} vs {c['brier']:.4f})")

    # 3. the calibrator for today's odds, of the spec that is live after this test
    now_live = reg[promote["name"]] if promote else live
    calibrator = data.calibrator(now_live, now) if now_live.calib == "temporal_platt" else None

    rows.insert(0, _row(stamp, live_name, "live", week_ago, len(data.split(week_ago, end)[0]), data.split(week_ago, end)[1],
                        live_m, decision="live", reason=None if live_m else "no later verdicts to check yet",
                        cal=calibrator, clusters=clusters))
    for c in cands:
        test = data.split(c["cut"], end)[1]
        rows.append(_row(stamp, c["name"], "candidate", c["cut"], c["n_train"], test, c, c.get("boot"),
                         decision=c["decision"], reason=c["reason"], cal=c["calibrator"], clusters=c["clusters"]))
    rows = [r[:3] + ((reg[r[1]].registered_at if r[1] in reg else None),) + r[4:] for r in rows]
    db.executemany("INSERT OR REPLACE INTO model_eval(evaluated_at, spec, role, registered_at, cut, n_train, n_test, "
                   "test_indexed, clusters, brier, ece, auc, auc_within, transition_auc, diff, diff_lo, diff_hi, decision, "
                   "reason, calib) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    db.execute("DELETE FROM model_eval WHERE evaluated_at < ?", (_ts(now - dt.timedelta(days=KEEP_DAYS)),))
    db.commit()
    for c in cands:
        c.pop("boot", None)
        c.pop("n_train", None)
    return {"evaluated_at": stamp, "live": live_out, "candidates": cands,
            "promote": promote["name"] if promote else None, "promote_reason": promote["reason"] if promote else None,
            "calibrator": calibrator}


# ---------------------------------------------------------------- the study (diagnostic)
def study(db, B=2000, out=print, cut=None):
    src = {}
    recs = model.frame(db, link_sources=src)
    lab_all = [r for r in recs if r["bucket"] in model.POS | model.NEG]
    y_all = np.array([1.0 if r["bucket"] in model.POS else 0.0 for r in lab_all])
    sites_all = np.array([r["site"] for r in lab_all])
    res = {"labelled": len(lab_all), "indexed": int(y_all.sum()), "class_balance": _r(float(y_all.mean()))}

    # 1. the live model as it reports itself (random 5-fold by URL hash), plus Brier / ECE of the same out-of-fold odds
    X0 = np.array([model.vector(r["raw"]) for r in lab_all])
    folds = np.array([model._fold(r["url"]) for r in lab_all])
    oof = np.zeros(len(y_all))
    for f in range(5):
        te = folds == f
        a, b = X0[~te].copy(), X0[te].copy()
        a[:, 0] = _rates(sites_all[~te], y_all[~te], sites_all[~te], y_all[~te])
        b[:, 0] = _rates(sites_all[~te], y_all[~te], sites_all[te])
        oof[te] = model.predict(model.fit(a, y_all[~te]), b)
    res["random_cv"] = metrics(y_all, oof, sites_all)
    res["random_cv"]["reported_auc"] = model.cross_validate(X0, y_all, sites_all, folds)

    # 2. the forecast split
    hist = history(db)
    cut = cut or cut_date([hist[r["url"]][0][0] for r in lab_all if hist.get(r["url"])])
    impr = impressions(db)
    train, test = forecast_split(lab_all, hist, cut, impr=impr)
    inl = inl_indexed_as_of(db, indexed_as_of(hist, cut), sources=src)
    yte = np.array([row[1] for row in test])
    ste = np.array([row[0]["site"] for row in test])
    res["split"] = {"cut": cut, "train": len(train), "train_indexed": int(sum(y for _, y, _ in train)),
                    "test": len(test), "test_indexed": int(yte.sum()),
                    "test_sites": {s: [int((ste == s).sum()), int(yte[ste == s].sum())] for s in sorted(set(ste))},
                    "no_verdict_date": sum(1 for r in lab_all if not hist.get(r["url"]))}

    days = np.array([row[2][:10] for row in test])
    clusters = np.char.add(np.char.add(ste.astype(str), "|"), days.astype(str))
    # the live model scored with today's link labels (what a naive temporal test would do) vs labels as of the cut
    p_look, y, look = evaluate(Spec("live"), train, test, None)
    p_live, _, live = evaluate(Spec("live"), train, test, inl)
    res["live_with_lookahead_links"] = {k: look[k] for k in ("auc", "auc_within_site", "brier", "ece")}
    res["live"] = live
    ytr = np.array([y_ for _, y_, _ in train])
    base = np.full(len(y), ytr.mean())
    res["baseline_base_rate"] = {"brier": _r(brier(y, base)), "ece": _r(ece(y, base)[0])}
    srate = fit_and_score(Spec("site_only", drop=tuple(n for n in model.NAMES if n != "site_rate")), train, test, inl)[0]
    res["baseline_site_rate_only"] = {k: metrics(y, srate, ste)[k] for k in ("auc", "auc_within_site", "brier", "ece")}

    # 3. probes: what each feature contributes to the forecast
    probes = {}
    for spec in (Spec("age_at_verdict", age=True), Spec("no_bing", drop=("log_bing_impr", "bing_click")),
                 Spec("no_age", drop=("log_age",)), Spec("no_site_rate", drop=("site_rate",)),
                 Spec("no_inl_indexed", drop=("inl_indexed",)), Spec("no_is_post", drop=("is_post",)),
                 Spec("no_in_sitemap", drop=("in_sitemap",)), Spec("no_words", drop=("log_words",))):
        m = evaluate(spec, train, test, inl)[2]
        probes[spec.name] = {"auc": m["auc"], "auc_within_site": m["auc_within_site"], "brier": m["brier"], "ece": m["ece"],
                             "transition_auc": m["transition"]["auc"], "new_auc": m["new"]["auc"]}
    res["probes"] = probes

    # 4. interactions chosen before looking at the test: forward selection on an inner forecast split ending at the cut
    inner_cut = (parse_ts(cut) - dt.timedelta(days=7)).date().isoformat()
    itrain, itest = forecast_split(lab_all, hist, inner_cut, end=cut, impr=impr)
    inl_in = inl_indexed_as_of(db, indexed_as_of(hist, inner_cut), sources=src)

    def inner(inter):
        p, y_, _ = evaluate(Spec("x", inter), itrain, itest, inl_in)
        return brier(y_, p)

    chosen, best = [], inner(())
    res["inner"] = {"cut": inner_cut, "train": len(itrain), "test": len(itest),
                    "test_indexed": int(sum(r[1] for r in itest)), "base_brier": _r(best), "steps": []}
    while True:
        trial = [(inner(tuple(chosen + [c])), c) for c in INTERACTIONS if c not in chosen]
        if not trial:
            break
        b, c = min(trial)
        res["inner"]["steps"].append({"add": "x".join(c), "brier": _r(b)})
        if b > best - 0.0005:                        # stop when the gain is below half a thousandth
            break
        chosen.append(c)
        best = b
    res["chosen"] = ["x".join(c) for c in chosen]
    alone = {}                                       # diagnostic only: the selection did not look at this
    for c in INTERACTIONS:
        m = evaluate(Spec("x", (c,)), train, test, inl)[2]
        alone["x".join(c)] = {"auc": m["auc"], "auc_within_site": m["auc_within_site"], "brier": m["brier"], "ece": m["ece"],
                              "transition_auc": m["transition"]["auc"], "new_auc": m["new"]["auc"],
                              "d_brier_vs_live": _r(m["brier"] - live["brier"], 5)}
    res["interaction_alone"] = alone

    # temporal calibration: a calibrator fitted on the inner split's forecasts (fit at the inner cut, verdicts up to the
    # cut), applied to the live forecasts at the cut
    p_in, y_in, _ = evaluate(Spec("live"), itrain, itest, inl_in)
    tpl = platt_fit(p_in, y_in)
    tiso = isotonic_fit(p_in, y_in)
    shift = float(np.log(y_in.mean() / (1 - y_in.mean())) - np.log(p_in.mean() / (1 - p_in.mean())))
    temporal_cal = {"platt": [round(tpl[0], 4), round(tpl[1], 4)], "intercept_shift": round(shift, 4)}
    for name, p in (("temporal_platt", platt_apply(tpl, p_live) if tpl[0] > 0 else p_live),
                    ("temporal_isotonic", isotonic_apply(tiso, p_live)),
                    ("temporal_intercept", platt_apply((1.0, shift), p_live))):
        m = metrics(y, p, ste)
        cb = cluster_bootstrap(y, p_live, p, clusters, B=B)
        temporal_cal[name] = {"brier": m["brier"], "ece": m["ece"], "auc": m["auc"], "mean_p": m["mean_p"],
                              "cluster_boot": {k: round(v, 5) for k, v in cb.items()}}
    res["temporal_calibration"] = temporal_cal

    # 5. shadow test: candidates against the live model on the same rows, pre-registered rule, two bootstraps
    ipa = [("is_post", "log_age")]
    nob = ("log_bing_impr", "bing_click")
    cands = [Spec("live_platt", calib="platt"), Spec("live_isotonic", calib="isotonic"),
             Spec("age_at_verdict", age=True), Spec("no_bing", drop=nob),
             Spec("inner_chosen", chosen), Spec("inner_chosen_platt", chosen, calib="platt"),
             Spec("all_interactions", INTERACTIONS),
             Spec("is_post_x_age", ipa), Spec("is_post_x_age_platt", ipa, calib="platt"),
             Spec("is_post_x_age_no_bing", ipa, drop=nob)]
    shadow = {}
    tcands = []
    for spec in (Spec("live"), Spec("is_post_x_age", ipa), Spec("inner_chosen", chosen), Spec("no_bing", drop=nob)):
        tcands.append((spec.name + "+temporal_platt", spec))
    preds = {}
    for name, spec in tcands:                          # calibrator: this spec's own forecasts of the inner window
        p_in, y_in, _ = evaluate(spec, itrain, itest, inl_in)
        c = platt_fit(p_in, y_in)
        preds[name] = (spec, c)
    kind = np.array([row[3] for row in test])
    for spec in cands + [n for n, _ in tcands]:
        if isinstance(spec, str):
            base_spec, c = preds[spec]
            p, _, m0 = evaluate(base_spec, train, test, inl)
            p = platt_apply(c, p) if c[0] > 0 else p
            m = metrics(y, p, ste)
            m["transition"] = {"auc": _r(model.auc(y[kind == "transition"], p[kind == "transition"])),
                               "mean_p": _r(float(p[kind == "transition"].mean()))}
            m["new"] = {"auc": _r(model.auc(y[kind == "new"], p[kind == "new"]))}
            spec = Spec(spec)
        else:
            p, _, m = evaluate(spec, train, test, inl)
        boot = paired_bootstrap(y, p_live, p, B=B)
        cboot = cluster_bootstrap(y, p_live, p, clusters, B=B)
        ok, why = decide(live, m, boot)
        ok_c, why_c = decide(live, m, cboot)
        shadow[spec.name] = {"brier": m["brier"], "ece": m["ece"], "auc": m["auc"], "auc_within_site": m["auc_within_site"],
                             "transition_auc": m["transition"]["auc"], "new_auc": m["new"]["auc"], "mean_p": m["mean_p"],
                             "transition_mean_p": m["transition"]["mean_p"], "rate": m["rate"],
                             "skill_vs_base_rate": _r(1 - m["brier"] / res["baseline_base_rate"]["brier"]),
                             "boot": {k: round(v, 5) for k, v in boot.items()},
                             "cluster_boot": {k: round(v, 5) for k, v in cboot.items()},
                             "promote_row_boot": ok, "promote_cluster_boot": ok_c, "reason_cluster": why_c}
    res["shadow"] = shadow
    out(json.dumps(res, indent=1, default=str))
    return res


# ---------------------------------------------------------------- one-off out-of-time check (read-only)
def backtest(db, cut, names=None, base=None, now=None, B=2000, out=print):
    """Each registered spec in `names` (default: all but `base`) against `base` (default: the live spec) on the verdicts
    Google gave from `cut` to now, fitted on what was known before the cut, scored by the same rule daily() uses
    (decide on the cluster bootstrap). Writes nothing: daily() alone decides promotions. Returns {name: result}."""
    from . import store
    now = (now or dt.datetime.now(dt.timezone.utc)).astimezone(dt.timezone.utc)
    live = store.get_meta(db, model.LIVE_META)
    base = base or (live.get("spec") if live.get("spec") in model.SPECS else model.DEFAULT_SPEC)
    recs = model.frame(db, link_sources=(src := {}))
    lab = [r for r in recs if r["bucket"] in model.POS | model.NEG]
    data = _Data(db, lab, history(db), src)
    end = _ts(now)
    train, test = data.split(cut, end)
    y = np.array([r[1] for r in test])
    sites = np.array([r[0]["site"] for r in test])
    cl = np.array([f"{r[0]['site']}|{r[2][:10]}" for r in test])
    res = {"cut": str(cut)[:10], "end": end[:19], "base": base, "n_train": len(train), "n_test": len(test),
           "indexed": int(y.sum()), "specs": {}}
    if not len(test) or not train:
        out(json.dumps(dict(res, error="no training or test rows for this cut"), indent=1))
        return res
    p_base, _ = _scored(data, Spec.of(base, model.SPECS[base]), cut, end, live=True)
    m_base = metrics(y, p_base, sites)
    res["base_metrics"] = {k: v for k, v in m_base.items() if k != "reliability"}
    for name in names or [n for n in model.SPECS if n != base]:
        spec = Spec.of(name, model.SPECS[name])
        p, _ = _scored(data, spec, cut, end)
        if p is None:
            res["specs"][name] = {"error": "calibrated spec without a calibrator for this cut"}
            continue
        m = metrics(y, p, sites)
        boot = cluster_bootstrap(y, p_base, p, cl, B=B)
        ok, why = decide(m_base, m, boot)
        res["specs"][name] = {**{k: v for k, v in m.items() if k != "reliability"},
                              "brier_diff": round(boot["diff"], 5), "lo": round(boot["lo"], 5), "hi": round(boot["hi"], 5),
                              "passes_rule": ok, "reason": why}
        if spec.asof():
            sig = data.asof(cut)
            res["specs"][name]["crawl_covered_sites"] = sorted(sig["covered"])
            res["specs"][name]["inbound_sites"] = sorted(sig["inbound"])
    out(json.dumps(res, indent=1))
    return res


def _main(argv):
    from pathlib import Path
    from . import store
    if len(argv) > 1 and argv[1] == "backtest":     # python -m engine.modeleval backtest out/ie.db 2026-11-25 [spec ...]
        backtest(store.connect(Path(argv[2])), argv[3], argv[4:] or None)
        return
    study(store.connect(Path(argv[1])), B=int(argv[2]) if len(argv) > 2 else 2000, cut=argv[3] if len(argv) > 3 else None)


if __name__ == "__main__":
    _main(sys.argv)
