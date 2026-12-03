# -*- coding: utf-8 -*-
"""Google Analytics 4, read-only (v3 package R): which GA4 property collects each site, and per landing page the
visits, key events, sales and revenue of the last 90 days, from organic search and from every channel.

Nothing is ever written to Google: the client sends only GETs to the Admin API and runReport POSTs (a read) to the Data
API, with the analytics.readonly scope, using the engine's own service account (the credential file of
engine/config.py). The service account must be a Viewer on a property for the engine to see it.

resolve(db, client, sites)   at most weekly per site. The properties the service account can see (accountSummaries),
                             their web streams and currency. A site maps to the property whose web stream has its host
                             (www. ignored). The owner file <revenue folder>/ga4_properties.json {site: "properties/N"}
                             overrides the mapping. Stored in site_meta ga4 = {property, name, currency, state, why, at,
                             revenue_tracked, tracked_at}, state one of:
                               ok            mapped and readable
                               no_property   no property the engine can see streams this site
                               ambiguous     more than one does: the owner names one in ga4_properties.json
                               no_access     Google refused the property (the service account is not a user of it)
                               api_disabled  the API is switched off in the service account's Cloud project (403
                                             SERVICE_DISABLED); the owner enables it
                               error         anything else (the HTTP status and Google's reason code are kept)
pull(db, client, sites)      full runs only. One report per mapped property: hostName x landingPage x
                             sessionDefaultChannelGroup over the 90 days ending today-2, collapsed to channel 'organic'
                             (Organic Search) and 'all'. A row belongs to the site whose host it is on: never to another
                             site of the engine, and a host no site has ('(not set)', a translation proxy) counts only in a
                             property that collects one site (a shared property cannot place it, so it counts nowhere).
                             A landing page maps to the engine's URL (trailing slash and www. variants); '(not set)' and
                             pages the engine does not know are summed under url '' so the site totals stay exact. Rows in
                             ga4_pages are replaced only after a complete read. Weekly, a 365-day total says whether the
                             property records revenue at all (revenue_tracked): 0 there means 'not tracked', never zero.

Logs carry the site, the HTTP status and Google's reason code only, never a response body.
"""
import datetime as dt
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from . import config, store, traffic
from .util import bare_host, err_text, host_of, is_transient, load_credentials, log, norm, now_iso, parse_ts, retrying

ADMIN = "https://analyticsadmin.googleapis.com/v1beta"
DATA = "https://analyticsdata.googleapis.com/v1beta"
SCOPE = "https://www.googleapis.com/auth/analytics.readonly"
RESOLVE_DAYS = 7                # how often the property mapping is looked up again
TRACKED_DAYS = 7                # how often the 365-day revenue total is read again
WINDOW_DAYS = 90
END_LAG_DAYS = 2                # the window ends two days ago: GA4 data of the last day or two is still incomplete
TRACKED_WINDOW_DAYS = 365
REPORT_LIMIT = 100_000
MAX_PAGES = 5                   # report pages per site (500,000 rows); more is not a landing-page report any more
WORKERS = 4                     # sites read at once (one report each takes 2-6 s; GA4 allows 10 at once per property)
BUDGET_S = 600                  # resolve + pull together, per client (one per run): a slow API never holds the daily run
TIMEOUT = (15, 60)              # connect, read (seconds) of every call
ATTEMPTS = 2                    # a call is tried again once on a dropped connection, a timeout or a 5xx
DIMENSIONS = ("hostName", "landingPage", "sessionDefaultChannelGroup")
METRICS = ("sessions", "keyEvents", "transactions", "purchaseRevenue", "totalRevenue")
ORGANIC = "Organic Search"
STATES = ("ok", "no_property", "ambiguous", "no_access", "api_disabled", "error")
PROPERTY = re.compile(r"^properties/\d{1,20}$")
DISABLED_REASONS = ("SERVICE_DISABLED", "accessNotConfigured")


class OutOfTime(Exception):
    """The run's time for Google Analytics (BUDGET_S) is used up: what was not read keeps its last state and data."""


