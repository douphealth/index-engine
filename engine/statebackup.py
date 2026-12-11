# -*- coding: utf-8 -*-
"""Encrypted snapshots of the engine's database, so the engine's state survives the machine it runs on.

    snapshot   SQLite online backup of the live database (consistent while the engine writes), gzip, then AES-256-GCM
               with a key that never leaves the runners (INDEX_ENGINE_BACKUP_KEY, base64 of 32 bytes, or the file
               config.BACKUP_KEY_FILE). Format: b"IEBK1" + 12-byte nonce + ciphertext; the header is authenticated.
    upload     to the dashboard (/api/engine/backup: KV parts of <= 12 MiB, base64), which keeps the newest 7 and
               numbers them (generation). The dashboard only ever holds ciphertext.
    restore    the newest complete snapshot (or a file): the hash is checked, then decrypted, decompressed, written
               next to the target and opened: PRAGMA integrity_check must answer ok and the engine's tables must be
               there before it replaces anything. The database it replaces is kept as <name>.pre-restore.

A restored snapshot is older than the state it replaces by up to one snapshot interval. Anything the engine did in
between (submissions, inspections) is not in it, so after restoring a snapshot older than QUIET_IF_OLDER_H the engine
holds submissions and site changes for QUIET_HOURS (quiet()): it re-reads the sites and the search engines first
instead of repeating sends it no longer remembers. Measured outcomes are unaffected.

Handoff (continuity()): every snapshot records the runner and lease fence it was taken under. When a runner takes the
lease from ANOTHER runner, the state it starts from is continuous only if it is that runner's last word: taken by the
previous holder, under its fence, after its last renewal, with nobody else holding the lease in between. Otherwise
(the PC's daily snapshot while the PC kept ticking, a hosted job that crashed before saving, an unreachable dashboard)
the state is uncertain and the runner goes quiet, the same hold as for an old snapshot. A quiet period travels inside
the snapshots taken during it, so the next hosted job cannot drop it by restoring a fresh cache.

Needs the `cryptography` package (requirements-hosted.txt). The PC's engine runs without it: backups are then off and
the log says so once.
"""
import base64
import datetime as dt
import gzip
import hashlib
import json
import os
import sqlite3
import tempfile
from pathlib import Path

from . import config
from .util import SECRETS, log, now_iso

MAGIC = b"IEBK1"
PART_BYTES = 12 * 1024 * 1024
QUIET_IF_OLDER_H = 1
QUIET_HOURS = 24
REQUIRED_TABLES = ("urls", "audits", "submissions", "gsc_history", "quota")


class BackupError(RuntimeError):
    pass


def _aesgcm():
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    except ImportError:
        raise BackupError("state backups need the cryptography package: pip install -r requirements-hosted.txt")
    return AESGCM


def load_key():
    """The 32-byte key, or None when none is configured."""
    raw = os.environ.get("INDEX_ENGINE_BACKUP_KEY")
    if not raw:
        p = Path(config.BACKUP_KEY_FILE)
        if not p.exists():
            return None
        raw = p.read_text(encoding="utf-8").strip().split()[-1]
    try:
        key = base64.b64decode(raw.strip(), validate=True)
    except ValueError:
        raise BackupError("the backup key is not base64")
    if len(key) != 32:
        raise BackupError("the backup key must be 32 bytes (base64 of 32 random bytes)")
    SECRETS.append(raw.strip())
    return key


def new_key_file(path=None):
    """Create the key file if it does not exist (never overwrite: a lost key makes every snapshot unreadable)."""
    p = Path(path or config.BACKUP_KEY_FILE)
    if p.exists():
        return p, False
    p.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(p), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(base64.b64encode(os.urandom(32)).decode("ascii") + "\n")
    return p, True


