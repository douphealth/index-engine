# -*- coding: utf-8 -*-
"""Interoperable claims with the sibling engines: schema portfolio-coord/1 (douphealth/aeo-optimization
docs/coordination.md, aeo/coord.py; contracts/portfolio-coord.v1.schema.json here).

Why: the siblings (AEO Optimization, Amazon Optimization, Backlink Command Center) read each other's actions from
data/coord/<domain>.json in each public repository. This engine published nothing, so AEO's 2026-12-11 coordination
reports list douphealth/index-engine as `unknown` for bing, indexnow, inspect and edit on all nine sites, and its
URL Inspection room cannot subtract what this engine spent. Two halves:

  export   build(db, site) -> this engine's claims for one site, newest per (kind, URL) over KEEP_DAYS: IndexNow and
           Bing URL Submission sends that the engine accepted (HTTP 2xx), URL Inspection calls (gsc_history), and the
           WordPress saves it applied (links, cleanups, prunes). usage = calls per day per kind. Written by
           `indexengine.py coord-export` (files) and published by the hosted runner (docs/hosted-runner.md). Nothing
           here is private: URLs of public pages, dates, kinds and a short detail.
  import   filter_inspections(db, site, cands): before spending URL Inspection quota, skip URLs a sibling inspected
           within SIBLING_INSPECT_DAYS while this engine's own reading is under OWN_FRESH_DAYS old, and return what the
           siblings say they spent on the property today. A sibling that does not answer is unknown: nothing is
           skipped for it (a duplicate call costs quota, a skipped one would cost evidence).

Reads are best effort: a 60-second network budget per process, 5 s connect / 20 s read per file, 8 MB per file, and
nothing at all unless coordination is enforced (tests and read-only tools run with INDEX_ENGINE_COORDINATION=off).
"""
import datetime as dt
import hashlib
import json
import os
from functools import lru_cache
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import urlsplit

from . import config
from .util import log

SCHEMA = "portfolio-coord/1"
REPO = "douphealth/index-engine"
KEEP_DAYS = 30
SIBLINGS = ("douphealth/aeo-optimization", "douphealth/amazon-optimization", "douphealth/backlink-command-center")
RAW = "https://raw.githubusercontent.com/{repo}/main/data/coord/{domain}.json"
SIBLING_INSPECT_DAYS = 7
OWN_FRESH_DAYS = 14
BUDGET_S = 60.0
TIMEOUT = (5, 20)
MAX_BYTES = 8_000_000
CACHE_S = 600
FETCH_WORKERS = 8
UNKNOWN_HOLDBACK = 100           # inspection calls held back per sibling whose spend is unknown today
MAX_FILE_AGE_DAYS = 7           # a sibling file older than this is unknown, not "nothing spent"
MAX_SKEW_DAYS = 1               # a date later than tomorrow (UTC) is never trusted
EXPECT_DAYS = 14                # a sibling that published for a domain within this many days is expected to keep doing so
# Verified AEO claim inventory from main/data/coord on 2026-12-14.
_EXPECTED_AEO = frozenset({
    "affiliatemarketingforsuccess.com", "efficientgptprompts.com", "frenchyfab.com",
    "gearuptofit.com", "gearuptogrow.com", "micegoneguide.com", "mysticaldigits.com",
    "outdoormisting.com", "plantastichaven.com",
})
_SEEN_KEY = "__coord_seen__"
UTC = dt.timezone.utc

_lock = threading.Lock()
_cache = {}                     # domain -> (monotonic time, UTC day, view)
_spent = {"t0": None}                # start of this process's window of sibling reads
_seen = {}                      # "repo|domain" -> last day a trusted file was read (persisted by save_seen)


def exact_key(url):
    """The siblings' key for one address (aeo config.exact_key): scheme, host with www kept, path as written."""
    p = urlsplit((url or "").strip())
    return f"{p.scheme.lower()}://{(p.hostname or '').lower()}{p.path or '/'}" + (f"?{p.query}" if p.query else "")