class GA4Error(Exception):
    """A refused or failed Google Analytics call: the HTTP status and Google's reason code, never the body."""

    def __init__(self, http, status="", reason="", api="Admin"):
        self.http, self.status, self.reason, self.api = http, status or "", reason or "", api
        super().__init__(self.why)

    @property
    def state(self):
        if self.reason in DISABLED_REASONS:
            return "api_disabled"
        if self.http in (401, 403, 404):
            return "no_access"
        return "error"

    @property
    def why(self):
        code = self.reason or self.status
        what = {"api_disabled": f"The Google Analytics {self.api} API is switched off in the engine's Google Cloud project",
                "no_access": "Google Analytics refused the engine's service account"}.get(self.state,
                                                                                         "Google Analytics answered with an error")
        return f"{what} (HTTP {self.http}{' ' + code if code else ''})"


def _error(r, api):
    try:
        err = (r.json() or {}).get("error") or {}
    except ValueError:
        err = {}
    details = [d for d in err.get("details") or [] if isinstance(d, dict)]
    reasons = [str(d.get("reason")) for d in details if d.get("reason")]
    reasons += [str(e.get("reason")) for e in err.get("errors") or [] if isinstance(e, dict) and e.get("reason")]
    reason = next((x for x in reasons if x in DISABLED_REASONS), reasons[0] if reasons else "")
    return GA4Error(r.status_code, str(err.get("status") or ""), reason[:60], api)


class GA4Client:
    """Read-only Google Analytics client with the GSCClient credential pattern (google.py): one set of credentials
    shared by every thread and renewed by one thread at a time, an AuthorizedSession per thread, reads retried once on
    a dropped connection, a timeout or a 5xx (util.retrying / util.is_transient). Every call waits at most 15 s to
    connect and 60 s for an answer, and all calls of one client (one per run: resolve and pull) share BUDGET_S; past it
    a call raises OutOfTime instead of going out."""

    def __init__(self, sa, budget_s=BUDGET_S):
        self.sa = sa
        self._session = None                  # a fixed session for every thread (the tests' stand-in Google)
        self._tls = threading.local()
        self._creds, self._creds_lock = None, threading.Lock()
        self.budget_s, self._t0 = budget_s, None      # the clock starts at the first call

    def _credentials(self):
        with self._creds_lock:
            if self._creds is None:
                from google.oauth2 import service_account
                creds = service_account.Credentials.from_service_account_info(self.sa, scopes=[SCOPE])
                refresh, lock, last = creds.refresh, threading.Lock(), [0.0]

                def refresh_once(request):
                    with lock:
                        if creds.valid and time.time() - last[0] < 30:
                            return                     # another thread renewed it while this one waited
                        refresh(request)
                        last[0] = time.time()

                creds.refresh = refresh_once
                self._creds = creds
            return self._creds

    def _s(self):
        if self._session is not None:
            return self._session
        s = getattr(self._tls, "s", None)
        if s is None:
            from google.auth.transport.requests import AuthorizedSession
            s = self._tls.s = AuthorizedSession(self._credentials())
        return s

    def _left(self):
        now = time.monotonic()
        if self._t0 is None:
            self._t0 = now
        left = self.budget_s - (now - self._t0)
        if left <= 0:
            raise OutOfTime()
        return left

    def _call(self, method, url, what, api, **kw):
        def once():
            left = self._left()                # checked before every attempt; no wait outlasts the budget
            return self._s().request(method, url, timeout=tuple(min(t, max(1.0, left)) for t in TIMEOUT), **kw)
        r = retrying(once, attempts=ATTEMPTS, retry_on=is_transient, what=f"[ga4] {what}")
        if r.status_code != 200:
            raise _error(r, api)
        try:
            return r.json()
        except ValueError:
            raise GA4Error(r.status_code, "", "NOT_JSON", api) from None

    def account_summaries(self):
        """[{property, name}] of every property the service account can see."""
        out, token = [], None
        for _ in range(20):
            params = {"pageSize": 200, **({"pageToken": token} if token else {})}
            j = self._call("GET", f"{ADMIN}/accountSummaries", "accountSummaries", "Admin", params=params)
            for a in j.get("accountSummaries") or []:
                for p in a.get("propertySummaries") or []:
                    if PROPERTY.match(str(p.get("property") or "")):
                        out.append({"property": p["property"], "name": str(p.get("displayName") or "")[:120]})
            token = j.get("nextPageToken")
            if not token:
                break
        return out

    def property(self, prop):
        j = self._call("GET", f"{ADMIN}/{prop}", "properties.get", "Admin")
        return {"name": str(j.get("displayName") or "")[:120], "currency": j.get("currencyCode"),
                "time_zone": j.get("timeZone")}

    def stream_hosts(self, prop):
        """The bare hosts of the property's web streams."""
        hosts, token = set(), None
        for _ in range(10):
            params = {"pageSize": 200, **({"pageToken": token} if token else {})}
            j = self._call("GET", f"{ADMIN}/{prop}/dataStreams", "dataStreams.list", "Admin", params=params)
            for s in j.get("dataStreams") or []:
                uri = ((s.get("webStreamData") or {}).get("defaultUri") or "").strip()
                if uri:
                    host = host_of(uri if "://" in uri else "https://" + uri)
                    if host:
                        hosts.add(bare_host(host.split(":")[0]))
            token = j.get("nextPageToken")
            if not token:
                break
        return hosts

    def run_report(self, prop, body):
        return self._call("POST", f"{DATA}/{prop}:runReport", "runReport", "Data", json=body)


