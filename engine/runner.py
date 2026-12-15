# -*- coding: utf-8 -*-
"""The runner lease: one engine runner at a time, wherever it runs (the owner's PC or a hosted runner).

The dashboard holds the lease (dashboard/lib/runner.js; docs/hosted-runner.md). A tick takes it before doing any work,
renews it every third of its time-to-live while it works, and releases it at the end. Every request this runner sends
the dashboard then carries X-Runner-Id and X-Runner-Fence; the fence grows whenever the holder changes, so a runner
that lost the lease (a PC that came back after a network outage, a hosted job that hung) is refused or recorded.

On this side the lease is also a local write gate: writes_blocked() names why this process must not change a site,
submit URLs or spend inspection quota, and every such step asks it. It blocks when

  * the lease was refused (another runner holds it): the tick does nothing but its heartbeat (outcome 'standby');
  * the lease was lost while working: a renewal was refused, or none succeeded before the lease's own expiry minus a
    safety margin (the dashboard may already have given it away: the local deadline ends first, by construction).

Without a dashboard (not configured, unreachable, or one from before this change answering 404) a 'pc' runner keeps
today's behaviour only while the owner's last known setting says no hosted runner exists (runner_hosted 'off', the
default): there is then nobody it could collide with. With runner_hosted 'standby' or 'primary' it cannot prove it
holds the lease, so it does no work. A 'hosted' runner never runs without the lease.

Identity: INDEX_ENGINE_RUNNER_ID (default the host name) and INDEX_ENGINE_RUNNER_KIND ('pc', the default, or 'hosted').
"""
import os
import re
import socket
import threading
import time

from .util import log

KINDS = ("pc", "hosted")
TTL_S = 15 * 60
MIN_EVERY_S = 5.0               # renewals never run more often than this
SAFETY_S = 90                   # the local deadline ends this long before the dashboard's expiry (clock skew, latency)
_ID_RE = re.compile(r"[^A-Za-z0-9_.:-]")

CURRENT = None                  # the Lease this process holds, if any


def runner_id():
    rid = os.environ.get("INDEX_ENGINE_RUNNER_ID") or socket.gethostname() or "runner"
    return _ID_RE.sub("-", rid)[:80]


def runner_kind():
    k = (os.environ.get("INDEX_ENGINE_RUNNER_KIND") or "pc").strip().lower()
    return k if k in KINDS else "pc"


