# -*- coding: utf-8 -*-
"""Sync with the online dashboard (Cloudflare Pages): pull the owner's decisions and queued runs, push results.

Connection details live OUTSIDE the repo, in D:\\Claude\\SEO-Setup\\Index-Engine-Dashboard.json:
    {"url": "https://<project>.pages.dev", "token": "<ENGINE_TOKEN>"}
or in the environment (INDEX_ENGINE_DASHBOARD_URL / INDEX_ENGINE_DASHBOARD_TOKEN). The token is never printed.
A dashboard failure never stops a run: every call here is best effort and logged.

Site tables are content-addressed: a 'site:*' upload whose content (upload time aside) is the same as the last one
sent to this dashboard is skipped, so a fresh tick that changed one site sends one table, not 22. The hashes live in
site_meta '__dashboard_hashes__' and are forgotten when the dashboard URL changes.
"""
import gzip
import hashlib
import json
import os
import socket
import time
from urllib.parse import quote, urlsplit

import requests

from . import config, store
from .util import SECRETS, days_since, log, now_iso

HEARTBEAT_TIMEOUT = 20      # seconds; one retry 2 s later at most, so a tick is never held up by the dashboard
LOG_MAX = 200_000           # characters of a run log that are uploaded (its end)
HASHES_KEY = "__dashboard_hashes__"
COMMITS_KEY = "__dashboard_commits__"   # generated_at of each site table the dashboard's manifest points at
RESEND_HOURS = 24           # an unchanged site table is still sent once a day, in case the dashboard lost it
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")
STATE_FROM = "_dashboard_url"   # added to a pulled state: the dashboard it came from


class HTTPStatusError(RuntimeError):
    """The dashboard answered with an error status (still a RuntimeError for older callers)."""

    def __init__(self, message, status):
        super().__init__(message)
        self.status = status


def is_local(url):
    """True for a dashboard on this PC (a wrangler preview): localhost, 127.0.0.1 or *.localhost."""
    host = (urlsplit(url or "").hostname or "").lower()
    return host in LOCAL_HOSTS or host.endswith(".localhost")


def _configured():
    """(url, token) from the environment or the connection file; (None, None) when not set up."""
    url, token = os.environ.get("INDEX_ENGINE_DASHBOARD_URL"), os.environ.get("INDEX_ENGINE_DASHBOARD_TOKEN")
    if not (url and token) and config.DASHBOARD_FILE.exists():
        try:
            d = json.loads(config.DASHBOARD_FILE.read_text(encoding="utf-8"))
            url, token = d.get("url"), d.get("token")
        except ValueError:
            log("[dashboard] connection file is not valid JSON - working offline")
    return url, token


def content_hash(body):
    """sha256 of a JSON body with its upload time (generated_at) left out: equal hashes mean equal content."""
    if isinstance(body, dict):
        body = {k: v for k, v in body.items() if k != "generated_at"}
    return hashlib.sha256(json.dumps(body, separators=(",", ":"), default=str).encode("utf-8")).hexdigest()


