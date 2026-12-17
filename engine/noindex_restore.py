# -*- coding: utf-8 -*-
"""Restore list and restore command for the engine's own noindex rules (noindex incident, 7-14 Dec 2026).

  build(db)            every page this engine noindexed whose rule is still live (prune_ops applied), judged by today's
                       noindex guard (engine/noindex_guard.py). `restore` when it fails a gate on known data (trust or
                       utility page, in the navigation, site at or over 50% indexed, any click, 20+ impressions, Bing
                       click, a GA4 session, inbound link, indexed with clicks, published under 180 or edited under 90
                       days before the rule was set); `unconfirmed` when a source is missing (it cannot be
                       judged either way); `keep` when it passes every gate. Trust pages first. Read-only.
  live(rows, n)        at most n polite GETs (one at a time, a pause between them, trust pages first): what the page
                       serves now, the robots meta tags and the X-Robots-Tag header, each on its own.
  write(rows, out)     noindex_restore_list.md / .csv / .json in `out`.
  restore(...)         undoes exactly the engine's own rule for each listed page: the helper's `remove_noindex` for that
                       post id, which takes away the meta (the wpseo_robots / wp_robots filters) and the X-Robots-Tag header
                       (template_redirect) together, since both read the same rule. Before any write, a JSON backup of the
                       site's live rules; after it, the helper must no longer hold the id and the live page is fetched again
                       (cache-busting, then plain). A page still served noindex by something else is reported, never
                       re-noindexed. Pages without a live engine rule are left alone. Only through
                       `indexengine.py noindex-restore --apply --list <file>`, which needs the owner's explicit approval.
"""
import csv
import datetime as dt
import json
import time
from pathlib import Path

import requests

from . import config, noindex_guard, prune, sharedlocks
from .util import log, now_iso

MECHANISM = ("Index Engine helper rule (option index_engine_rules): noindex, follow through the SEO plugin's robots "
             "filters (wpseo_robots, wpseo_robots_array, wp_robots), an X-Robots-Tag: noindex, follow header "
             "(template_redirect), and the page left out of the sitemaps")
LIVE_PAUSE_S = 1.5
FIELDS = ("verdict", "site", "url", "trust", "post_id", "applied_at", "google_coverage_before", "google_coverage_now",
          "google_clicks_16m", "google_clicks_90d", "google_impr_90d", "bing_clicks_90d", "bing_impr_90d", "inbound_links",
          "in_nav", "reasons", "missing", "live_status", "live_meta_robots", "live_x_robots_tag", "live_noindex_by",
          "live_checked_at")


def _one(db, sql, args):
    try:
        return db.execute(sql, args).fetchone()
    except Exception:
        return None