def _dom(domain):
    return (domain or "").lower().strip().removeprefix("www.")


def _owns(domain, url):
    host = (urlsplit(url).hostname or "").lower().removeprefix("www.")
    return host == domain or host.endswith("." + domain)


# ---------------------------------------------------------------- export

def build(db, site, today=None, keep_days=KEEP_DAYS):
    """This engine's portfolio-coord/1 document for one site."""
    today = today or dt.datetime.now(UTC).date()
    since = (today - dt.timedelta(days=keep_days)).isoformat()
    dom = _dom(site)
    latest, usage = {}, {}

    def add(kind, url, at, detail="", post_id=None):
        day = str(at or "")[:10]
        if not day or day < since or not url or not _owns(dom, url) or "?" in url or "#" in url:
            return                      # public file: canonical paths only, never query strings (previews, tokens)
        usage.setdefault(kind, {}).setdefault(day, 0)
        usage[kind][day] += 1
        k = (kind, exact_key(url) if kind != "edit" else url)
        cur = latest.get(k)
        if cur is None or day > cur["day"]:
            c = {"kind": kind, "url": url, "day": day}
            if detail:
                c["detail"] = str(detail)[:80]
            if post_id:
                c["post_id"] = str(post_id)
            latest[k] = c

    for r in db.execute("SELECT s.url, s.channel, s.submitted_at FROM submissions s JOIN urls u ON u.url = s.url "
                        "WHERE u.site = ? AND s.submitted_at >= ? AND s.http_status BETWEEN 200 AND 299 "
                        "AND s.channel IN ('bing', 'indexnow')", (site, since)):
        add(r["channel"], r["url"], r["submitted_at"],
            "Bing URL Submission API" if r["channel"] == "bing" else "IndexNow")
    for r in db.execute("SELECT h.url, h.inspected_at, h.coverage FROM gsc_history h JOIN urls u ON u.url = h.url "
                        "WHERE u.site = ? AND h.inspected_at >= ?", (site, since)):
        add("inspect", r["url"], r["inspected_at"], r["coverage"] or "")
    for table, col, detail in (("link_ops", "source", "internal link"), ("cleanup_ops", "url", "cleanup"),
                               ("prune_ops", "url", None)):
        try:
            rows = db.execute(f"SELECT * FROM {table} WHERE site = ? AND status = 'applied' AND applied_at >= ?",
                              (site, since)).fetchall()
        except Exception:
            continue
        for r in rows:
            keys = r.keys()
            add("edit", r[col], r["applied_at"], detail or (r["action"] if "action" in keys else "prune"),
                r["post_id"] if "post_id" in keys else None)
    claims = sorted(latest.values(), key=lambda c: (c["kind"], c["url"]))
    return {"schema": SCHEMA, "repo": REPO, "domain": dom, "updated": today.isoformat(), "keep_days": keep_days,
            "acts": ["bing", "edit", "indexnow", "inspect"], "covers": ["bing", "edit", "indexnow", "inspect"],
            "usage": {k: dict(sorted(v.items())) for k, v in sorted(usage.items())}, "claims": claims,
            "noindex": noindex_decisions(db, site, since)}


NOINDEX_MECHANISM = "index-engine helper: robots meta via SEO plugin filters + X-Robots-Tag header + sitemap exclusion"