def encrypt(plain, key, meta=None):
    meta = meta or {}
    nonce = os.urandom(12)
    head = json.dumps(meta, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ct = _aesgcm()(key).encrypt(nonce, plain, MAGIC + head)
    return MAGIC + len(head).to_bytes(4, "big") + head + nonce + ct


def decrypt(blob, key):
    """-> (plain bytes, meta). Raises BackupError on a wrong key, a damaged or a foreign file."""
    if not blob.startswith(MAGIC) or len(blob) < len(MAGIC) + 4 + 12 + 16:
        raise BackupError("not an Index Engine state snapshot")
    n = int.from_bytes(blob[5:9], "big")
    head = blob[9:9 + n]
    nonce, ct = blob[9 + n:21 + n], blob[21 + n:]
    try:
        plain = _aesgcm()(key).decrypt(nonce, ct, MAGIC + head)
    except Exception:
        raise BackupError("the snapshot cannot be decrypted with this key (wrong key or damaged file)")
    return plain, json.loads(head.decode("utf-8"))


def snapshot(db_path=None, key=None, meta=None):
    """-> (encrypted bytes, meta). The copy is taken with SQLite's online backup, so it is consistent."""
    src_path = Path(db_path or config.DB_PATH)
    if not src_path.exists():
        raise BackupError(f"no database at {src_path}")
    key = key or load_key()
    if key is None:
        raise BackupError("no backup key: set INDEX_ENGINE_BACKUP_KEY or create the key file (indexengine.py backup --new-key)")
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "snap.db"
        src = sqlite3.connect(str(src_path), timeout=30)
        dst = sqlite3.connect(str(copy))
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()
        raw = copy.read_bytes()
    meta = {"taken_at": now_iso(), "db_sha256": hashlib.sha256(raw).hexdigest(), "db_bytes": len(raw),
            "schema": "statebackup.v1", **lineage(), **(meta or {})}
    held = _quiet_until(target=src_path)
    if held:
        meta["quiet_until"] = held
    return encrypt(gzip.compress(raw, 6), key, meta), meta


def check_database(path):
    """Open a restored file and prove it is a usable engine database. -> None or why not."""
    try:
        db = sqlite3.connect(f"file:{Path(path).as_posix()}?mode=ro", uri=True)
        try:
            ok = db.execute("PRAGMA integrity_check").fetchone()[0]
            tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        finally:
            db.close()
    except sqlite3.Error as e:
        return f"{type(e).__name__}: {e}"
    if ok != "ok":
        return f"integrity_check: {ok}"
    missing = [t for t in REQUIRED_TABLES if t not in tables]
    return f"missing tables: {', '.join(missing)}" if missing else None


def restore_bytes(blob, key, target=None, force=False, now=None):
    """Decrypt, verify and install a snapshot as the engine's database. -> meta (with restored_at, quiet_until)."""
    target = Path(target or config.DB_PATH)
    plain, meta = decrypt(blob, key)
    raw = gzip.decompress(plain)
    if meta.get("db_sha256") and hashlib.sha256(raw).hexdigest() != meta["db_sha256"]:
        raise BackupError("the snapshot's database does not match its recorded hash")
    if target.exists() and not force:
        raise BackupError(f"{target} exists: restore only replaces a database with --force (it is kept as .pre-restore)")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".restoring")
    tmp.write_bytes(raw)
    why = check_database(tmp)
    if why:
        tmp.unlink(missing_ok=True)
        raise BackupError(f"the restored database is not usable: {why}")
    if target.exists():
        os.replace(str(target), str(target.with_name(target.name + ".pre-restore")))
    for suffix in ("-wal", "-shm"):
        Path(str(target) + suffix).unlink(missing_ok=True)
    os.replace(str(tmp), str(target))
    t = now or dt.datetime.now(dt.timezone.utc)
    taken = dt.datetime.fromisoformat(str(meta.get("taken_at")).replace("Z", "+00:00"))
    age_h = (t - taken).total_seconds() / 3600
    meta = {**meta, "restored_at": t.isoformat(timespec="seconds"), "age_hours": round(age_h, 2)}
    carried = _parse(meta.pop("quiet_until", None))
    until = t + dt.timedelta(hours=QUIET_HOURS) if age_h > QUIET_IF_OLDER_H else None
    if carried and carried > t and (until is None or carried > until):
        until = carried                     # a quiet period already running when the snapshot was taken goes on
    if until:
        meta["quiet_until"] = until.isoformat(timespec="seconds")
    _marker(target).write_text(json.dumps(meta), encoding="utf-8")
    return meta


def _marker(target=None):
    return Path(target or config.DB_PATH).with_name("restored.json")


def _parse(v):
    try:
        d = dt.datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return d if d.tzinfo else d.replace(tzinfo=dt.timezone.utc)
    except (TypeError, ValueError):
        return None


def _quiet_until(now=None, target=None):
    """The end of the running quiet period (ISO text), or None."""
    p = _marker(target)
    try:
        m = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except (OSError, ValueError):
        return None
    until = _parse(m.get("quiet_until"))
    return until.isoformat(timespec="seconds") if until and until > (now or dt.datetime.now(dt.timezone.utc)) else None


