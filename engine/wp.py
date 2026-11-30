# -*- coding: utf-8 -*-
"""WordPress REST client for the link autopilot. Logs in with an application password from the site's
credentials.txt (same files and layout the other portfolio scripts use). Credentials are never printed;
the working login is remembered by hash only (out/wp_auth_hint.json).

Which folder under PORTFOLIO holds a site's credentials.txt (site_dir): SITE_DIRS, then the PC-local wp_sites.json
(config.WP_SITES_FILE), then a folder whose name ends with the domain's first label ('09-newsite' for newsite.com),
so a WordPress site added from the dashboard works once its folder exists, with no code change."""
import base64
import hashlib
import json
import re
import time  # noqa: F401  util.retrying sleeps through time.sleep; tests patch it as wp.time.sleep
from urllib.parse import urlsplit

import requests

from . import config
from .util import SECRETS, log, norm, retrying, retrying_write, same_page

SITE_DIRS = {
    "gearuptofit.com": "01-gearuptofit", "affiliatemarketingforsuccess.com": "02-affiliatemarketingforsuccess",
    "mysticaldigits.com": "03-mysticaldigits", "frenchyfab.com": "04-frenchyfab", "micegoneguide.com": "05-micegoneguide",
    "gearuptogrow.com": "06-gearuptogrow", "plantastichaven.com": "07-plantastichaven",
    "efficientgptprompts.com": "08-efficientgptprompts",
}
KNOWN_USERS = {"frenchyfab.com": ["Alexios"], "mysticaldigits.com": ["Alexios"], "efficientgptprompts.com": ["Alexios"],
               "affiliatemarketingforsuccess.com": ["Papalexios"], "plantastichaven.com": ["Admin"]}
APP_PW = re.compile(r"\b[A-Za-z0-9]{4}(?: ?[A-Za-z0-9]{4}){5}\b")


def _hints():
    return config.OUT / "wp_auth_hint.json"


def _local_dirs():
    """{domain: folder} from the PC-local wp_sites.json; {} when it is missing or unreadable."""
    try:
        data = json.loads(config.WP_SITES_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k).lower(): v for k, v in data.items() if isinstance(v, str) and v.strip()}


def _bare(site):
    d = site.split("://")[-1].strip("/").lower()
    return d[4:] if d.startswith("www.") else d


def _scan_dir(site, claimed):
    """The one PORTFOLIO folder with a credentials.txt whose name ends with the domain's first label or the whole
    domain ('09-newsite' or '09-newsite.com' for newsite.com). None when there is none, or more than one: a login is
    never sent to a guessed site."""
    names = {_bare(site), _bare(site).split(".")[0]}
    try:
        folders = [p.parent.name for p in config.PORTFOLIO.glob("*/credentials.txt")]
    except OSError:
        return None
    hits = [f for f in folders if f not in claimed
            and any(f.lower() == n or re.search(r"[-_.]" + re.escape(n) + "$", f.lower()) for n in names)]
    return hits[0] if len(hits) == 1 else None


def site_dir(site):
    """The folder under PORTFOLIO that holds this WordPress site's credentials.txt, or None."""
    d = _bare(site)
    if d in SITE_DIRS:
        return SITE_DIRS[d]
    local = _local_dirs()
    if d in local:
        return local[d]
    claimed = set(SITE_DIRS.values()) | set(local.values())
    return _scan_dir(site, claimed)


def wp_sites(sites):
    """The sites that have a WordPress credentials folder on this PC, in their order: the ones WordPress steps run on."""
    return [s for s in sites if site_dir(s)]


def _candidates(site):
    folder = site_dir(site)
    path = config.PORTFOLIO / folder / "credentials.txt" if folder else None
    if not path or not path.exists():
        return []
    txt = path.read_text(encoding="utf-8", errors="replace")
    pws = APP_PW.findall(txt) + [m.strip() for m in re.findall(r"(?im)password\s*[:=]\s*([^\r\n]+)", txt)]
    users = re.findall(r"(?im)^\s*(?:wp[-_ ]?)?user(?:name)?\s*[:=]\s*(\S+)", txt) + KNOWN_USERS.get(site, []) + \
        ["Alexios", "Papalexios", "Admin", "admin"]
    pws, users = list(dict.fromkeys(p for p in pws if p)), list(dict.fromkeys(users))
    SECRETS.extend(pws)
    return [(u, p) for p in pws[:6] for u in users[:8]]


