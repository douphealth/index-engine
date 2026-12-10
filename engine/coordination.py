# -*- coding: utf-8 -*-
"""Per-URL writer coordination between the owner's engines (Index Engine 3.0, contract: contracts/).

Four automations change the same WordPress pages: this engine (links, cleanups, prunes), AEO Optimization, Amazon
Optimization and Backlink Command Center, plus Claude threads and the owner by hand. Each wrote without knowing the
others, so two could save one page minutes apart (one overwriting the other's change) and every measured result on
such a page was confounded. Two shared, file-based contracts in the interventions folder on this PC
(config.INTERVENTIONS_DIR) now coordinate them; no server is needed and each engine only needs file access:

  * intervention records (contracts/intervention.v1.schema.json): every writer records each change once, with its
    `writer` and `kind`; this engine measures them (engine/interventions.py) and reads them here;
  * leases (contracts/lease.v1.schema.json): before saving a page a writer creates leases/<sha1(url)>.json with
    O_CREAT|O_EXCL (atomic on Windows and POSIX file systems), saves, then deletes it. A lease expires after its
    expires_at, so a crashed writer never blocks a page for long.

may_write() says whether this engine may change a page now: not while another writer's lease is active, not within
COORD_COOLDOWN_HOURS of another writer's recorded change, and not within that time of a save by someone else that
discovery saw (engine/churn.py). A page held back is simply retried on a later run. With no interventions folder
(tests, CI, a fresh install) leases are off and only the database checks apply.
"""
import datetime as dt
import hashlib
import json
import os
import uuid
from pathlib import Path

from . import config
from .util import log, norm, parse_ts

WRITER = "index-engine"
UTC = dt.timezone.utc


def lease_dir():
    root = Path(config.INTERVENTIONS_DIR)
    return root / "leases" if root.is_dir() else None


def _path(url):
    d = lease_dir()
    return d / f"{hashlib.sha1((norm(url) or url).encode('utf-8')).hexdigest()}.json" if d else None


def _now(now=None):
    return now or dt.datetime.now(UTC)


def _read(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def holder(url, now=None):
    """The active lease on url (a dict), or None."""
    p = _path(url)
    if p is None or not p.exists():
        return None
    lease = _read(p)
    exp = parse_ts((lease or {}).get("expires_at"))
    if lease is None:
        # Being written this instant, or damaged: treat as held for a minute from the file's own time.
        try:
            age = _now(now).timestamp() - p.stat().st_mtime
        except OSError:
            return None
        return {"writer": "unknown", "url": url} if age < 60 else None
    return lease if exp and exp > _now(now) else None


def acquire(url, writer=WRITER, minutes=None, kind=None, ref=None, now=None):
    """Take the lease on url. -> the lease dict, or None when another writer holds it (or leases are off: {})."""
    p = _path(url)
    if p is None:
        return {}                                        # no shared folder: nothing to coordinate through
    p.parent.mkdir(parents=True, exist_ok=True)
    t = _now(now)
    lease = {"schema": "lease.v1", "url": norm(url) or url, "writer": writer, "kind": kind, "ref": ref,
             "token": uuid.uuid4().hex, "acquired_at": t.isoformat(timespec="seconds"),
             "expires_at": (t + dt.timedelta(minutes=minutes or config.COORD_LEASE_MINUTES)).isoformat(timespec="seconds")}
    for _ in range(2):
        try:
            fd = os.open(str(p), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            if holder(url, now) is not None:
                return None
            # Expired: move it aside atomically (only one taker succeeds), then try to create ours.
            try:
                os.replace(str(p), str(p.with_suffix(f".expired-{uuid.uuid4().hex[:8]}")))
            except OSError:
                return None
            for old in p.parent.glob(p.stem + ".expired-*"):
                try:
                    old.unlink()
                except OSError:
                    pass
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(lease, f)
        return lease
    return None


def release(lease):
    """Give a lease back (only our own: the token must match)."""
    if not lease:
        return
    p = _path(lease["url"])
    cur = _read(p) if p is not None and p.exists() else None
    if cur and cur.get("token") == lease.get("token"):
        try:
            p.unlink()
        except OSError:
            pass


def recent_other_change(db, site, url, writer=WRITER, now=None):
    """Why url changed by another writer within COORD_COOLDOWN_HOURS, or None."""
    t = _now(now)
    lo = t - dt.timedelta(hours=config.COORD_COOLDOWN_HOURS)
    u = norm(url) or url
    try:
        rows = db.execute("SELECT data FROM interventions WHERE site=? AND data IS NOT NULL", (site,)).fetchall()
    except Exception:                                    # an older database without the table
        rows = []
    for r in rows:
        rec = json.loads(r["data"])
        if rec.get("writer") == writer or u not in rec.get("urls", ()):
            continue
        at = parse_ts(rec.get("executed_at"))
        if at and lo <= at <= t + dt.timedelta(minutes=5):
            return f"{rec.get('writer') or rec.get('actor') or 'another writer'} changed it at {rec['executed_at']} ({rec['id']})"
    try:
        from . import churn
        saved = [x for x in churn.by_url(db, site).get(u, ()) if lo <= x <= t]
    except Exception:
        saved = []
    if saved:
        return f"someone else saved it at {max(saved).isoformat(timespec='minutes')}"
    return None


def may_write(db, site, url, writer=WRITER, now=None, new_change=True):
    """(True, None) or (False, why). An undo (new_change=False) only waits for another writer's active lease."""
    h = holder(url, now)
    if h is not None and h.get("writer") != writer:
        return False, f"{h.get('writer')} holds it until {h.get('expires_at', 'soon')}"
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
    """Leases on every page of a batch, held while the batch is applied (a context manager). Items whose page another
    writer took meanwhile are dropped from .items."""

    def __init__(self, items, kind):
        self.items, self.kind, self.held = list(items), kind, []

    def __enter__(self):
        kept = []
        for it in self.items:
            url = page_of(it)
            lease = acquire(url, kind=self.kind, ref=str(it.get("id") or "")) if url else {}
            if lease is None:
                log(f"[coordination] {url}: another writer took it just now; tried again next run")
                continue
            if lease:
                self.held.append(lease)
            kept.append(it)
        self.items = kept
        return self

    def __exit__(self, *exc):
        for lease in self.held:
            release(lease)
        self.held = []
        return False