def mark_quiet(reason, now=None, target=None, hours=QUIET_HOURS):
    """Hold submissions and site changes for `hours` (or longer, if a quiet period already runs) because the state is
    uncertain. -> the new quiet_until."""
    t = now or dt.datetime.now(dt.timezone.utc)
    p = _marker(target)
    try:
        m = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    except (OSError, ValueError):
        m = {}
    until = t + dt.timedelta(hours=hours)
    old = _parse(m.get("quiet_until"))
    if old and old > until:
        until = old
    m.update({"quiet_until": until.isoformat(timespec="seconds"), "reason": str(reason)[:300],
              "age_hours": m.get("age_hours", "unknown"), "marked_at": t.isoformat(timespec="seconds")})
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(m), encoding="utf-8")
    log(f"[backup] submissions and site changes wait until {m['quiet_until']}: {reason}")
    return m["quiet_until"]


def lineage():
    """The runner and lease fence this process works under: from the lease it holds, else from the environment the
    hosted job passes between its steps (INDEX_ENGINE_RUNNER_FENCE)."""
    from . import runner
    cur = runner.CURRENT
    if cur is not None and cur.ok and cur.fence:
        return {"runner_id": cur.id, "fence": int(cur.fence)}
    try:
        fence = int(os.environ.get("INDEX_ENGINE_RUNNER_FENCE") or 0)
    except ValueError:
        fence = 0
    return {"runner_id": runner.runner_id(), "fence": fence} if fence > 0 else {}


def continuity(state, previous, fence):
    """Why `state` ({runner_id, fence, taken_at} of the database about to be used) may miss work of the runner that
    held the lease before this one (`previous`, as the dashboard saw it just before `fence` was granted); None when
    it is that runner's last word."""
    if not previous:
        return None                         # nobody held the lease before: nothing can be missing
    state = state or {}
    try:
        pf, sf, nf = int(previous.get("fence") or 0), int(state.get("fence") or 0), int(fence or 0)
    except (TypeError, ValueError):
        return "the lease fences are not readable"
    if nf != pf + 1:
        return f"the lease changed hands between fence {pf} and this runner's fence {nf}"
    if state.get("runner_id") != previous.get("runner_id") or sf != pf:
        return (f"the state was saved by {state.get('runner_id') or 'an unknown runner'} under fence {sf or '?'}, but "
                f"{previous.get('runner_id')} held the lease last (fence {pf})")
    taken, renewed = _parse(state.get("taken_at")), _parse(previous.get("renewed_at"))
    if taken is None or renewed is None or taken < renewed:
        return (f"the state was saved at {state.get('taken_at')}, before {previous.get('runner_id')} last renewed the "
                f"lease ({previous.get('renewed_at')}): what it did after that is not in it")
    return None


def quiet(now=None, target=None):
    """Why submissions and site changes wait after a restore of an older snapshot, or None."""
    p = _marker(target)
    if not p.exists():
        return None
    try:
        m = json.loads(p.read_text(encoding="utf-8"))
        until = dt.datetime.fromisoformat(str(m["quiet_until"]))
    except (OSError, ValueError, KeyError, TypeError):
        return None
    t = now or dt.datetime.now(dt.timezone.utc)
    if t < until:
        why = m.get("reason") or f"state restored from a snapshot {m.get('age_hours')} h old"
        return f"{why}: submissions and site changes wait until {m['quiet_until']} while the engine re-reads what changed"
    return None


# ---------------------------------------------------------------- the dashboard copy

def upload(dash, blob, meta):
    sha = hashlib.sha256(blob).hexdigest()
    sid = f"s{dt.datetime.now(dt.timezone.utc).strftime('%Y%m%d%H%M%S')}{os.urandom(4).hex()}"
    parts = [blob[i:i + PART_BYTES] for i in range(0, len(blob), PART_BYTES)] or [b""]
    begun = dash.backup_begin({"id": sid, "taken_at": meta["taken_at"], "bytes": len(blob), "parts": len(parts),
                               "sha256": sha})
    for n, p in enumerate(parts):
        dash.backup_part(sid, n, base64.b64encode(p).decode("ascii"))
    dash.backup_complete(sid)
    return {"id": sid, "generation": begun.get("generation"), "bytes": len(blob), "parts": len(parts), "sha256": sha}


def download_latest(dash):
    """-> (blob, the dashboard's record) of the newest complete snapshot, hash-checked; (None, None) when there is none."""
    rec = (dash.backup_latest() or {}).get("latest")
    if not rec:
        return None, None
    blob = b"".join(base64.b64decode(dash.backup_get_part(rec["id"], n)) for n in range(rec["parts"]))
    if hashlib.sha256(blob).hexdigest() != rec["sha256"]:
        raise BackupError(f"snapshot {rec['id']} does not match its recorded hash: not restored")
    return blob, rec