def client(path=None):
    """A read-only client with the engine's service account, or None when there is no credential file."""
    sa, _keys = load_credentials(path or config.CRED_FILE)
    return GA4Client(sa) if sa else None


# ---------------------------------------------------------------- property mapping

def _due(info, days, key="at"):
    at = parse_ts((info or {}).get(key))
    return at is None or (dt.datetime.now(dt.timezone.utc) - at).total_seconds() >= days * 86400


def overrides(folder=None):
    """{site: 'properties/N'} from the owner's ga4_properties.json in the revenue folder; bad entries are skipped."""
    from . import revenue
    path = (folder or revenue.REVENUE_DIR) / revenue.PROPERTIES_FILE
    if not path.is_file():
        return {}
    try:
        obj = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        log(f"[ga4] {path.name} could not be read as JSON; GA4 properties are matched by site address")
        return {}
    out = {}
    for site, prop in (obj.items() if isinstance(obj, dict) else []):
        match = next((s for s in config.SITES if bare_host(s) == bare_host(str(site).strip().lower())), None)
        if match and isinstance(prop, str) and PROPERTY.match(prop.strip()):
            out[match] = prop.strip()
        else:
            log(f"[ga4] {path.name}: skipped an entry that is not a site of the engine with 'properties/<number>'")
    return out


def _save(db, site, **info):
    old = store.get_meta(db, site).get("ga4") or {}
    keep = {k: old.get(k) for k in ("revenue_tracked", "tracked_at", "fetched_at", "unmatched_share", "window")
            if info.get("property") and old.get("property") == info.get("property") and old.get(k) is not None}
    new = {"property": None, "name": None, "currency": None, "time_zone": None, "state": "error", "why": "",
           "revenue_tracked": None, "at": now_iso(), **keep, **info}
    store.set_meta(db, site, ga4=new)
    return new


def _out_of_time(db, client, stage, n):
    db.commit()
    minutes = round(getattr(client, "budget_s", BUDGET_S) / 60)
    log(f"[ga4] the time for Google Analytics in this run ({minutes} minutes) ran out while {stage}: "
        f"{n} site{'' if n == 1 else 's'} keep their last {'mapping' if stage.startswith('finding') else 'data'} "
        "and are read again next run")


def resolve(db, client, sites, force=False, folder=None):
    """Map each site to its GA4 property, at most once a week per site (force: now). Returns {site: state} of the
    sites looked up now. When the run's time for Google Analytics runs out, the sites not looked up yet keep their
    mapping as it was (and are looked up next run)."""
    due = [s for s in sites if force or _due(store.get_meta(db, s).get("ga4"), RESOLVE_DAYS)]
    if not due:
        return {}
    out = {}
    try:
        return _resolve(db, client, due, folder, out)
    except OutOfTime:
        _out_of_time(db, client, "finding the properties", len(due) - len(out))
        return out


