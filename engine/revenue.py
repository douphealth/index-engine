# -*- coding: utf-8 -*-
"""The owner's own revenue figures, read from files dropped into a folder (v3 package R).

The engine never estimates money. Money appears on the dashboard only where the owner's own records (these files) or
Google Analytics (engine/ga4.py) report it, in the currency they report it in, never converted.

Folder: REVENUE_DIR (env INDEX_ENGINE_REVENUE_DIR, default <portfolio>/Index-Engine-Revenue). The engine reads it once
per full run and never creates, moves or writes anything in it. Every *.csv and *.json in it is one import, apart from
ga4_properties.json (the owner's GA4 property choices, read by engine/ga4.py).

Accepted files
  CSV, one row per amount, header case-insensitive:
      date            or  start, end      ISO dates (2026-11-30); a row covers start..end, at most 92 days
      site and/or url                     a site of the engine; a url must be a page the engine knows on that site
      amount, currency                    a number (at most one million either way) and a three-letter ISO code
      source   (optional, default 'import')   where the figures come from: 'amazon', 'stripe', 'adsense', ...
      kind     (optional, default 'commission')   commission | sale | ad | refund
      orders   (optional)                 how many orders the amount is from (it gives the value its interval)
      returns  (optional)                 returned items: a commission row may be negative only when it has returns
  JSON: {"source": ..., "currency": ..., "rows": [{the same fields}, ...]}; a row's own fields win over the top level.

Validation (the whole file is rejected on the first error, which names its row; the spreadsheet row for a CSV, the
1-based position in 'rows' for JSON): at most 5 MB and 200,000 rows; ISO dates with start <= end <= today; a finite
amount; negative only for a refund or for a commission with returns; one currency per site across the file and every
stored row that stays; the url on the site's own host. Rows whose url the engine does not know are dropped and counted
as rejected, unless they are more than 10% of the rows that name a url: then the file is rejected (a wrong mapping).

Import semantics: the import id is the sha256 of the normalised rows, so the same figures imported twice are a
'duplicate' that changes nothing (a re-saved copy of the file included). New rows of a (source, site) replace the stored
rows of the same (source, site) whose period overlaps theirs: the latest file wins ('replaced' counts them). Each stored
row keeps its import_id and source. A rejected file leaves the revenue table as it was and is recorded once, with its
error, in revenue_imports. Logs carry counts only, never an amount.

Stdlib only.
"""
import csv
import datetime as dt
import hashlib
import io
import json
import math
import os
import re
from pathlib import Path

from . import config, traffic
from .util import bare_host, host_of, log, norm, now_iso

REVENUE_DIR = Path(os.environ.get("INDEX_ENGINE_REVENUE_DIR", config.PORTFOLIO / "Index-Engine-Revenue"))
PROPERTIES_FILE = "ga4_properties.json"     # not a revenue file: engine/ga4.py reads it
MAX_BYTES = 5 * 1024 * 1024
MAX_ROWS = 200_000
MAX_SPAN_DAYS = 92
MAX_AMOUNT = 1e6
MAX_UNKNOWN_URL_SHARE = 0.10
KINDS = ("commission", "sale", "ad", "refund")
DEFAULT_SOURCE, DEFAULT_KIND = "import", "commission"
SUMMARY_ROWS = 20
CURRENCY = re.compile(r"^[A-Z]{3}$")
ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
SOURCE = re.compile(r"^[a-z0-9][a-z0-9 _.-]{0,39}$")
NEEDED = "date (or start and end), site or url, amount and currency"


class Rejected(Exception):
    """The file cannot be imported; the message is shown to the owner as is (and never holds an amount)."""


# ---------------------------------------------------------------- parsing

def _csv_rows(text):
    reader = csv.reader(io.StringIO(text))
    header = next(reader, None)
    if not header or not any(c.strip() for c in header):
        raise Rejected("The file is empty")
    cols = [c.strip().lower() for c in header]
    if len(set(c for c in cols if c)) != len([c for c in cols if c]):
        raise Rejected("Row 1: a column name appears twice")
    _need(set(cols))
    out = []
    for rec in reader:
        if not any(c.strip() for c in rec):
            continue
        if len(out) >= MAX_ROWS:
            raise Rejected(f"The file has more than {MAX_ROWS:,} rows")
        out.append((reader.line_num, {c: v.strip() for c, v in zip(cols, rec) if c}))
    return out


