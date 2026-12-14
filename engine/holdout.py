# -*- coding: utf-8 -*-
"""Randomized holdout: a true control group for the engine's links and cleanups.

engine/results.py compares a linked page with similar pages that got no link. That is observational: the engine chose
which pages to link, so its picks may differ from the controls in ways the data does not show. Here the choice is
taken out of the engine's hands. When a page first becomes eligible for a kind of change (a link proposal can be made
for it; a post has scaffolding to cut), a hash of (kind, site, URL) puts it in one of two arms, once and for good:

  * hold (HOLDOUT_PCT of pages, 10% by default): no change of that kind for HOLD_DAYS days;
  * treat: proposed (and applied, under the autopilot or after approval) as usual.

The hash is fixed, so the assignment does not depend on anything the engine knows about the page, and it never moves
a page between arms. After HOLD_DAYS a held page is released and treated like any other. The outcome is measured per
arm for pages that were not in Google's index when they were enrolled: the share Google indexed within OUTCOME_DAYS.
Because some treat-arm pages wait for approval or a daily cap, the comparison is "offered the change" against "held
back" (intention to treat): if anything it understates the effect of the change itself.

The outcome is read the way the action ledger reads it (engine/ledger.py): Google's verdict at its first inspection
after since + OUTCOME_DAYS, so pages inspected more often do not get more chances. Pages that already had a change
before they were enrolled are left out of both arms (excluded_pretreated). Compliance is the share of each arm's pages
that actually got the change within OUTCOME_DAYS; the effect on pages that got it (CACE) is the difference between the
arms divided by the difference in compliance, given only when that difference is at least MIN_COMPLIANCE: below it the
interval is too wide to say anything. The compliance in that ratio is the one of the measured pages (compliance_measured,
published next to the compliance of every enrolled page). An effect on a share cannot exceed 100 points: a CACE beyond
that means an assumption of the comparison fails (for example, getting the change depends on how the page would have
done), so it is not given; one whose 90% range reaches beyond is given but not used. A result is 'ready' (it can set the
link ranking) only with a CACE and no such reason.
"""
import datetime as dt
import hashlib
import math
import zlib
from collections import defaultdict

import numpy as np

from . import config
from .util import norm, now_iso, parse_ts

HOLD_DAYS = 31
OUTCOME_DAYS = 30
MIN_ARM = 15                   # pages measured in the smaller arm before the result counts
MIN_COMPLIANCE = 0.2           # treat-minus-hold share of pages that got the change, below which no CACE is given
MIN_OUTCOME_COVERAGE = 0.80    # conservative initial policy; validate on real experiment histories
MAX_COVERAGE_GAP = 0.10        # differential observation between arms can bias complete-case outcomes
BOOT = 2000
NOT_INDEXED = ("crawled", "discovered", "unknown")


BUCKET_STATE = {"INDEXED": "indexed", "CRAWLED_NOT_INDEXED": "crawled", "DISCOVERED_NOT_INDEXED": "discovered",
                "UNKNOWN_TO_GOOGLE": "unknown"}


def states(buckets, urls):
    """{url: Google state} from the triage buckets, for assign()."""
    return {u: BUCKET_STATE.get((buckets.get(u) or (None,))[0]) for u in urls}


def arm(kind, site, url, pct):
    """'hold' or 'treat' from a fixed hash: pure, the same answer on every run and every PC."""
    h = int(hashlib.sha1(f"holdout|{kind}|{site}|{norm(url)}".encode()).hexdigest()[:8], 16) % 100
    return "hold" if h < pct else "treat"


def assign(db, kind, site, urls, states=None, pct=None, now=None, enrol=True):
    """Enrol pages seen eligible for the first time, and return the ones held back right now.
    states: {url: Google state when enrolled ('indexed', 'crawled', 'discovered', 'unknown' or None)}.
    enrol=False enrols nothing: it only returns which of the pages an earlier run holds back right now."""
    pct = config.HOLDOUT_PCT if pct is None else pct
    now = now or dt.datetime.now(dt.timezone.utc)
    urls = list(dict.fromkeys(urls))
    if not urls:
        return set()
    have = {}
    for i in range(0, len(urls), 500):
        chunk = urls[i:i + 500]
        q = ",".join("?" * len(chunk))
        for r in db.execute(f"SELECT url, arm, since FROM experiment WHERE kind=? AND url IN ({q})", (kind, *chunk)):
            have[r["url"]] = (r["arm"], r["since"])
    held = set()
    stamp = now.isoformat(timespec="seconds")
    for u in urls:
        if u in have:
            a, since = have[u]
        else:
            if pct <= 0 or not enrol:
                continue                                    # holdout switched off, or only reading: nothing is enrolled
            a, since = arm(kind, site, u, pct), stamp
            db.execute("INSERT OR IGNORE INTO experiment(kind, site, url, arm, since, state) VALUES(?,?,?,?,?,?)",
                       (kind, site, u, a, since, (states or {}).get(u)))
        t = parse_ts(since)
        if a == "hold" and t and (now - t).days < HOLD_DAYS:
            held.add(u)
    return held


