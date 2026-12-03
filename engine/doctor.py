# -*- coding: utf-8 -*-
"""Read-only connection diagnostics. Never copy credentials, access tokens or API responses to the dashboard.

Checks are performed by the existing local engine, not by a public Cloudflare Worker.
A configured file is NOT proof of authorization. All errors are categorical so secrets
and remote response bodies cannot enter logs, GitHub or KV.

Every status that is not ok carries 'fix': the one thing to do about it. The checks run side by side and the whole
report is bounded by DEADLINE seconds (a check still running then is reported 'unverified'), so the engine can run it
after every daily run. The WordPress check is the engine's own read-only login (GET users/me); the Cloudflare checks
only list the zones each token can read; the PC check only reads the event log and the scheduled task.
"""
import json
import sqlite3
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, wait
from urllib.parse import urlsplit

import requests

from . import bing, config, google, indexnow, wp
from .dashboard import Dashboard
from .util import load_credentials, now_iso

DEADLINE = 45                   # seconds for all the online checks together (the report must stay under about 60 s)
WORKERS = 10
CF_API = "https://api.cloudflare.com/client/v4"
TASK = "Index Engine"
FINE = ("ok", "login_ok", "not_applicable", "not_needed", "configured")    # every other status carries 'fix'
SITE_COLUMNS = ("google", "bing", "indexnow", "wordpress", "cf_analytics", "cf_dns", "ga4")
COLUMN_TITLES = {"google": "Google", "bing": "Bing", "indexnow": "IndexNow", "wordpress": "WordPress",
                 "cf_analytics": "CF analytics", "cf_dns": "CF DNS", "ga4": "Google Analytics"}
# WordPress sites whose REST API discovery cannot see yet (config.py: "WordPress (CyberPanel)"). A site whose meta
# says wp, or that is in wp.SITE_DIRS, counts as WordPress as well.
WORDPRESS_BY_CONFIG = {"outdoormisting.com"}

TIMED_OUT = "The check did not finish within the time limit; it runs again with the next connection check"
FIX = {
    "credential_file": f"Put the Google service-account JSON and the Bing API key in {config.CRED_FILE.name} in the "
                       "portfolio folder on the PC (or the file named by INDEX_ENGINE_CREDS).",
    "google": "Check that the service-account JSON in the credential file is current and that the Search Console API "
              "is enabled in its Google Cloud project.",
    "bing": "Copy a current API key from Bing Webmaster Tools > Settings > API access into the credential file.",
    "dashboard_engine_token": f"Check url and token in {config.DASHBOARD_FILE.name}: the token must be the "
                              "dashboard's ENGINE_TOKEN secret.",
    "cloudflare_cache_purge": f"Add Zone > Cache Purge to the Index Engine Cloudflare token ({config.CF_TOKEN_FILE.name}), "
                              "so a page whose links changed is shown fresh at once.",
    "cloudflare_analytics": "Create a Cloudflare API token with Analytics Read for the account that holds the sites "
                            "and save it in Index-Engine-Cloudflare-Analytics-Token.txt in the portfolio folder. "
                            "Without it the Crawlers page has no data.",
    "cloudflare_dns": "Create a Cloudflare API token with Zone Read and DNS Edit and save it in "
                      f"{config.DNS_TOKEN_FILES[0].name if config.DNS_TOKEN_FILES else 'the DNS token file'} in the "
                      "portfolio folder. It is used only to verify new sites with Google and Bing.",
    "unverified": "Run the connection check online: Check connections now in the dashboard, or "
                  "python indexengine.py doctor on the PC.",
    "site_google": "Add the service account as a user of this site's Search Console property (Settings > Users and "
                   "permissions), or let onboarding verify the Domain property by itself (needs the DNS token).",
    "site_bing": "Add and verify the site in Bing Webmaster Tools under the account the engine's key belongs to "
                 "(onboarding does this by itself when the DNS token covers the zone).",
    "site_indexnow": f"Upload <key>.txt, holding only the key, to the site root and list the key in "
                     f"{config.INDEXNOW_KEYS_FILE}; or turn IndexNow on in Rank Math or the official IndexNow plugin.",
    "site_cf_analytics": "Add this site's zone (or its Cloudflare account) to the analytics token. A site whose DNS is "
                         "not on Cloudflare cannot have crawler data.",
    "site_cf_dns": "Add this site's zone to the DNS token (Zone Read, DNS Edit) so the engine can verify it with "
                   "Google and Bing by itself; or add it in Search Console and Bing Webmaster Tools by hand.",
    "wp_unreachable": "The site did not answer the engine. Check that it is up (wp-admin loads); the login itself may "
                      "be fine.",
}
PC_POWER_FIX = ("After a power cut the PC stays off until someone switches it on: in the BIOS/UEFI set 'Restore on AC "
                "power loss' (also called 'AC Back' or 'After Power Failure') to 'Power On', and consider a small UPS.")