def _resolve(db, client, due, folder, out):
    chosen = overrides(folder)
    try:
        props = client.account_summaries()
    except OutOfTime:
        raise
    except Exception as e:
        g = e if isinstance(e, GA4Error) else None
        state, why = (g.state, g.why) if g else ("error", f"Google Analytics could not be reached ({err_text(e, 80)})")
        log("[ga4] the property list could not be read: " + (f"HTTP {g.http} {g.reason or g.status}" if g else err_text(e)))
        for s in due:
            old = store.get_meta(db, s).get("ga4") or {}
            if state == "error" and old.get("property"):
                continue                      # a passing failure: keep the mapping, look again next run
            # 'at' stays empty after a passing failure, so the next run looks again instead of a week later.
            out[s] = _save(db, s, state=state, why=why, **({"at": None} if state == "error" else {}))["state"]
        db.commit()
        return out
    names = {p["property"]: p["name"] for p in props}
    hosts, unreadable = {}, []
    if any(s not in chosen for s in due):
        for p in props:
            try:
                hosts[p["property"]] = client.stream_hosts(p["property"])
            except GA4Error as e:
                unreadable.append(p["property"])
                log(f"[ga4] the web streams of one property could not be read: HTTP {e.http} {e.reason or e.status}")
    details = {}
    for site in due:
        if site in chosen:
            cands, how = [chosen[site]], "named in ga4_properties.json"
        else:
            cands, how = sorted(p for p, hs in hosts.items() if bare_host(site) in hs), "streams this site"
        if not cands:
            why = ("No Google Analytics property the engine can see collects this site's visits"
                   + (f" ({len(unreadable)} propert{'y' if len(unreadable) == 1 else 'ies'} could not be checked)"
                      if unreadable else ""))
            out[site] = _save(db, site, state="no_property", why=why)["state"]
            db.execute("DELETE FROM ga4_pages WHERE site=?", (site,))
            continue
        if len(cands) > 1:
            listed = ", ".join(f"'{names.get(p) or p}'" for p in cands[:4])
            out[site] = _save(db, site, state="ambiguous", why=f"{len(cands)} Google Analytics properties collect this "
                                                              f"site's visits: {listed}. Name the one to use in "
                                                              "ga4_properties.json")["state"]
            db.execute("DELETE FROM ga4_pages WHERE site=?", (site,))
            continue
        prop = cands[0]
        try:
            info = details[prop] if prop in details else details.setdefault(prop, client.property(prop))
        except GA4Error as e:
            log(f"[ga4] {site}: the property could not be read: HTTP {e.http} {e.reason or e.status}")
            out[site] = _save(db, site, property=prop, name=names.get(prop), state=e.state, why=e.why)["state"]
            continue
        except OutOfTime:
            raise
        except Exception as e:
            log(f"[ga4] {site}: the property could not be read: {err_text(e)}")
            out[site] = _save(db, site, property=prop, name=names.get(prop), state="error",
                              why=f"Google Analytics could not be reached ({err_text(e, 80)})")["state"]
            continue
        out[site] = _save(db, site, property=prop, name=info["name"] or names.get(prop), currency=info["currency"],
                          time_zone=info["time_zone"], state="ok", why=f"The property {how}")["state"]
    db.commit()
    counts = {s: sum(1 for v in out.values() if v == s) for s in STATES}
    log("[ga4] properties: " + ", ".join(f"{n} {s}" for s, n in counts.items() if n))
    return out


# ---------------------------------------------------------------- landing-page report

def _window(today=None):
    end = (today or dt.date.today()) - dt.timedelta(days=END_LAG_DAYS)
    return end - dt.timedelta(days=WINDOW_DAYS - 1), end


def _num(v):
    try:
        x = float(v)
    except (TypeError, ValueError):
        return 0.0
    return x if x == x and x not in (float("inf"), float("-inf")) else 0.0


