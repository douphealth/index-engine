# -*- coding: utf-8 -*-
"""Logging with secret scrubbing, credential loading, HTTP sessions, network retries, URL and time helpers."""
import datetime as dt
import json
import random
import re
import socket
import ssl
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.client import RemoteDisconnected
from urllib.parse import urlsplit, urlunsplit

import requests
import urllib3

from . import config

SECRETS = []
_log_fh = None
_log_lock = threading.Lock()
LOG_PATH = None


def scrub(s):
    s = str(s)
    for sec in SECRETS:
        if sec and len(sec) >= 6:
            s = s.replace(sec, "***")
    return s


def open_log(name):
    global _log_fh, LOG_PATH
    config.LOG_DIR.mkdir(parents=True, exist_ok=True)
    LOG_PATH = config.LOG_DIR / f"{name}-{dt.datetime.now():%Y%m%d-%H%M%S}.txt"
    _log_fh = open(LOG_PATH, "w", encoding="utf-8")


def log_text():
    """Everything logged since open_log (already scrubbed)."""
    try:
        return LOG_PATH.read_text(encoding="utf-8") if LOG_PATH else ""
    except OSError:
        return ""


def close_log():
    global _log_fh
    if _log_fh:
        _log_fh.close()
        _log_fh = None


_held = threading.local()         # .lines: what a fetching thread has logged, printed when its result is taken


_console_stuck = False            # set when a print() to the console never returned (see log_file_only)


def _to_file(msg):
    if _log_fh:
        _log_fh.write(msg + "\n")
        _log_fh.flush()


def log(msg=""):
    msg = scrub(msg)
    lines = getattr(_held, "lines", None)
    if lines is not None:
        lines.append(msg)
        return
    if _console_stuck:
        try:
            _to_file(msg)
        except Exception:
            pass
        return
    with _log_lock:
        _to_file(msg)                  # first: a console that stops taking output must not keep the line from the file
        try:
            print(msg, flush=True)
        except UnicodeEncodeError:
            print(msg.encode("ascii", "replace").decode(), flush=True)


def log_file_only(wait_s=5):
    """For the run deadline (LC-4): when another thread has held the log lock for wait_s (a print() blocked by a console
    in Mark mode, the Pause key or a hung conhost), every later log() goes to the log file only, without the lock, so the
    deadline can still record the timeout, close the run and exit. True when the console was found stuck."""
    global _console_stuck
    if _log_lock.acquire(timeout=wait_s):
        _log_lock.release()
        return False
    _console_stuck = True
    return True


# ---------------------------------------------------------------- reading several sites at once

def fetched(items, fetch, workers=None):
    """fetch(item) for every item, several at a time; yields (item, result, error) in the items' own order.

    Only the fetching runs on worker threads. The caller takes each result on its own thread, one at a time and in
    order, so the database is still written by one thread and the log reads as if the sites had been read one after
    another: what a worker logs is held and printed when its result is taken. An exception in fetch is handed back as
    `error` (result None), never raised here, so one site's failure does not cost the others their data."""
    items = list(items)
    workers = min(workers or config.FETCH_WORKERS, len(items))

    def job(item):
        _held.lines = lines = []
        try:
            return fetch(item), None, lines
        except Exception as e:                       # the caller decides what a failed site means
            return None, e, lines
        finally:
            _held.lines = None

    if workers <= 1:
        for item in items:
            result, error, lines = job(item)
            for line in lines:
                log(line)
            yield item, result, error
        return
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futures = [ex.submit(job, item) for item in items]
        for item, future in zip(items, futures):
            result, error, lines = future.result()
            for line in lines:
                log(line)
            yield item, result, error


# ---------------------------------------------------------------- where a run's time goes

_stages = []


class stage:
    """with stage("audit"): ...   records how long that part of a run took; stage_report() says where the time went."""

    def __init__(self, name):
        self.name = name

    def __enter__(self):
        self.t0 = time.time()
        return self

    def __exit__(self, *exc):
        _stages.append((self.name, time.time() - self.t0))
        return False


def _span(seconds):
    return f"{seconds:.0f} s" if seconds < 90 else f"{seconds / 60:.1f} min"


def stage_report(reset=True):
    """One log line: the run's stages, slowest first, with each one's time (stages under a second are left out)."""
    total = sum(s for _, s in _stages)
    parts = [f"{name} {_span(s)}" for name, s in sorted(_stages, key=lambda x: -x[1]) if s >= 1]
    line = f"[time] {_span(total)} in all" + (": " + ", ".join(parts) if parts else "")
    if reset:
        _stages.clear()
    return line


# ---------------------------------------------------------------- credentials
# Same parser as portfolio-audit-2026-09-17/export_gsc_bing.py, so one file serves every script.

def load_service_account(raw):
    for text in (raw, raw.replace('""', '"')):
        text = text.replace("“", '"').replace("”", '"')
        dec = json.JSONDecoder()
        for m in re.finditer(r"\{", text):
            try:
                obj, _ = dec.raw_decode(text[m.start():])
            except ValueError:
                continue
            if isinstance(obj, dict) and obj.get("type") == "service_account" and obj.get("private_key"):
                return obj
    return None