def _json_rows(text):
    try:
        obj = json.loads(text)
    except ValueError:
        raise Rejected("The file is not valid JSON") from None
    if not isinstance(obj, dict) or not isinstance(obj.get("rows"), list):
        raise Rejected('A JSON file needs the form {"source": ..., "currency": ..., "rows": [...]}')
    if len(obj["rows"]) > MAX_ROWS:
        raise Rejected(f"The file has more than {MAX_ROWS:,} rows")
    top = {k: obj.get(k) for k in ("source", "currency", "kind") if obj.get(k) not in (None, "")}
    out = []
    for i, r in enumerate(obj["rows"], start=1):
        if not isinstance(r, dict):
            raise Rejected(f"Row {i}: not an object")
        row = {**top, **{str(k).strip().lower(): v for k, v in r.items() if v not in (None, "")}}
        out.append((i, {k: v if isinstance(v, (int, float)) and not isinstance(v, bool) else str(v).strip()
                        for k, v in row.items()}))
    if out:
        _need(set().union(*(set(r) for _, r in out)))
    return out


def _need(cols):
    if not ("date" in cols or {"start", "end"} <= cols) or not ({"site", "url"} & cols) \
            or not {"amount", "currency"} <= cols:
        raise Rejected(f"The file needs the columns {NEEDED}")


def _day(n, value, what):
    s = str(value or "").strip()
    if not ISO_DATE.match(s):
        raise Rejected(f"Row {n}: the {what} '{s[:20]}' is not a date like 2026-11-30")
    try:
        return dt.date.fromisoformat(s)
    except ValueError:
        raise Rejected(f"Row {n}: the {what} '{s[:20]}' is not a real date") from None


def _number(n, value, what, integer=False):
    s = str(value).strip().replace(",", "") if not isinstance(value, (int, float)) else value
    try:
        x = float(s)
    except (TypeError, ValueError):
        raise Rejected(f"Row {n}: the {what} is not a number") from None
    if not math.isfinite(x):
        raise Rejected(f"Row {n}: the {what} is not a finite number")
    if integer and (x < 0 or x != int(x)):
        raise Rejected(f"Row {n}: the {what} must be a whole number of 0 or more")
    return int(x) if integer else x


def _site_of(n, row):
    site = str(row.get("site") or "").strip().lower()
    site = re.sub(r"^[a-z]+://", "", site).split("/")[0]
    url = str(row.get("url") or "").strip()
    if url:
        if not norm(url):
            raise Rejected(f"Row {n}: the url '{url[:80]}' is not a web address")
        host = bare_host(host_of(norm(url)))
        if site and bare_host(site) != host:
            raise Rejected(f"Row {n}: the url '{url[:80]}' is not on {site}")
        site = site or host
    match = next((s for s in config.SITES if bare_host(s) == bare_host(site)), None) if site else None
    if not match:
        raise Rejected(f"Row {n}: '{site[:80]}' is not a site of the engine")
    return match, url


def _normalise(n, row, today):
    """One row -> (source, kind, site, url, day_start, day_end, amount, orders, currency); raises Rejected."""
    site, url = _site_of(n, row)
    if row.get("date"):
        start = end = _day(n, row["date"], "date")
    else:
        start, end = _day(n, row.get("start"), "start"), _day(n, row.get("end"), "end")
    if start > end:
        raise Rejected(f"Row {n}: the start {start} is after the end {end}")
    if end > today:
        raise Rejected(f"Row {n}: the end {end} is in the future")
    if (end - start).days + 1 > MAX_SPAN_DAYS:
        raise Rejected(f"Row {n}: the period {start} to {end} is longer than {MAX_SPAN_DAYS} days; split it into months")
    kind = str(row.get("kind") or DEFAULT_KIND).strip().lower()
    if kind not in KINDS:
        raise Rejected(f"Row {n}: the kind '{kind[:20]}' is not one of {', '.join(KINDS)}")
    source = str(row.get("source") or DEFAULT_SOURCE).strip().lower()
    if not SOURCE.match(source):
        raise Rejected(f"Row {n}: the source must be a short name of letters and digits, like amazon or stripe")
    amount = _number(n, row.get("amount", ""), "amount")
    if abs(amount) > MAX_AMOUNT:
        raise Rejected(f"Row {n}: the amount is above one million")
    returns = _number(n, row["returns"], "returns", integer=True) if row.get("returns") not in (None, "") else 0
    if kind == "refund" and amount > 0:
        raise Rejected(f"Row {n}: a refund must be a negative amount")
    if amount < 0 and kind != "refund" and not (kind == "commission" and returns > 0):
        raise Rejected(f"Row {n}: the amount is negative, but the row is not a refund (or a commission with returns)")
    currency = str(row.get("currency") or "").strip().upper()
    if not CURRENCY.match(currency):
        raise Rejected(f"Row {n}: the currency '{currency[:10]}' is not a three-letter code like USD or EUR")
    orders = _number(n, row["orders"], "orders", integer=True) if row.get("orders") not in (None, "") else None
    return (source, kind, site, url, start.isoformat(), end.isoformat(), round(amount, 6), orders, currency)


