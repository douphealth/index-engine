# -*- coding: utf-8 -*-
"""Fresh-content autopilot: on every tick, find posts and pages published or updated since the last look, and get them
to the search engines within minutes: audit -> Google inspection -> site gate -> Bing/IndexNow.

WordPress sites: one small REST call per site per tick when nothing changed.
Other sites: at most once per config.FRESH_SITEMAP_MINUTES, one conditional request per sitemap root (ETag /
Last-Modified, or a hash of the body when the server sends neither). Only a changed sitemap is read, and a sitemap index
is followed only into the children that changed, so a metered site (tenderatlas.shop) pays for one request an hour.

A site whose page does not answer is dropped from this tick (removed from `changes`) and waits for the next one; the
other sites go ahead. Nothing is acknowledged for a site until it was processed."""
import datetime as dt
import hashlib
import random
import time
from urllib.parse import urlsplit

from . import alerts, audit, config, discover, sitemaps, store
from .util import days_since, err_text, get, log, norm, now_iso, parse_ts, same_site

UNREACHABLE_AFTER = 6           # failed ticks in a row (about an hour) before the owner is told
CHILDREN_PER_TICK = 5           # child sitemaps of an index read in one check
SITEMAP_ITEMS_DEFAULT = 100     # new sitemap URLs taken per tick when config.AUDIT_SITE_MAX has no entry for the site
VALIDATORS = ("etag", "lastmod", "sha1", "listed")   # per sitemap URL, in meta fresh_sitemap_<name>
_sleep, _uniform = time.sleep, random.uniform        # tests replace these


def changed(db, sites):
    """{site: [(url, kind, modified, published)]}: what changed since the last acknowledged look."""
    out = {}
    for site in sites:
        meta = store.get_meta(db, site)
        items = _wp_changes(db, site, meta) if meta.get("wp") else _sitemap_changes(db, site, meta)
        if items:
            out[site] = items          # the watermark moves in acknowledge(), after these are processed
    return out


# ---------------------------------------------------------------- WordPress: the REST API, since the watermark

