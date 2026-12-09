# -*- coding: utf-8 -*-
"""Search equity at risk: pages that earned Google search traffic in the last ~16 months and are now out of search.

The rest of the engine reads Google's page data over 90 days (perf) and 28-day windows (page_trend). A site that lost its
rankings months ago has almost nothing left in those windows, so a page that once ranked and was later noindexed,
deleted or redirected to the home page looks like any other page with no traffic. On 9 Dec 2026 seven gearuptofit.com
pages with 246 to 762 impressions over 16 months at positions 3.6 to 8.2 were noindexed by an old pruning list, and no
90-day number showed it. This module keeps the long view.

pull(): once a week per property, one Search Analytics call for the ~16 months Search Console keeps (page_equity).
check(): every page above EQUITY_MIN_IMPR impressions or EQUITY_MIN_CLICKS clicks is judged from the latest audit, or,
  for a page the audit does not read (deleted, unlisted), from a live read without following redirects (equity_probe):
    noindex          served with noindex (and not by this engine's own owner-approved prune queue)
    gone             404 or 410
    redirect_home    redirects to the home page: Google treats that as a soft 404, so the equity is lost
    canonical_other  declares another page canonical
  A page the owner ignored on the dashboard, or the prune queue noindexed or redirected, is left out.
source(): for a noindexed page on a site with Yoast's public head API, which layer serves the noindex. When Yoast's own
  output says `index` but the page says `noindex`, the tag comes from outside Yoast (the theme's functions.php, a
  plugin, a Code Snippet or an mu-plugin filtering wp_robots): that is where the fix goes, and editing the post's Yoast
  setting would change nothing. On gearuptofit.com that took hours to find by hand (twentyten-child functions.php,
  gutf_prune_noindex_ids()).
raise_alerts(): one grouped `equity_at_risk` alert per site, urgent when a page had EQUITY_HIGH_CLICKS clicks or
  EQUITY_HIGH_IMPR impressions. It clears by itself once every listed page is back in search or deliberately handled.
write_csv(): out/equity_at_risk.csv, the full list with evidence.

Read-only towards Google and the sites. It proposes nothing automatic: bringing a page back is an index-policy decision
for the owner (master prompt section 5), so the alert names the page, its evidence and where the block is served.
"""
import csv
import datetime as dt
import json
import re
from urllib.parse import quote, urlsplit

from . import alerts, config, store
from .audit import _noindex
from .util import bare_host, days_since, fetched, log, norm, now_iso

WINDOW_DAYS = 480               # Search Console keeps 16 months; the API answers with what it has
LAG_DAYS = 2
_META = re.compile(r"<meta\b[^>]*>", re.I)
_ATTR = re.compile(r"""(\w[\w-]*)\s*=\s*(["'])(.*?)\2""", re.S)

STATE_WORDS = {"noindex": "noindex", "gone": "removed (404/410)", "redirect_home": "redirects to the home page",
               "canonical_other": "canonical points elsewhere"}
SOURCE_WORDS = {"outside_yoast": "served outside Yoast (theme, plugin, Code Snippet or mu-plugin)",
                "yoast": "Yoast outputs it (post setting, type default or a Yoast robots filter)"}


# ---------------------------------------------------------------- pull

def due(db, site, force=False):
    age = days_since(store.get_meta(db, site).get("equity_at"))
    return force or age is None or age >= config.EQUITY_REFRESH_DAYS


def pull(db, client, props, force=False, today=None):
    """Google's per-page clicks, impressions and position over ~16 months, at most weekly per property."""
    from . import traffic
    end = (today or dt.date.today()) - dt.timedelta(days=LAG_DAYS)
    start = end - dt.timedelta(days=WINDOW_DAYS - 1)
    todo = [(s, p) for s, p in props.items() if due(db, s, force)]
    if not todo:
        return 0
    n = 0
    for (site, _prop), rows, err in fetched(todo, lambda it: client.search_pages(it[1], start, end)):
        if err:
            log(f"[equity] {site}: 16-month page report failed: {str(err)[:160]}")
            continue
        alias, _seen = traffic.aliaser(db, site)
        agg = {}
        for r in rows:
            url = alias(norm(r["keys"][0]))
            if not url or bare_host(urlsplit(url).netloc) != bare_host(site):
                continue
            c, i, w = agg.get(url, (0, 0, 0.0))
            imp = int(r.get("impressions", 0))
            agg[url] = (c + int(r.get("clicks", 0)), i + imp, w + float(r.get("position") or 0) * imp)
        now = now_iso()
        db.execute("DELETE FROM page_equity WHERE site=?", (site,))
        db.executemany("INSERT OR REPLACE INTO page_equity(url, site, clicks, impr, pos, start, end, at) "
                       "VALUES(?,?,?,?,?,?,?,?)",
                       [(u, site, c, i, round(w / i, 1) if i else None, start.isoformat(), end.isoformat(), now)
                        for u, (c, i, w) in agg.items()])
        store.set_meta(db, site, equity_at=now)
        n += 1
        log(f"[equity] {site}: {len(agg)} pages with Google impressions since {start.isoformat()}")
    db.commit()
    return n