# The task still starts python.exe, in a console window: closing it ends the engine, a click into it freezes it (nine
# daily runs died that way in November 2026). Since 30 Nov 2026 run_hidden is on unless the owner turned it off, and
# the next tick moves the task to pythonw.exe; pc_item says why that has not happened when the database knows.
PC_HIDDEN_FIX = ("'Run without a console window' (run_hidden) is on unless it is turned off in the dashboard Settings: "
                 "with it on, the next tick tests pythonw.exe and moves the task to it, so no console window can be "
                 "closed or clicked to stop or freeze the engine. Until then, leave the console window alone.")
PC_HIDDEN_OFF_FIX = ("'Run without a console window' (run_hidden) is turned off in the dashboard Settings: turn it on, "
                     "so closing or clicking into the console window cannot stop or freeze the engine.")
PC_HIDDEN_REVERTED_FIX = ("The engine switched the task back to python.exe on {at} because no tick ran under pythonw.exe "
                          "afterwards. To try the hidden mode (run_hidden) again, turn 'Run without a console window' "
                          "off and on in the dashboard Settings.")
PC_HIDDEN_NO_PYTHONW_FIX = ("There is no pythonw.exe next to the engine's python.exe ({where}), so run_hidden cannot "
                            "take effect: repair or reinstall Python from python.org, which installs both.")
PC_HIDDEN_CANARY_FIX = ("pythonw.exe failed its start test at {at} (UTC), so the task keeps python.exe; the engine tries "
                        "again every hour while run_hidden is on.")
# Since 1 Dec 2026 apart from the start test: Python is fine, Windows refused the change (PC-1 of the 30 Nov review).
PC_HIDDEN_SET_FIX = ("pythonw.exe passed its start test, but Windows refused to point the task 'Index Engine' at it at "
                     "{at} (UTC): {why}. Python is fine: the task must be one the user the engine runs as may change "
                     "(Task Scheduler > Index Engine > Properties). The engine tries again every hour while run_hidden is on.")


def hidden_fix(metas=None):
    """Why the task still starts python.exe, from what the engine's database knows (meta __dashboard__ settings and
    __engine__ task_*), with what to do about it."""
    metas = metas or {}
    eng = metas.get("__engine__") or {}
    settings = (metas.get("__dashboard__") or {}).get("settings") or {}
    if settings.get("run_hidden") is False:
        return PC_HIDDEN_OFF_FIX
    if eng.get("task_reverted_at"):
        return PC_HIDDEN_REVERTED_FIX.format(at=str(eng["task_reverted_at"])[:16].replace("T", " ") + " UTC")
    if eng.get("task_action_missing"):
        return PC_HIDDEN_NO_PYTHONW_FIX.format(where=eng["task_action_missing"])
    refused = eng.get("task_action_set_failed")
    if isinstance(refused, dict) and refused.get("at"):
        return PC_HIDDEN_SET_FIX.format(at=str(refused["at"])[:16].replace("T", " "),
                                        why=str(refused.get("why") or "no reason given").rstrip("."))
    if eng.get("task_action_failed_at"):
        return PC_HIDDEN_CANARY_FIX.format(at=str(eng["task_action_failed_at"])[:16].replace("T", " "))
    return PC_HIDDEN_FIX
PC_S4U_FIX = ("Optional, so the engine also runs while nobody is signed in: in an elevated PowerShell run "
              "$p = New-ScheduledTaskPrincipal -UserId \"$env:USERDOMAIN\\$env:USERNAME\" -LogonType S4U -RunLevel "
              "Limited; 'Index Engine','Index Engine (wake)' | % { Set-ScheduledTask -TaskName $_ -Principal $p } "
              "and check afterwards that the next tick still updates the engine (git fetch).")