def _z_p(x1, n1, x2, n2):
    """Two-sided p-value of a two-proportion z-test (pooled). None when it cannot be computed."""
    if not n1 or not n2:
        return None
    p = (x1 + x2) / (n1 + n2)
    se = math.sqrt(p * (1 - p) * (1 / n1 + 1 / n2))
    if se == 0:
        return 1.0
    z = abs(x1 / n1 - x2 / n2) / se
    return round(math.erfc(z / math.sqrt(2)), 4)


def _changes(db):
    """{url: [(time, ledger kind)]}: every change the engine or the owner made, from the op tables and the ledger."""
    from .ledger import _all, _ops
    out, seen = defaultdict(list), set()
    for o in _ops(db):
        seen.add(o["id"])
        out[o["url"]].append((o["t"], o["kind"]))
    for r in _all(db, "SELECT id, url, kind, executed_at FROM action_ledger"):
        t = parse_ts(r["executed_at"])
        if r["id"] not in seen and t:
            out[r["url"]].append((t, r["kind"]))
    return out


def _pick(sorted_vals, q):
    return round(float(sorted_vals[min(len(sorted_vals) - 1, int(q * len(sorted_vals)))]), 4)


def effects(treat, hold, key, B=BOOT):
    """(itt_ci, cace, cace_ci, cace_reason) from [(indexed 0/1, got the change 0/1)] per arm. 90% intervals by
    resampling each arm on its own (seeded by crc32(key)). A CACE beyond +-1 is impossible for a share: none is given;
    an interval reaching beyond +-1 comes with a reason, so the result is not ready."""
    if not treat or not hold:
        return None, None, None, "not measured yet"
    T, H = np.asarray(treat, float), np.asarray(hold, float)
    itt, comp = T[:, 0].mean() - H[:, 0].mean(), T[:, 1].mean() - H[:, 1].mean()
    rng = np.random.default_rng(zlib.crc32(key.encode()))
    ti, hi = rng.integers(0, len(T), (B, len(T))), rng.integers(0, len(H), (B, len(H)))
    itt_b = T[:, 0][ti].mean(1) - H[:, 0][hi].mean(1)
    itt_ci = [_pick(np.sort(itt_b), 0.05), _pick(np.sort(itt_b), 0.95)]
    if comp < MIN_COMPLIANCE:
        return itt_ci, None, None, "too few offered pages got the change"
    if abs(itt) > comp:
        return itt_ci, None, None, (f"the two groups differ by {itt * 100:+.0f} points, more than the change could explain "
                                    f"when only {comp:.0%} more of the offered pages got it, so the comparison is not used")
    comp_b = T[:, 1][ti].mean(1) - H[:, 1][hi].mean(1)
    ok = np.abs(comp_b) > 1e-9
    cace_b = np.sort(itt_b[ok] / comp_b[ok])
    ci = [_pick(cace_b, 0.05), _pick(cace_b, 0.95)]
    why = "its 90% range is still too wide to use" if ci[0] < -1 or ci[1] > 1 else None
    return itt_ci, round(float(itt / comp), 3), ci, why


def observation_quality(t, h, mature_t, mature_h):
    """Complete-case coverage and worst-case ITT bounds without treating missing URLs as unindexed."""
    nt, nh = len(t), len(h)
    it, ih = sum(y for y, _ in t), sum(y for y, _ in h)
    observed = {"treat": nt / mature_t if mature_t else None, "hold": nh / mature_h if mature_h else None}
    bounds = None
    reason = None
    if not mature_t or not mature_h:
        reason = "both arms need mature outcomes"
    else:
        bounds = [round(it / mature_t - (ih + mature_h - nh) / mature_h, 4),
                  round((it + mature_t - nt) / mature_t - ih / mature_h, 4)]
        if min(observed.values()) < MIN_OUTCOME_COVERAGE:
            reason = "outcome observation coverage is too low"
        elif abs(observed["treat"] - observed["hold"]) > MAX_COVERAGE_GAP + 1e-12:
            reason = "outcome observation coverage differs across arms"
    return {"matured": {"treat": mature_t, "hold": mature_h},
            "unobserved": {"treat": mature_t - nt, "hold": mature_h - nh},
            "coverage": {a: round(v, 4) if v is not None else None for a, v in observed.items()},
            "itt_missing_bounds": bounds, "ready": reason is None, "reason": reason}


