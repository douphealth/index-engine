# -*- coding: utf-8 -*-
"""WordPress REST client for the link autopilot. Logs in with an application password from the site's
credentials.txt (same files and layout the other portfolio scripts use). Credentials are never printed;
the working login is remembered by hash only (out/wp_auth_hint.json).

Which folder under PORTFOLIO holds a site's credentials.txt (site_dir): SITE_DIRS, then the PC-local wp_sites.json
(config.WP_SITES_FILE), then a folder bound to that exact domain: named after the whole domain ('newsite.com' or
'09-newsite.com'), or named after its first label ('09-newsite') with a credentials.txt that names the domain (a
'site: https://newsite.com' line). So a WordPress site added from the dashboard works once its folder exists, with no
code change, and a login is never sent to a host that only shares a name with the folder (newsite.co, a lookalike)."""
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


def _folder_is(folder, name):
    """'name' or 'NN-name' / 'NN_name' (a numbered portfolio folder), nothing longer: '12-my-newsite' is not 'newsite'."""
    return re.fullmatch(r"(?:\d+[-_ ])?" + re.escape(name), folder.lower()) is not None


def _file_names(folder, domain):
    """Does the folder's credentials.txt name this exact domain (newsite.com, not newsite.com.evil.net)?"""
    try:
        txt = (config.PORTFOLIO / folder / "credentials.txt").read_text(encoding="utf-8", errors="replace").lower()
    except OSError:
        return False
    return re.search(r"(?<![a-z0-9.-])(?:www\.)?" + re.escape(domain) + r"(?![a-z0-9-]|\.[a-z0-9])", txt) is not None


def _bound(folder, domain):
    """The folder belongs to this exact domain: named after it, or named after its first label and naming it inside."""
    return _folder_is(folder, domain) or (_folder_is(folder, domain.split(".")[0]) and _file_names(folder, domain))


def _scan_dir(site, claimed):
    """The one PORTFOLIO folder with a credentials.txt bound to this exact domain (see _bound). None when there is none,
    more than one, or when the folder is also bound to another configured site: a login is never sent to a guessed
    site."""
    d = _bare(site)
    try:
        folders = [p.parent.name for p in config.PORTFOLIO.glob("*/credentials.txt")]
    except OSError:
        return None
    hits = [f for f in folders if f not in claimed and _bound(f, d)]
    if len(hits) != 1:
        return None
    others = {_bare(s) for s in config.SITES} - {d}
    if any(_bound(hits[0], o) for o in others):
        log(f"[wp] {d}: the folder {hits[0]} also fits another site; it is used for neither (name it in wp_sites.json)")
        return None
    return hits[0]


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


class WriteConflict(RuntimeError):
    """The post changed between the read a change was made from and the save: nothing was written."""


class LockRefused(WriteConflict):
    """Another engine holds the page's shared write lock, or the lock store cannot be reached (enforce mode only)."""


class WriteUnverified(RuntimeError):
    """WordPress accepted the save but stored something other than what was sent (a content filter, a plugin). The
    save was taken back when nobody had changed the post since (rolled_back=True); otherwise it was left alone."""

    def __init__(self, msg, rolled_back):
        super().__init__(msg)
        self.rolled_back = rolled_back


class DateWouldMove(WriteConflict):
    """A save that must keep the post's modified date (keep_modified) on a site whose helper cannot keep it: refused,
    nothing written. Without the helper every save moves the date, the sitemap lastmod and dateModified, and that
    manufactured freshness pulls re-audits, re-inspections and IndexNow/Bing resubmissions (P0 re-date churn)."""


class DateMoved(WriteUnverified):
    """keep_modified was asked and the helper said it could, but WordPress moved modified_gmt anyway. The content was
    taken back when nobody changed the post since (rolled_back=True); the date itself cannot be restored by the API."""