def upload_due(dash, hours):
    """True when the dashboard's newest snapshot is older than `hours` (or there is none). Raises when the dashboard
    cannot say: the caller decides (an upload is then attempted)."""
    rec = (dash.backup_latest() or {}).get("latest")
    taken = _parse((rec or {}).get("taken_at"))
    return taken is None or dt.datetime.now(dt.timezone.utc) - taken >= dt.timedelta(hours=hours)


def _install(blob, key, target, force=True):
    meta = restore_bytes(blob, key, target, force=force)
    log(f"[backup] restored the snapshot taken {meta.get('taken_at')} by {meta.get('runner_id') or 'an unknown runner'}"
        f" (fence {meta.get('fence') or '?'})")
    return meta


def handoff(dash, previous, fence, key, cache_file=None, target=None):
    """A hosted job that just took the lease installs the newest state it can trust: the Actions cache file (its own
    kind's last job) when that is the previous holder's last word (continuity()), else the dashboard's newest
    snapshot when that is, else the newer of the two with a quiet period. Fails closed: an unreadable dashboard or a
    state that is not continuous means quiet. -> {"source", "quiet": reason or None}. Raises BackupError when there
    is no state at all (a fresh database would resubmit every URL)."""
    target = Path(target or config.DB_PATH)
    reasons, options, trusted = [], [], False
    if cache_file and Path(cache_file).exists():
        blob = Path(cache_file).read_bytes()
        _, meta = decrypt(blob, key)
        why = continuity(meta, previous, fence)
        if why is None:
            _install(blob, key, target)
            return {"source": "cache", "quiet": None}
        reasons.append(f"cache: {why}")
        options.append((str(meta.get("taken_at") or ""), "cache", lambda b=blob: b))
    try:
        rec = (dash.backup_latest() or {}).get("latest") if dash is not None else None
        if rec:
            state = {"runner_id": rec.get("runner_id"), "fence": rec.get("fence"), "taken_at": rec.get("taken_at")}
            why = continuity(state, previous, fence)
            if why is None:
                trusted = True
                options.append(("~", "dashboard", lambda: download_latest(dash)[0]))  # "~" sorts after any date
            else:
                reasons.append(f"dashboard: {why}")
                options.append((str(rec.get("taken_at") or ""), "dashboard", lambda: download_latest(dash)[0]))
        elif dash is None:
            reasons.append("no dashboard to check for a newer snapshot")
    except Exception as e:
        reasons.append(f"the dashboard's snapshots could not be read ({type(e).__name__})")
    for _, source, get in sorted(options, key=lambda o: o[0], reverse=True):
        try:
            _install(get(), key, target)
        except Exception as e:
            reasons.append(f"{source} snapshot not installed ({type(e).__name__}: {str(e)[:120]})")
            continue
        if trusted and source == "dashboard":
            reasons = []                     # the continuous snapshot is installed: nothing uncertain remains
        if reasons:
            mark_quiet(f"state handoff from {(previous or {}).get('runner_id') or 'an earlier runner'} is uncertain: "
                       + "; ".join(reasons), target=target)
        return {"source": source, "quiet": "; ".join(reasons) or None}
    raise BackupError("; ".join(reasons) or "no state snapshot to start from: upload one from the PC first "
                      "(docs/hosted-runner.md stage 2)")


def pc_handback(dash, lease, db_path=None):
    """The PC took the lease back from another runner (a hosted job): its own database misses what that runner did.
    Install the dashboard's newest snapshot when it is the other runner's last word and newer than the local state;
    otherwise keep the local database and go quiet. Never raises. Call with the database closed. -> what happened."""
    previous = getattr(lease, "previous", None) or {}
    target = Path(db_path or config.DB_PATH)
    if not previous or previous.get("runner_id") in (None, lease.id):
        return None
    try:
        key = load_key()
        rec = (dash.backup_latest() or {}).get("latest") if dash is not None else None
        if not rec:
            why = "the dashboard holds no snapshot from it"
        elif key is None:
            why = "no backup key on this PC to read its snapshot"
        else:
            state = {"runner_id": rec.get("runner_id"), "fence": rec.get("fence"), "taken_at": rec.get("taken_at")}
            why = continuity(state, previous, lease.fence)
            if why is None:
                if str(rec.get("taken_at") or "") <= _last_tick(target):
                    return "kept the local database: it is newer than the other runner's last snapshot"
                blob, _ = download_latest(dash)
                _install(blob, key, target)
                return "installed the other runner's last snapshot"
    except Exception as e:
        why = f"its snapshot could not be read or installed ({type(e).__name__}: {str(e)[:120]})"
    mark_quiet(f"the lease came back from {previous.get('runner_id')} and this database may miss its work: {why}",
               target=target)
    return f"quiet: {why}"