PC_SCRIPT = (
    "$ErrorActionPreference='SilentlyContinue'; "
    "$b=(Get-CimInstance Win32_OperatingSystem).LastBootUpTime; "
    "$n=@(Get-WinEvent -FilterHashtable @{LogName='System';Id=6008;StartTime=(Get-Date).AddDays(-7)}).Count; "
    f"$t=Get-ScheduledTask -TaskName '{TASK}'; "
    "[pscustomobject]@{boot_at=$(if($b){$b.ToUniversalTime().ToString('o')}else{$null}); unexpected_shutdowns_7d=$n; "
    "task_found=[bool]$t; task_execute=$(if($t){[string]$t.Actions[0].Execute}else{$null}); "
    "task_logon=$(if($t){[string]$t.Principal.LogonType}else{$null})} | ConvertTo-Json -Compress")


def item(status, detail, fix=None, **extra):
    out = {"status": status, "detail": detail}
    if fix and status not in FINE:
        out["fix"] = fix
    out.update(extra)
    return out


def matched_property(site, entries):
    dom = site.split("://")[-1].rstrip("/")
    possibilities = (
        "sc-domain:" + dom, "https://" + dom + "/", "https://www." + dom + "/",
        "http://" + dom + "/", "http://www." + dom + "/"
    )
    return next((p for p in possibilities
                 if any(e.get("siteUrl") == p and
                        e.get("permissionLevel") not in (None, "siteUnverifiedUser")
                        for e in entries)), None)


def matched_bing(site, entries):
    host = site.split("://")[-1].rstrip("/").removeprefix("www.").lower()
    for entry in entries:
        url = entry.get("Url", "")
        eh = urlsplit(url).hostname or ""
        eh = eh.removeprefix("www.").lower()
        if eh == host and entry.get("IsVerified") is not False:
            return url
    return None


# ---------------------------------------------------------------- what the engine's database says (read-only)

def _ro_db():
    db = sqlite3.connect(f"file:{config.DB_PATH.as_posix()}?mode=ro", uri=True, timeout=10)
    db.row_factory = sqlite3.Row
    return db


def read_meta():
    """{site: site_meta} from the engine's database opened read-only; {} when there is none yet."""
    if not config.DB_PATH.is_file():
        return {}
    try:
        db = _ro_db()
        try:
            return {r["site"]: json.loads(r["data"] or "{}") for r in db.execute("SELECT site, data FROM site_meta")}
        finally:
            db.close()
    except (sqlite3.Error, ValueError):
        return {}


# ---------------------------------------------------------------- WordPress (shared with publish.setup_gaps)

def is_wordpress(site, meta):
    return bool((meta or {}).get("wp")) or bool(wp.site_dir(site)) or site in WORDPRESS_BY_CONFIG


def credentials_dir(site):
    """The site's credentials folder on this PC, or None (wp.site_dir when the engine has it, else wp.SITE_DIRS)."""
    finder = getattr(wp, "site_dir", None)
    folder = finder(site) if finder else wp.SITE_DIRS.get(site)
    return config.PORTFOLIO / folder if folder else None


def credentials_path(site):
    """Where the site's credentials.txt is, or would go: a folder named after the whole domain, which the engine binds
    to that site only (wp.site_dir)."""
    folder = credentials_dir(site) or config.PORTFOLIO / wp._bare(site)
    return folder / "credentials.txt"


def wp_password_fix(path):
    return ("In wp-admin go to Users > Profile > Application Passwords, create one, and save it with the WordPress "
            f"user name in {path} on the PC.")


def wp_folder_fix(path):
    return (f"Create {path} on the PC with the WordPress user name and an application password (wp-admin > Users > "
            "Profile > Application Passwords). The next run finds it.")


def wordpress_check(site, meta, online=True):
    """(status, detail, fix): login_ok, login_failed, no_credentials_folder, unverified or not_applicable.
    The login is the engine's own read-only GET users/me."""
    if not is_wordpress(site, meta):
        return "not_applicable", None, None
    path = credentials_path(site)
    if credentials_dir(site) is None or not path.is_file():
        return "no_credentials_folder", f"No WordPress login on this PC: {path} does not exist", wp_folder_fix(path)
    if not online:
        return "unverified", "credentials.txt found; the login is tested only online", FIX["unverified"]
    client = wp.WPClient(site)
    if client.ok:
        return "login_ok", "WordPress accepted the saved application password (users/me)", None
    if client.unreachable:
        return "login_failed", getattr(client, "why", None) or "WordPress did not answer", FIX["wp_unreachable"]
    why = getattr(client, "why", None) or "WordPress refused every saved application password"
    return "login_failed", why, wp_password_fix(path)