def noindex_decisions(db, site, since):
    """Every noindex this engine set on the site that is still live, whatever its age (a standing noindex matters to
    the siblings as long as it serves), and those undone since `since`: [{url, post_id, day, status, guard}]. guard is
    today's noindex guard verdict (engine/noindex_restore.py): restore (fails a gate), unconfirmed (a source is missing),
    keep (passes). Public pages only; an error leaves the list empty and says so in the log, never fails the file."""
    dom = _dom(site)
    try:
        rows = db.execute("SELECT url, post_id, applied_at, status FROM prune_ops WHERE site=? AND action='noindex' "
                          "AND (status='applied' OR (status='undone' AND applied_at>=?)) ORDER BY url",
                          (site, since)).fetchall()
    except Exception:
        return []
    verdict = {}
    if any(r["status"] == "applied" for r in rows):
        try:
            from . import noindex_restore
            verdict = {x["url"]: x["verdict"] for x in noindex_restore.build(db, [site])}
        except Exception as e:
            log(f"[coord] {site}: noindex guard verdicts not computed ({type(e).__name__})")
    out = []
    for r in rows:
        url, day = r["url"], str(r["applied_at"] or "")[:10]
        if not url or not day or not _owns(dom, url) or "?" in url or "#" in url:
            continue
        e = {"url": url, "day": day, "status": "live" if r["status"] == "applied" else "undone",
             "mechanism": NOINDEX_MECHANISM}
        if r["post_id"]:
            e["post_id"] = str(r["post_id"])
        if r["status"] == "applied":
            e["guard"] = verdict.get(url, "unknown")
        out.append(e)
    return out


def dump(doc):
    """One header field and one claim per line, as the siblings write it, so git diffs stay small."""
    head = {k: v for k, v in doc.items() if k not in ("claims", "noindex")}
    lines = ["{"] + [f" {json.dumps(k)}: {json.dumps(v, sort_keys=True)}," for k, v in head.items()]
    lines.append(' "claims": [')
    claims = doc.get("claims") or []
    lines += [f"  {json.dumps(c, sort_keys=True)}{',' if i < len(claims) - 1 else ''}" for i, c in enumerate(claims)]
    noindex = doc.get("noindex")
    if noindex is not None:
        lines.append(" ],")
        lines.append(' "noindex": [')
        lines += [f"  {json.dumps(c, sort_keys=True)}{',' if i < len(noindex) - 1 else ''}" for i, c in enumerate(noindex)]
    lines += [" ]", "}"]
    return "\n".join(lines) + "\n"


def export(db, sites, out_dir, today=None):
    """Write data/coord/<domain>.json for each site into out_dir. -> {domain: claims written}."""
    from pathlib import Path
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    done = {}
    for s in sites:
        doc = build(db, s, today)
        p = out / f"{doc['domain']}.json"
        tmp = p.with_suffix(".json.tmp")
        tmp.write_text(dump(doc), encoding="utf-8")
        tmp.replace(p)
        done[doc["domain"]] = len(doc["claims"])
    return done


PUBLISH_EVERY_MIN = 360            # at most 4 uploads a day per changed site: KV writes are a daily budget
_PUBLISHED_KEY = "__coord_published__"


def publish(db, dash, sites, now=None, force=False):
    """Upload each site's document to the dashboard at most every PUBLISH_EVERY_MIN minutes (the coord-publish workflow commits them to
    data/coord/). Only a document that changed is sent. -> number uploaded. Never raises."""
    from . import store
    if dash is None:
        return 0
    t = now or dt.datetime.now(UTC)
    meta = store.get_meta(db, _PUBLISHED_KEY) or {}
    last = meta.get("at")
    if not force and last:
        try:
            if (t - dt.datetime.fromisoformat(last)).total_seconds() < PUBLISH_EVERY_MIN * 60:
                return 0
        except ValueError:
            pass
    hashes, sent = dict(meta.get("sha") or {}), 0
    for s in sites:
        try:
            text = dump(build(db, s, today=t.date()))
            h = hashlib.sha256(text.encode("utf-8")).hexdigest()
            if hashes.get(s) == h and not force:
                continue
            dash.put_coord(_dom(s), text)
            hashes[s], sent = h, sent + 1
        except Exception as e:
            log(f"[coord] {s}: claims not published ({type(e).__name__}: {str(e)[:120]})")
    store.set_meta(db, _PUBLISHED_KEY, at=t.isoformat(timespec="seconds"), sha=hashes)
    db.commit()
    if sent:
        log(f"[coord] published this engine's claims for {sent} site(s) (portfolio-coord/1)")
    return sent


# ---------------------------------------------------------------- import