# ---------------------------------------------------------------- judge

def _home(site, url):
    p = urlsplit(url or "")
    return bare_host(p.netloc) == bare_host(site) and (p.path or "/") in ("/", "") and not p.query


def _handled(db, url):
    """The owner ignored the page, or the prune queue (owner-approved) noindexed or redirected it."""
    for sql in ("SELECT 1 FROM owner_state WHERE url=? AND ignored=1",
                "SELECT 1 FROM prune_ops WHERE url=? AND status='applied'"):
        try:
            if db.execute(sql, (url,)).fetchone():
                return True
        except Exception:                               # an older database without the table
            pass
    return False


def judge(site, a=None, probe=None):
    """(state, detail) for an equity page from its audit row (a) or live probe; state None when it is in search."""
    if a is not None and a["status"] is not None:
        status, hops, final = a["status"], a["hops"] or 0, a["final_url"]
        if status in (404, 410):
            return "gone", f"HTTP {status}"
        if status != 200:
            return None, None                           # a server error is the site's alert, not a lost page
        if hops and _home(site, final):
            return "redirect_home", "redirects to the home page"
        if a["noindex"]:
            return "noindex", f"noindex ({a['noindex_src'] or 'meta'})"
        if a["canonical_state"] == "other":
            return "canonical_other", f"canonical to {a['canonical']}"
        return None, None
    if probe is not None and probe["status"]:
        s = probe["status"]
        if s in (404, 410):
            return "gone", f"HTTP {s}"
        if s in (301, 302, 307, 308) and _home(site, probe["location"]):
            return "redirect_home", "redirects to the home page"
        if s == 200 and probe["noindex"]:
            return "noindex", "noindex"
    return None, None


def candidates(db, site):
    return db.execute("SELECT url, clicks, impr, pos FROM page_equity WHERE site=? AND (impr>=? OR clicks>=?) "
                      "ORDER BY clicks DESC, impr DESC", (site, config.EQUITY_MIN_IMPR, config.EQUITY_MIN_CLICKS)).fetchall()


def _audit(db, url):
    return db.execute("SELECT status, hops, final_url, noindex, noindex_src, canonical, canonical_state FROM audits "
                      "WHERE url=?", (url,)).fetchone()


def check(db, site):
    """[{url, clicks, impr, pos, state, detail, source}] for the site's equity pages that are out of search now."""
    out = []
    for r in candidates(db, site):
        url = r["url"]
        if _handled(db, url):
            continue
        probe = db.execute("SELECT status, location, noindex FROM equity_probe WHERE url=?", (url,)).fetchone()
        state, detail = judge(site, _audit(db, url), probe)
        if not state:
            continue
        src = db.execute("SELECT verdict FROM noindex_src WHERE url=?", (url,)).fetchone() if state == "noindex" else None
        out.append({"url": url, "clicks": r["clicks"], "impr": r["impr"], "pos": r["pos"], "state": state,
                    "detail": detail, "source": src["verdict"] if src else None})
    return out


# ---------------------------------------------------------------- live reads

def _probe_one(url, session):
    r = session.get(url, allow_redirects=False, timeout=(8, 25), headers={"User-Agent": config.UA})
    noindex = 0
    if r.status_code == 200:
        metas = []
        for tag in _META.findall(r.text[:300_000]):
            attrs = {k.lower(): v for k, _q, v in _ATTR.findall(tag)}
            if attrs.get("name"):
                metas.append((attrs["name"].lower(), (attrs.get("content") or "").lower()))
        noindex = int(bool(_noindex(metas, r.headers.get("X-Robots-Tag"))))
    return r.status_code, (r.headers.get("Location") or "")[:300], noindex


def probe(db, site, session=None, limit=None):
    """Live reads (no redirects followed) of equity pages the audit has no answer for, each at most weekly."""
    import requests
    s = session or requests
    limit = config.EQUITY_PROBE_PER_SITE if limit is None else limit
    rows = [r["url"] for r in candidates(db, site)
            if _audit(db, r["url"]) is None and bare_host(urlsplit(r["url"]).netloc) == bare_host(site)]
    due_urls = []
    for url in rows:
        p = db.execute("SELECT at FROM equity_probe WHERE url=?", (url,)).fetchone()
        if p is None or (days_since(p["at"]) or 0) >= 7:
            due_urls.append(url)
        if len(due_urls) >= limit:
            break
    for url in due_urls:
        try:
            status, loc, noindex = _probe_one(url, s)
        except Exception as e:
            status, loc, noindex = 0, type(e).__name__, 0
        db.execute("INSERT OR REPLACE INTO equity_probe(url, site, status, location, noindex, at) VALUES(?,?,?,?,?,?)",
                   (url, site, status, loc, noindex, now_iso()))
    db.commit()
    return len(due_urls)


