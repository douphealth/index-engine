# -*- coding: utf-8 -*-
"""Fresh-content autopilot: on every tick, find posts and pages published or updated since the last look, and get them
to the search engines within minutes: audit -> Google inspection -> site gate -> Bing/IndexNow.

WordPress sites: one small REST call per site per tick when nothing changed. Sites are read side by side
(config.WP_WORKERS at once, one request per site in flight); the database is used on the calling thread only.
Other sites: at most once per config.FRESH_SITEMAP_MINUTES, one conditional request per sitemap root (ETag /
Last-Modified, or a hash of the body when the server sends neither). Only a changed sitemap is read, and a sitemap index
is followed only into the children that changed, so a metered site (tenderatlas.shop) pays for one request an hour.

A page that does not answer waits on its own (meta fresh_retry, at least RETRY_MINUTES or the site's Retry-After) while
the site's other pages go ahead; a site none of whose pages answered is dropped from this tick (removed from `changes`)
and waits for the next one. Nothing is acknowledged for a site until it was processed."""
import datetime as dt
import hashlib
import random
import time
from urllib.parse import urlsplit

from . import alerts, audit, config, discover, sitemaps, store
from .util import days_since, err_text, fetched, get, log, norm, now_iso, parse_ts, same_site

UNREACHABLE_AFTER = 6           # failed ticks in a row (about an hour) before the owner is told
CHILDREN_PER_TICK = 5           # child sitemaps of an index read in one check
SITEMAP_ITEMS_DEFAULT = 100     # new sitemap URLs taken per tick when config.AUDIT_SITE_MAX has no entry for the site
VALIDATORS = ("etag", "lastmod", "sha1", "listed", "checked")   # per sitemap URL, in meta fresh_sitemap_<name>
RETRY_MINUTES = 30              # a page that failed while its site answered waits at least this long (or its Retry-After)
RETRY_TRIES = 6                 # ... and is left to the daily run's audit after this many failed tries
_sleep, _uniform = time.sleep, random.uniform        # tests replace these


def changed(db, sites):
    """{site: [(url, kind, modified, published)]}: what changed since the last acknowledged look.

    The sites are read side by side and the database is used on this thread only: (a) each site's look is planned
    here, in the sites' order; (b) the reads run on util.fetched's workers, at most config.WP_WORKERS sites at once and
    one request per site in flight, without the database; (c) each result is applied here, in the sites' order, right
    after the log lines its read held. A WordPress read that failed in an unexpected way (not a failed listing) is
    raised, but only after every other site's result is applied: the due sitemap sites were stamped when planned, so a
    result dropped here would wait out FRESH_SITEMAP_MINUTES for nothing."""
    metas, found, jobs = {}, {}, {}
    for site in sites:
        meta = metas[site] = store.get_meta(db, site)
        job = _wp_plan(db, site, meta) if meta.get("wp") else _sitemap_plan(db, site, meta)
        if job[0] == "items":
            found[site] = job[1]
        else:
            jobs[site] = job
    raised = None
    for site, result, error in fetched(list(jobs), lambda s: _read(s, jobs[s]), config.WP_WORKERS):
        try:
            found[site] = _apply(db, site, metas[site], jobs[site], result, error)
        except Exception as e:
            raised = raised or e
    if raised is not None:
        raise raised
    out = {}
    for site in sites:
        items = found[site]
        due, held = _retries(metas[site])
        if due or held:
            items = [x for x in items if x[0] not in held and x[0] not in due] + list(due.values())
        if items:
            out[site] = items          # the watermark moves in acknowledge(), after these are processed
    return out


def _read(site, job):
    """The network part of a planned look, on a worker thread: no database here. A WordPress site's posts then pages,
    None when a listing failed; a sitemap site's (found, new validators), which raises when a sitemap does not answer."""
    if job[0] == "wp":
        _, base, since, wm = job
        items = []
        for typ in ("posts", "pages"):
            got = _wp_listing(site, base, typ, since, wm)
            if got is None:
                return None            # never acknowledge a partial scan: the next tick retries every type
            items += got
        return items
    _, roots, old, _ = job
    return _read_sitemaps(roots, old)