def after_daily_run(dash):
    """Best effort after a successful daily run: snapshot and upload. Never raises."""
    if dash is None:
        return None
    try:
        key = load_key()
        if key is None:
            return None
        blob, meta = snapshot(key=key)
        out = upload(dash, blob, meta)
        log(f"[backup] encrypted state snapshot uploaded: generation {out['generation']}, "
            f"{out['bytes'] / 1e6:.1f} MB in {out['parts']} part(s)")
        return out
    except Exception as e:
        log(f"[backup] no state snapshot this time ({type(e).__name__}: {str(e)[:160]})")
        return None


# ---------------------------------------------------------------- command line (indexengine.py backup / restore)

def _last_tick(path):
    """The newest tick or finished run recorded in a database file (ISO text), or ''."""
    try:
        db = sqlite3.connect(f"file:{Path(path).as_posix()}?mode=ro", uri=True)
        try:
            vals = []
            for sql in ("SELECT MAX(at) FROM ticks", "SELECT MAX(finished_at) FROM local_runs"):
                try:
                    vals.append(db.execute(sql).fetchone()[0] or "")
                except sqlite3.Error:
                    pass
            return max(vals or [""])
        finally:
            db.close()
    except sqlite3.Error:
        return ""


def cli_backup(args, dash=None):
    if args.new_key:
        p, made = new_key_file()
        print(f"{'Created' if made else 'Kept the existing'} backup key file {p}. Copy its one line into the hosted "
              "runner's secret INDEX_ENGINE_BACKUP_KEY; without it no snapshot can be read.")
        if not (args.upload or args.to_file):
            return 0
    blob, meta = snapshot()
    if args.to_file:
        p = Path(args.to_file)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_bytes(blob)
        os.replace(str(tmp), str(p))
        print(f"Encrypted snapshot written: {p} ({len(blob) / 1e6:.1f} MB, taken {meta['taken_at']})")
    every = getattr(args, "upload_if_older", None)
    if args.upload or every:
        if dash is None:
            print("No dashboard configured: nothing uploaded.")
            return 2
        fence = lineage()
        if fence:
            dash.set_fence(fence["runner_id"], fence["fence"])
        if every and not args.upload:
            try:
                if not upload_due(dash, every):
                    print(f"Not uploaded: the dashboard's newest snapshot is under {every} h old.")
                    return 0
            except Exception as e:
                print(f"The dashboard's snapshots could not be listed ({type(e).__name__}); uploading anyway.")
        out = upload(dash, blob, meta)
        print(f"Encrypted snapshot uploaded: generation {out['generation']} ({out['bytes'] / 1e6:.1f} MB, {out['parts']} part(s))")
    return 0


def cli_restore(args, dash=None):
    key = load_key()
    if key is None:
        print("No backup key configured (INDEX_ENGINE_BACKUP_KEY or the key file).")
        return 2
    if getattr(args, "handoff", None):
        info = json.loads(Path(args.handoff).read_text(encoding="utf-8"))
        try:
            out = handoff(dash, info.get("previous"), info.get("fence"), key, cache_file=args.from_file)
        except BackupError as e:
            print(f"No state installed: {e}")
            return 1
        print(json.dumps({"source": out["source"], "quiet": bool(out["quiet"])}))
        return 0
    if args.from_file:
        blob, rec = Path(args.from_file).read_bytes(), {"source": args.from_file}
    else:
        if dash is None:
            print("No dashboard configured and no --from-file: nothing to restore from.")
            return 2
        blob, rec = download_latest(dash)
        if blob is None:
            print("The dashboard holds no snapshot yet.")
            return 2
    target = Path(config.DB_PATH)
    if args.if_newer and target.exists():
        _, meta = decrypt(blob, key)
        mine = _last_tick(target)
        if mine and str(meta.get("taken_at") or "") <= mine:
            print(f"Kept the local database: its last tick ({mine}) is not older than the snapshot ({meta.get('taken_at')}).")
            return 0
    meta = restore_bytes(blob, key, target, force=bool(args.force or args.if_newer))
    print(f"Restored the snapshot taken {meta.get('taken_at')} ({meta.get('age_hours')} h old) into {target}."
          + (f" Submissions and site changes wait until {meta['quiet_until']}." if meta.get("quiet_until") else ""))
    return 0