class Dashboard:
    def __init__(self, url, token):
        self.url = url.rstrip("/")
        self.token = token
        SECRETS.append(token)
        self.s = requests.Session()
        self.s.headers.update({"Authorization": f"Bearer {token}", "X-Engine-Host": socket.gethostname()[:60],
                               "User-Agent": config.UA, "X-Engine-Capabilities": "run,doctor"})
        from .update import version
        if version():
            self.s.headers["X-Engine-Version"] = version()
        self.db = None              # set by track(): where the site-table hashes are kept

    @classmethod
    def from_config(cls):
        url, token = _configured()
        return cls(url, token) if url and token else None

    def track(self, db):
        """Remember in this database what each site table looked like when it was last sent, so an unchanged one is
        not sent again (publish.push calls this)."""
        self.db = db

    def _call(self, method, path, **kw):
        """One API call, retried with backoff on network errors and 5xx (a dropped TLS connection must not cost
        a run's upload)."""
        timeout = kw.pop("timeout", 60)
        for attempt in range(4):
            try:
                r = self.s.request(method, self.url + path, timeout=timeout, **kw)
            except requests.RequestException:
                if attempt == 3:
                    raise
                time.sleep(3 * (attempt + 1))
                continue
            if r.status_code >= 500 and attempt < 3:
                time.sleep(3 * (attempt + 1))
                continue
            if r.status_code >= 300:
                raise HTTPStatusError(f"{method} {path} -> HTTP {r.status_code}: {r.text[:160]}", r.status_code)
            return r.json() if "json" in r.headers.get("Content-Type", "") else r.text

    def set_fence(self, runner_id, fence):
        """Send the runner lease's identity and fence on every later request (engine/runner.py); None clears them."""
        if runner_id and fence:
            self.s.headers.update({"X-Runner-Id": str(runner_id), "X-Runner-Fence": str(int(fence))})
        else:
            self.s.headers.pop("X-Runner-Id", None)
            self.s.headers.pop("X-Runner-Fence", None)

    def lease(self, action, body):
        """POST /api/engine/lease -> (status, json body). Never raises on an HTTP status: 409 is an answer (someone else
        holds it), 404 means a dashboard from before the lease. Tried twice on a network error, 20 s timeout."""
        data = json.dumps({"action": action, **body}, separators=(",", ":")).encode("utf-8")
        for attempt in range(2):
            try:
                r = self.s.request("POST", self.url + "/api/engine/lease", data=data, timeout=HEARTBEAT_TIMEOUT,
                                   headers={"Content-Type": "application/json"})
            except requests.RequestException:
                if attempt:
                    raise
                time.sleep(2)
                continue
            try:
                payload = r.json()
            except ValueError:
                payload = {"why": r.text[:160]}
            if r.status_code >= 500 and not attempt:
                time.sleep(2)
                continue
            return r.status_code, payload

    def quota(self, body):
        """POST /api/engine/quota (reserve / settle / external) -> its JSON answer; raises on failure."""
        return self._call("POST", "/api/engine/quota", json=body, timeout=30)

    def backup_begin(self, meta):
        return self._call("POST", "/api/engine/backup", json={"action": "begin", **meta}, timeout=30)

    def backup_part(self, sid, n, text):
        return self._call("PUT", f"/api/engine/backup?id={quote(sid)}&part={int(n)}", data=text.encode("ascii"),
                          headers={"Content-Type": "text/plain"}, timeout=300)

    def backup_complete(self, sid):
        return self._call("POST", "/api/engine/backup", json={"action": "complete", "id": sid}, timeout=60)

    def backup_latest(self):
        return self._call("GET", "/api/engine/backup", timeout=30)

    def backup_get_part(self, sid, n):
        return self._call("GET", f"/api/engine/backup?id={quote(sid)}&part={int(n)}", timeout=300)

    def put_coord(self, domain, text):
        """Upload this engine's portfolio-coord/1 document for one domain, uncompressed (engine/portfolio_coord.py)."""
        return self._call("PUT", f"/api/engine/ingest/{quote('coord:' + domain, safe=':')}", data=text.encode("utf-8"),
                          headers={"Content-Type": "application/json"}, timeout=60)

    def heartbeat(self, payload):
        """POST /api/engine/heartbeat with the engine's health. Unlike every other call it is tried at most twice,
        2 s apart, with a 20 s timeout, so a tick is never held up by a slow or absent dashboard."""
        data = json.dumps(payload, separators=(",", ":"), default=str).encode("utf-8")
        for attempt in range(2):
            try:
                r = self.s.request("POST", self.url + "/api/engine/heartbeat", data=data, timeout=HEARTBEAT_TIMEOUT,
                                   headers={"Content-Type": "application/json"})
            except requests.RequestException:
                if attempt:
                    raise
                time.sleep(2)
                continue
            if r.status_code >= 500 and not attempt:
                time.sleep(2)
                continue
            if r.status_code >= 300:
                raise HTTPStatusError(f"POST /api/engine/heartbeat -> HTTP {r.status_code}: {r.text[:160]}",
                                      r.status_code)
            return r.json() if "json" in r.headers.get("Content-Type", "") else r.text

    def state(self):
        st = self._call("GET", "/api/engine/state")
        if isinstance(st, dict):
            st.setdefault(STATE_FROM, self.url)     # so apply_state knows which dashboard the settings came from
        return st

    def command(self, cid, status, result=""):
        return self._call("POST", "/api/engine/command", json={"id": cid, "status": status, "result": result})

    def run_start(self, trigger, options):
        return self._call("POST", "/api/engine/run", json={"event": "start", "trigger": trigger, "options": options})["id"]

    def run_finish(self, run_id, status, summary=None, error=None):
        return self._call("POST", "/api/engine/run", json={"event": "finish", "id": run_id, "status": status,
                                                           "summary": summary, "error": error})

    def alerts(self, items, resolved=None):
        """New alerts, plus the ones that cleared by themselves: resolved = [{engine_id, at, resolved_at, reason}]."""
        return self._call("POST", "/api/engine/alerts", json={"alerts": items, "resolved": resolved or []})

    def proposals(self, items, sites):
        """Replace the open link proposals of these sites (approved/applied/rejected ones are kept)."""
        return self._call("POST", "/api/engine/links", json={"proposals": items, "sites": sites}, timeout=120)

    def link_result(self, lid, status, result, applied_at=None):
        return self._call("POST", "/api/engine/link", json={"id": lid, "status": status, "result": result,
                                                            "applied_at": applied_at})

    def cleanups(self, items, sites):
        """Replace the open cleanup proposals of these sites (approved/applied/rejected ones are kept)."""
        return self._call("POST", "/api/engine/cleanups", json={"proposals": items, "sites": sites}, timeout=120)

    def cleanup_result(self, cid, status, result, applied_at=None):
        return self._call("POST", "/api/engine/cleanup", json={"id": cid, "status": status, "result": result,
                                                               "applied_at": applied_at})

    def prunes(self, items, sites):
        """Replace the open prune proposals (noindex / 301) of these sites; decided ones are kept."""
        return self._call("POST", "/api/engine/prunes", json={"proposals": items, "sites": sites}, timeout=120)

    def prune_result(self, pid, status, result, applied_at=None):
        return self._call("POST", "/api/engine/prune", json={"id": pid, "status": status, "result": result,
                                                             "applied_at": applied_at})

    def put(self, key, body, timeout=180, generation=None):
        """Upload one value. A 'site:*' table identical to the last one sent here (upload time aside) is skipped,
        and the answer is then {"ok": True, "skipped": True, "generated_at": <generated_at of the stored table>, "ref"}.
        With generation, a site key is stored under its versioned key (the answer's ref), visible once committed."""
        tracked = self.db is not None and key.startswith("site:") and isinstance(body, dict)
        digest = content_hash(body) if tracked else None
        if tracked:
            last = self._hashes().get(key) or {}
            age = days_since(last.get("sent_at"))
            if last.get("sha") == digest and age is not None and age * 24 < RESEND_HOURS and \
                    (generation is None or last.get("ref") or last.get("plain")):
                answer = {"ok": True, "skipped": True, "generated_at": last.get("at")}
                if generation is not None and last.get("ref"):
                    answer["ref"] = last["ref"]
                return answer
        data = body if isinstance(body, (bytes, bytearray)) else (body if isinstance(body, str) else json.dumps(body, separators=(",", ":")))
        if isinstance(data, str):
            data = data.encode("utf-8")
        # Stored and served gzipped: ~9x smaller uploads and faster dashboard loads.
        headers = {"Content-Type": "application/octet-stream", "X-Content-Gzip": "1"}
        if generation is not None and key.startswith("site:"):
            headers["X-Generation"] = str(generation)
        result = self._call("PUT", f"/api/engine/ingest/{quote(key, safe=':')}", data=gzip.compress(data, 6),
                            headers=headers, timeout=timeout)
        if tracked:
            ref = result.get("ref") if isinstance(result, dict) and generation is not None else None
            self._remember(key, digest, body.get("generated_at"), ref, plain=generation is not None and not ref)
        return result

    def commit(self, generation, sites):
        """Switch each complete site to its values of this generation at once (POST /api/engine/commit)."""
        data = json.dumps({"generation": str(generation), "sites": sites}, separators=(",", ":")).encode("utf-8")
        result = self._call("POST", "/api/engine/commit", data=data, headers={"Content-Type": "application/json"})
        if self.db is not None:
            meta = store.get_meta(self.db, COMMITS_KEY)
            known = dict(meta.get("sites") or {}) if meta.get("url") == self.url else {}
            stale = set(result.get("stale") or []) if isinstance(result, dict) else set()
            known.update({base: g.get("at") for base, g in sites.items() if base not in stale})
            store.set_meta(self.db, COMMITS_KEY, url=self.url, sites=known)
        return result

    def committed_at(self, key):
        """generated_at of the site table last committed under this key, or None."""
        if self.db is None:
            return None
        meta = store.get_meta(self.db, COMMITS_KEY)
        return (meta.get("sites") or {}).get(key) if meta.get("url") == self.url else None

    def forget(self, keys):
        """Forget what was sent under these keys, so they are uploaded again next time (an uncommitted generation)."""
        if self.db is None:
            return
        known = dict(self._hashes())
        if any(known.pop(k, None) is not None for k in list(keys)):
            store.set_meta(self.db, HASHES_KEY, url=self.url, keys=known)

    def put_log(self, run_id, text):
        """This run's own log, under log:<dashboard run id> (the plain 'log' key holds the last full run's)."""
        if not run_id:
            return None
        return self.put(f"log:{int(run_id)}", (text or "")[-LOG_MAX:])

    def stored_at(self, key):
        """generated_at of the table last sent under this key, or None when not known."""
        return (self._hashes().get(key) or {}).get("at") if self.db is not None else None

    def _hashes(self):
        meta = store.get_meta(self.db, HASHES_KEY)
        return (meta.get("keys") or {}) if meta.get("url") == self.url else {}

    def _remember(self, key, digest, at, ref=None, plain=False):
        keys = dict(self._hashes())
        keys[key] = {"sha": digest, "at": at, "sent_at": now_iso()}
        if ref:
            keys[key]["ref"] = ref
        elif plain:
            keys[key]["plain"] = True       # a dashboard without generations stored it under the plain key
        store.set_meta(self.db, HASHES_KEY, url=self.url, keys=keys)