def _apply(db, site, meta, job, result, error):
    """What changed on the site, from its read: on this thread, with the failure count and sitemap state kept."""
    if job[0] == "wp":
        if error is not None:
            raise error
        if result is None:
            _note_failure(db, site)
            return []
        if not result:
            _note_ok(db, site)
        return result
    waiting = job[3]
    if error is not None:
        log(f"[fresh] {site}: sitemap check failed ({err_text(error)}); tried again at the next check")
        return waiting
    found, new = result
    items, capped = _new_items(db, site, meta, found, waiting)
    validators = None if capped else new          # capped: read it all again next time, so nothing is skipped
    if items:
        store.set_meta(db, site, fresh_sitemap_pending={"validators": validators, "items": items})
        return items
    store.set_meta(db, site, fresh_sitemap_pending=None, **_validator_meta(validators))
    _note_ok(db, site)
    return []


def _one(db, site, meta, job):
    """A planned look read and applied on this thread."""
    if job[0] == "items":
        return job[1]
    try:
        result, error = _read(site, job), None
    except Exception as e:
        result, error = None, e
    return _apply(db, site, meta, job, result, error)


def _retries(meta, now=None):
    """({url: item} of the pages that failed earlier and may be tried again now, {url} of those still waiting)."""
    now = now or dt.datetime.now(dt.timezone.utc)
    due, held = {}, set()
    for x in meta.get("fresh_retry") or []:
        try:
            url, kind, modified, published, not_before = x[:5]
        except (TypeError, ValueError):
            continue
        t = parse_ts(not_before)
        if t and t > now:
            held.add(url)
        else:
            due[url] = (url, kind, modified, published)
    return due, held


def _keep_retries(db, site, done, failed):
    """Remember the pages that failed while the site answered others: each waits RETRY_MINUTES (or the Retry-After it
    was given), up to RETRY_TRIES tries; the ones that answered now are forgotten."""
    old = {x[0]: x for x in (store.get_meta(db, site).get("fresh_retry") or []) if isinstance(x, list) and len(x) >= 6}
    failing = {item[0] for item, _ in failed}
    keep = [x for u, x in old.items() if u not in done and u not in failing]
    now = dt.datetime.now(dt.timezone.utc)
    for item, hold in failed:
        tries = int(old[item[0]][5]) + 1 if item[0] in old else 1
        if tries >= RETRY_TRIES:
            log(f"[fresh] {site}: {item[0]} failed {tries} times; left to the daily run's audit")
            continue
        wait = max(RETRY_MINUTES * 60, int(hold or 0))
        keep.append(list(item) + [(now + dt.timedelta(seconds=wait)).isoformat(timespec="seconds"), tries])
    if keep or old:
        store.set_meta(db, site, fresh_retry=keep or None)


# ---------------------------------------------------------------- WordPress: the REST API, since the watermark

def _wp_changes(db, site, meta):
    return _one(db, site, meta, _wp_plan(db, site, meta))