# ---------------------------------------------------------------- Cloudflare tokens (read-only: zone lists)

def cf_tokens(kind):
    """The analytics tokens (crawler telemetry) or the DNS tokens (onboarding). Never printed."""
    from . import crawl, onboard
    return crawl.tokens() if kind == "analytics" else onboard.dns_tokens()


def cf_zones(token, http=requests):
    """Names of the zones this token can read, or None when Cloudflare refused it."""
    names = []
    for page in range(1, 6):
        r = http.get(f"{CF_API}/zones", headers={"Authorization": f"Bearer {token}"},
                     params={"per_page": 50, "page": page}, timeout=20)
        if r.status_code != 200:
            return names if page > 1 else None
        body = r.json()
        names += [z["name"] for z in body.get("result") or [] if z.get("name")]
        if page >= ((body.get("result_info") or {}).get("total_pages") or 1):
            break
    return names


def cf_verify(token, http=requests):
    """True when Cloudflare says the token is active (user tokens; an account token is judged by its zone list)."""
    r = http.get(f"{CF_API}/user/tokens/verify", headers={"Authorization": f"Bearer {token}"}, timeout=20)
    return r.status_code == 200 and ((r.json() or {}).get("result") or {}).get("status") == "active"


def cloudflare_zones(kind, http=requests):
    """{tokens, working, refused, zones} for one kind of token."""
    toks = cf_tokens(kind)
    out = {"tokens": len(toks), "working": 0, "refused": 0, "zones": set()}
    for tok in toks:
        names = cf_zones(tok, http)
        if names is None:
            out["refused"] += 1 if not cf_verify(tok, http) else 0
            continue
        out["working"] += 1
        out["zones"].update(n.lower() for n in names)
    return out


def zone_of(site, zones):
    host = (urlsplit(config.site_base(site)).hostname or site).lower().removeprefix("www.")
    return next((z for z in sorted(zones, key=len, reverse=True) if host == z or host.endswith("." + z)), None)


def cloudflare_item(kind, result):
    name = "cloudflare_analytics" if kind == "analytics" else "cloudflare_dns"
    if result["tokens"] == 0:
        return item("missing", "No token file with a token was found", FIX[name])
    if not result["working"]:
        return item("error", f"Cloudflare refused all {result['tokens']} token(s) or did not answer", FIX[name])
    detail = (f"{result['working']} of {result['tokens']} token(s) work; they can read {len(result['zones'])} zones"
              + (f"; {result['refused']} expired or revoked" if result["refused"] else ""))
    return item("attention" if result["working"] < result["tokens"] else "ok", detail, FIX[name])


# ---------------------------------------------------------------- the PC (power and the scheduled task)

def _task_action(execute):
    name = str(execute or "").strip().strip('"').replace("/", "\\").rsplit("\\", 1)[-1].lower()
    return name if name in ("python.exe", "pythonw.exe") else "unknown"


def _task_logon(logon):
    return logon if logon in ("Interactive", "S4U", "Password") else "unknown"