def apply_state(db, state, url=None):
    """Store the owner's URL decisions locally (triage and submission read them) and return the settings.
    url is the dashboard the state came from (default: the one Dashboard.state() noted in it, else the URL in the
    environment). Settings from a dashboard on this PC (a preview) are kept under '__dashboard_local__', so a preview
    never replaces the live settings snapshot."""
    rows = state.get("url_state") or []
    db.execute("DELETE FROM owner_state")
    db.executemany("INSERT OR REPLACE INTO owner_state(url, site, ignored, requested_at) VALUES(?,?,?,?)",
                   [(r["url"], r["site"], int(r.get("ignored") or 0), r.get("requested_at")) for r in rows])
    db.commit()
    settings = state.get("settings") or {}
    url = url or state.get(STATE_FROM) or os.environ.get("INDEX_ENGINE_DASHBOARD_URL")
    key = "__dashboard_local__" if is_local(url) else "__dashboard__"
    store.set_meta(db, key, settings=settings, pulled_at=now_iso())   # fail closed when it is unreachable
    register_sites(settings)
    ignored = sum(1 for r in rows if r.get("ignored"))
    done = sum(1 for r in rows if r.get("requested_at"))
    log(f"[dashboard] pulled: {ignored} ignored URLs, {done} request-indexing marks, settings {sorted(k for k in settings if k != 'engine_last_seen')}")
    return settings


def cached_settings(db):
    """The settings the dashboard last gave us. Used when it cannot be reached, so a pause or a disabled site stays
    in force instead of silently lapsing."""
    meta = store.get_meta(db, "__dashboard__")
    if meta.get("settings"):
        log(f"[dashboard] not connected: keeping the settings pulled at {str(meta.get('pulled_at'))[:16]}")
    register_sites(meta.get("settings") or {})
    return meta.get("settings") or {}


def register_sites(settings):
    """Add the websites the owner listed in the dashboard to this run's site list."""
    added = config.add_sites(settings.get("sites_extra") or [])
    if added:
        log(f"[dashboard] websites added in the dashboard: {', '.join(added)}")
    return added


def safe(fn, *a, what="dashboard call", **kw):
    try:
        return fn(*a, **kw)
    except Exception as e:
        log(f"[dashboard] {what} failed: {str(e)[:200]}")
        return None