def parse(text, repo, domain, now=None):
    """A sibling's file -> {"inspect": {exact_key: day}, "usage": {kind: {day: n}}} or None when it cannot be trusted
    as this sibling's current word for the domain (wrong schema, domain or repo; no, malformed, stale or future
    `updated`; an `inspect` act the file does not say it covers). None makes the sibling unknown: its spend is held
    back, nothing is skipped for it. A claim dated after tomorrow (UTC) is a clock or data error and is ignored, so it
    cannot keep a URL "recently inspected" forever."""
    doc = json.loads(text)
    dom = _dom(domain)
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA or _dom(str(doc.get("domain") or "")) != dom:
        return None
    if doc.get("repo") != repo:                        # require an identified publisher
        return None
    t = now or dt.datetime.now(UTC)
    oldest = (t - dt.timedelta(days=MAX_FILE_AGE_DAYS)).date().isoformat()
    latest = (t + dt.timedelta(days=MAX_SKEW_DAYS)).date().isoformat()
    upd = str(doc.get("updated") or "")
    if not _is_day(upd) or upd[:10] < oldest or upd[:10] > latest:
        return None                                     # missing, stale or future: says nothing about today
    acts, covers = doc.get("acts"), doc.get("covers")
    if acts is not None and (not isinstance(acts, list) or not all(isinstance(a, str) for a in acts)):
        return None
    if not isinstance(covers, list) or not all(isinstance(a, str) for a in covers):
        return None
    if (acts is None or "inspect" in acts) and "inspect" not in covers:
        return None
    claims = doc.get("claims")
    if not isinstance(claims, list):
        return None
    usage = doc.get("usage")
    if not isinstance(usage, dict):
        return None
    for kind, days in usage.items():
        if not isinstance(kind, str) or not isinstance(days, dict):
            return None
        if any(not isinstance(day, str) or len(day) != 10 or not _is_day(day) or day > latest
               or type(n) is not int or n < 0 for day, n in days.items()):
            return None
    seen = {}
    for c in claims:
        if not isinstance(c, dict) or c.get("kind") != "inspect" or c.get("exact") is False:
            continue
        url, day = str(c.get("url") or ""), str(c.get("day") or "")[:10]
        try:
            if url and _is_day(day) and day <= latest and urlsplit(url).scheme.lower() in ("http", "https") and _owns(dom, url):
                k = exact_key(url)
                seen[k] = max(seen.get(k, ""), day)
        except ValueError:
            continue
    return {"inspect": seen, "usage": usage, "updated": upd[:10],
            "inspector": acts is None or "inspect" in acts or "inspect" in covers}


def _is_day(s):
    try:
        dt.date.fromisoformat(s[:10])
        return len(s) >= 10
    except (TypeError, ValueError):
        return False


def _http_get(url):
    import requests
    try:
        r = requests.get(url, timeout=TIMEOUT, headers={"User-Agent": config.UA})
        if r.status_code != 200 or len(r.content) > MAX_BYTES:
            return r.status_code, ""
        return 200, r.text
    except requests.RequestException:
        return 0, ""


def _budget_left():
    """Seconds of sibling reads this process may still spend: a wall-clock window from its first read, so reads made
    in parallel are not counted several times over."""
    with _lock:
        if _spent.get("t0") is None:
            _spent["t0"] = time.monotonic()
        return BUDGET_S - (time.monotonic() - _spent["t0"])


def _fetch_all(pairs, fetch):
    """{(repo, domain): (status, text)} for every pair, fetched in parallel within the budget; a pair left unread
    once the budget is spent gets status None."""
    pairs = list(pairs)
    out = {}
    if not pairs:
        return out
    if _budget_left() <= 0:
        return {p: (None, "") for p in pairs}

    def one(p):
        if _budget_left() <= 0:
            return p, (None, "")
        return p, fetch(RAW.format(repo=p[0], domain=p[1]))

    with ThreadPoolExecutor(max_workers=min(FETCH_WORKERS, len(pairs))) as ex:
        for p, res in ex.map(one, pairs):
            out[p] = res
    return out