def build(db, sites=None):
    """The restore list, trust pages first, then restore, unconfirmed, keep; within each, by site and evidence."""
    q = "SELECT * FROM prune_ops WHERE status='applied' AND action='noindex'"
    ops = db.execute(q + (f" AND site IN ({','.join('?' * len(sites))})" if sites else "") + " ORDER BY site, applied_at",
                     tuple(sites or ())).fetchall()
    ctx = noindex_guard.Context(db)
    rows = []
    for op in ops:
        site, url = op["site"], op["url"]
        missing, site_fails = ctx.site_checks(site)
        # Age and last edit are judged as of when the rule was set; search evidence is the stored one.
        page_missing, page = noindex_guard.page_checks(db, site, url, "noindex", ctx, at=op["applied_at"])
        missing = list(missing) + page_missing
        u = _one(db, "SELECT kind FROM urls WHERE url=?", (url,))
        a = _one(db, "SELECT title FROM audits WHERE url=?", (url,))
        trust = noindex_guard.trust_reason(url, u["kind"] if u else "", (a["title"] if a else "") or "")
        nav = ctx.nav(site)
        p = _one(db, "SELECT gsc_clicks, gsc_impr, bing_clicks, bing_impr FROM perf WHERE url=?", (url,))
        e = _one(db, "SELECT clicks FROM page_equity WHERE url=?", (url,))
        il = _one(db, "SELECT links FROM inbound_links WHERE url=?", (url,))
        before = _one(db, "SELECT coverage FROM gsc_history WHERE url=? AND inspected_at<=? ORDER BY inspected_at DESC LIMIT 1",
                      (url, op["applied_at"]))
        now = _one(db, "SELECT coverage FROM gsc WHERE url=?", (url,))
        fails = site_fails + page
        verdict = "restore" if fails else ("unconfirmed" if missing else "keep")
        rows.append({
            "verdict": verdict, "site": site, "url": url, "trust": trust or "", "post_id": op["post_id"],
            "applied_at": op["applied_at"], "what_was_set": MECHANISM, "result_at_apply": op["result"] or "",
            "google_coverage_before": (before["coverage"] if before else "") or "",
            "google_coverage_now": (now["coverage"] if now else "") or "",
            "google_clicks_16m": (e["clicks"] or 0) if e else 0,
            "google_clicks_90d": (p["gsc_clicks"] or 0) if p else 0, "google_impr_90d": (p["gsc_impr"] or 0) if p else 0,
            "bing_clicks_90d": (p["bing_clicks"] or 0) if p else 0, "bing_impr_90d": (p["bing_impr"] or 0) if p else 0,
            "inbound_links": il["links"] if il else (0 if "inbound" not in " ".join(missing) else None),
            "in_nav": None if nav is None else noindex_guard._bare(url) in nav,
            "reasons": fails, "missing": missing,
            "live_status": None, "live_meta_robots": None, "live_x_robots_tag": None, "live_noindex_by": None,
            "live_checked_at": None})
    order = {"restore": 0, "unconfirmed": 1, "keep": 2}
    rows.sort(key=lambda r: (0 if r["trust"] else 1, order[r["verdict"]], r["site"],
                             -(r["google_clicks_16m"] + r["google_impr_90d"] + r["bing_impr_90d"]), r["url"]))
    return rows


def _get(url):
    return requests.get(url, headers={"User-Agent": config.UA}, timeout=40, allow_redirects=False)


def live(rows, max_gets=40, fetch=_get, pause=LIVE_PAUSE_S):
    """Fill the live_* fields of at most max_gets rows (trust pages, then restore rows, then the rest), one GET each,
    one at a time with a pause. -> GETs made."""
    picked = sorted(rows, key=lambda r: (0 if r["trust"] else 1, 0 if r["verdict"] == "restore" else 1))[:max(0, max_gets)]
    n = 0
    for r in picked:
        if n:
            time.sleep(pause)
        n += 1
        r["live_checked_at"] = now_iso()
        try:
            resp = fetch(r["url"])
        except requests.RequestException as e:
            r["live_status"] = f"no answer ({type(e).__name__})"
            continue
        lay = prune.robots_layers(resp)
        r["live_status"] = resp.status_code
        r["live_meta_robots"] = " | ".join(lay["meta"]) or "(none)"
        r["live_x_robots_tag"] = lay["header"] or "(none)"
        by = [k for k, v in (("meta", any("noindex" in m.lower() for m in lay["meta"])),
                             ("header", "noindex" in lay["header"].lower())) if v]
        r["live_noindex_by"] = "+".join(by) or "none (served indexable)"
    return n


def _cell(v):
    if isinstance(v, list):
        return "; ".join(v)
    return "" if v is None else str(v)


