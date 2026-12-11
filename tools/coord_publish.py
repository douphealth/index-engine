# -*- coding: utf-8 -*-
"""Write this engine's portfolio-coord/1 claims from the dashboard into data/coord/<domain>.json (the coord-publish
workflow then commits them). The sibling engines read them from this public repository's main branch
(douphealth/aeo-optimization aeo/coord.py SOURCES). Every document is validated before it is written; a site whose
document is missing or invalid keeps its previous file. Needs DASHBOARD_URL and ENGINE_TOKEN in the environment.

    python tools/coord_publish.py data/coord
"""
import json
import os
import sys
from pathlib import Path

import requests

DOMAIN_CHARS = set("abcdefghijklmnopqrstuvwxyz0123456789.-")
KINDS = {"bing", "indexnow", "inspect", "edit"}


def valid(doc, domain):
    if not isinstance(doc, dict) or doc.get("schema") != "portfolio-coord/1" or doc.get("domain") != domain:
        return "not a portfolio-coord/1 document for this domain"
    if doc.get("repo") != "douphealth/index-engine":
        return "wrong repo"
    for c in doc.get("claims") or []:
        if not isinstance(c, dict) or c.get("kind") not in KINDS or len(str(c.get("day") or "")) != 10:
            return f"bad claim {str(c)[:80]}"
        host = (str(c.get("url") or "").split("/") + ["", "", ""])[2].lower().removeprefix("www.")
        if not (host == domain or host.endswith("." + domain)):
            return f"claim for another host {host}"
    return None


def main(out_dir):
    url, token = os.environ.get("DASHBOARD_URL", "").rstrip("/"), os.environ.get("ENGINE_TOKEN", "")
    if not url or not token:
        print("coord-publish is not configured (DASHBOARD_URL, ENGINE_TOKEN): nothing to do.")
        return 0
    s = requests.Session()
    s.headers.update({"Authorization": f"Bearer {token}", "User-Agent": "index-engine coord-publish"})
    r = s.get(f"{url}/api/engine/coord", timeout=30)
    r.raise_for_status()
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    written, kept = 0, []
    for domain in r.json().get("domains") or []:
        if not domain or set(domain) - DOMAIN_CHARS:
            continue
        g = s.get(f"{url}/api/engine/coord", params={"domain": domain}, timeout=60)
        if g.status_code != 200:
            kept.append(f"{domain} (HTTP {g.status_code})")
            continue
        try:
            doc = json.loads(g.text)
        except ValueError:
            kept.append(f"{domain} (not JSON)")
            continue
        why = valid(doc, domain)
        if why:
            kept.append(f"{domain} ({why})")
            continue
        p = out / f"{domain}.json"
        if not p.exists() or p.read_text(encoding="utf-8") != g.text:
            p.write_text(g.text, encoding="utf-8")
            written += 1
    print(f"coord-publish: {written} file(s) changed" + (f"; kept the previous file for {', '.join(kept)}" if kept else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "data/coord"))
