# -*- coding: utf-8 -*-
"""Interventions made outside the engine: recorded once, measured like the engine's own changes.

The engine measures what it does itself (links, cleanups, prunes, request marks) in the action ledger. Changes made by
hand, by another engine or by a Claude session (a theme edit, a Yoast setting, a redirect, a code deploy such as
douphealth/claw-skills-hub PR 20 on 9 Dec 2026) were measured nowhere: their record lived in a Markdown file and their
"re-measure on Dec 16" in someone's memory. Now each one is a JSON record in INTERVENTIONS_DIR (on this PC, next to the
other Index-Engine files, never in git), and the ledger measures every page it names at 7, 28 and 56 days against
comparable untouched pages, exactly as it measures the engine's own changes (kind `external`).

A record (one object, or a list of them, per *.json file):
  {
    "id": "2026-12-09-openclaw-404-recovery",          # unique, [a-z0-9-], at most 80 characters
    "site": "openclaw-skillshub.com",                   # one of config.SITES
    "urls": ["https://openclaw-skillshub.com/use-cases/..."],   # the pages changed, all on that site (1-200)
    "executed_at": "2026-12-09T12:59:00Z",              # when it went live (ISO 8601 with a zone)
    "change": "what was changed, exactly",
    "hypothesis": "why it should help",
    "expected": "up",                                   # up | down | neutral: the direction expected for the pages
    "actor": "claude-thread",                           # who made it (free text)
    "writer": "aeo-optimization",                       # optional: the automation, [a-z0-9-] (contracts/, coordination)
    "kind": "content",                                  # optional: content|links|technical|schema|redirect|noindex|...
    "ref": "https://github.com/...",                    # optional: PR, commit or ticket
    "backup": "where the pre-change copy is",           # optional but expected for a content or code change
    "rollback": "how to undo it",                       # optional but expected
    "status": "live",                                   # live | rolled_back
    "rolled_back_at": null                              # ISO time when status is rolled_back
  }

load() reads every file, validates every record and keeps it in `interventions` (an invalid record is kept with its
error and measured nowhere; the log and `indexengine.py interventions` say why). ops() gives the ledger its rows.
Read-only towards the sites and Google.
"""
import datetime as dt
import hashlib
import json
import re
from urllib.parse import urlsplit

from . import config
from .util import bare_host, log, norm, now_iso, parse_ts

ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,79}$")
ZONED = re.compile(r"T\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})$")
EXPECTED = ("up", "down", "neutral")
WRITER_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,39}$")
KINDS = ("content", "links", "technical", "schema", "redirect", "noindex", "affiliate", "media", "other")
STATUS = ("live", "rolled_back")
MAX_URLS = 200
TEXT_MAX = 2000


def _text(rec, key, required=False):
    v = rec.get(key)
    if v is None or v == "":
        if required:
            raise ValueError(f"'{key}' is required")
        return None
    if not isinstance(v, str):
        raise ValueError(f"'{key}' must be text")
    return v.strip()[:TEXT_MAX]