@lru_cache(maxsize=8)
def _configured_publishers(raw):
    """Additive operator registry: {domain: [repository, ...]}. Invalid configuration fails conservative."""
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("not a mapping")
        out = {}
        for domain, repos in data.items():
            if not isinstance(domain, str) or not config.DOMAIN_RE.fullmatch(domain) or not isinstance(repos, list):
                raise ValueError("invalid publisher registry entry")
            if not all(isinstance(repo, str) and repo in SIBLINGS for repo in repos):
                raise ValueError("unknown publisher")
            out[_dom(domain)] = frozenset(repos)
        return out
    except (ValueError, TypeError):
        log("[coord] invalid INDEX_ENGINE_COORD_EXPECTED registry; treating missing publishers as unknown")
        return None


def _expected(repo, dom, today):
    """Explicit registry or recent trusted history."""
    configured = _configured_publishers(os.environ.get("INDEX_ENGINE_COORD_EXPECTED", ""))
    if configured is None or repo in configured.get(dom, ()):
        return True
    if repo == "douphealth/aeo-optimization" and dom in _EXPECTED_AEO:
        return True
    with _lock:
        last = _seen.get(f"{repo}|{dom}")
    if not last:
        return False
    try:
        return (dt.date.fromisoformat(today) - dt.date.fromisoformat(last)).days <= EXPECT_DAYS
    except ValueError:
        return False


def _view(dom, got, today):
    view = {"inspected": {}, "used_today": {}, "unknown": []}
    for repo in SIBLINGS:
        status, text = got.get((repo, dom), (None, ""))
        if status == 404 and not _expected(repo, dom, today):
            continue                    # this sibling publishes no claims for the site: nothing to coordinate with
        try:
            parsed = parse(text, repo, dom, now=dt.datetime.fromisoformat(today).replace(tzinfo=UTC)) \
                if status == 200 else None
        except (ValueError, TypeError):
            parsed = None
        if parsed is None:
            view["unknown"].append(repo)    # unreadable, untrusted, or an expected publisher whose file vanished
            continue
        with _lock:
            _seen[f"{repo}|{dom}"] = max(_seen.get(f"{repo}|{dom}", ""), today)
        for k, day in parsed["inspect"].items():
            view["inspected"][k] = max(view["inspected"].get(k, ""), day)
        n = (parsed["usage"].get("inspect") or {}).get(today)
        if isinstance(n, int) and n > 0:
            view["used_today"][repo] = n
        if parsed["inspector"] and parsed["updated"] != today:
            # Yesterday's claims are useful, but they do not prove today's spend.
            view["unknown"].append(repo)
    return view


def prefetch(domains, fetch=None, now=None):
    """Read every sibling's claims for all these domains at once (in parallel) and cache the views, so the per-site
    sibling_view calls that follow cost nothing. Returns how many domains were read."""
    from . import coordination
    if fetch is None and coordination.mode() == "off":
        return 0
    today = (now or dt.datetime.now(UTC)).date().isoformat()
    doms = []
    with _lock:
        for d in domains:
            dom = _dom(d)
            hit = _cache.get(dom)
            if dom not in doms and not (hit and hit[1] == today and time.monotonic() - hit[0] < CACHE_S and fetch is None):
                doms.append(dom)
    if not doms:
        return 0
    got = _fetch_all([(r, d) for d in doms for r in SIBLINGS], fetch or _http_get)
    # _view records trusted publishers under _lock; never call it while holding that non-reentrant lock.
    views = {dom: _view(dom, got, today) for dom in doms}
    with _lock:
        for dom, view in views.items():
            _cache[dom] = (time.monotonic(), today, view)
    return len(doms)


def sibling_view(domain, fetch=None, now=None):
    """{"inspected": {exact_key: newest day}, "used_today": {repo: n}, "unknown": [repos]} for one domain, cached."""
    from . import coordination
    dom = _dom(domain)
    if fetch is None and coordination.mode() == "off":
        return {"inspected": {}, "used_today": {}, "unknown": list(SIBLINGS), "off": True}
    today = (now or dt.datetime.now(UTC)).date().isoformat()
    with _lock:
        hit = _cache.get(dom)
        if hit and hit[1] == today and time.monotonic() - hit[0] < CACHE_S and fetch is None:
            return hit[2]
    view = _view(dom, _fetch_all([(r, dom) for r in SIBLINGS], fetch or _http_get), today)
    with _lock:
        _cache[dom] = (time.monotonic(), today, view)
    return view