class Lease:
    """What this process knows about its runner lease. ok: it may work. legacy: no lease system (see the module doc)."""

    def __init__(self, ok, why=None, fence=None, legacy=False, dash=None, ttl_s=TTL_S, primary=None, holder=None,
                 previous=None, hosted_policy="off"):
        self.ok, self.why, self.fence, self.legacy = ok, why, fence, legacy
        self.previous = previous         # the holder before this one, as the dashboard saw it (statebackup.continuity)
        self.hosted_policy = hosted_policy
        self.dash, self.ttl_s, self.primary, self.holder = dash, ttl_s, primary, holder
        self.id, self.kind = runner_id(), runner_kind()
        self.lost = None
        self.deadline = time.monotonic() + ttl_s - SAFETY_S if ok and not legacy else None
        self._stop = threading.Event()
        self._thread = None

    # -------------------------------------------------------------- the local gate
    def blocked(self):
        """Why this process must not write now, or None."""
        if not self.ok:
            return self.why or "this runner does not hold the runner lease"
        if self.legacy:
            return None
        if self.lost:
            return self.lost
        if self.deadline is not None and time.monotonic() > self.deadline:
            self.lost = "the runner lease could not be renewed before it expired"
            return self.lost
        return None

    # -------------------------------------------------------------- renewal
    def renew(self):
        if not self.ok or self.legacy or self.lost:
            return bool(self.ok and not self.lost)
        status, body = self.dash.lease("renew", {"runner_id": self.id, "fence": self.fence, "ttl_s": self.ttl_s})
        if status == 200 and isinstance(body, dict) and body.get("ok"):
            self.deadline = time.monotonic() + self.ttl_s - SAFETY_S
            return True
        if status == 409:
            self.lost = "the runner lease was taken by another runner"
            log(f"[runner] {self.lost}: no more writes from this process")
        return False

    def _loop(self):
        every = max(MIN_EVERY_S, self.ttl_s / 3)
        while not self._stop.wait(every):
            if not self.renew() and self.blocked():
                log(f"[runner] lease lost: {self.blocked()}")
                return

    def start(self):
        if self.ok and not self.legacy and self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="runner-lease", daemon=True)
            self._thread.start()
        return self

    def release(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
        keep = os.environ.get("INDEX_ENGINE_KEEP_LEASE") == "1"     # a hosted job snapshots under it, then releases
        if self.ok and not self.legacy and not self.lost and self.dash is not None and not keep:
            try:
                self.dash.lease("release", {"runner_id": self.id, "fence": self.fence})
            except Exception as e:          # the lease then simply expires
                log(f"[runner] release failed ({type(e).__name__}); the lease expires by itself")
        if self.dash is not None:
            self.dash.set_fence(None, None)


def lease_request(dash, ttl_s=TTL_S):
    """Acquire initially; renew only the original fence for a restored hosted job.

    A lapsed fence is a different state lineage, even with the same runner ID.
    """
    rid, kind = runner_id(), runner_kind()
    original = os.environ.get("INDEX_ENGINE_RUNNER_FENCE") if kind == "hosted" else None
    if original is None:
        return dash.lease("acquire", {"runner_id": rid, "kind": kind, "ttl_s": ttl_s})
    try:
        fence = int(original)
    except (TypeError, ValueError):
        fence = 0
    if fence <= 0:
        return 400, {"ok": False, "why": "invalid original hosted fence"}
    status, body = dash.lease("renew", {"runner_id": rid, "fence": fence, "ttl_s": ttl_s})
    if status == 200 and isinstance(body, dict) and body.get("ok"):
        renewed = body.get("lease") or {}
        if renewed.get("runner_id") != rid or renewed.get("fence") != fence:
            return 409, {"ok": False, "why": "original hosted fence was not confirmed"}
    return status, body


def take(dash, settings, ttl_s=TTL_S):
    """Take the runner lease for this tick or run. -> a Lease (check .ok); it becomes CURRENT."""
    global CURRENT
    kind, rid = runner_kind(), runner_id()
    hosted_policy = str((settings or {}).get("runner_hosted") or "off")
    status, body = (None, None)
    if dash is not None:
        try:
            status, body = lease_request(dash, ttl_s)
        except Exception as e:
            status, body = None, {"why": f"{type(e).__name__}: {str(e)[:120]}"}
    if status == 200 and isinstance(body, dict) and body.get("ok"):
        lease = body["lease"]
        dash.set_fence(rid, lease["fence"])
        prev = body.get("previous") if isinstance(body.get("previous"), dict) else None
        CURRENT = Lease(True, fence=lease["fence"], dash=dash, ttl_s=ttl_s, primary=body.get("primary"),
                        previous=prev, hosted_policy=hosted_policy).start()
        log(f"[runner] {rid} ({kind}) holds the runner lease, fence {lease['fence']}"
            + (" as the standby: the primary has not run for 30 minutes" if body.get("primary") is False else ""))
        return CURRENT
    if status == 409:
        holder = (body or {}).get("holder") or {}
        why = (body or {}).get("why") or f"held by {holder.get('runner_id')}"
        CURRENT = Lease(False, why=f"another runner holds the lease: {why}", holder=holder)
        return CURRENT
    # No answer about the lease: no dashboard, unreachable, or one from before the lease (404).
    if kind == "pc" and hosted_policy == "off":
        CURRENT = Lease(True, legacy=True, why="no runner lease: the owner's settings say only this PC runs")
        if dash is not None:
            log(f"[runner] the runner lease is not available ({status or (body or {}).get('why')}); "
                "running as the only runner (runner_hosted is off)")
        return CURRENT
    why = (f"the runner lease could not be checked ({status or (body or {}).get('why') or 'no dashboard'}) and "
           f"{'a hosted runner may be active (runner_hosted ' + hosted_policy + ')' if kind == 'pc' else 'a hosted runner never runs without it'}")
    CURRENT = Lease(False, why=why)
    return CURRENT


def writes_blocked():
    """Why this process must not change a site, submit or spend inspection quota now; None when it may.

    Fail closed: a process that never took a lease has no runner context, so it may not write, unless coordination
    is explicitly off (INDEX_ENGINE_COORDINATION=off: the unit tests, CI and the PC updater's test run, and the
    owner's documented escape hatch) or it opened a local context on purpose (local_context(), e.g. the selftest
    against its own fake sites). Every engine command that writes (run, tick) takes the lease first."""
    if CURRENT is not None:
        return CURRENT.blocked()
    from . import coordination
    if coordination.mode() == "off":
        return None
    return "this process holds no runner lease (no runner context): run it through `indexengine.py run` or `tick`"


class local_context:
    """with runner.local_context("why"): writes allowed in this process as the only runner (a legacy lease), for
    tools that act on their own private fixtures (the selftest). Restores whatever was CURRENT before."""

    def __init__(self, why):
        self.why, self.prev = why, None

    def __enter__(self):
        global CURRENT
        self.prev = CURRENT
        CURRENT = Lease(True, legacy=True, why=self.why)
        return CURRENT

    def __exit__(self, *exc):
        global CURRENT
        CURRENT = self.prev
        return False


def release():
    global CURRENT
    if CURRENT is not None:
        CURRENT.release()
    CURRENT = None


# ---------------------------------------------------------------- the shared quota ledger (dashboard /api/engine/quota)

def _ledger():
    """The dashboard of a leased runner, or None (legacy or no lease: the local quota count stands alone)."""
    c = CURRENT
    return c.dash if c is not None and c.ok and not c.legacy and c.dash is not None else None


def ledger_required():
    """True when another runner of this engine may spend the same quota (a hosted runner exists, or this is one):
    the shared ledger is then the only count that sees both, and quota-consuming calls fail closed without it."""
    c = CURRENT
    return bool(c is not None and c.ok and not c.legacy and (c.kind == "hosted" or c.hosted_policy in ("standby", "primary")))


def reserve(op, prop, day, want, limit, ttl_s=3 * 3600):
    """Reserve `want` calls of `op` on `prop` for `day` in the shared ledger. -> {"id", "granted"}, or None when there
    is no ledger to ask and none is needed (a single runner: its local count decides). When the ledger is required
    (ledger_required) and cannot be reached the answer is a refusal, {"id": None, "granted": 0, "why"}: fail closed."""
    dash = _ledger()
    if dash is None or want <= 0:
        if want > 0 and ledger_required():
            return {"id": None, "granted": 0, "why": "no shared quota ledger while another runner may spend this quota"}
        return None
    rid = os.urandom(12).hex()
    try:
        r = dash.quota({"action": "reserve", "id": rid, "op": op, "property": prop, "day": day, "want": int(want),
                        "limit": int(limit), "ttl_s": int(ttl_s)})
        return {"id": rid, "granted": max(0, int(r.get("granted") or 0))}
    except Exception as e:
        if ledger_required():
            log(f"[runner] quota ledger not reached ({type(e).__name__}): no {op} calls on {prop} now (fail closed)")
            return {"id": None, "granted": 0, "why": f"quota ledger not reached ({type(e).__name__})"}
        log(f"[runner] quota ledger not reached ({type(e).__name__}); the local count decides (single runner)")
        return None


def settle(rid, used):
    dash = _ledger()
    if dash is None or not rid:
        return False
    try:
        return bool(dash.quota({"action": "settle", "id": rid, "used": int(used)}).get("ok"))
    except Exception as e:
        log(f"[runner] quota settle failed ({type(e).__name__}); the reservation expires as fully used")
        return False