def load_bing_key(raw):
    for line in raw.splitlines():
        if "bing" in line.lower():
            m = re.search(r"\b([0-9a-fA-F]{32})\b", line)
            if m:
                return m.group(1)
    m = re.search(r"(?is)bing.{0,300}?\b([0-9a-fA-F]{32})\b", raw)
    return m.group(1) if m else None


def bing_key_candidates(raw):
    """Every 32-hex token in the file, the one the old parser picks first. The file can hold a stale key next
    to the current one, so the caller validates each against the API instead of trusting position."""
    first = load_bing_key(raw)
    found = re.findall(r"\b[0-9a-fA-F]{32}\b", raw)
    return list(dict.fromkeys(([first] if first else []) + found))


def load_credentials(path=None):
    """Return (service_account_dict_or_None, [bing_key_candidates]). Never prints either."""
    path = path or config.CRED_FILE
    try:
        raw = open(path, encoding="utf-8", errors="replace").read()
    except OSError:
        return None, []
    sa, keys = load_service_account(raw), bing_key_candidates(raw)
    if sa:
        SECRETS.append(sa.get("private_key_id", ""))
        SECRETS.append(sa.get("private_key", ""))
    SECRETS.extend(keys)
    return sa, keys


# ---------------------------------------------------------------- HTTP

_tls = threading.local()


def http():
    """One requests.Session per thread."""
    s = getattr(_tls, "session", None)
    if s is None:
        s = requests.Session()
        s.headers.update({"User-Agent": config.UA, "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"})
        adapter = requests.adapters.HTTPAdapter(pool_connections=20, pool_maxsize=20, max_retries=0)
        s.mount("http://", adapter)
        s.mount("https://", adapter)
        _tls.session = s
    return s


def get(url, timeout=None, **kw):
    return http().get(url, timeout=timeout or (config.CONNECT_TIMEOUT, config.READ_TIMEOUT), **kw)


# ---------------------------------------------------------------- network errors and retries
# A dropped connection, a TLS handshake that fails or a 5xx from Google or Bing usually passes within seconds. Reads are
# tried again a few times; writes only when the request never left the PC, so nothing is ever sent twice.

TRANSIENT = (requests.exceptions.ConnectionError, requests.exceptions.SSLError, requests.exceptions.Timeout,
             requests.exceptions.ChunkedEncodingError)
RETRY_STATUS = frozenset({500, 502, 503, 504})
# The same failures as they appear further down an exception's chain (urllib3, http.client, ssl, the socket).
NETWORK = TRANSIENT + (urllib3.exceptions.ProtocolError, urllib3.exceptions.TimeoutError, urllib3.exceptions.SSLError,
                       RemoteDisconnected, ssl.SSLError, ConnectionError, TimeoutError)
# Failures before the request reached the server: no connection, a connect timeout, a TLS handshake that failed.
# Not every SSL error: urllib3 wraps an ssl.SSLError raised while READING the response (a bad record, a TLS alert from a
# middlebox) into the same SSLError a failed handshake gives, and by then the server has the request. Only the two that
# cannot come from that read count: a certificate that failed verification (handshake only) and an EOF in violation of
# protocol (on a read, Python suppresses a ragged EOF and http.client reports RemoteDisconnected instead).
CONNECT_PHASE = (requests.exceptions.ConnectTimeout, urllib3.exceptions.NewConnectionError,
                 urllib3.exceptions.ConnectTimeoutError, ssl.SSLCertVerificationError, ssl.SSLEOFError,
                 ConnectionRefusedError, socket.gaierror)
_SECRET_PARAM = re.compile(r"(?i)\b(apikey|api_key|key|token|access_token)=[^&\s'\")]+")


def causes(e):
    """The exception and what it wraps, outermost first: urllib3's MaxRetryError.reason, an exception among the args
    (requests and urllib3 wrap that way), then __cause__ / __context__."""
    out, seen = [], set()
    while isinstance(e, BaseException) and id(e) not in seen and len(out) < 12:
        seen.add(id(e))
        out.append(e)
        nxt = getattr(e, "reason", None)
        if not isinstance(nxt, BaseException):
            nxt = next((a for a in reversed(e.args) if isinstance(a, BaseException)), None)
        if nxt is None:
            nxt = e.__cause__ or (None if e.__suppress_context__ else e.__context__)
        e = nxt
    return out


def _reason(e):
    r = getattr(e, "reason", None)
    if isinstance(r, str) and r:
        return r                                       # ssl errors: 'UNEXPECTED_EOF_WHILE_READING'
    text = str(e)
    m = re.search(r"\[SSL: ([A-Z0-9_]+)\]", text)
    if m:
        return m.group(1)
    text = re.sub(r"\w*ConnectionPool\([^()]*\):\s*", "", re.sub(r"<[^<>]* at 0x[0-9a-fA-F]+>:?\s*", "", text))
    return " ".join(text.split())