def validate(rec, sites=None):
    """The record cleaned, or ValueError with the first problem."""
    if not isinstance(rec, dict):
        raise ValueError("a record must be a JSON object")
    sites = sites if sites is not None else config.SITES
    rid = _text(rec, "id", True)
    if not ID_RE.match(rid):
        raise ValueError("'id' must be 3-80 characters of a-z, 0-9 and '-'")
    site = _text(rec, "site", True).lower()
    if site not in sites:
        raise ValueError(f"site '{site}' is not one of the engine's sites")
    urls = rec.get("urls")
    if not isinstance(urls, list) or not urls or len(urls) > MAX_URLS:
        raise ValueError(f"'urls' must list 1 to {MAX_URLS} pages")
    clean = []
    for u in urls:
        n = norm(u) if isinstance(u, str) else None
        if not n or bare_host(urlsplit(n).netloc) != bare_host(site):
            raise ValueError(f"url {str(u)[:120]!r} is not a page of {site}")
        if n not in clean:
            clean.append(n)
    raw_t = _text(rec, "executed_at", True)
    t = parse_ts(raw_t) if ZONED.search(raw_t) else None      # parse_ts would read a time without a zone as UTC
    if t is None:
        raise ValueError("'executed_at' must be an ISO 8601 time with a zone, e.g. 2026-12-09T12:59:00Z")
    if t > dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1):
        raise ValueError("'executed_at' is in the future")
    expected = (_text(rec, "expected") or "up").lower()
    if expected not in EXPECTED:
        raise ValueError(f"'expected' must be one of {', '.join(EXPECTED)}")
    status = (_text(rec, "status") or "live").lower()
    if status not in STATUS:
        raise ValueError(f"'status' must be one of {', '.join(STATUS)}")
    writer = (_text(rec, "writer") or "").lower() or None
    if writer is not None and not WRITER_RE.match(writer):
        raise ValueError("'writer' must be 2-40 characters of a-z, 0-9 and '-' (e.g. aeo-optimization)")
    kind = (_text(rec, "kind") or "").lower() or None
    if kind is not None and kind not in KINDS:
        raise ValueError(f"'kind' must be one of {', '.join(KINDS)}")
    if rec.get("schema") not in (None, "intervention.v1"):
        raise ValueError("'schema' must be intervention.v1")
    back = parse_ts(_text(rec, "rolled_back_at")) if rec.get("rolled_back_at") else None
    if status == "rolled_back" and back is None:
        raise ValueError("a rolled_back record needs 'rolled_back_at'")
    return {"id": rid, "site": site, "urls": clean, "executed_at": t.astimezone(dt.timezone.utc).isoformat(),
            "change": _text(rec, "change", True), "hypothesis": _text(rec, "hypothesis", True), "expected": expected,
            "actor": _text(rec, "actor") or "owner", "ref": _text(rec, "ref"), "backup": _text(rec, "backup"),
            "rollback": _text(rec, "rollback"), "status": status, "writer": writer, "kind": kind,
            "rolled_back_at": back.astimezone(dt.timezone.utc).isoformat() if back else None}


def load(db, folder=None, sites=None):
    """Read every record file. -> {ok, invalid, files}. Records no longer in any file stay (the ledger never forgets)."""
    folder = folder or config.INTERVENTIONS_DIR
    got = {"ok": 0, "invalid": 0, "files": 0}
    if not folder.is_dir():
        return got
    now = now_iso()
    seen = set()
    for path in sorted(folder.glob("*.json")):
        got["files"] += 1
        raw = path.read_bytes()
        sha = hashlib.sha1(raw).hexdigest()
        try:
            data = json.loads(raw.decode("utf-8-sig"))
        except (ValueError, UnicodeDecodeError) as e:
            _bad(db, f"file:{path.stem}"[:80], path.name, sha, f"not valid JSON: {e}", now)
            got["invalid"] += 1
            continue
        for i, rec in enumerate(data if isinstance(data, list) else [data]):
            try:
                r = validate(rec, sites)
            except ValueError as e:
                rid = rec.get("id") if isinstance(rec, dict) and isinstance(rec.get("id"), str) else f"{path.stem}#{i}"
                _bad(db, rid[:80], path.name, sha, str(e), now)
                got["invalid"] += 1
                continue
            if r["id"] in seen:
                _bad(db, r["id"], path.name, sha, "the same id appears twice", now)
                got["invalid"] += 1
                continue
            seen.add(r["id"])
            db.execute("INSERT INTO interventions(id, site, file, sha, data, imported_at, error) VALUES(?,?,?,?,?,?,NULL) "
                       "ON CONFLICT(id) DO UPDATE SET site=excluded.site, file=excluded.file, sha=excluded.sha, "
                       "data=excluded.data, error=NULL, imported_at=CASE WHEN interventions.data=excluded.data "
                       "THEN interventions.imported_at ELSE excluded.imported_at END",
                       (r["id"], r["site"], path.name, sha, json.dumps(r), now))
            got["ok"] += 1
    db.commit()
    if got["files"]:
        log(f"[interventions] {got['ok']} recorded interventions read from {got['files']} files"
            + (f", {got['invalid']} invalid (see `indexengine.py interventions`)" if got["invalid"] else ""))
    return got