def _wp_plan(db, site, meta):
    """('wp', base, since, watermark); ('items', []) for a site without a watermark, which starts from now."""
    base = meta.get("wp_base") or meta.get("base") or config.site_base(site)
    wm = parse_ts(meta.get("fresh_watermark"))
    if wm is None:
        store.set_meta(db, site, fresh_watermark=now_iso())
        return "items", []
    since = (wm - dt.timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%S")   # WP compares in site time; margin, then exact filter
    return "wp", base, since, wm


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
    return _one(db, site, meta, _sitemap_plan(db, site, meta))


def _sitemap_plan(db, site, meta):
    """('sitemap', roots, old validators, waiting) when the sitemaps are due a look: stamped now, before the read.
    Otherwise ('items', the pages still waiting)."""
    pending = meta.get("fresh_sitemap_pending") or {}
    waiting = [tuple(x) for x in pending.get("items") or []]
    roots = meta.get("sitemap_roots") or []
    age = days_since(meta.get("fresh_sitemap_at"))
    if not roots or (age is not None and age * 1440 < config.FRESH_SITEMAP_MINUTES):
        return "items", waiting
    store.set_meta(db, site, fresh_sitemap_at=now_iso())
    old = {k: dict(meta.get(f"fresh_sitemap_{k}") or {}) for k in VALIDATORS}
    return "sitemap", roots, old, waiting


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
    """Read the children an index lists as changed (or new), at most budget[0] of them, the least recently read first:
    an index without <lastmod> lists every child as a candidate, and reading them in listed order spent the budget on
    the same first ones at every check (net-5). True when none was left."""
    complete = True
    todo = [(c, lm) for c, lm in entries if not (lm and lm == old["listed"].get(c))]   # the index says unchanged
    todo.sort(key=lambda e: old["checked"].get(e[0]) or "")                          # stable: never read first
    for child, listed in todo:
        if budget[0] <= 0:
            complete = False
            continue
        budget[0] -= 1
        body = _fetch_changed(child, old, new)
        new["checked"][child] = now_iso()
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
    from .submit import engine_touched
    ours = engine_touched(db, site)                 # a lastmod the engine's own save moved is not a fresh change
    items = {x[0]: x for x in waiting}
    for loc, lastmod in found.items():
        url, lm = norm(loc), parse_ts(lastmod)
        if not url or url in items or discover.ASSET_RE.search(urlsplit(url).path) or not same_site(url, host):
            continue
        if url in have and not (trusted and lm and have[url] and lm > have[url]):
            continue
        if url in have and url in ours and have[url] and (parse_ts(ours[url]) or have[url]) >= have[url]:
            continue                                # moved by the engine's own save (P0 re-date churn): not re-audited
        items[url] = (url, "page", lm.isoformat() if lm else now, None)
    cap = min(config.AUDIT_SITE_MAX.get(site, SITEMAP_ITEMS_DEFAULT), SITEMAP_ITEMS_DEFAULT)   # a tick stays light
    ordered = sorted(items.values(), key=lambda x: (x[2], x[0]), reverse=True)
    return ordered[:cap], len(ordered) > cap


# ---------------------------------------------------------------- processing

def ingest(db, changes):
    """Record and audit the changed URLs now. Returns the URLs that answered.

    A page that does not answer (a network error, no status, 429, 5xx, a bot challenge) is tried once more after 5-10 s.
    If it fails again it is REMOVED FROM `changes[site]` IN PLACE and waits on its own (meta fresh_retry), while the
    site's pages that answered go on to inspection, submission and acknowledge(). A site none of whose pages answered is
    removed from `changes`, so its watermark (or sitemap state) does not move and the next tick tries it again. Audits
    already saved stay. Fetch failures never raise; database errors do."""
    urls = []
    for site in list(changes):
        got = _ingest_site(db, site, changes[site])
        if got is None:
            del changes[site]
        else:
            ok = set(got)
            changes[site] = [x for x in changes[site] if x[0] in ok]
            urls += got
    db.commit()
    return urls


def _ingest_site(db, site, items):
    meta = store.get_meta(db, site)
    rp = audit.robots_parser(meta.get("robots", ""))
    listed = "in_wp" if meta.get("wp") else "in_sitemap"     # where the change was seen: the REST API or the sitemap
    done, failed = [], []
    for url, kind, modified, published in items:
        db.execute(f"""INSERT INTO urls(url, site, kind, lastmod, {listed}, first_seen, last_seen, published)
                       VALUES(?,?,?,?,1,?,?,?)
                       ON CONFLICT(url) DO UPDATE SET {listed}=1, lastmod=excluded.lastmod, last_seen=excluded.last_seen,
                         published=COALESCE(urls.published, excluded.published)""",
                   (url, site, kind, modified, now_iso(), now_iso(), published))
        rec, cause = _fetch(url, rp)
        if cause:
            # The previous audit is kept: a page that did not answer is not a successful audit.
            log(f"[fresh] {site}: {url} unavailable ({cause})")
            failed.append(((url, kind, modified, published), (rec or {}).get("hold")))
            continue
        audit.save(db, rec, modified)
        done.append(url)
    holds = [hold for _, hold in failed if hold]
    if holds:
        audit.note_come_back(db, site, max(holds))      # the daily audit's failed re-reads wait for it as well
    elif done:
        audit.site_answers_again(db, site)              # answered without "come back later": that wait is over
    if not done:
        log(f"[fresh] {site}: no page answered; this site waits for the next tick")
        _note_failure(db, site)
        return None
    _keep_retries(db, site, set(done), failed)
    _note_ok(db, site)
    log(f"[fresh] {site}: {len(done)} new or updated: " + ", ".join(done[:5]) + (" ..." if len(done) > 5 else "")
        + (f"; {len(failed)} did not answer and wait on their own" if failed else ""))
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