def _wp_changes(db, site, meta):
    base = meta.get("wp_base") or meta.get("base") or config.site_base(site)
    wm = parse_ts(meta.get("fresh_watermark"))
    if wm is None:
        store.set_meta(db, site, fresh_watermark=now_iso())
        return []
    since = (wm - dt.timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S")   # WP compares in site time; margin, then exact filter
    items = []
    for typ in ("posts", "pages"):
        got = _wp_listing(site, base, typ, since, wm)
        if got is None:
            _note_failure(db, site)
            return []                  # never acknowledge a partial scan: the next tick retries every type
        items += got
    if not items:
        _note_ok(db, site)
    return items


def _wp_listing(site, base, typ, since, wm):
    """Posts (or pages) modified after the watermark; None when a page of the listing failed."""
    items, page = [], 1
    while True:
        try:
            r = get(f"{base}/wp-json/wp/v2/{typ}", timeout=(10, 60),
                    params={"modified_after": since, "per_page": 100, "page": page, "orderby": "modified", "order": "asc",
                            "_fields": "link,modified_gmt,date_gmt", "_ie": int(dt.datetime.now().timestamp())})
            if r.status_code != 200 or "json" not in r.headers.get("Content-Type", ""):
                raise RuntimeError(f"HTTP {r.status_code}")
            data = r.json()
            if not isinstance(data, list):
                raise ValueError("WordPress response is not a list")
        except Exception as e:
            log(f"[fresh] {site}: {typ} page {page} failed: {type(e).__name__}")
            return None
        for it in data:
            mod = parse_ts((it.get("modified_gmt") or "") + "+00:00")
            if mod and mod > wm and it.get("link"):
                items.append((norm(it["link"]), typ[:-1], it["modified_gmt"] + "+00:00", it.get("date_gmt")))
        if len(data) < 100:
            return items
        page += 1
        if page > 1000:
            log(f"[fresh] {site}: pagination safety limit reached")
            return None


# ---------------------------------------------------------------- other sites: a conditional read of the sitemaps

def _sitemap_changes(db, site, meta):
    """New or updated pages of a site without WordPress. Pages found earlier but not yet acknowledged (the site did not
    answer, say) are offered again on every tick until they are."""
    pending = meta.get("fresh_sitemap_pending") or {}
    waiting = [tuple(x) for x in pending.get("items") or []]
    roots = meta.get("sitemap_roots") or []
    age = days_since(meta.get("fresh_sitemap_at"))
    if not roots or (age is not None and age * 1440 < config.FRESH_SITEMAP_MINUTES):
        return waiting
    store.set_meta(db, site, fresh_sitemap_at=now_iso())
    old = {k: dict(meta.get(f"fresh_sitemap_{k}") or {}) for k in VALIDATORS}
    try:
        found, new = _read_sitemaps(roots, old)
    except Exception as e:
        log(f"[fresh] {site}: sitemap check failed ({err_text(e)}); tried again at the next check")
        return waiting
    items, capped = _new_items(db, site, meta, found, waiting)
    validators = None if capped else new          # capped: read it all again next time, so nothing is skipped
    if items:
        store.set_meta(db, site, fresh_sitemap_pending={"validators": validators, "items": items})
        return items
    store.set_meta(db, site, fresh_sitemap_pending=None, **_validator_meta(validators))
    _note_ok(db, site)
    return []


def _validator_meta(validators):
    return {f"fresh_sitemap_{k}": validators[k] for k in VALIDATORS} if validators else {}


def _read_sitemaps(roots, old):
    """({page url: lastmod} from every sitemap that changed, the validators to keep once these are processed). An
    index whose changed children could not all be read this time keeps its old validators, so it is read again."""
    new = {k: dict(v) for k, v in old.items()}
    found, budget = {}, [CHILDREN_PER_TICK]
    for root in roots:
        body = _fetch_changed(root, old, new)
        if body is None:
            continue
        kind, entries = discover.parse_sitemap(body)
        if kind == "urlset":
            found.update(entries)
        elif not _read_children(entries, old, new, found, budget):
            for k in ("etag", "lastmod", "sha1"):
                new[k].pop(root, None)
                if root in old[k]:
                    new[k][root] = old[k][root]
    return found, new


def _read_children(entries, old, new, found, budget):
    """Read the children an index lists as changed (or new), at most budget[0] of them. True when none was left."""
    complete = True
    for child, listed in entries:
        if listed and listed == old["listed"].get(child):
            continue                                   # the index says it has not changed
        if budget[0] <= 0:
            complete = False
            continue
        budget[0] -= 1
        body = _fetch_changed(child, old, new)
        if listed:
            new["listed"][child] = listed
        if body is not None:
            kind, items = discover.parse_sitemap(body)
            if kind == "urlset":
                found.update(items)
    return complete


def _fetch_changed(url, old, new):
    """The sitemap's body when it changed since the stored validators, else None (HTTP 304, or the same body).
    The validators it answered with go into `new`. Raises when it does not answer."""
    headers = {}
    if old["etag"].get(url):
        headers["If-None-Match"] = old["etag"][url]
    if old["lastmod"].get(url):
        headers["If-Modified-Since"] = old["lastmod"][url]
    r = get(url, timeout=(10, 60), headers=headers)
    if r.status_code == 304:
        return None
    if r.status_code != 200:
        raise RuntimeError(f"{url} answered HTTP {r.status_code}")
    body = discover.unzip(url, r.content)
    sha = hashlib.sha1(body).hexdigest()
    for k, v in (("etag", r.headers.get("ETag")), ("lastmod", r.headers.get("Last-Modified")), ("sha1", sha)):
        if v:
            new[k][url] = v
        else:
            new[k].pop(url, None)
    return None if sha == old["sha1"].get(url) else body


def _new_items(db, site, meta, found, waiting):
    """(items, capped): sitemap pages the engine does not know, or whose lastmod moved past the stored one (only when
    the site's lastmod values are trustworthy), plus those still waiting; newest first, at most the site's cap."""
    host = urlsplit(meta.get("base") or config.site_base(site)).netloc
    have = {r["url"]: parse_ts(r["lastmod"]) for r in db.execute("SELECT url, lastmod FROM urls WHERE site=?", (site,))}
    trusted, now = sitemaps.lastmod_trusted(meta), now_iso()
    items = {x[0]: x for x in waiting}
    for loc, lastmod in found.items():
        url, lm = norm(loc), parse_ts(lastmod)
        if not url or url in items or discover.ASSET_RE.search(urlsplit(url).path) or not same_site(url, host):
            continue
        if url in have and not (trusted and lm and have[url] and lm > have[url]):
            continue
        items[url] = (url, "page", lm.isoformat() if lm else now, None)
    cap = min(config.AUDIT_SITE_MAX.get(site, SITEMAP_ITEMS_DEFAULT), SITEMAP_ITEMS_DEFAULT)   # a tick stays light
    ordered = sorted(items.values(), key=lambda x: (x[2], x[0]), reverse=True)
    return ordered[:cap], len(ordered) > cap


# ---------------------------------------------------------------- processing

def ingest(db, changes):
    """Record and audit the changed URLs now. Returns the URLs of the sites that answered.

    A page that does not answer (a network error, no status, 429, 5xx, a bot challenge) is tried once more after 5-10 s.
    If it fails again its site is REMOVED FROM `changes` IN PLACE: the tick's inspection, submission and acknowledge()
    then see only the sites that answered, so the failed site's watermark (or sitemap state) does not move and the next
    tick tries it again. Audits already saved for that site stay. Fetch failures never raise; database errors do."""
    urls = []
    for site in list(changes):
        got = _ingest_site(db, site, changes[site])
        if got is None:
            del changes[site]
        else:
            urls += got
    db.commit()
    return urls


def _ingest_site(db, site, items):
    meta = store.get_meta(db, site)
    rp = audit.robots_parser(meta.get("robots", ""))
    listed = "in_wp" if meta.get("wp") else "in_sitemap"     # where the change was seen: the REST API or the sitemap
    done = []
    for url, kind, modified, published in items:
        db.execute(f"""INSERT INTO urls(url, site, kind, lastmod, {listed}, first_seen, last_seen, published)
                       VALUES(?,?,?,?,1,?,?,?)
                       ON CONFLICT(url) DO UPDATE SET {listed}=1, lastmod=excluded.lastmod, last_seen=excluded.last_seen,
                         published=COALESCE(urls.published, excluded.published)""",
                   (url, site, kind, modified, now_iso(), now_iso(), published))
        rec, cause = _fetch(url, rp)
        if cause:
            # The previous audit is kept: a page that did not answer is not a successful audit.
            log(f"[fresh] {site}: {url} unavailable ({cause}); this site waits for the next tick")
            _note_failure(db, site)
            return None
        audit.save(db, rec, modified)
        done.append(url)
    _note_ok(db, site)
    log(f"[fresh] {site}: {len(items)} new or updated: " + ", ".join(u for u, *_ in items[:5]) + (" ..." if len(items) > 5 else ""))
    return done


def _fetch(url, rp):
    """(audit record, None), or (record, why) when the page failed twice, 5-10 s apart."""
    rec, cause = {}, None
    for attempt in (1, 2):
        try:
            rec = audit.fetch_page(url, rp)
            cause = _failure(rec)
        except Exception as e:
            rec, cause = {}, err_text(e)
        if not cause:
            return rec, None
        if attempt == 1:
            _sleep(_uniform(5, 10))
    return rec, cause


def _failure(rec):
    status = rec.get("status")
    if rec.get("error"):
        return str(rec["error"])[:100] + (f", HTTP {status}" if status else "")
    if status is None:
        return "no answer"
    if status == 429 or status >= 500:
        return f"HTTP {status}"
    return None


def _note_failure(db, site):
    n = int(store.get_meta(db, site).get("fresh_failures") or 0) + 1
    store.set_meta(db, site, fresh_failures=n)
    if n >= UNREACHABLE_AFTER:
        alerts.add(db, site, None, "fresh_site_unreachable", "warn",
                   f"{site} has not answered the fresh check for an hour; its new posts wait")
        db.commit()


def _note_ok(db, site):
    if store.get_meta(db, site).get("fresh_failures"):
        store.set_meta(db, site, fresh_failures=0)


def acknowledge(db, changes):
    """Commit each site's progress only after ingest, inspection and submission succeeded: a WordPress site's watermark
    moves to its newest change; a sitemap site keeps the sitemap validators read with these pages."""
    for site, items in changes.items():
        meta = store.get_meta(db, site)
        if not meta.get("wp"):
            pending = meta.get("fresh_sitemap_pending") or {}
            store.set_meta(db, site, fresh_sitemap_pending=None, **_validator_meta(pending.get("validators")))
            continue
        times = [parse_ts(mod) for _, _, mod, _ in items]
        times = [t for t in times if t is not None]
        if times:
            old = parse_ts(meta.get("fresh_watermark"))
            newest = max(times)
            if old is None or newest > old:
                store.set_meta(db, site, fresh_watermark=newest.isoformat())