def _bad(db, rid, name, sha, error, now):
    log(f"[interventions] {name}: {rid}: {error}")
    # A valid record already stored under this id keeps its data (and its ledger rows); only the error is noted.
    db.execute("INSERT INTO interventions(id, site, file, sha, data, imported_at, error) VALUES(?,NULL,?,?,NULL,?,?) "
               "ON CONFLICT(id) DO UPDATE SET error=excluded.error, file=excluded.file, sha=excluded.sha",
               (rid, name, sha, now, error[:300]))


def ops(db):
    """Ledger rows: one per (record, page). {id, kind, ref, site, url, at, actor, backup, undone}."""
    out = []
    try:
        rows = db.execute("SELECT id, data FROM interventions WHERE data IS NOT NULL").fetchall()
    except Exception:                                   # an older database without the table
        return out
    for r in rows:
        rec = json.loads(r["data"])
        for url in rec["urls"]:
            out.append({"id": "external:" + hashlib.sha1(f"{rec['id']}|{url}".encode()).hexdigest()[:16],
                        "kind": "external", "ref": rec["id"], "site": rec["site"], "url": url,
                        "at": rec["executed_at"], "actor": rec["actor"], "backup": rec.get("backup"),
                        "undone": rec["status"] == "rolled_back", "undone_at": rec.get("rolled_back_at")})
    return out


def report(db):
    """[{record, error, pages: [{url, status, outcomes, next_due}]}] for the command line."""
    out = []
    for r in db.execute("SELECT id, file, data, error FROM interventions ORDER BY id").fetchall():
        rec = json.loads(r["data"]) if r["data"] else None
        pages = []
        if rec:
            for p in db.execute("SELECT url, status, outcomes, next_due, baseline_src FROM action_ledger "
                                "WHERE kind='external' AND op_ref=? ORDER BY url", (rec["id"],)):
                pages.append({"url": p["url"], "status": p["status"], "baseline": p["baseline_src"],
                              "outcomes": json.loads(p["outcomes"] or "{}"), "next_due": p["next_due"]})
        out.append({"id": r["id"], "file": r["file"], "record": rec, "error": r["error"], "pages": pages})
    return out


def print_report(db):
    rows = report(db)
    if not rows:
        print(f"No recorded interventions. Put one JSON record per change in {config.INTERVENTIONS_DIR} "
              "(see engine/interventions.py for the fields).")
        return
    for r in rows:
        rec = r["record"]
        head = f"{r['id']} ({r['file']})"
        if r["error"]:
            head += f"  INVALID: {r['error']}"
        print(head)
        if not rec:
            continue
        print(f"  {rec['site']} | {rec['executed_at']} | {rec['status']} | expected {rec['expected']} | by {rec['actor']}")
        print(f"  change: {rec['change'][:200]}")
        if rec.get("rollback"):
            print(f"  rollback: {rec['rollback'][:200]}")
        for p in r["pages"]:
            cells = []
            for h, ms in sorted(p["outcomes"].items(), key=lambda kv: int(kv[0])):
                for m, c in sorted(ms.items()):
                    if "skip" in c:
                        cells.append(f"{m}@{h}d: skipped ({c['skip']})")
                    elif m in ("index", "refetch"):
                        cells.append(f"{m}@{h}d: {c['y']} vs {c['c']:.0%} of {c['n_c']} comparable pages")
                    else:
                        cells.append(f"google@{h}d: impressions {c.get('impr_lift', 0):+.0%}, clicks "
                                     f"{c.get('clicks_lift', 0):+.0%}"
                                     + (" (site-wide swing)" if c.get("site_swing") else ""))
            due = f" | next measurement {p['next_due'][:10]}" if p["next_due"] else ""
            print(f"    {p['url']} [{p['status']}, baseline {p['baseline']}]{due}")
            for c in cells:
                print(f"      {c}")