class WPClient:
    def __init__(self, site, base=None, creds=None):
        self.site = site
        self.base = (base or config.site_base(site)).rstrip("/")
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": config.UA})
        self.unreachable = False
        self.ok = self._login(creds if creds is not None else _candidates(site))

    def _login(self, combos):
        try:
            hints = json.loads(_hints().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            hints = {}
        digest = lambda u, p: hashlib.sha256(f"{u}:{p}".encode()).hexdigest()  # noqa: E731
        for u, p in sorted(combos, key=lambda c: digest(*c) != hints.get(self.site)):
            auth = "Basic " + base64.b64encode(f"{u}:{p}".encode()).decode()
            try:
                r = self.s.get(f"{self.base}/wp-json/wp/v2/users/me", params={"context": "edit"},
                               headers={"Authorization": auth}, timeout=40)
            except requests.RequestException as e:
                # The site did not answer at all: another password cannot change that. Trying each saved login in
                # turn cost 326 s on 28 Nov 2026, when mysticaldigits.com's origin stopped answering.
                log(f"[wp] {self.site}: WordPress did not answer ({type(e).__name__}); WordPress steps skipped this run")
                self.unreachable = True
                return False
            if r.status_code == 200:
                self.s.headers["Authorization"] = auth
                if hints.get(self.site) != digest(u, p):
                    hints[self.site] = digest(u, p)
                    _hints().parent.mkdir(parents=True, exist_ok=True)
                    _hints().write_text(json.dumps(hints), encoding="utf-8")
                return True
        log(f"[wp] {self.site}: no working application-password login")
        return False

    def _call(self, method, path, **kw):
        """A REST call. A read is tried again on a dropped connection, a timeout or a 5xx; a change only when it never
        reached the server, so a post is never written twice."""
        def call():
            return self.s.request(method, f"{self.base}/wp-json/wp/v2/{path}", timeout=90, **kw)

        what = f"[wp] {getattr(self, 'site', self.base)}: {method} {path.split('?')[0]}"
        r = retrying(call, what=what) if method == "GET" else retrying_write(call, what=what)
        if r.status_code >= 300:
            raise RuntimeError(f"{method} {path} -> HTTP {r.status_code}: {r.text[:160]}")
        return r.json()

    def find(self, url):
        """(id, type) of the published post or page at this URL, or None."""
        slug = [s for s in urlsplit(url).path.split("/") if s]
        if not slug:
            return None
        for typ in ("posts", "pages"):
            for it in self._call("GET", typ, params={"slug": slug[-1], "_fields": "id,link,status"}):
                if same_page(norm(it.get("link", "")), url) and it.get("status") == "publish":
                    return it["id"], typ
        return None

    def raw(self, pid, typ):
        d = self._call("GET", f"{typ}/{pid}", params={"context": "edit", "_fields": "id,content,modified_gmt,link"})
        return d["content"]["raw"], d.get("modified_gmt")

    def corpus(self, after=None, per_page=50):
        """Every published post and page with its stored content, in pages of per_page (optionally only those
        modified after an ISO time). Yields {"url", "id", "type", "modified", "raw"}."""
        for typ in ("posts", "pages"):
            page, pages = 1, 1
            while page <= pages:
                params = {"context": "edit", "status": "publish", "per_page": per_page, "page": page, "orderby": "id",
                          "_fields": "id,link,modified_gmt,content"}
                if after:
                    params["modified_after"] = after
                r = self._get(typ, params, timeout=180)
                if r.status_code == 400 and page > 1:
                    break                                   # past the last page
                if r.status_code >= 300:
                    raise RuntimeError(f"GET {typ} page {page} -> HTTP {r.status_code}: {r.text[:120]}")
                pages = int(r.headers.get("X-WP-TotalPages") or 1)
                for it in r.json():
                    raw = (it.get("content") or {}).get("raw")
                    if raw and it.get("link"):
                        yield {"url": norm(it["link"]), "id": it["id"], "type": typ, "modified": it.get("modified_gmt"),
                               "raw": raw}
                page += 1

    def _get(self, typ, params, timeout=120):
        """One page of a collection, tried up to three times: a server that drops one connection (RemoteDisconnected)
        or answers one 5xx usually answers the next."""
        return retrying(lambda: self.s.get(f"{self.base}/wp-json/wp/v2/{typ}", params=params, timeout=timeout),
                        what=f"[wp] {getattr(self, 'site', self.base)}: GET {typ}")

    def listing(self, per_page=100):
        """Every published post and page without its content: {"url", "id", "type", "modified"}. A few kilobytes per
        hundred posts, so the weekly check of what changed or disappeared costs seconds instead of the whole site."""
        for typ in ("posts", "pages"):
            page, pages = 1, 1
            while page <= pages:
                r = self._get(typ, {"status": "publish", "per_page": per_page, "page": page, "orderby": "id",
                                    "_fields": "id,link,modified_gmt"})
                if r.status_code == 400 and page > 1:
                    break
                if r.status_code >= 300:
                    raise RuntimeError(f"GET {typ} list page {page} -> HTTP {r.status_code}: {r.text[:120]}")
                pages = int(r.headers.get("X-WP-TotalPages") or 1)
                for it in r.json():
                    if it.get("link"):
                        yield {"url": norm(it["link"]), "id": it["id"], "type": typ, "modified": it.get("modified_gmt")}
                page += 1

    def contents(self, typ, ids, per_page=20):
        """The stored content of these published posts (or pages), per_page at a time. Same items as corpus()."""
        ids = sorted(set(ids))
        for i in range(0, len(ids), per_page):
            chunk = ids[i:i + per_page]
            r = self._get(typ, {"context": "edit", "status": "publish", "include": ",".join(map(str, chunk)),
                                "per_page": len(chunk), "_fields": "id,link,modified_gmt,content"}, timeout=180)
            if r.status_code >= 300:
                raise RuntimeError(f"GET {typ} by id -> HTTP {r.status_code}: {r.text[:120]}")
            for it in r.json():
                raw = (it.get("content") or {}).get("raw")
                if raw and it.get("link"):
                    yield {"url": norm(it["link"]), "id": it["id"], "type": typ, "modified": it.get("modified_gmt"),
                           "raw": raw}

    def update(self, pid, typ, raw):
        return self._call("POST", f"{typ}/{pid}", json={"content": raw})