def _known_pages(db, site, cache):
    if site not in cache:
        alias, _seen = traffic.aliaser(db, site)
        cache[site] = (alias, {r[0] for r in db.execute("SELECT url FROM urls WHERE site=?", (site,))})
    return cache[site]


def _page(db, site, url, cache):
    """The engine's URL for a page address (trailing slash and www. variants), or None when it does not know it."""
    alias, known = _known_pages(db, site, cache)
    u = norm(url)
    host = host_of(u)
    other = u.replace("://" + host, "://" + (host[4:] if host.startswith("www.") else "www." + host), 1)
    for cand in (u, other):
        got = alias(cand)
        if got in known:
            return got
    return None


# ---------------------------------------------------------------- import

def _record(db, rid, origin, name, status, error=None, rows=0, rejected=0, sites=(), span=(None, None), replaced=0,
            source=None):
    db.execute("INSERT INTO revenue_imports(id, origin, name, source, rows, rejected, sites, day_start, day_end, status, "
               "error, replaced, imported_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?) "
               "ON CONFLICT(id) DO UPDATE SET error=excluded.error",
               (rid, origin, name, source, rows, rejected, json.dumps(sorted(sites)), span[0], span[1], status, error,
                replaced, now_iso()))


def _result(rid, status, name, rows=0, rejected=0, replaced=0, sites=(), span=(None, None), error=None, repeat=False):
    return {"id": rid, "status": status, "name": name, "rows": rows, "rejected": rejected, "replaced": replaced,
            "sites": sorted(sites), "day_start": span[0], "day_end": span[1], "error": error, "repeat": repeat}


def _reject(db, name, raw_id, origin, error, rows=0, sites=()):
    seen = db.execute("SELECT 1 FROM revenue_imports WHERE id=?", (raw_id,)).fetchone() is not None
    _record(db, raw_id, origin, name, "rejected", error=error, rows=rows, rejected=rows, sites=sites)
    db.commit()
    return _result(raw_id, "rejected", name, rows=rows, rejected=rows, sites=sites, error=error, repeat=seen)


def _merged(periods):
    out = []
    for a, b in sorted(periods):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def import_text(db, name, text, origin="folder", today=None):
    """Import one file's text. Returns {id, status: imported | rejected | duplicate, name, rows, rejected, replaced,
    sites, day_start, day_end, error, repeat}; repeat is True when this very file was rejected before."""
    today = today or dt.date.today()
    name = str(name or "")[:200]
    raw = text if isinstance(text, str) else str(text)
    raw_id = "file:" + hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()
    if len(raw.encode("utf-8", "replace")) > MAX_BYTES:
        return _reject(db, name, raw_id, origin, "The file is larger than 5 MB")
    raw = raw.lstrip("﻿")
    parsed, sites = [], set()
    try:
        is_json = name.lower().endswith(".json") or raw.lstrip().startswith("{")
        found = _json_rows(raw) if is_json else _csv_rows(raw)
        if not found:
            raise Rejected("The file has no rows")
        for n, row in found:
            parsed.append((n, _normalise(n, row, today)))
            sites.add(parsed[-1][1][2])
        # One currency per site in the file.
        cur = {}
        for n, r in parsed:
            if cur.setdefault(r[2], r[8]) != r[8]:
                raise Rejected(f"Row {n}: {r[2]} already has revenue in {cur[r[2]]} in this file; amounts are never "
                               "converted between currencies")
        # Page addresses the engine knows; too many unknown ones means the file is mapped wrongly.
        cache, kept, unknown = {}, [], []
        for n, r in parsed:
            if r[3]:
                page = _page(db, r[2], r[3], cache)
                if page is None:
                    unknown.append(n)
                    continue
                r = r[:3] + (page,) + r[4:]
            kept.append((n, r))
        with_url = sum(1 for _, r in parsed if r[3])
        if with_url and len(unknown) / with_url > MAX_UNKNOWN_URL_SHARE:
            raise Rejected(f"{len(unknown)} of {with_url} page addresses ({len(unknown) / with_url:.0%}) are not pages "
                           f"the engine knows (first: row {unknown[0]}); check the url column")
    except Rejected as e:
        return _reject(db, name, raw_id, origin, str(e), rows=len(parsed), sites=sites)

    rows = [r for _, r in parsed]
    rid = hashlib.sha256(json.dumps(sorted(rows, key=lambda r: tuple("" if v is None else str(v) for v in r)),
                                    separators=(",", ":")).encode()).hexdigest()
    span = (min(r[4] for r in rows), max(r[5] for r in rows))
    if db.execute("SELECT 1 FROM revenue_imports WHERE id=?", (rid,)).fetchone():
        return _result(rid, "duplicate", name, rows=len(rows), sites=sites, span=span)

    # Stored rows this file replaces: same (source, site), overlapping period.
    periods = {}
    for _, r in kept:
        periods.setdefault((r[0], r[2]), []).append((r[4], r[5]))
    merged = {k: _merged(v) for k, v in periods.items()}
    replace_where = [(src, site, a, b) for (src, site), ps in merged.items() for a, b in ps]
    for site in sorted({r[2] for _, r in kept}):
        stays = {c for c, src, a, b in db.execute("SELECT currency, source, day_start, day_end FROM revenue WHERE site=?",
                                                  (site,))
                 if not any(src == s and a <= e and b >= st for s, si, st, e in replace_where if si == site)}
        mine = next(r[8] for _, r in kept if r[2] == site)
        other = sorted(stays - {mine})
        if other:
            first = next(n for n, r in kept if r[2] == site)
            return _reject(db, name, raw_id, origin, f"Row {first}: {site} already has revenue in {other[0]}; amounts "
                                                     "are never converted between currencies", rows=len(rows), sites=sites)
    replaced = 0
    for src, site, a, b in replace_where:
        replaced += db.execute("DELETE FROM revenue WHERE site=? AND source=? AND day_start <= ? AND day_end >= ?",
                               (site, src, b, a)).rowcount
    db.executemany("INSERT INTO revenue(import_id, source, kind, site, url, day_start, day_end, amount, orders, currency) "
                   "VALUES(?,?,?,?,?,?,?,?,?,?)", [(rid, *r) for _, r in kept])
    sources = sorted({r[0] for _, r in kept})
    _record(db, rid, origin, name, "imported", rows=len(kept), rejected=len(unknown), sites=sites, span=span,
            replaced=replaced, source=",".join(sources)[:120] or None)
    db.commit()
    return _result(rid, "imported", name, rows=len(kept), rejected=len(unknown), replaced=replaced, sites=sites, span=span)


