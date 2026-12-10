# -*- coding: utf-8 -*-
"""Per-URL writer coordination between the owner's engines (contracts/intervention.v1, contracts/lease.v1).

Four automations change the same WordPress pages: this engine (links, cleanups, prunes), AEO Optimization, Amazon
Optimization and Backlink Command Center, plus Claude threads and the owner by hand. They coordinate through files in
the shared interventions folder on this PC (config.INTERVENTIONS_DIR); each engine only needs file access:

  * intervention records: every writer records each change once, with its `writer` and `kind`. This engine measures
    the records in the folder's top level (engine/interventions.py) and writes its own under index-engine/ (written
    atomically: a temporary file, then a rename), so other engines can see them.
  * leases: before saving a page a writer creates leases/<sha1(normalized url)>.json, saves, then deletes it.

Fail closed. With COORD_MODE 'enforce' (the default), this engine writes nothing to a site unless coordination is
operational: the folder exists and a probe lease can be created, read back and removed (operational()). 'off' is for
tests and read-only tools only (INDEX_ENGINE_COORDINATION=off); it is never assumed.

Lease lifecycle (cross-process, Windows and POSIX). Every step that reads and then changes a lease runs under a per-URL
OS lock (leases/<sha1>.lock: fcntl.flock on POSIX, msvcrt.locking on Windows; the OS drops it when a process dies, so
a crash cannot leave it held):
  acquire    free: created with O_CREAT|O_EXCL (so a writer that takes leases without the lock still races safely);
             expired: replaced atomically (temporary file + os.replace) only if it still holds the expired token read
             under the lock; held: refused.
  renew      extends expires_at, only while the token is ours (Leases renews every third of the lease while a batch
             runs, and stops after COORD_MAX_HOLD_MINUTES, so a hung write cannot hold a page for ever).
  release    deletes the file only while the token is ours.
Ownership is the token, not the writer name: a lease taken by another process of this same engine still blocks;
may_write() runs before a batch takes its leases, so any active lease means someone else is writing.

may_write() also waits COORD_COOLDOWN_HOURS after another writer's recorded change or a save by someone else that
discovery saw (engine/churn.py), and fails closed when it cannot read either.
"""
import contextlib
import datetime as dt
import hashlib
import json
import os
import socket
import threading
import time
import uuid
from pathlib import Path

from . import config
from .util import log, norm, parse_ts

WRITER = "index-engine"
UTC = dt.timezone.utc
LOCK_WAIT_S = 10
PROBE_TTL_S = 600
_probe = {"at": 0.0, "ok": None, "why": None, "dir": None}


def mode():
    return "off" if str(os.environ.get("INDEX_ENGINE_COORDINATION", config.COORD_MODE)).lower() == "off" else "enforce"


def lease_dir():
    root = Path(config.INTERVENTIONS_DIR)
    return root / "leases" if root.is_dir() else None


def key(url):
    """The normalized identity of a page: every writer must hash the same string."""
    return norm(url) or url


def _paths(url):
    d = lease_dir()
    if d is None:
        return None, None
    h = hashlib.sha1(key(url).encode("utf-8")).hexdigest()
    return d / f"{h}.json", d / f"{h}.lock"


def _now(now=None):
    return now or dt.datetime.now(UTC)