def _report(client, prop, body):
    """Every row of a report (paged by offset), or raises: a partial read never reaches the table."""
    rows, offset = [], 0
    meta = {}
    for _ in range(MAX_PAGES):
        j = client.run_report(prop, dict(body, limit=REPORT_LIMIT, offset=offset))
        got = j.get("rows") or []
        rows.extend(got)
        meta = j.get("metadata") or meta
        total = int(_num(j.get("rowCount")) or 0)
        offset += len(got)
        if not got or offset >= total:
            return rows, meta
    raise GA4Error(200, "", "TOO_MANY_ROWS", "Data")


def _host(site):
    return bare_host(host_of(config.site_base(site)).split(":")[0])


def _mapper(db, site, sole=True):
    """to_url(host, landing page) -> the engine's URL, '' for a page it does not list, or None for a row that is not
    this site's: a row on another site of the engine never is, and in a property that collects several sites neither is
    a row on a host none of them has ('(not set)', a translation proxy); in a property of this site alone it is."""
    alias, _seen = traffic.aliaser(db, site)
    known = {r[0] for r in db.execute("SELECT url FROM urls WHERE site=?", (site,))}
    base = config.site_base(site) + "/"
    mine = _host(site)
    others = {_host(s) for s in config.SITES} - {mine}

    def to_url(host, path):
        h = bare_host(str(host or "").strip().lower().split(":")[0])
        if h != mine and (h in others or not sole):
            return None
        path = (path or "").strip()
        if not path or path == "(not set)":
            return ""
        u = norm(path, base)
        if not u or bare_host(host_of(u)) != bare_host(site):
            return ""
        host = host_of(u)
        for cand in (u, u.replace("://" + host, "://" + (host[4:] if host.startswith("www.") else "www." + host), 1)):
            got = alias(cand)
            if got in known:
                return got
        return ""
    return to_url


def collapse(rows, to_url):
    """{(url, channel): [sessions, key_events, transactions, purchase_revenue, total_revenue]} with channel 'all' for
    every row and 'organic' for Organic Search; unknown landing pages under url ''; rows to_url places on no URL of
    this site (None: another site's host) are left out."""
    out = {}
    for r in rows:
        dims = [d.get("value") for d in r.get("dimensionValues") or []]
        vals = [_num(m.get("value")) for m in r.get("metricValues") or []]
        if len(dims) != len(DIMENSIONS) or len(vals) != len(METRICS):
            continue
        host, page, channel_group = dims
        url = to_url(host, page)
        if url is None:
            continue
        for channel in ("all", "organic") if channel_group == ORGANIC else ("all",):
            acc = out.setdefault((url, channel), [0.0] * len(METRICS))
            for i, v in enumerate(vals):
                acc[i] += v
    return out


def _tracked(client, prop, today):
    end = (today or dt.date.today()) - dt.timedelta(days=1)
    start = end - dt.timedelta(days=TRACKED_WINDOW_DAYS - 1)
    j = client.run_report(prop, {"dateRanges": [{"startDate": start.isoformat(), "endDate": end.isoformat()}],
                                 "metrics": [{"name": "totalRevenue"}, {"name": "purchaseRevenue"}], "limit": 1})
    vals = [_num(m.get("value")) for r in j.get("rows") or [] for m in r.get("metricValues") or []]
    return sum(vals) > 0


def _read(client, prop, body, infos, today):
    """One property's landing-page report and, when due for any of its sites, its 365-day revenue total:
    (rows, metadata, tracked, tracked_at), or the exception (network only: nothing here touches the database)."""
    try:
        rows, meta = _report(client, prop, body)
        tracked, tracked_at = infos[0].get("revenue_tracked"), infos[0].get("tracked_at")
        if any(i.get("revenue_tracked") is None or _due(i, TRACKED_DAYS, "tracked_at") for i in infos):
            tracked, tracked_at = _tracked(client, prop, today), now_iso()
        return rows, meta, tracked, tracked_at
    except Exception as e:
        return e