def write(rows, out_dir, gets=0, generated=None):
    """noindex_restore_list.{json,csv,md} in out_dir. -> paths."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    generated = generated or now_iso()
    paths = {k: out / f"noindex_restore_list.{k}" for k in ("json", "csv", "md")}
    paths["json"].write_text(json.dumps({"generated": generated, "dry_run": True, "rows": rows}, indent=1, ensure_ascii=False),
                             encoding="utf-8", newline="\n")
    with open(paths["csv"], "w", encoding="utf-8", newline="") as fh:
        w = csv.writer(fh, lineterminator="\n")
        w.writerow(FIELDS)
        for r in rows:
            w.writerow([_cell(r.get(k)) for k in FIELDS])
    paths["md"].write_text(markdown(rows, gets, generated), encoding="utf-8", newline="\n")
    return paths


def summary(rows):
    """{site: {verdict: n, "trust": [urls]}}"""
    out = {}
    for r in rows:
        s = out.setdefault(r["site"], {"restore": 0, "unconfirmed": 0, "keep": 0, "trust": []})
        s[r["verdict"]] += 1
        if r["trust"]:
            s["trust"].append(r["url"])
    return out


def markdown(rows, gets=0, generated=""):
    sm = summary(rows)
    tot = {k: sum(s[k] for s in sm.values()) for k in ("restore", "unconfirmed", "keep")}
    lines = [f"# Noindex restore list (dry run) - {generated[:10]}", "",
             "Every page the Index Engine noindexed whose rule is still live, judged by the new noindex guard "
             "(engine/noindex_guard.py). Nothing was changed: restoring needs the owner's explicit approval, then "
             "`python indexengine.py noindex-restore --apply --list out/noindex_restore_list.json` (exactly the engine's own "
             "rule: meta and header; backup first, live re-check after).", "",
             f"What was set on each page: {MECHANISM}.", "",
             f"Totals: {len(rows)} live engine noindex rules; **{tot['restore']} restore** (fail a gate on known data), "
             f"{tot['unconfirmed']} unconfirmed (a source is missing, cannot be judged), {tot['keep']} keep (pass every gate). "
             f"Live checks: {gets} GETs (trust pages first).", "",
             "| Site | Restore | Unconfirmed | Keep | Trust pages |", "|---|---:|---:|---:|---|"]
    for site, s in sorted(sm.items()):
        lines.append(f"| {site} | {s['restore']} | {s['unconfirmed']} | {s['keep']} | "
                     f"{', '.join(u.split('/', 3)[-1] or '/' for u in s['trust']) or '-'} |")
    lines += ["", "## Pages", "",
              "| # | Verdict | URL | Set at (UTC) | Google before / now | Clicks 16m / 90d, Bing | Impr 90d G / B | Inbound | Nav | "
              "Live: status, meta robots, X-Robots-Tag | Why |",
              "|---:|---|---|---|---|---|---|---|---|---|---|"]
    for i, r in enumerate(rows, 1):
        live_ = (f"{r['live_status']}, meta: {r['live_meta_robots']}, header: {r['live_x_robots_tag']}"
                 if r["live_checked_at"] else "not fetched")
        why = "; ".join(r["reasons"] + r["missing"]) or "passes every gate"
        lines.append(f"| {i} | {r['verdict']} | {r['url']} | {str(r['applied_at'])[:16]} | "
                     f"{r['google_coverage_before'] or '?'} / {r['google_coverage_now'] or '?'} | "
                     f"{r['google_clicks_16m']} / {r['google_clicks_90d']}, {r['bing_clicks_90d']} | "
                     f"{r['google_impr_90d']} / {r['bing_impr_90d']} | {_cell(r['inbound_links']) or '?'} | "
                     f"{'?' if r['in_nav'] is None else ('yes' if r['in_nav'] else 'no')} | {live_} | {why.replace('|', '/')} |")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- restore (owner-approved only)

def restore(db, rows, clients, report=None, out_dir=None, fetch_state=None, pause=LIVE_PAUSE_S):
    """Undo the engine's own noindex for each row (verdict 'restore' only). -> [(url, status, message)].
    status: restored | still_noindex | skipped | failed. Never adds a rule."""
    from .links import _log_change, purge
    fetch_state = fetch_state or (lambda url: [prune._fetch(url, bust) for bust in (True, False)])
    out_dir = Path(out_dir or (config.OUT / "backups" / "noindex-restore"))
    results = []
    by_site = {}
    for r in rows:
        if r.get("verdict") == "restore":
            by_site.setdefault(r["site"], []).append(r)
    for site, items in sorted(by_site.items()):
        wpc = clients.get(site)
        why = prune._blocked(site, wpc)
        if why:
            results += [(r["url"], "skipped", why) for r in items]
            continue
        rules = prune.helper_rules(wpc)
        if rules is None:
            results += [(r["url"], "skipped", "the Index Engine helper does not answer; nothing changed") for r in items]
            continue
        out_dir.mkdir(parents=True, exist_ok=True)
        bk = out_dir / f"{site}-{dt.datetime.now(dt.timezone.utc):%Y%m%d-%H%M%S}.json"
        bk.write_text(json.dumps({"site": site, "rules_before": rules, "items": [r["url"] for r in items], "at": now_iso()},
                                 ensure_ascii=False), encoding="utf-8")
        live_ids = set(str(k) for k in (rules.get("noindex") or {}))
        for i, r in enumerate(items):
            if i:
                time.sleep(pause)
            op = db.execute("SELECT * FROM prune_ops WHERE url=? AND status='applied' AND action='noindex'",
                            (r["url"],)).fetchone()
            if op is None:
                results.append((r["url"], "skipped", "no live engine noindex recorded on this PC for it"))
                continue
            pid = str(op["post_id"])
            if pid not in live_ids:
                results.append((r["url"], "skipped", f"the helper holds no rule for post {pid}: nothing of the engine's to undo"))
                continue
            try:
                with sharedlocks.guard(r["url"]) as g:
                    g.check()
                    after = prune._rules_call(wpc, {"remove_noindex": [int(pid)]})
                if pid in set(str(k) for k in (after.get("noindex") or {})):
                    results.append((r["url"], "failed", "the helper still holds the rule after the removal"))
                    continue
            except Exception as e:
                results.append((r["url"], "failed", f"rule not removed: {type(e).__name__}: {str(e)[:120]}"))
                continue
            purged = purge(db, site, [r["url"]])
            states = []
            for resp in _safe(fetch_state, r["url"]):
                states.append(None if resp is None else (resp.status_code, prune.robots_layers(resp)))
            msg, status = _recheck_message(states)
            msg += f"; cache purge: {purged}; backup {bk.name}"
            db.execute("UPDATE prune_ops SET status='undone', result=COALESCE(result,'') || ? WHERE id=?",
                       (f" | restored {now_iso()[:16]}Z by noindex-restore (owner-approved): {msg}", op["id"]))
            db.commit()
            _log_change(site, f"- {now_iso()[:16]}Z | Index Engine noindex-restore, owner-approved | {r['url']} | {msg}")
            if report:
                report(op["id"], "undone", f"restored (owner-approved noindex-restore): {msg}", None)
            results.append((r["url"], status, msg))
            log(f"[noindex-restore] {r['url']}: {status}: {msg}")
    return results


def _safe(fetch_state, url):
    try:
        return fetch_state(url)
    except requests.RequestException:
        return [None, None]


def _recheck_message(states):
    """(message, status) from the cache-busting and the plain fetch after the rule was removed."""
    seen = [s for s in states if s is not None]
    if not seen:
        return "engine rule removed; the live page could not be checked", "restored"
    still = []
    for code, lay in seen:
        if "noindex" in lay["header"].lower():
            still.append(f"X-Robots-Tag '{lay['header']}'")
        if any("noindex" in m.lower() for m in lay["meta"]):
            still.append(f"meta robots '{' | '.join(lay['meta'])}'")
    if still:
        return (f"engine rule removed, but the page is still served noindex ({'; '.join(sorted(set(still)))}): another "
                "source or a page cache; not re-added, check by hand"), "still_noindex"
    return f"engine rule removed; the live page is served indexable (HTTP {seen[0][0]})", "restored"