def pc_info(runner=subprocess.run, platform=None, metas=None):
    """Last boot, unexpected shutdowns (EventLog 6008) in 7 days, and the scheduled task's action and logon type.
    Read-only: Get-CimInstance, Get-WinEvent and Get-ScheduledTask. Off Windows it is 'unverified'. metas: read_meta(),
    for why the task still starts python.exe."""
    if (platform or sys.platform) != "win32":
        return item("unverified", "The PC checks run on Windows only", None)
    try:
        r = runner(["powershell", "-NoProfile", "-NonInteractive", "-Command", PC_SCRIPT], capture_output=True,
                   text=True, timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        data = json.loads((r.stdout or "").strip() or "null")
        if not isinstance(data, dict):
            raise ValueError("no answer")
    except Exception as e:
        return item("unverified", f"Windows did not answer the PC check ({type(e).__name__})", PC_POWER_FIX)
    return pc_item(data, metas)


def pc_item(data, metas=None):
    boot, shutdowns = data.get("boot_at"), data.get("unexpected_shutdowns_7d")
    action, logon = _task_action(data.get("task_execute")), _task_logon(data.get("task_logon"))
    facts = {"boot_at": boot, "unexpected_shutdowns_7d": shutdowns if isinstance(shutdowns, int) else None,
             "task_action": action if data.get("task_found") else "unknown",
             "task_logon": logon if data.get("task_found") else "unknown"}
    said = [f"last boot {str(boot)[:16].replace('T', ' ')} UTC" if boot else "last boot unknown"]
    if isinstance(shutdowns, int):
        said.append(f"{shutdowns} unexpected shutdown{'s' if shutdowns != 1 else ''} in 7 days")
    if not data.get("task_found"):
        return item("missing", "; ".join(said + [f"the scheduled task '{TASK}' was not found"]),
                    "Register the task as described in README 'Run it every day'. " + PC_POWER_FIX, **facts)
    said.append(f"the task runs {action}" + (", logged on only while you are signed in" if logon == "Interactive"
                                             else f", logon {logon}"))
    fixes = [PC_POWER_FIX] + [hidden_fix(metas)] * (action != "pythonw.exe") + [PC_S4U_FIX] * (logon == "Interactive")
    fine = not shutdowns and action == "pythonw.exe" and logon in ("S4U", "Password")
    return item("ok" if fine else "attention", "; ".join(said), " ".join(fixes), **facts)


# ---------------------------------------------------------------- running the checks side by side

def run_parallel(jobs, deadline=None):
    """{name: ('done', value) | ('error', exception) | ('timeout', None)}; returns by the deadline at the latest.
    A check still running then is left to finish in the background (each has its own network timeout)."""
    if not jobs:
        return {}
    ex = ThreadPoolExecutor(max_workers=min(WORKERS, len(jobs)))
    futures = {ex.submit(fn): name for name, fn in jobs.items()}
    done, _ = wait(futures, timeout=DEADLINE if deadline is None else deadline)
    ex.shutdown(wait=False, cancel_futures=True)
    out = {}
    for f, name in futures.items():
        if f not in done:
            out[name] = ("timeout", None)
        elif f.exception() is not None:
            out[name] = ("error", f.exception())
        else:
            out[name] = ("done", f.result())
    return out


def _bing_entries(keys):
    for key in keys:
        try:
            return bing.BingClient(key).user_sites()
        except Exception:
            continue
    raise RuntimeError("no key accepted")


def _indexnow(site):
    if not config.DB_PATH.is_file():
        raise FileNotFoundError("local engine database unavailable")
    # Read-only diagnostics must not create or alter the local SQLite state: key discovery needs only public key
    # files and site metadata, so each check opens the existing database read-only.
    db = _ro_db()
    try:
        return bool(indexnow.detect_key(db, site, persist=False))
    finally:
        db.close()


def _jobs(online, dash, sa, keys, metas, check_indexnow, check_pc):
    jobs = {}
    if online and sa:
        jobs["google"] = lambda: google.GSCClient(sa).list_sites()
    if online and keys:
        jobs["bing"] = lambda: _bing_entries(keys)
    if online and dash:
        jobs["dashboard"] = dash.state
    if online:
        jobs["cf_analytics"] = lambda: cloudflare_zones("analytics")
        jobs["cf_dns"] = lambda: cloudflare_zones("dns")
    if check_pc:
        jobs["pc"] = lambda: pc_info(metas=metas)
    for site in config.SITES:
        jobs[("wordpress", site)] = lambda s=site: wordpress_check(s, metas.get(s), online)
        if online and check_indexnow:
            jobs[("indexnow", site)] = lambda s=site: _indexnow(s)
    return jobs


def collect(online=True, dash=None, check_indexnow=True, check_pc=True, dash_configured=False):
    """Collect evidence with read-only operations; return only categorical status, site names and fix steps.
    dash_configured: a dashboard URL and token exist although `dash` is None because this check must not contact it
    (doctor --no-dashboard or --no-creds): the token is then reported as not checked, not as missing."""
    started = time.monotonic()
    report = {"version": 2, "checked_at": now_iso(), "mode": "online" if online else "offline",
              "sources": {}, "sites": [], "privacy": "No credential values or remote response bodies."}
    source = report["sources"]
    sa, keys = load_credentials()
    metas = read_meta()
    results = run_parallel(_jobs(online, dash, sa, keys, metas, check_indexnow, check_pc))
    got = lambda name: results.get(name, ("skipped", None))  # noqa: E731

    has_file = config.CRED_FILE.is_file()
    source["credential_file"] = item("configured" if has_file else "missing", "Local credential file found" if has_file
                                     else "Local credential file missing from the configured path", FIX["credential_file"])
    source["google"], gsc = _google_item(sa, online, got("google"))
    source["bing"], bing_entries = _bing_item(keys, online, got("bing"))
    source["dashboard_engine_token"] = _dashboard_item(dash, online, got("dashboard"), dash_configured,
                                                       metas.get("__engine__"))
    source["cloudflare_cache_purge"] = _cache_purge_item(metas)
    cf = {}
    for kind in ("analytics", "dns"):
        name = "cloudflare_analytics" if kind == "analytics" else "cloudflare_dns"
        state, value = got("cf_" + kind)
        if state == "done":
            source[name], cf[kind] = cloudflare_item(kind, value), value["zones"] if value["working"] else None
        else:
            source[name] = item("unverified", TIMED_OUT if state == "timeout" else
                                "Tokens not tested" + ("" if online else " offline"), FIX["unverified"])
            cf[kind] = None
    state, value = got("pc")
    source["pc"] = value if state == "done" else item(
        "unverified", TIMED_OUT if state == "timeout" else "The PC check was not run", PC_POWER_FIX)
    for site in config.SITES:
        report["sites"].append(_site_row(site, metas.get(site) or {}, results, gsc, bing_entries, cf, source))
    report["took_s"] = round(time.monotonic() - started, 1)
    return report


def _google_item(sa, online, result):
    state, value = result
    if not sa:
        return item("missing", "Google service-account JSON was not found or could not be parsed", FIX["credential_file"]), None
    if not online:
        return item("unverified", "Service-account JSON parsed; API authorization not tested", FIX["unverified"]), None
    if state == "done":
        return item("ok", "Search Console sites.list succeeded"), value or []
    if state == "timeout":
        return item("unverified", TIMED_OUT, FIX["unverified"]), None
    return item("error", "Google authentication or Search Console API access failed", FIX["google"]), None


def _bing_item(keys, online, result):
    state, value = result
    if not keys:
        return item("missing", "No Bing API key candidate was found", FIX["bing"]), None
    if not online:
        return item("unverified", "Bing API key candidate found; authorization not tested", FIX["unverified"]), None
    if state == "done":
        return item("ok", "Bing GetUserSites succeeded"), value or []
    if state == "timeout":
        return item("unverified", TIMED_OUT, FIX["unverified"]), None
    return item("error", "Bing rejected every available key or its API was unreachable", FIX["bing"]), None


def _dashboard_item(dash, online, result, configured=False, engine_meta=None):
    state, value = result
    if not dash and configured:
        # Since 30 Nov 2026: doctor --no-dashboard said "missing" here although every tick uploaded fine.
        last = (engine_meta or {}).get("last_upload_ok_at")
        seen = f"; the engine's last complete upload reached it {str(last)[:16].replace('T', ' ')} UTC" if last else ""
        return item("configured", "Worker URL and engine token configured; not checked, the dashboard was not contacted "
                                  "in this check" + seen, FIX["unverified"])
    if not dash:
        return item("missing", "Local Worker URL and engine token are not configured", FIX["dashboard_engine_token"])
    if not online:
        return item("configured", "Engine token configured; Worker authorization not checked", FIX["unverified"])
    if state == "done" and isinstance(value, dict):
        return item("ok", "Worker accepted engine token and returned state")
    if state == "timeout":
        return item("unverified", TIMED_OUT, FIX["unverified"])
    return item("error", "Worker authorization or read-back failed", FIX["dashboard_engine_token"])


def _cache_purge_item(metas):
    if not config.CF_TOKEN_FILE.is_file():
        return item("missing", "Local cache-purge token file missing", FIX["cloudflare_cache_purge"])
    denied = sorted(s for s, m in metas.items() if "not permitted" in str((m.get("cf_purge_denied") or {}).get("why")))
    if denied:
        return item("missing", f"Cloudflare refused to clear cached pages on {len(denied)} site(s): the token lacks "
                               "Zone > Cache Purge", FIX["cloudflare_cache_purge"], sites=denied)
    return item("configured", "Token file present; Cloudflare has not refused a cache purge", FIX["cloudflare_cache_purge"])


def _site_row(site, meta, results, gsc, bing_entries, cf, source):
    row, detail, fix = {"site": site}, {}, {}
    for col, entries, matched in (("google", gsc, matched_property), ("bing", bing_entries, matched_bing)):
        if entries is None:                     # the source itself is not working: its own fix applies
            row[col], fix[col] = source[col]["status"], source[col].get("fix")
        else:
            row[col] = "ok" if matched(site, entries) else "missing"
    state, value = results.get(("indexnow", site), ("skipped", None))
    row["indexnow"] = ("ok" if value else "missing") if state == "done" else "unverified"
    state, value = results.get(("wordpress", site), ("timeout", None))
    if state == "done":
        row["wordpress"], detail["wordpress"], fix["wordpress"] = value
    else:
        row["wordpress"] = "unverified"
        detail["wordpress"] = TIMED_OUT if state == "timeout" else "The WordPress check failed"
    for kind, col in (("analytics", "cf_analytics"), ("dns", "cf_dns")):
        zone = zone_of(site, cf[kind]) if cf[kind] is not None else None
        if cf[kind] is None:                    # no working token of this kind: the source's own fix applies
            src = source["cloudflare_" + kind]
            row[col], fix[col] = (src["status"] if src["status"] in ("missing", "error") else "unverified"), src.get("fix")
        elif zone:
            row[col], detail[col] = "ok", f"zone {zone}"
        elif kind == "dns" and meta.get("gsc_property") and meta.get("bing_site"):
            row[col] = "not_needed"        # the DNS token is only for onboarding, and this site has both
        else:
            row[col] = "missing"
    onboarding = {k: {f: v.get(f) for f in ("state", "note", "at")} for k, v in (meta.get("onboarding") or {}).items()
                  if isinstance(v, dict)}
    row["onboarding"] = onboarding or None
    for engine_name in ("google", "bing"):
        st = onboarding.get(engine_name)
        if st and st.get("state") != "done" and row[engine_name] != "ok":
            detail[engine_name] = f"Onboarding {st.get('state')}: {st.get('note') or ''}".strip()
    # Google Analytics (engine/ga4.py): what the last full run found; this check makes no Analytics call of its own.
    ga4 = meta.get("ga4") if isinstance(meta.get("ga4"), dict) else {}
    row["ga4"] = str(ga4.get("state") or "unverified")
    if row["ga4"] not in ("ok", "unverified"):
        from .publish import GA4_FIX                    # one fix text for the dashboard's setup list and this check
        detail["ga4"] = str(ga4.get("why") or "")[:200]
        fix["ga4"] = GA4_FIX.get(row["ga4"]) or "Google Analytics could not be read; the next daily run tries again."
    elif row["ga4"] == "unverified":
        detail["ga4"] = "The engine has not looked for this site's Google Analytics property yet"
        fix["ga4"] = "The next daily run looks for it; nothing to do unless it reports a problem."
    for col in SITE_COLUMNS:
        if row[col] not in FINE and not fix.get(col):
            fix[col] = FIX["unverified"] if row[col] in ("unverified", "configured") else (
                FIX.get("site_" + col) or FIX.get(col) or FIX["unverified"])
    row["detail"] = {k: v for k, v in detail.items() if v}
    row["fix"] = {k: v for k, v in fix.items() if v and row.get(k) not in FINE}
    return row


def print_report(report):
    """Human-readable, sanitized. Never prints values or paths from secret files."""
    for name, info in report["sources"].items():
        print(f"{name}: {info['status']} - {info['detail']}")
        if info.get("fix"):
            print(f"    fix: {info['fix']}")
    print(" | ".join(["site"] + [COLUMN_TITLES.get(c, c) for c in SITE_COLUMNS]))     # one heading per column
    for row in report["sites"]:
        print(" | ".join([row["site"]] + [str(row.get(c)) for c in SITE_COLUMNS]))
        for col, text in (row.get("fix") or {}).items():
            print(f"    {col}: {text}")
    if report.get("took_s") is not None:
        print(f"Checked in {report['took_s']} s")
    return report


def run(online=True, publish=True):
    configured = Dashboard.from_config()                        # reads the local file only
    dash = configured if publish else None
    report = collect(online=online, dash=dash, dash_configured=configured is not None)
    uploaded = False
    if dash:
        try:
            result = dash.put("health", report, timeout=30)        # a few KB: a slow dashboard must not hold a run
            uploaded = bool(result and result.get("ok"))
        except Exception:
            pass
    print_report(report)
    print("Dashboard health snapshot: " + ("uploaded" if uploaded else "not uploaded (local-only result)"))
    report["uploaded"] = uploaded
    return report