def _same(a, b):
    """Compare content without erasing significant internal whitespace (words, pre, code, shortcodes)."""
    return (str(a or "").replace("\r\n", "\n").replace("\r", "\n").strip() ==
            str(b or "").replace("\r\n", "\n").replace("\r", "\n").strip())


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
            if r.status_code not in (401, 403):
                # Only 401/403 is WordPress refusing this login. A stopped origin behind Cloudflare (521-524), a
                # maintenance page (503) or a rate limit (429) says nothing about the password, and another saved login
                # cannot change it: the site is down, not the login (LC-3).
                log(f"[wp] {self.site}: WordPress answered HTTP {r.status_code} to the login check; WordPress steps "
                    "skipped this run")
                self.unreachable = True
                self.why = f"WordPress answered HTTP {r.status_code} instead of a login answer"
                return False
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
        if not hasattr(self, "_links"):
            self._links = {}
        self._links[(typ, pid)] = d.get("link")         # URL identity for the next update() of this post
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

    def helper_features(self):
        """What the AEO engine's WordPress helper (douphealth/aeo-optimization, infra/wordpress/aeo-engine-helper.php)
        offers on this site, e.g. {"keep_modified", ...}; empty when it is not installed, not reachable or the login may
        not ask. Asked once per client. Without it every save moves the post's modified date, as before."""
        if getattr(self, "_helper", None) is None:
            self._helper = frozenset()
            try:
                r = self.s.get(f"{self.base}/wp-json/aeo/v1/ping", timeout=20)
                if r.status_code == 200:
                    feats = (r.json() or {}).get("features") or []
                    self._helper = frozenset(str(f) for f in feats if isinstance(f, str))
            except (requests.RequestException, ValueError, AttributeError):
                pass
        return self._helper

    def update(self, pid, typ, raw, expect=None, keep_modified=False, url=None):
        """Save the post's content.

        url: the page's address. With it the save takes the portfolio's shared write lock for that page first
        (engine/sharedlocks.py, the protocol of amazon-optimization ace/locks.py): in enforce mode a page another
        engine holds, or a lock store that cannot be reached, raises LockRefused (a WriteConflict: nothing written).

        expect: the raw content this change was made from. The post is read again just before the save and the save
        is refused (WriteConflict, nothing written) when it no longer holds exactly that: another editor or engine
        (aeo-optimization, amazon-optimization, a person in wp-admin) saved it in between, and writing would silently
        undo their change. Content, not modified_gmt, is compared: an engine that keeps the modified date (below)
        leaves modified_gmt as it was, so the date cannot show its save. The check narrows the window to one round trip;
        only a check inside WordPress could close it.

        keep_modified: ask WordPress to keep the post's modified date (aeo_keep_modified, honoured only where the AEO
        engine's helper is installed and says so). For changes that are not content changes (one internal link, its
        undo): Google asks for a page's date to move only with a substantial change, and SEO plugins copy the modified
        date into the sitemap lastmod and dateModified."""
        from . import coordination, runner, sharedlocks
        blocked = runner.writes_blocked()
        if blocked:                         # the fence at the write boundary: a runner that lost its lease saves nothing
            raise LockRefused(f"{typ}/{pid}: {blocked}; nothing was saved")
        if expect is None and coordination.mode() != "off":
            # Without the content it was made from, a save cannot tell whether it would overwrite someone else's change.
            raise WriteConflict(f"{typ}/{pid}: no base content to compare against (expect); nothing was saved")
        if keep_modified and "keep_modified" not in self.helper_features():
            raise DateWouldMove(f"{typ}/{pid}: this change must not re-date the post, and {getattr(self, 'site', self.base)} "
                                "has no helper that keeps the modified date (aeo-engine-helper keep_modified); nothing was saved")
        mod_before = None
        try:
            with sharedlocks.guard(url, expect) as g:
                if expect is not None:
                    now, mod_before = self.raw(pid, typ)
                    link = getattr(self, "_links", {}).get((typ, pid))
                    if url and link and not same_page(norm(link), url):
                        raise WriteConflict(f"{typ}/{pid} is {link}, not {url}: the post id no longer names that page; "
                                            "nothing was saved")
                    if now != expect:
                        if _same(now, raw):     # an earlier attempt landed (its answer was lost): nothing to send
                            log(f"[wp] {typ}/{pid}: already holds this change; not saved again (idempotent)")
                            return {"id": pid, "idempotent": True, "content": {"raw": now}}
                        raise WriteConflict(f"{typ}/{pid} changed since it was read; nothing was saved")
                body = {"content": raw}
                if keep_modified and "keep_modified" in self.helper_features():
                    body["aeo_keep_modified"] = True
                g.check()                       # the token is still ours, right before the save
                blocked = runner.writes_blocked()
                if blocked:
                    raise sharedlocks.Refused(f"{blocked}; nothing was saved")
                out = self._call("POST", f"{typ}/{pid}", json=body)
                self._verify(pid, typ, raw, expect, out, keep_modified, guard=g)
                if keep_modified and mod_before:
                    self._verify_date(pid, typ, raw, expect, out, mod_before, guard=g)
                return out
        except sharedlocks.Refused as e:
            raise LockRefused(str(e)) from None

    def _verify_date(self, pid, typ, sent, before, out, mod_before, guard=None):
        """keep_modified: the post's modified_gmt must be what it was before the save. If it moved, the content is
        put back (only while the post still holds exactly what was sent) and DateMoved is raised for an alert."""
        from . import runner
        mod_after = out.get("modified_gmt") if isinstance(out, dict) else None
        if not mod_after:
            try:
                _, mod_after = self.raw(pid, typ)
            except Exception:
                mod_after = None
        if not mod_after or str(mod_after) == str(mod_before):
            return
        rolled = False
        try:
            now, _ = self.raw(pid, typ)
            if _same(now, sent) and before is not None and not runner.writes_blocked():
                if guard is not None:
                    guard.check()
                self._call("POST", f"{typ}/{pid}", json={"content": before, "aeo_keep_modified": True})
                back, _ = self.raw(pid, typ)
                rolled = _same(back, before)
        except Exception as e:
            log(f"[wp] {typ}/{pid}: rollback after a moved date failed: {type(e).__name__}")
        log(f"[wp] {typ}/{pid}: modified date moved {mod_before} -> {mod_after} despite keep_modified; "
            f"content {'rolled back' if rolled else 'NOT rolled back'}")
        raise DateMoved(f"{typ}/{pid}: WordPress moved the modified date ({mod_before} -> {mod_after}) although "
                        f"keep_modified was asked; content {'rolled back' if rolled else 'left as saved'}", rolled_back=rolled)

    def _verify(self, pid, typ, sent, before, out, keep_modified, guard=None):
        """Verify the stored content. A missing edit-context response requires a read, not a success assumption.
        A known filtered save can be restored only while the same content and write authority still hold.
        This is a client-side check; it does not replace a server-side atomic compare-and-swap.
        """
        from . import runner
        content = out.get("content") if isinstance(out, dict) else None
        stored = content.get("raw") if isinstance(content, dict) else None
        if not isinstance(stored, str):
            # Without a receipt a divergent read-back cannot be attributed to our write.
            try:
                now, _ = self.raw(pid, typ)
            except Exception as e:
                raise WriteUnverified(f"{typ}/{pid}: save response omitted raw content and read-back failed "
                                      f"({type(e).__name__}); reconcile before retrying", rolled_back=False) from e
            if isinstance(now, str) and _same(now, sent):
                return
            raise WriteUnverified(f"{typ}/{pid}: save response omitted raw content and read-back differs; "
                                  "left untouched pending reconciliation", rolled_back=False)
        if _same(stored, sent):
            return
        if before is None:
            raise WriteUnverified(f"{typ}/{pid}: WordPress stored different content; no base to restore",
                                  rolled_back=False)
        try:
            now, _ = self.raw(pid, typ)
            if now != stored:
                raise WriteUnverified(f"{typ}/{pid}: WordPress stored different content and changed again; "
                                      "left untouched", rolled_back=False)
            if guard is not None:
                guard.check()
            blocked = runner.writes_blocked()
            if blocked:
                raise WriteUnverified(f"{typ}/{pid}: cannot roll back after loss of write authority: {blocked}",
                                      rolled_back=False)
            body = {"content": before}
            if keep_modified and "keep_modified" in self.helper_features():
                body["aeo_keep_modified"] = True
            back = self._call("POST", f"{typ}/{pid}", json=body)
            back_content = back.get("content") if isinstance(back, dict) else None
            restored = back_content.get("raw") if isinstance(back_content, dict) else None
            if not isinstance(restored, str):
                restored, _ = self.raw(pid, typ)
            ok = isinstance(restored, str) and _same(restored, before)
        except WriteUnverified:
            raise
        except Exception as e:
            raise WriteUnverified(f"{typ}/{pid}: rollback could not be verified ({type(e).__name__}); "
                                  "reconcile before retrying", rolled_back=False) from e
        log(f"[wp] {typ}/{pid}: stored content differed from what was sent; rolled back "
            f"({'verified' if ok else 'UNVERIFIED'})")
        raise WriteUnverified(f"{typ}/{pid}: WordPress stored different content; "
                              f"rollback {'verified' if ok else 'unverified'}", rolled_back=ok)