def _yoast_verdict(base, url, session):
    r = session.get(f"{base}/wp-json/yoast/v1/get_head?url={quote(url, safe='')}", timeout=(8, 25),
                    headers={"User-Agent": config.UA, "Accept": "application/json"})
    if r.status_code != 200 or "json" not in (r.headers.get("Content-Type") or ""):
        return None, "no_yoast_api"
    try:
        robots = ((r.json() or {}).get("json") or {}).get("robots") or {}
    except ValueError:
        return None, "no_yoast_api"
    idx = str(robots.get("index") or "").lower()
    if idx == "noindex":
        return json.dumps(robots)[:500], "yoast"
    if idx == "index":
        return json.dumps(robots)[:500], "outside_yoast"
    return json.dumps(robots)[:500], "unknown"


def source(db, site, items, session=None, limit=None):
    """Which layer serves each noindex (Yoast's head API, read-only), at most weekly per page."""
    import requests
    s = session or requests
    limit = config.EQUITY_SOURCE_PER_SITE if limit is None else limit
    base = config.site_base(site)
    n = 0
    for it in items:
        if it["state"] != "noindex" or n >= limit:
            continue
        row = db.execute("SELECT at FROM noindex_src WHERE url=?", (it["url"],)).fetchone()
        if row and (days_since(row["at"]) or 0) < 7:
            continue
        try:
            yoast, verdict = _yoast_verdict(base, it["url"], s)
        except Exception:
            continue
        n += 1
        db.execute("INSERT OR REPLACE INTO noindex_src(url, site, yoast, verdict, at) VALUES(?,?,?,?,?)",
                   (it["url"], site, yoast, verdict, now_iso()))
        it["source"] = verdict
        if verdict == "no_yoast_api":
            break                                       # the site has no Yoast head API: no use asking for the rest
    db.commit()
    return n


def run(db, sites, session=None):
    """Live reads and noindex sources for every site with equity data. -> {site: [items]}"""
    out = {}
    for site in sites:
        if not db.execute("SELECT 1 FROM page_equity WHERE site=? LIMIT 1", (site,)).fetchone():
            continue
        try:
            probe(db, site, session)
            items = check(db, site)
            if items:
                source(db, site, items, session)
            out[site] = items
        except Exception as e:
            log(f"[equity] {site}: check failed: {type(e).__name__}: {str(e)[:160]}")
    return out


# ---------------------------------------------------------------- alerts and report

def _detail(it):
    d = STATE_WORDS[it["state"]] if it["state"] != "noindex" else it["detail"]
    if it.get("source") in SOURCE_WORDS:
        d += ", " + SOURCE_WORDS[it["source"]]
    ev = f"{it['impr']:,} impressions" + (f", {it['clicks']:,} clicks" if it["clicks"] else "")
    if it.get("pos"):
        ev += f", avg position {it['pos']}"
    return f"{d}; {ev} in 16 months"


GROUP = alerts.group_message(
    "that earned Google search traffic in the last 16 months are now out of search",
    "Bring back the ones whose search intent no other live page serves: remove the noindex where it is served, restore "
    "a removed page or 301 it to the closest match (never the home page). A deliberate removal can be ignored on the "
    "dashboard.", details=True)


def _high(it):
    return (it["clicks"] or 0) >= config.EQUITY_HIGH_CLICKS or (it["impr"] or 0) >= config.EQUITY_HIGH_IMPR


def raise_alerts(db, found):
    n = 0
    for site, items in found.items():
        for it in items:
            n += alerts.add_to_group(db, site, "equity_at_risk", "high" if _high(it) else "warn", it["url"],
                                     _detail(it), GROUP, extra={"state": it["state"]})
    db.commit()
    return n


def page_back(db, url, item):
    """Clearing check (alerts.RESOLVE): the page is in search again, or the owner decided about it."""
    if _handled(db, url):
        return "handled by the owner"
    site = db.execute("SELECT site FROM page_equity WHERE url=?", (url,)).fetchone()
    if site is None:
        return "no longer among the pages with search history"
    probe_ = db.execute("SELECT status, location, noindex FROM equity_probe WHERE url=?", (url,)).fetchone()
    a = _audit(db, url)
    if a is None and probe_ is None:
        return None
    state, _ = judge(site["site"], a, probe_)
    return "back in search" if state is None else None


def write_csv(found, path=None):
    path = path or (config.OUT / "equity_at_risk.csv")
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["site", "url", "state", "detail", "noindex_source", "clicks_16m", "impressions_16m", "avg_position"])
        for site, items in sorted(found.items()):
            for it in items:
                w.writerow([site, it["url"], it["state"], it["detail"], it.get("source") or "", it["clicks"], it["impr"],
                            it["pos"] if it["pos"] is not None else ""])
    return path
