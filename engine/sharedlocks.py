# -*- coding: utf-8 -*-
"""The portfolio's shared URL write lock: the protocol of douphealth/amazon-optimization ace/locks.py, which the
owner chose (2026-12-11) as the one authority every engine that saves WordPress posts takes part in.

One JSON record per page, compare-and-swap on the record's version:

    locks/<host>/<sha1(norm_url)[:20]>.json
    {"url": "...", "fence": 41,
     "holders": [{"engine": "index-engine", "scopes": ["content", "links"], "token": 41, "key": "<idempotency key>",
                  "revision": "<sha1 of the post body read>", "acquired": "...Z", "expires": "...Z"}]}

acquire() refuses while an unexpired holder of another engine shares a scope; otherwise it adds a holder whose token
is fence + 1, conditional on the version it read (of two engines racing, exactly one write lands). check() just before
the save proves the token is still live; release() drops it. Records, keys, scopes and timestamps are byte-for-byte
what ACE writes, so ACE and this engine see each other's holders (tests/test_shared_locks.py runs the same record
through both shapes).

This engine also keeps WPClient.update's own check (the post must still hold exactly the content the change was made
from), which plays the role of ACE's revision check.

Configuration (nothing is locked until the owner sets a store):
    INDEX_ENGINE_LOCKS_URL (or ACE_LOCKS_URL)      github://<owner>/<repo>@<branch> | file:///<dir>
    INDEX_ENGINE_LOCKS_TOKEN (or ACE_LOCKS_TOKEN)  a token that may write that branch (never a general GITHUB_TOKEN)
    or the file config.LOCKS_FILE: one line "<url> <token>" next to the other credentials on the PC.
    INDEX_ENGINE_SHARED_LOCKS  observe (default) | enforce | off
        observe: take and release the lock, log what enforce would have refused, never block a save.
        enforce: no lock, no save (another engine holds the page, or the store cannot be reached: fail closed).
"""
import base64
import hashlib
import json
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

from . import config
from .util import SECRETS, log

ENGINE = "index-engine"
SCOPES = ("content", "links")       # what ACE takes for a body change; a shared scope is a clash
TTL_MINUTES = 30
CAS_TRIES = 5
MODES = ("off", "observe", "enforce")


def _now():
    return datetime.now(timezone.utc)


def _iso(t):
    return t.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse(s):
    return datetime.fromisoformat(str(s).replace("Z", "+00:00"))


def norm_url(url):
    """ACE's join key (ace/config.py norm_url): host without www, path without trailing slash, no query or fragment."""
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        rest = url.strip().split("#", 1)[0].split("?", 1)[0]
        rest = rest.split("://", 1)[1] if "://" in rest else rest.removeprefix("//")
        host, _, path = rest.partition("/")
        return f"{host.lower().removeprefix('www.')}{('/' + path).rstrip('/') if path else ''}"
    return f"{parts.netloc.lower().removeprefix('www.')}{parts.path.rstrip('/')}"


def key_for(url):
    n = norm_url(url)
    return f"{n.split('/', 1)[0]}/{hashlib.sha1(n.encode()).hexdigest()[:20]}.json"