def err_text(e, limit=200):
    """'SSLError/SSLEOFError: UNEXPECTED_EOF_WHILE_READING': the outer type, then the innermost cause and its reason.
    str(e) of a requests error is mostly the pool and URL, and its real reason sits at the end, where cutting it lost it."""
    inner = causes(e)[-1]
    head = type(e).__name__ if inner is e else f"{type(e).__name__}/{type(inner).__name__}"
    msg = _reason(inner)
    return scrub(_SECRET_PARAM.sub(r"\1=***", f"{head}: {msg}" if msg else head))[:limit]


def is_transient(e):
    """A network failure that usually passes: a dropped or refused connection, a timeout, a TLS failure."""
    return any(isinstance(x, NETWORK) for x in causes(e))


def connect_phase(e):
    """True when the request never reached the server (no connection, connect timeout, TLS handshake). Repeating such a
    request cannot send anything twice, and it costs no API quota."""
    return any(isinstance(x, CONNECT_PHASE) for x in causes(e))


def _retryable(e, retry_on):
    if isinstance(retry_on, (tuple, type)):
        return isinstance(e, retry_on)
    return bool(retry_on(e))


def retrying(fn, attempts=3, base=2.0, cap=20.0, retry_on=TRANSIENT, retry_status=RETRY_STATUS, what=None):
    """fn() up to `attempts` times. A retry_on exception or a response whose status is in retry_status is tried again
    after a random pause of up to base * 2**attempt seconds (full jitter, at most cap). The last attempt's response is
    returned, or its exception raised. retry_on is exception types or a predicate (connect_phase for writes)."""
    for i in range(attempts):
        last = i == attempts - 1
        try:
            r = fn()
        except Exception as e:
            if not _retryable(e, retry_on):
                raise
            if last:
                if what and attempts > 1:
                    log(f"{what}: no answer after {attempts} attempts ({err_text(e)})")
                raise
        else:
            if getattr(r, "status_code", None) not in retry_status:
                return r
            if last:
                if what and attempts > 1:
                    log(f"{what}: HTTP {r.status_code} after {attempts} attempts")
                return r
        time.sleep(random.uniform(0, min(cap, base * 2 ** i)))


def retrying_write(fn, what=None):
    """For requests that change something: tried again only when it never reached the server."""
    return retrying(fn, retry_on=connect_phase, retry_status=(), what=what)


# ---------------------------------------------------------------- URLs

def host_of(url):
    return urlsplit(url).netloc.lower()


def bare_host(host):
    host = host.lower()
    return host[4:] if host.startswith("www.") else host


def same_site(url, site_host):
    return bare_host(host_of(url)) == bare_host(site_host)


def norm(url, base=None):
    """Canonical form for comparisons: lowercase scheme/host, no fragment, no query, no default port."""
    if not url:
        return ""
    url = url.strip()
    if base and not re.match(r"^[a-z][a-z0-9+.-]*:", url, re.I):
        from urllib.parse import urljoin
        url = urljoin(base, url)
    p = urlsplit(url)
    if p.scheme not in ("http", "https"):
        return ""
    netloc = p.netloc.lower()
    if netloc.endswith(":443") and p.scheme == "https":
        netloc = netloc[:-4]
    if netloc.endswith(":80") and p.scheme == "http":
        netloc = netloc[:-3]
    path = p.path or "/"
    return urlunsplit((p.scheme.lower(), netloc, path, "", ""))


def same_page(a, b):
    """True when two URLs point at the same page, ignoring a trailing slash and www."""
    a, b = norm(a), norm(b)
    if not a or not b:
        return False
    pa, pb = urlsplit(a), urlsplit(b)
    return (bare_host(pa.netloc) == bare_host(pb.netloc)
            and pa.path.rstrip("/") == pb.path.rstrip("/") and pa.scheme == pb.scheme)


# ---------------------------------------------------------------- time

def now_iso():
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def parse_ts(s):
    """ISO-8601 (with or without zone), or YYYY-MM-DD -> aware UTC datetime. None on failure."""
    if not s:
        return None
    s = str(s).strip().replace("Z", "+00:00")
    try:
        d = dt.datetime.fromisoformat(s)
    except ValueError:
        try:
            d = dt.datetime.strptime(s[:10], "%Y-%m-%d")
        except ValueError:
            return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=dt.timezone.utc)
    return d.astimezone(dt.timezone.utc)


def days_since(s):
    d = parse_ts(s)
    if not d:
        return None
    return (dt.datetime.now(dt.timezone.utc) - d).total_seconds() / 86400


def pacific_day():
    """Google API quotas reset at midnight Pacific time."""
    try:
        from zoneinfo import ZoneInfo
        return dt.datetime.now(ZoneInfo("America/Los_Angeles")).date().isoformat()
    except Exception:
        return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=8)).date().isoformat()


def utf8_stdout():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