def summary(db, now=None):
    """{kind: {...}} per kind of change: pages enrolled per arm, pages left out because they were changed before they
    were enrolled, compliance per arm, and once measurable the share indexed per arm (at the first inspection after the
    outcome window), the difference (lift, with itt_ci), its p-value and the effect on pages that got the change (cace,
    cace_ci, cace_reason), with the compliance it divides by (compliance_measured: among the measured pages). 'ready'
    says whether the smaller arm has MIN_ARM measured pages and a usable CACE (one without a reason) exists."""
    from .ledger import _History, _grace
    now = now or dt.datetime.now(dt.timezone.utc)
    rows = db.execute("SELECT kind, url, arm, since, state FROM experiment").fetchall()
    if not rows:
        return {}
    hist, changes = _History(db), _changes(db)
    out, pairs = {}, defaultdict(lambda: {"treat": [], "hold": []})
    for r in rows:
        k = out.setdefault(r["kind"], {"enrolled": {"treat": 0, "hold": 0}, "next": None, "excluded_pretreated": 0,
                                       "unobserved": 0, "_comp": {"treat": [0, 0], "hold": [0, 0]},
                                       "_mature": {"treat": 0, "hold": 0}})
        k["enrolled"][r["arm"]] += 1
        since = parse_ts(r["since"])
        if not since:
            continue
        mine = changes.get(r["url"], ())
        if any(t < since for t, _kind in mine):
            k["excluded_pretreated"] += 1
            continue
        if r["state"] not in NOT_INDEXED:
            continue
        end = since + dt.timedelta(days=OUTCOME_DAYS)
        got = int(any(kind == r["kind"] and since <= t <= end for t, kind in mine))
        c = k["_comp"][r["arm"]]
        c[0], c[1] = c[0] + 1, c[1] + got
        due = end + dt.timedelta(days=_grace(r["state"]))
        if due > now:
            k["next"] = min(k["next"] or due.date().isoformat(), due.date().isoformat())
            continue
        k["_mature"][r["arm"]] += 1
        seen = hist.first_after(r["url"], end, due)
        if seen is None:
            k["unobserved"] += 1                        # Google did not look in the days after: not counted
            continue
        pairs[r["kind"]][r["arm"]].append((int(seen == "indexed"), got))
    for kind, k in out.items():
        t, h = pairs[kind]["treat"], pairs[kind]["hold"]
        nt, it, nh, ih = len(t), sum(y for y, _ in t), len(h), sum(y for y, _ in h)
        k["treat"] = {"n": nt, "indexed": it, "rate": round(it / nt, 3) if nt else None}
        k["hold"] = {"n": nh, "indexed": ih, "rate": round(ih / nh, 3) if nh else None}
        k["lift"] = round(it / nt - ih / nh, 3) if nt and nh else None
        k["p_value"] = _z_p(it, nt, ih, nh)
        comp = k.pop("_comp")
        k["compliance"] = {a: round(c[1] / c[0], 3) if c[0] else None for a, c in comp.items()}
        k["compliance_measured"] = {a: round(sum(g for _, g in v) / len(v), 3) if v else None
                                    for a, v in (("treat", t), ("hold", h))}
        k["itt_ci"], k["cace"], k["cace_ci"], k["cace_reason"] = effects(t, h, f"holdout|{kind}")
        mature = k.pop("_mature")
        k["observation"] = observation_quality(t, h, mature["treat"], mature["hold"])
        k["ready"] = (min(nt, nh) >= MIN_ARM and k["cace"] is not None and k["cace_reason"] is None
                      and k["observation"]["ready"])
    out["_meta"] = {"pct": config.HOLDOUT_PCT, "hold_days": HOLD_DAYS, "outcome_days": OUTCOME_DAYS, "min_arm": MIN_ARM,
                    "min_compliance": MIN_COMPLIANCE, "min_outcome_coverage": MIN_OUTCOME_COVERAGE,
                    "max_coverage_gap": MAX_COVERAGE_GAP, "at": now_iso()}
    return out