def revision(body):
    return hashlib.sha1(str(body).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- stores: read(key) -> (record|None, version); write

class FileCAS:
    GUARD_TTL = 60

    def __init__(self, root):
        self.root = Path(root)

    def read(self, key):
        path = self.root / key
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return None, None
        return json.loads(raw), hashlib.sha1(raw).hexdigest()

    def write(self, key, record, version):
        path = self.root / key
        path.parent.mkdir(parents=True, exist_ok=True)
        guard = path.with_name(path.name + ".guard")
        try:
            fd = os.open(guard, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            try:
                if time.time() - guard.stat().st_mtime > self.GUARD_TTL:
                    guard.unlink(missing_ok=True)
                    fd = os.open(guard, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                else:
                    return False
            except OSError:
                return False
        try:
            current = hashlib.sha1(path.read_bytes()).hexdigest() if path.exists() else None
            if current != version:
                return False
            tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(record, sort_keys=True), encoding="utf-8")
            tmp.replace(path)
            return True
        finally:
            os.close(fd)
            guard.unlink(missing_ok=True)


class GitHubCAS:
    API = "https://api.github.com"

    def __init__(self, repo, branch, token, session=None):
        import requests
        self.repo, self.branch = repo, branch
        self.session = session or requests.Session()
        if token:
            self.session.headers["Authorization"] = f"Bearer {token}"
        self.session.headers["Accept"] = "application/vnd.github+json"
        self.session.headers["User-Agent"] = config.UA

    def _url(self, key):
        return f"{self.API}/repos/{self.repo}/contents/locks/{key}"

    def read(self, key):
        r = self.session.get(self._url(key), params={"ref": self.branch}, timeout=20)
        if r.status_code == 404:
            return None, None
        r.raise_for_status()
        body = r.json()
        return json.loads(base64.b64decode(body["content"])), body["sha"]

    def write(self, key, record, version):
        payload = {"message": f"lock {record.get('url', key)} fence {record.get('fence')}", "branch": self.branch,
                   "content": base64.b64encode(json.dumps(record, sort_keys=True).encode()).decode()}
        if version:
            payload["sha"] = version
        r = self.session.put(self._url(key), json=payload, timeout=20)
        if r.status_code in (409, 422):
            return False
        r.raise_for_status()
        return True


def _settings():
    """(store url, token) from the environment or config.LOCKS_FILE; ('', '') when not configured."""
    url = os.environ.get("INDEX_ENGINE_LOCKS_URL") or os.environ.get("ACE_LOCKS_URL") or ""
    token = os.environ.get("INDEX_ENGINE_LOCKS_TOKEN") or os.environ.get("ACE_LOCKS_TOKEN") or ""
    if not url:
        try:
            words = config.LOCKS_FILE.read_text(encoding="utf-8").split()
        except OSError:
            words = []
        if words:
            url = words[0]
            token = token or (words[1] if len(words) > 1 else "")
    if token:
        SECRETS.append(token)
    return url.strip(), token.strip()


def store_from(url, token=""):
    if not url:
        return None
    if url.startswith("file://"):
        raw = url[7:]
        if len(raw) >= 3 and raw[0].isalpha() and raw[1] == ":" and raw[2] in ("/", "\\"):
            return FileCAS(Path(raw))
        from urllib.request import url2pathname
        return FileCAS(Path(url2pathname(urlsplit(url).path)))
    if url.startswith("github://"):
        repo, _, branch = url[9:].partition("@")
        return GitHubCAS(repo, branch or "locks", token)
    raise ValueError("the shared lock store must start with github:// or file://")


def mode():
    m = (os.environ.get("INDEX_ENGINE_SHARED_LOCKS") or "observe").strip().lower()
    return m if m in MODES else "observe"


# ---------------------------------------------------------------- the protocol (ace/locks.py Locker)

@dataclass
class Lock:
    ok: bool
    url: str
    token: int = 0
    scopes: list = field(default_factory=list)
    key: str = ""
    revision: str = ""
    detail: str = ""


class Locker:
    def __init__(self, store, engine=ENGINE, ttl_minutes=TTL_MINUTES, now=_now, sleep=time.sleep):
        self.store, self.engine, self.ttl = store, engine, timedelta(minutes=ttl_minutes)
        self.now, self.sleep = now, sleep

    def _live(self, holder):
        try:
            return bool(holder) and _parse(holder["expires"]) > self.now()
        except (KeyError, ValueError, TypeError):
            return False

    def acquire(self, url, scopes, revision="", key=""):
        k = key_for(url)
        for attempt in range(CAS_TRIES):
            try:
                record, version = self.store.read(k)
            except Exception as exc:
                return Lock(False, url, detail=f"lock store unreachable: {type(exc).__name__}")
            record = record or {"url": url, "fence": 0, "holders": []}
            live = [h for h in record.get("holders") or [] if self._live(h)]
            for h in live:
                if h.get("engine") == self.engine and key and h.get("key") == key:
                    return Lock(True, url, h["token"], h.get("scopes", []), key, h.get("revision", ""),
                                "already held (same idempotency key)")
            clash = next((h for h in live if set(h.get("scopes") or []) & set(scopes)), None)
            if clash:
                return Lock(False, url, detail=f"locked by {clash.get('engine')} until {clash.get('expires')} "
                                               f"({', '.join(clash.get('scopes') or [])}, token {clash.get('token')})")
            now = self.now()
            fence = int(record.get("fence") or 0) + 1
            holder = {"engine": self.engine, "scopes": sorted(scopes), "token": fence, "key": key,
                      "revision": revision, "acquired": _iso(now), "expires": _iso(now + self.ttl)}
            try:
                if self.store.write(k, {"url": url, "fence": fence, "holders": live + [holder]}, version):
                    return Lock(True, url, fence, sorted(scopes), key, revision)
            except Exception as exc:
                return Lock(False, url, detail=f"lock store unreachable: {type(exc).__name__}")
            self.sleep(0.2 * (attempt + 1))
        return Lock(False, url, detail="lost every compare-and-swap attempt")

    def check(self, lock):
        try:
            record, _ = self.store.read(key_for(lock.url))
        except Exception:
            return False
        return any(self._live(h) and h.get("token") == lock.token and h.get("engine") == self.engine
                   for h in (record or {}).get("holders") or [])

    def release(self, lock):
        if not lock.ok:
            return False
        k = key_for(lock.url)
        for attempt in range(CAS_TRIES):
            try:
                record, version = self.store.read(k)
            except Exception:
                return False
            holders = (record or {}).get("holders") or []
            if not any(h.get("token") == lock.token for h in holders):
                return False
            kept = [h for h in holders if h.get("token") != lock.token and self._live(h)]
            try:
                if self.store.write(k, {**record, "holders": kept}, version):
                    return True
            except Exception:
                return False
            self.sleep(0.2 * (attempt + 1))
        return False


# ---------------------------------------------------------------- what WPClient.update uses

_locker = [None, None]               # (settings it was built from, Locker | None)


def locker():
    s = _settings()
    if _locker[0] != s:
        try:
            _locker[1] = Locker(store_from(*s)) if s[0] else None
        except ValueError as e:
            log(f"[locks] shared lock store not used: {e}")
            _locker[1] = None
        _locker[0] = s
    return _locker[1]


class Refused(Exception):
    """enforce mode: no lock, so no save."""


class guard:
    """with guard(url, expect) as g: ...; g.check() right before the save. Raises Refused (enforce) on entry or check
    when the page is locked by another engine or the store cannot be reached; in observe mode only logs."""

    def __init__(self, url, expect=None, key=""):
        self.url, self.expect, self.key = url, expect, key
        self.m = mode()
        self.lk = locker() if self.m != "off" and url else None
        self.lock = None

    def _refuse(self, why):
        if self.m == "enforce":
            raise Refused(f"shared write lock: {why}; nothing was saved")
        log(f"[locks] observe: enforce would not save {self.url}: {why}")

    def __enter__(self):
        if self.m != "off" and not self.url:
            # No URL identity: the lock cannot name the page, so another engine could be saving it right now.
            self._refuse("the save names no page address (URL identity is required to take the lock)")
            return self
        if self.lk is None:
            if self.m == "enforce":
                why = ("no lock store is configured" if not _settings()[0]
                       else "the lock store setting is not usable (github://owner/repo@branch or file:///dir)")
                raise Refused(f"shared write lock: enforce is on but {why}; nothing was saved")
            return self
        rev = revision(self.expect) if self.expect is not None else ""
        self.lock = self.lk.acquire(self.url, list(SCOPES), revision=rev,
                                    key=self.key or f"{ENGINE}:{key_for(self.url)}:{rev[:12]}")
        if not self.lock.ok:
            self._refuse(self.lock.detail)
        return self

    def check(self):
        if self.lk is not None and self.lock is not None and self.lock.ok and not self.lk.check(self.lock):
            self._refuse(f"token {self.lock.token} is no longer held")

    def __exit__(self, *exc):
        if self.lk is not None and self.lock is not None and self.lock.ok:
            try:
                if not self.lk.release(self.lock):
                    log(f"[locks] {self.url}: token {self.lock.token} was not released (it expires by itself)")
            except Exception as e:
                log(f"[locks] {self.url}: release failed ({type(e).__name__}); it expires by itself")
        return False
