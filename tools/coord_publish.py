# -*- coding: utf-8 -*-
"""Write this engine's portfolio-coord/1 claims from the dashboard into data/coord/<domain>.json (the coord-publish
workflow then commits them). The sibling engines read them from this public repository's main branch
(douphealth/aeo-optimization aeo/coord.py SOURCES). Every document is validated before it is written; a site whose
document is missing, invalid or stale keeps its previous file. Needs DASHBOARD_URL and ENGINE_TOKEN in the environment.

    python tools/coord_publish.py data/coord

Outcomes (exit code, and `status=` / `changed=` in $GITHUB_OUTPUT when the workflow runs it):
  unconfigured   0, a ::warning:: annotation: the secrets are missing, nothing is fetched or committed. This used to
                 leave the commit step to fail on a data/coord folder that did not exist (every hour, a red run that
                 hid real failures).
  ok             0: every listed domain was valid and fresh (changed= how many files differ).
  partial        0, a ::warning:: per domain kept at its previous file (HTTP error, invalid, stale, future-dated).
  failed         1, an ::error::: the dashboard did not answer, refused the token, or listed domains of which none
                 could be published. A sibling then reads the previous files, which its own staleness rule ages out.
"""
import datetime as dt
import json
import os
import sys
from pathlib import Path

import requests

SCHEMA = "portfolio-coord/1"
REPO = "douphealth/index-engine"
DOMAIN_CHARS = set("abcdefghijklmnopqrstuvwxyz0123456789.-")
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
    usage = doc.get("usage", {})
    if not isinstance(usage, dict) or any(not isinstance(v, dict) or any(not isinstance(n, int) or n < 0 for n in v.values())
                                          for v in usage.values()):
        return "usage is not {kind: {day: count}}"
    for c in doc["claims"]:
        if not isinstance(c, dict) or c.get("kind") not in KINDS:
            return f"bad claim {str(c)[:80]}"
        d = _day(c.get("day"))
        if d is None or len(str(c.get("day"))) != 10:
            return f"bad claim day {str(c)[:80]}"
        if d > today + dt.timedelta(days=MAX_SKEW_DAYS):
            return f"claim dated in the future ({d})"
        host = (str(c.get("url") or "").split("/") + ["", "", ""])[2].lower().removeprefix("www.")
        if not (host == domain or host.endswith("." + domain)):
            return f"claim for another host {host}"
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
    if not url or not token:
        print("::warning::coord-publish is not configured: add the repository secrets DASHBOARD_URL and ENGINE_TOKEN "
              "(docs/hosted-runner.md, stage 1). Nothing was fetched or committed.")
        _output(status="unconfigured", changed=0)
        return 0
    if not url.startswith("https://") and not url.startswith("http://127.0.0.1"):
        print("::error::DASHBOARD_URL must be an https:// address")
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
        if not isinstance(domain, str) or not domain or set(domain) - DOMAIN_CHARS:
            kept.append(f"{str(domain)[:40]!r} (not a domain)")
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
    _output(status="partial" if kept else "ok", changed=written)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "data/coord"))
