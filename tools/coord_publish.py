# -*- coding: utf-8 -*-
"""Write this engine's portfolio-coord/1 claims from the dashboard into data/coord/<domain>.json (the coord-publish
workflow then commits them). The sibling engines read them from this public repository's main branch
(douphealth/aeo-optimization aeo/coord.py SOURCES). Every document is validated before it is written; a site whose
document is missing, invalid or stale keeps its previous file. Needs DASHBOARD_URL and ENGINE_TOKEN in the environment.

    python tools/coord_publish.py data/coord

Outcomes (exit code, and `status=` / `changed=` in $GITHUB_OUTPUT when the workflow runs it):
  unconfigured   0, a ::warning:: annotation: neither secret exists (the owner has not set this up), nothing is fetched
                 or committed, and the run stays green: an hourly red run for a step nobody has taken hides real
                 failures. One secret without the other is a mistake in the setup: failed.
  ok             0: every listed domain was valid and fresh (changed= how many files differ).
  partial        0, a ::warning:: per domain kept at its previous file (HTTP error, invalid, stale, future-dated).
  failed         1, an ::error::: only one of the secrets is set, the dashboard did not answer, refused the token, or
                 listed domains of which none could be published. A sibling then reads the previous files, which its own staleness rule ages out.
"""
import datetime as dt
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlsplit

import requests