def pull(db, client, sites, today=None, workers=WORKERS):
    """The 90-day landing-page report of every mapped site. Returns {site: state} of the sites read.
    One report per property, by host: a property that collects several sites is read once and its rows go to the site
    whose host they are on. The first property is read alone: when the Data API is switched off for the project, it is
    asked once, not per site. The others are read side by side; the database is written afterwards, from this thread.
    When the run's time for Google Analytics runs out, a site whose report was not read in full keeps its last state
    and data, untouched (read again next run)."""
    start, end = _window(today)
    body = {"dateRanges": [{"startDate": start.isoformat(), "endDate": end.isoformat()}],
            "dimensions": [{"name": d} for d in DIMENSIONS], "metrics": [{"name": m} for m in METRICS]}
    jobs = []
    for site in sites:
        info = store.get_meta(db, site).get("ga4") or {}
        if info.get("property") and info.get("state") in ("ok", "api_disabled", "error"):
            jobs.append((site, info))
    if not jobs:
        return {}
    by_prop = {}
    for site, info in jobs:
        by_prop.setdefault(info["property"], []).append(info)
    props = list(by_prop)
    got = {props[0]: _read(client, props[0], body, by_prop[props[0]], today)}
    first = got[props[0]]
    rest = props[1:]
    if isinstance(first, OutOfTime) or (isinstance(first, GA4Error) and first.state == "api_disabled"):
        got.update({prop: first for prop in rest})          # no time left, or a project-wide switch: no need to ask again
    elif rest:
        with ThreadPoolExecutor(max_workers=max(1, min(workers, len(rest)))) as ex:
            futures = {prop: ex.submit(_read, client, prop, body, by_prop[prop], today) for prop in rest}
        got.update({prop: f.result() for prop, f in futures.items()})
    out, late = {}, 0
    for site, info in jobs:
        res = got[info["property"]]
        keep = {"at": info.get("at")}
        if isinstance(res, OutOfTime):
            late += 1
            continue
        if isinstance(res, Exception):
            e = res
            if isinstance(e, GA4Error):
                if not (e is first and site != jobs[0][0]):
                    log(f"[ga4] {site}: the landing-page report could not be read: HTTP {e.http} {e.reason or e.status}")
                state, why = e.state, e.why
            else:
                log(f"[ga4] {site}: the landing-page report could not be read: {err_text(e)}")
                state, why = "error", f"Google Analytics could not be reached ({err_text(e, 80)})"
            out[site] = _save(db, site, **{**info, "state": state, "why": why, **keep})["state"]
            continue
        rows, meta, tracked, tracked_at = res
        data = collapse(rows, _mapper(db, site, sole=len(by_prop[info["property"]]) == 1))
        fetched = now_iso()
        db.execute("DELETE FROM ga4_pages WHERE site=?", (site,))
        db.executemany('INSERT INTO ga4_pages(site, url, channel, "start", "end", sessions, key_events, transactions, '
                       'purchase_revenue, total_revenue, fetched_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                       [(site, url, ch, start.isoformat(), end.isoformat(), int(round(v[0])), round(v[1], 3),
                         int(round(v[2])), round(v[3], 6), round(v[4], 6), fetched) for (url, ch), v in sorted(data.items())])
        all_sessions = sum(v[0] for (u, ch), v in data.items() if ch == "all")
        unmatched = (data.get(("", "all")) or [0.0])[0]
        out[site] = _save(db, site, **{**info, "state": "ok", "why": info.get("why") if info.get("state") == "ok" else
                                       "The property streams this site", **keep,
                                       "currency": meta.get("currencyCode") or info.get("currency"),
                                       "revenue_tracked": bool(tracked), "tracked_at": tracked_at, "fetched_at": fetched,
                                       "window": {"start": start.isoformat(), "end": end.isoformat()},
                                       "unmatched_share": round(unmatched / all_sessions, 3) if all_sessions else None})["state"]
        log(f"[ga4] {site}: {len(data)} landing-page rows over {WINDOW_DAYS} days"
            + (f", {unmatched / all_sessions:.0%} of visits on pages the engine does not list" if all_sessions else ""))
    db.commit()
    if late:
        _out_of_time(db, client, "reading the landing-page reports", late)
    return out
