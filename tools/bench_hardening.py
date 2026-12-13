# -*- coding: utf-8 -*-
"""Benchmarks for the 2026-12-13 hardening, on production-shaped synthetic data (no production values):
  * model.snapshot_features / features_asof (point-in-time inputs) at 1x / 10x / 100x the portfolio's ~3,000 scored pages;
  * portfolio_coord.parse of a sibling claims file at 1x / 10x / 100x the size AEO publishes for gearuptofit.com today
    (1,482 claims).
    python tools/bench_hardening.py
"""
import json
import random
import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from engine import model, portfolio_coord  # noqa: E402

PAGES = 3_000
CLAIMS = 1_482


def recs(n, rnd, drift=0.0):
    out = []
    for i in range(n):
        raw = {"words": 800 + (i % 900), "near_dup": int(i % 17 == 0), "thin": int(i % 23 == 0), "trust": 0,
               "bing_impr": int(rnd.random() < drift) * rnd.randint(1, 50), "bing_click": 0, "in_sitemap": 1,
               "is_post": 1, "inl_all": i % 12, "inl_body": i % 7, "pagerank": 1.0, "click_depth": 2 + i % 4}
        out.append({"url": f"https://site{i % 9}.example/p{i}/", "raw": raw})
    return out


def bench_pit(scale):
    rnd = random.Random(1)
    db = sqlite3.connect(":memory:")
    n = PAGES * scale
    t = time.perf_counter()
    first = model.snapshot_features(db, recs(n, rnd), "2026-11-01")
    t1 = time.perf_counter() - t
    t = time.perf_counter()
    again = model.snapshot_features(db, recs(n, rnd, drift=0.02), "2026-11-02")      # ~2% of pages changed
    t2 = time.perf_counter() - t
    t = time.perf_counter()
    got = model.features_asof(db, "2026-11-03")
    t3 = time.perf_counter() - t
    size = sum(len(r[0]) for r in db.execute("SELECT data FROM feature_hist"))
    return {"pages": n, "first_snapshot_s": round(t1, 3), "rows_first": first, "daily_snapshot_s": round(t2, 3),
            "rows_daily": again, "asof_read_s": round(t3, 3), "asof_pages": len(got), "stored_bytes": size}


def bench_parse(scale):
    day = "2026-12-13"
    claims = [{"kind": "inspect", "url": f"https://gearuptofit.com/p{i}/", "day": day} for i in range(CLAIMS * scale)]
    text = json.dumps({"schema": "portfolio-coord/1", "repo": "douphealth/aeo-optimization", "domain": "gearuptofit.com",
                       "updated": day, "acts": ["bing", "inspect", "edit"], "covers": ["bing", "inspect", "edit"],
                       "usage": {"inspect": {day: 40}}, "claims": claims})
    import datetime as dt
    now = dt.datetime(2026, 12, 13, 12, tzinfo=dt.timezone.utc)
    t = time.perf_counter()
    got = portfolio_coord.parse(text, "douphealth/aeo-optimization", "gearuptofit.com", now=now)
    return {"claims": len(claims), "bytes": len(text), "parse_s": round(time.perf_counter() - t, 3),
            "inspect_keys": len(got["inspect"])}


if __name__ == "__main__":
    for s in (1, 10, 100):
        print(json.dumps({"scale": s, "pit": bench_pit(s), "coord_parse": bench_parse(s)}))