SCHEMA = "portfolio-coord/1"
REPO = "douphealth/index-engine"
DOMAIN_RE = re.compile(r"^(?=.{4,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
KINDS = {"bing", "indexnow", "inspect", "edit"}
MAX_AGE_DAYS = 2            # the runner uploads at most every 6 h when something changed, and daily at the least
MAX_SKEW_DAYS = 1           # a date later than tomorrow (UTC) is a clock or data error, never trusted
UTC = dt.timezone.utc


def _day(s):
    try:
        return dt.date.fromisoformat(str(s)[:10]) if len(str(s or "")) >= 10 else None
    except ValueError:
        return None


def valid(doc, domain, today=None):
    """None when doc may be published as data/coord/<domain>.json, else why not."""
    today = today or dt.datetime.now(UTC).date()
    if not isinstance(doc, dict) or doc.get("schema") != SCHEMA or doc.get("domain") != domain:
        return "not a portfolio-coord/1 document for this domain"
    if doc.get("repo") != REPO:
        return "wrong repo"
    upd = _day(doc.get("updated"))
    if upd is None:
        return "no valid `updated` date"
    if upd > today + dt.timedelta(days=MAX_SKEW_DAYS):
        return f"`updated` {upd} is in the future"
    if upd < today - dt.timedelta(days=MAX_AGE_DAYS):
        return f"stale: updated {upd}, older than {MAX_AGE_DAYS} days"
    if not isinstance(doc.get("claims"), list):
        return "claims is not a list"
    for field in ("acts", "covers"):
        value = doc.get(field)
        if not isinstance(value, list) or not all(isinstance(k, str) for k in value) or set(value) != KINDS:
            return "incomplete capability coverage"
    usage = doc.get("usage")
    latest = today + dt.timedelta(days=MAX_SKEW_DAYS)
    if not isinstance(usage, dict):
        return "usage is not {kind: {day: count}}"
    for kind, counts in usage.items():
        if kind not in KINDS or not isinstance(counts, dict):
            return "invalid usage kind"
        for day, n in counts.items():
            stamp = _day(day)
            if not isinstance(day, str) or len(day) != 10 or stamp is None or stamp > latest or type(n) is not int or n < 0:
                return "invalid usage day or count"
    for c in doc["claims"]:
        if not isinstance(c, dict) or c.get("kind") not in KINDS:
            return "bad claim kind or shape"
        d = _day(c.get("day"))
        if d is None or len(str(c.get("day"))) != 10:
            return "bad claim day"
        if d > today + dt.timedelta(days=MAX_SKEW_DAYS):
            return f"claim dated in the future ({d})"
        raw = c.get("url")
        if not isinstance(raw, str) or any(ch.isspace() or ord(ch) < 32 for ch in raw) or "?" in raw or "#" in raw:
            return "claim is not a public canonical URL"
        try:
            p = urlsplit(raw)
            host = (p.hostname or "").lower().removeprefix("www.")
            if p.scheme not in ("http", "https") or p.username is not None or p.password is not None or p.port is not None:
                return "claim is not a public canonical URL"
        except ValueError:
            return "claim has an invalid URL"
        if not (host == domain or host.endswith("." + domain)):
            return "claim for another host"
    noindex = doc.get("noindex", [])
    if not isinstance(noindex, list):
        return "noindex is not a list"
    for n in noindex:                       # this engine's noindex decisions (engine/portfolio_coord.noindex_decisions)
        if not isinstance(n, dict) or n.get("status") not in ("live", "undone"):
            return "bad noindex entry"
        d = _day(n.get("day"))
        if d is None or d > today + dt.timedelta(days=MAX_SKEW_DAYS):
            return "bad noindex day"
        raw = n.get("url")
        if not isinstance(raw, str) or any(ch.isspace() or ord(ch) < 32 for ch in raw) or "?" in raw or "#" in raw:
            return "noindex entry is not a public canonical URL"
        host = (urlsplit(raw).hostname or "").lower().removeprefix("www.")
        if urlsplit(raw).scheme not in ("http", "https") or not (host == domain or host.endswith("." + domain)):
            return "noindex entry for another host"
    return None


def _output(**kv):
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            for k, v in kv.items():
                f.write(f"{k}={v}\n")


def _write(p, text):
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(text, encoding="utf-8")
    tmp.replace(p)


def main(out_dir, today=None, session=None):
    url, token = os.environ.get("DASHBOARD_URL", "").strip().rstrip("/"), os.environ.get("ENGINE_TOKEN", "").strip()
    if bool(url) != bool(token):
        print(f"::error::coord-publish is half configured: the repository secret {'ENGINE_TOKEN' if url else 'DASHBOARD_URL'} "
              "is missing (docs/hosted-runner.md, stage 1)")
        _output(status="failed", changed=0)
        return 1
    if not url:
        print("::warning::coord-publish is not configured: add the repository secrets DASHBOARD_URL and ENGINE_TOKEN "
              "(docs/hosted-runner.md, stage 1). Nothing was fetched or committed.")
        _output(status="unconfigured", changed=0)
        return 0
    try:
        p = urlsplit(url)
        secure = bool(p.hostname and not p.username and not p.password and not p.query and not p.fragment
                      and p.path in ("", "/") and (p.scheme == "https" or (p.scheme == "http" and p.hostname == "127.0.0.1")))
    except ValueError:
        secure = False
    if not secure:
        print("::error::DASHBOARD_URL must be a clean https:// origin")
        _output(status="failed", changed=0)
        return 1
    s = session or requests.Session()
    s.headers.update({"Authorization": f"Bearer {token}", "User-Agent": "index-engine coord-publish"})
    try:
        r = s.get(f"{url}/api/engine/coord", timeout=30)
        r.raise_for_status()
        domains = r.json().get("domains")
        if not isinstance(domains, list):
            raise ValueError("the answer has no domains list")
    except (requests.RequestException, ValueError) as e:
        status = getattr(getattr(e, "response", None), "status_code", None)
        hint = " (the token was refused: ENGINE_TOKEN must match the dashboard's)" if status in (401, 403) else ""
        print(f"::error::coord-publish could not list the claims: {type(e).__name__}{hint}")
        _output(status="failed", changed=0)
        return 1
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    written, kept, good = 0, [], 0
    for domain in domains:
        if not isinstance(domain, str) or not DOMAIN_RE.fullmatch(domain):
            kept.append("invalid domain (not a domain name)")
            continue
        try:
            g = s.get(f"{url}/api/engine/coord", params={"domain": domain}, timeout=60)
        except requests.RequestException as e:
            kept.append(f"{domain} ({type(e).__name__})")
            continue
        if g.status_code != 200:
            kept.append(f"{domain} (HTTP {g.status_code})")
            continue
        try:
            doc = json.loads(g.text)
        except ValueError:
            kept.append(f"{domain} (not JSON)")
            continue
        why = valid(doc, domain, today)
        if why:
            kept.append(f"{domain} ({why})")
            continue
        good += 1
        p = out / f"{domain}.json"
        if not p.exists() or p.read_text(encoding="utf-8") != g.text:
            _write(p, g.text)
            written += 1
    for k in kept:
        print(f"::warning::coord-publish kept the previous file for {k}")
    print(f"coord-publish: {good}/{len(domains)} domain(s) valid, {written} file(s) changed")
    if domains and not good:
        print("::error::coord-publish: no listed domain could be published")
        _output(status="failed", changed=written)
        return 1
    _output(status="partial" if kept else "ok" if domains else "empty", changed=written)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "data/coord"))