def _spend(view):
    """Calls the siblings spent on the property today, with UNKNOWN_HOLDBACK for each sibling whose file could not be
    read or trusted: an unknown spend is not a zero spend. A sibling that publishes nothing for the site (404) holds
    nothing back."""
    return sum(view["used_today"].values()) + UNKNOWN_HOLDBACK * len(view.get("unknown") or [])


def sibling_spend(site, fetch=None, now=None):
    try:
        view = sibling_view(site, fetch=fetch, now=now)
    except Exception as e:
        log(f"[coord] {site}: sibling spend not read ({type(e).__name__}); holding back {UNKNOWN_HOLDBACK * len(SIBLINGS)}")
        return UNKNOWN_HOLDBACK * len(SIBLINGS)
    return 0 if view.get("off") else _spend(view)


def filter_inspections(db, site, cands, fetch=None, now=None):
    """(the candidates to inspect, inspection calls siblings spent on the property today). A candidate is skipped when
    a sibling inspected it within SIBLING_INSPECT_DAYS and this engine's own last inspection is under OWN_FRESH_DAYS
    old (so this engine's own evidence never goes stale because of a sibling)."""
    if not cands:
        return cands, 0
    load_seen(db)
    try:
        view = sibling_view(site, fetch=fetch, now=now)
        save_seen(db)
    except Exception as e:
        log(f"[coord] {site}: sibling claims not read ({type(e).__name__}); nothing skipped")
        return cands, UNKNOWN_HOLDBACK * len(SIBLINGS)
    used = 0 if view.get("off") else _spend(view)
    if not view["inspected"]:
        return cands, used
    t = now or dt.datetime.now(UTC)
    sib_since = (t - dt.timedelta(days=SIBLING_INSPECT_DAYS)).date().isoformat()
    own_since = (t - dt.timedelta(days=OWN_FRESH_DAYS)).isoformat(timespec="seconds")
    recent = {k for k, d in view["inspected"].items() if d >= sib_since}
    if not recent:
        return cands, used
    fresh_own = set()
    for i in range(0, len(cands), 500):
        chunk = cands[i:i + 500]
        q = ",".join("?" * len(chunk))
        fresh_own |= {r[0] for r in db.execute(
            f"SELECT url FROM gsc_history WHERE url IN ({q}) GROUP BY url HAVING MAX(inspected_at) >= ?",
            (*chunk, own_since))}
    kept = [u for u in cands if not (exact_key(u) in recent and u in fresh_own)]
    skipped = len(cands) - len(kept)
    if skipped or used:
        log(f"[coord] {site}: {skipped} inspections left to a sibling that inspected them within "
            f"{SIBLING_INSPECT_DAYS} days; siblings spent {used} calls on the property today"
            + (f"; unknown: {', '.join(view['unknown'])}" if view["unknown"] else ""))
    return kept, used


def load_seen(db):
    """Merge the database's memory of which siblings publish for which domains into this process."""
    from . import store
    try:
        got = store.get_meta(db, _SEEN_KEY) or {}
    except Exception:
        return
    with _lock:
        for k, v in got.items():
            if isinstance(k, str) and isinstance(v, str) and _is_day(v):
                _seen[k] = max(_seen.get(k, ""), v[:10])


def save_seen(db):
    from . import store
    with _lock:
        snap = dict(_seen)
    if snap:
        try:
            store.set_meta(db, _SEEN_KEY, **snap)
        except Exception as e:
            log(f"[coord] sibling publisher memory not saved ({type(e).__name__})")


def reset_cache():
    with _lock:
        _cache.clear()
        _seen.clear()
    _spent["t0"] = None