def import_folder(db, folder=None):
    """Import every *.csv and *.json in the revenue folder that is new. Logs counts only, never amounts."""
    folder = Path(folder or REVENUE_DIR)
    if not folder.is_dir():
        return []
    files = sorted((p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in (".csv", ".json")
                    and p.name.lower() != PROPERTIES_FILE), key=lambda p: p.name.lower())
    out = []
    for p in files:
        try:
            st = p.stat()
            if st.st_size > MAX_BYTES:
                rid = "file:" + hashlib.sha256(f"{p.name}:{st.st_size}:{st.st_mtime_ns}".encode()).hexdigest()
                res = _reject(db, p.name, rid, "folder", "The file is larger than 5 MB")
            else:
                try:
                    text = p.read_bytes().decode("utf-8-sig")
                except UnicodeDecodeError:
                    rid = "file:" + hashlib.sha256(p.read_bytes()).hexdigest()
                    res = _reject(db, p.name, rid, "folder", "The file is not UTF-8 text: save it as CSV UTF-8")
                else:
                    res = import_text(db, p.name, text, "folder")
        except OSError as e:
            log(f"[revenue] {p.name}: could not be read ({type(e).__name__})")
            continue
        out.append(res)
        if res["status"] == "imported":
            log(f"[revenue] {p.name}: imported {res['rows']} row(s) for {len(res['sites'])} site(s); "
                f"{res['rejected']} dropped (unknown page), {res['replaced']} earlier row(s) replaced")
        elif res["status"] == "rejected" and not res["repeat"]:
            log(f"[revenue] {p.name}: rejected - {res['error']}")
    if out:
        n = {s: sum(1 for r in out if r["status"] == s) for s in ("imported", "duplicate", "rejected")}
        log(f"[revenue] {len(out)} file(s) in {folder.name}: {n['imported']} imported, {n['duplicate']} already "
            f"imported, {n['rejected']} rejected")
    return out


def summary(db, limit=SUMMARY_ROWS):
    """The last imports, newest first, for the dashboard (no amounts: they stay in the revenue table)."""
    out = []
    for r in db.execute("SELECT id, origin, name, source, rows, rejected, sites, day_start, day_end, status, error, "
                        "replaced, imported_at FROM revenue_imports ORDER BY imported_at DESC, rowid DESC LIMIT ?",
                        (limit,)):
        d = dict(r)
        try:
            d["sites"] = json.loads(d["sites"] or "[]")
        except ValueError:
            d["sites"] = []
        out.append(d)
    return out