def _read(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


@contextlib.contextmanager
def _locked(lock_path, wait=LOCK_WAIT_S):
    """An exclusive OS lock on lock_path (released by the OS if the process dies)."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    f = open(lock_path, "a+b")
    deadline = time.monotonic() + wait
    try:
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise TimeoutError(f"lease lock {lock_path.name} busy for {wait} s")
                time.sleep(0.05)
        yield
    finally:
        try:
            if os.name == "nt":
                import msvcrt
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        f.close()


def _write_atomic(path, data):
    tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    tmp.write_text(json.dumps(data), encoding="utf-8")
    os.replace(str(tmp), str(path))


def _active(lease, path, now=None):
    if lease is None:
        try:                                          # being written this instant (a writer without the lock), or damaged
            return time.time() - path.stat().st_mtime < 60
        except OSError:
            return False
    exp = parse_ts(lease.get("expires_at"))
    return bool(exp and exp > _now(now))


def holder(url, now=None):
    """The active lease on url (a dict), or None."""
    path, _ = _paths(url)
    if path is None or not path.exists():
        return None
    lease = _read(path)
    if _active(lease, path, now):
        return lease or {"writer": "unknown", "url": key(url)}
    return None


def _new_lease(url, writer, minutes, kind, ref, now):
    t = _now(now)
    return {"schema": "lease.v1", "url": key(url), "writer": writer, "kind": kind, "ref": ref,
            "holder": f"{socket.gethostname()[:40]}:{os.getpid()}", "token": uuid.uuid4().hex,
            "acquired_at": t.isoformat(timespec="seconds"),
            "expires_at": (t + dt.timedelta(minutes=minutes or config.COORD_LEASE_MINUTES)).isoformat(timespec="milliseconds")}


def acquire(url, writer=WRITER, minutes=None, kind=None, ref=None, now=None):
    """Take the lease on url. -> the lease dict, or None when someone else holds it or coordination is not available
    (in mode 'off' without a folder: {} — nothing to coordinate through, allowed only there)."""
    if mode() == "off":                               # tests and read-only tools: nothing to coordinate, nothing touched
        return {}
    path, lock = _paths(url)
    if path is None:
        return None
    lease = _new_lease(url, writer, minutes, kind, ref, now)
    try:
        with _locked(lock):
            if path.exists():
                cur = _read(path)
                if _active(cur, path, now):
                    return None
                # Expired: replace it only if it is still the lease read above (checked under the lock).
                again = _read(path)
                if (again or {}).get("token") != (cur or {}).get("token"):
                    return None
                _write_atomic(path, lease)
            else:
                try:
                    fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                except FileExistsError:               # a writer without the lock created it just now
                    return None
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    json.dump(lease, f)
    except (OSError, TimeoutError) as e:
        log(f"[coordination] {key(url)}: lease not taken ({type(e).__name__}: {str(e)[:80]})")
        return None
    return lease


def renew(lease, minutes=None, now=None):
    """Extend our lease. -> True while it is still ours."""
    if not lease:
        return bool(lease == {} and mode() == "off")
    path, lock = _paths(lease["url"])
    if path is None:
        return False
    try:
        with _locked(lock):
            cur = _read(path)
            if (cur or {}).get("token") != lease["token"]:
                return False
            t = _now(now)
            lease["expires_at"] = (t + dt.timedelta(minutes=minutes or config.COORD_LEASE_MINUTES)).isoformat(timespec="milliseconds")
            _write_atomic(path, lease)
            return True
    except (OSError, TimeoutError):
        return False


def release(lease):
    """Give a lease back: deleted only while the token is ours (a lease that expired and was taken stays)."""
    if not lease:
        return
    path, lock = _paths(lease["url"])
    if path is None:
        return
    try:
        with _locked(lock):
            cur = _read(path)
            if cur and cur.get("token") == lease.get("token"):
                path.unlink()
    except (OSError, TimeoutError) as e:
        log(f"[coordination] {lease['url']}: lease not released ({type(e).__name__}); it expires at {lease.get('expires_at')}")


def operational(force=False):
    """(ok, why): can this process coordinate right now? A probe lease is created, read back and released; cached for
    PROBE_TTL_S. In mode 'off' always (True, 'off')."""
    if mode() == "off":
        return True, "off"
    if (not force and _probe["ok"] is not None and _probe["dir"] == str(config.INTERVENTIONS_DIR)
            and time.monotonic() - _probe["at"] < PROBE_TTL_S):
        return _probe["ok"], _probe["why"]
    ok, why = False, None
    if lease_dir() is None:
        why = f"the shared interventions folder {config.INTERVENTIONS_DIR} does not exist"
    else:
        probe = f"https://coordination.probe/{socket.gethostname()[:40]}-{os.getpid()}/"
        lease = acquire(probe, minutes=1)
        if not lease:
            why = "a probe lease could not be created in the shared folder"
        else:
            back = holder(probe)
            release(lease)
            ok = bool(back and back.get("token") == lease["token"]) and holder(probe) is None
            why = None if ok else "a probe lease could not be read back and released"
    _probe.update(at=time.monotonic(), ok=ok, why=why, dir=str(config.INTERVENTIONS_DIR))
    if not ok:
        log(f"[coordination] site writes are held: {why}")
    return ok, why


def recent_other_change(db, site, url, writer=WRITER, now=None):
    """Why url changed by another writer within COORD_COOLDOWN_HOURS (or why that cannot be known), or None."""
    t = _now(now)
    lo = t - dt.timedelta(hours=config.COORD_COOLDOWN_HOURS)
    u = key(url)
    try:
        rows = db.execute("SELECT data FROM interventions WHERE site=? AND data IS NOT NULL", (site,)).fetchall()
    except Exception as e:                            # fail closed: an unreadable record is not an absent one
        return f"recorded interventions could not be read ({type(e).__name__})"
    for r in rows:
        try:
            rec = json.loads(r["data"])
        except ValueError:
            continue
        if rec.get("writer") == writer or u not in rec.get("urls", ()):
            continue
        at = parse_ts(rec.get("executed_at"))
        if at and lo <= at <= t + dt.timedelta(minutes=5):
            return f"{rec.get('writer') or rec.get('actor') or 'another writer'} changed it at {rec['executed_at']} ({rec['id']})"
    try:
        from . import churn
        saved = [x for x in churn.by_url(db, site).get(u, ()) if lo <= x <= t]
    except Exception as e:
        return f"saves by others could not be read ({type(e).__name__})"
    if saved:
        return f"someone else saved it at {max(saved).isoformat(timespec='minutes')}"
    return None


def may_write(db, site, url, writer=WRITER, now=None, new_change=True):
    """(True, None) or (False, why). An undo (new_change=False) only waits for another holder's active lease."""
    ok, why = operational()
    if not ok:
        return False, f"coordination is not operational: {why}"
    h = holder(url, now)
    if h is not None:                                 # any active lease, this engine's other processes included
        return False, f"{h.get('writer')} ({h.get('holder', 'another process')}) holds it until {h.get('expires_at', 'soon')}"
    if new_change:
        why = recent_other_change(db, site, url, writer, now)
        if why:
            return False, why
    return True, None


def page_of(item):
    """The page an engine change saves: a link is written into its source page; cleanups and prunes change url."""
    return item.get("source") or item.get("url")


def gate(db, items, new_change=True):
    """Split items into (allowed, held back), logging each held-back page once."""
    ok, held = [], []
    for it in items:
        url = page_of(it)
        allowed, why = may_write(db, it.get("site"), url, new_change=new_change) if url else (True, None)
        if allowed:
            ok.append(it)
        else:
            held.append(it)
            log(f"[coordination] {url}: waiting, {why}")
    return ok, held


class Leases:
    """Leases on every page of a batch, held (and renewed) while the batch is applied. Items whose lease could not be
    taken are dropped from .items. Renewal stops after COORD_MAX_HOLD_MINUTES, so the leases of a hung batch expire."""

    def __init__(self, items, kind):
        self.items, self.kind, self.held = list(items), kind, []
        self._stop = threading.Event()
        self._thread = None
        self.lost = []

    def __enter__(self):
        kept = []
        for it in self.items:
            url = page_of(it)
            lease = acquire(url, kind=self.kind, ref=str(it.get("id") or "")) if url else {}
            if lease is None:
                log(f"[coordination] {url}: lease not available; tried again next run")
                continue
            if lease:
                self.held.append(lease)
            kept.append(it)
        self.items = kept
        if self.held:
            self._thread = threading.Thread(target=self._renew, daemon=True)
            self._thread.start()
        return self

    def _renew(self):
        every = max(1.0, config.COORD_LEASE_MINUTES * 60 / 3)
        until = time.monotonic() + config.COORD_MAX_HOLD_MINUTES * 60
        while not self._stop.wait(every) and time.monotonic() < until:
            for lease in self.held:
                if lease["token"] not in [x["token"] for x in self.lost] and not renew(lease):
                    self.lost.append(lease)
                    log(f"[coordination] {lease['url']}: lease lost while writing")

    def __exit__(self, *exc):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        for lease in self.held:
            release(lease)
        self.held = []
        return False


# ---------------------------------------------------------------- this engine's own records

def _records_dir():
    root = Path(config.INTERVENTIONS_DIR)
    return root / WRITER if root.is_dir() else None


OPS = {"links": ("SELECT id, site, source AS url, applied_at FROM link_ops WHERE status='applied' AND applied_at>=?", "links"),
       "cleanup": ("SELECT id, site, url, applied_at FROM cleanup_ops WHERE status='applied' AND applied_at>=?", "content"),
       "prune": ("SELECT id, site, url, action, applied_at FROM prune_ops WHERE status='applied' AND applied_at>=?", None)}


def record_changes(db, module_kind, since):
    """Write an intervention.v1 record (writer index-engine) for each change this engine applied since `since`, into
    <folder>/index-engine/, so the other engines see them. Atomic and idempotent (one file per change id)."""
    d = _records_dir()
    spec = OPS.get(module_kind)
    if d is None or spec is None or mode() == "off":
        return 0
    d.mkdir(parents=True, exist_ok=True)
    n = 0
    try:
        rows = db.execute(spec[0], (since,)).fetchall()
    except Exception as e:
        log(f"[coordination] own change records not written ({type(e).__name__})")
        return 0
    for r in rows:
        kind = spec[1] or ("noindex" if r["action"] == "noindex" else "redirect")
        rid = f"index-engine-{module_kind}-{r['id']}"[:80].lower()
        path = d / f"{rid}.json"
        if path.exists():
            continue
        _write_atomic(path, {"schema": "intervention.v1", "id": rid, "site": r["site"], "urls": [r["url"]],
                             "executed_at": r["applied_at"], "change": f"Index Engine {module_kind} change {r['id']}",
                             "hypothesis": "see the Index Engine action ledger", "writer": WRITER, "kind": kind,
                             "actor": "index-engine", "ref": str(r["id"]), "status": "live"})
        n += 1
    return n
