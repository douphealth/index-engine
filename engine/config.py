# -*- coding: utf-8 -*-
"""Settings for the index engine. Edit SITES to add or remove a site."""
import os
import re
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1]
PORTFOLIO = APP_DIR.parent
OUT = APP_DIR / "out"
DB_PATH = OUT / "index_engine.db"
LOG_DIR = OUT / "logs"

# Same credential file the other portfolio scripts read (GSC service account JSON + Bing key).
CRED_FILE = Path(os.environ.get("INDEX_ENGINE_CREDS", PORTFOLIO / "GSC-Bing.txt"))
# Online dashboard connection, kept with the other credential files and never in the repo:
# {"url": "https://<project>.pages.dev", "token": "<ENGINE_TOKEN>"}
DASHBOARD_FILE = Path(os.environ.get("INDEX_ENGINE_DASHBOARD_FILE", PORTFOLIO / "Index-Engine-Dashboard.json"))
DAILY_RUN_TIME = "10:30"        # local time; the dashboard setting overrides it
# The app's own Cloudflare token (deploys; clears the edge cache of a page after a link change when it has Cache Purge).
CF_TOKEN_FILE = Path(os.environ.get("INDEX_ENGINE_CF_TOKEN_FILE", PORTFOLIO / "Index-Engine-Cloudflare-Token.txt"))
LOCK_FILE = OUT / "run.lock"
LOCK_STALE_HOURS = 4
# Optional: {"example.com": {"key": "...", "keyLocation": "https://example.com/<key>.txt"}}
INDEXNOW_KEYS_FILE = APP_DIR / "indexnow_keys.json"
# Automatic onboarding (engine/onboard.py): Cloudflare tokens that may write DNS, read in this order (missing files are
# skipped), and local settings (owners to add in Search Console, the Bing account code). Neither is in git.
DNS_TOKEN_FILES = [Path(p) for p in os.environ.get("INDEX_ENGINE_DNS_TOKEN_FILES", "").split(os.pathsep) if p] or [
    PORTFOLIO / "Index-Engine-Cloudflare-DNS-Token.txt", PORTFOLIO / "Cloudflare_API-Token.txt", CF_TOKEN_FILE]
ONBOARDING_FILE = APP_DIR / "onboarding.json"
# Optional, PC-local and not in git: {"newsite.com": "09-newsite"}, the folder under PORTFOLIO that holds a WordPress
# site's credentials.txt, for a site added from the dashboard whose folder name does not end with its name.
WP_SITES_FILE = APP_DIR / "wp_sites.json"
ONBOARD_RETRY_HOURS = 6         # a site that could not be onboarded is tried again after this long
HOLDOUT_PCT = 10                # randomized control group (engine/holdout.py): share of eligible pages held back; 0 = off

SITES = [
    "gearuptofit.com",
    "affiliatemarketingforsuccess.com",
    "mysticaldigits.com",
    "frenchyfab.com",
    "micegoneguide.com",
    "gearuptogrow.com",
    "plantastichaven.com",
    "efficientgptprompts.com",
    "openclaw-skillshub.com",
    "imagealchemy.app",
    # Added 25 Nov 2026 (owner's list). Cloudflare-hosted sites unless noted; no WordPress login on the PC yet.
    "outdoormisting.com",        # WordPress (CyberPanel)
    "tenderatlas.shop",
    "signalroom.store",
    "stainsolver.shop",
    "borderwise.online",
    "checkthetag.shop",
    "solarpayback.shop",
    "stopthat.shop",
    "buyonce.site",
    "cabinvolt.shop",
    "bordercover.shop",
    "fixorrefund.shop",
]

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124 Safari/537.36 PortfolioIndexEngine/1.0")

# ---------------------------------------------------------------- live audit
PER_HOST_CONCURRENCY = 3        # requests in flight per site at the start of an audit
# A site that keeps answering fast gets one more request in flight at a time, up to this many; a slow answer, an error,
# a 429/5xx or a bot challenge halves it at once and caps it there for the rest of the run (engine/audit.py Pace).
PER_HOST_MAX = 8
AUDIT_FAST_MS = 800             # an answer within this counts as fast ...
AUDIT_RAMP_AFTER = 8            # ... and this many fast answers in a row earn one more request in flight
AUDIT_SLOW_MS = 5_000           # an answer slower than this means the site is busy: back off
SLOW_HOSTS = {"mysticaldigits.com": 2}   # uncached pages take up to ~60 s (Sep 2026 audit); never raised
CONNECT_TIMEOUT, READ_TIMEOUT = 15, 90
AUDIT_MAX_AGE_DAYS = 7          # re-fetch a page after this, or sooner if its sitemap lastmod moves
# A URL goes to IndexNow/Bing only on an audit this recent of the version the sitemap lists now. The audit stage
# re-reads pages older than AUDIT_MAX_AGE_DAYS; one extra day covers a run that has not reached the page yet.
SUBMIT_EVIDENCE_DAYS = AUDIT_MAX_AGE_DAYS + 1
# A lastmod that is missing, unparseable or in the future says nothing about which version the audit read: such a page
# goes out only on an audit this recent, and the audit stage re-reads the valuable ones sooner (AUDIT_UNCERTAIN_PER_RUN
# a site per run, bounded). A lastmod more than SUBMIT_LASTMOD_SKEW_HOURS ahead of now counts as in the future.
SUBMIT_NO_LASTMOD_DAYS = 2
SUBMIT_LASTMOD_SKEW_HOURS = 24
AUDIT_UNCERTAIN_PER_RUN = 50
# A page whose text changed though its lastmod did not (its stored sketch resembles the one sent before less than
# this) is due again, like a moved lastmod. IndexNow: submit URLs whose content was added, updated or deleted.
SUBMIT_CHANGED_RESEMBLANCE = 0.8
# A re-read of a page whose last full answer carried an ETag or Last-Modified asks with If-None-Match /
# If-Modified-Since; a 304 keeps the stored audit without downloading or parsing the page (audit.fetch_page). The page
# is downloaded in full again at least this often anyway, so a parser or feature change reaches every page.
AUDIT_CONDITIONAL_MAX_DAYS = 28
# Most pages one run fetches from one site (an explicit --audit-max or --force-audit overrides it). On 25 Nov 2026
# the first audit of tenderatlas.shop fetched 3,313 pages in ten minutes; every page costs that site database reads,
# its daily allowance ran out part-way, and 2,102 pages then answered 404. A large site is now read over several runs.
AUDIT_MAX_PER_SITE = 500
# Sites without WordPress get their new pages between daily runs from their sitemaps: one conditional request (ETag /
# Last-Modified) per site at most this often (engine/fresh.py).
FRESH_SITEMAP_MINUTES = 60
# Sites read at the same time by the stages that ask one question per site (sitemaps, search data, crawler access).
# Each site is still asked one thing at a time; only different sites overlap. Bing's API is asked more gently.
FETCH_WORKERS = 6
BING_WORKERS = 4
WP_WORKERS = 4                  # WordPress sites whose changed posts are read at once (several may share a server)
# tenderatlas.shop has a metered database behind every page (Cloudflare D1 free plan, 5M rows read a day). It was held
# to 150 until its fix of 26 Nov 2026 was measured: a page now costs about 40 rows (600+ before), so 500 pages are
# about 20,000 rows, 0.4% of a day. Kept as an entry so the number is one edit away if that site's cost changes.
AUDIT_SITE_MAX = {"tenderatlas.shop": 500}
AUDIT_RECHECK_SHARE = 1 / 3     # of a capped run, kept for pages due a re-read when new pages alone would fill it
AUDIT_RECHECK_BROKEN_DAYS = 1   # a page the sitemap lists but that answered 4xx is fetched again after this, not a week
AUDIT_RECHECK_FAILED_MINUTES = 60   # no answer, 429, 5xx or a fetch error: read again after this (or the site's Retry-After)
# A failed answer (as above, or a listed 4xx) goes ahead of other pages only while its run of such answers is younger
# than this when it was read: the same failure read again on a later day is the page's own state (a deleted post the
# sitemap still lists), and it is then read again among the ordinary re-reads.
AUDIT_FAILED_FIRST_HOURS = 12
# This many failed answers in a row (404, 410, 429, 5xx, no answer), after the site had answered normally in the same
# run, stops that site's audit for the run: the site is failing, and more requests only add to it.
AUDIT_STOP_AFTER = 12
AUDIT_STOP_MIN_OK = 5
SLOW_MS = 10_000                # pages slower than this are a crawl-rate risk
THIN_WORDS = 250                # main-content words below this = thin
HEAVY_PAGE_BYTES = 1_000_000    # HTML served above this is a heavy page (this portfolio's normal article is 150-250 KB)
HEAVY_B64_CHARS = 20_000        # embedded base64 image data above this makes a page heavy on its own

# ---------------------------------------------------------------- Google
# URL Inspection API: 2,000 queries/day and 600/minute per property
# (developers.google.com/webmaster-tools/limits, checked 23 Oct 2026). Day = Pacific time.
INSPECT_DAILY_LIMIT = 2000
INSPECT_SAFETY_MARGIN = 50
# One inspection takes Google several seconds to answer, so the calls in flight decide the speed, not the per-minute
# cap. Measured on one property on 26 Nov 2026: 4 in flight, 0.53 URLs a second (6.6 s a call); 12 in flight, 1.31 a
# second (11 s a call: Google slows each call as they pile up, so more than this buys little). The pacing in
# google.inspect_due still keeps every property under 600 a minute whatever this is.
INSPECT_WORKERS_PER_PROPERTY = 12
# Each property starts with this many calls in flight and earns one more per 10 answers in a row (up to the number
# above); a network error halves it. On 26-30 Nov 2026, 64 threads opening TLS connections at once failed in bursts
# (703 of 9,200 inspections in 7 days) while batches of 48 or fewer never did.
INSPECT_WORKERS_START = 3
INSPECT_WORKERS_MAX = 32        # threads in total, however many properties have work
# Re-inspect a URL only after this many days in its last state.
REINSPECT_DAYS = {"indexed": 45, "crawled": 14, "discovered": 7, "unknown": 7, "other": 10}
# A failed inspection is tried again after this many minutes when the failure was the network or Google's server
# (SSLError, timeouts, HTTP 5xx), and after a day when Google refused the URL itself (HTTP 400/404).
ERROR_RETRY_MINUTES = 30
EVIDENCE_DAYS = 14              # a page with Search impressions in this window is indexed; skip inspecting it
PERF_DAYS = 90

# ---------------------------------------------------------------- submission
INDEXNOW_ENDPOINT = "https://api.indexnow.org/indexnow"
INDEXNOW_MAX_PER_POST = 10_000  # indexnow.org/documentation
BING_BATCH = 100
RESUBMIT_UNCHANGED_DAYS = 30    # never re-send an unchanged URL on the same channel sooner than this
SUBMIT_KINDS = {"post", "page", "product", "other"}   # taxonomy archives are skipped unless --include-taxonomy

# Sitemaps and the RSS feed, registered with Google and Bing (engine/sitemaps.py).
SITEMAP_RESUBMIT_MIN_HOURS = 1  # a registered sitemap is resubmitted after URLs were added or updated, at most this often
SITEMAP_DENIED_RETRY_DAYS = 7   # after a 401/403 (no permission), wait this long before trying that sitemap again
WEBSUB_MIN_MINUTES = 10         # at most one WebSub publish notice per site per tick

# Sites whose own rules require their gate before any submission (gearuptofit AGENTS.md rule 4).
# The script is called as `python <gate> gate --file <list>` and only its PASS lines are submitted.
SITE_GATES = {"gearuptofit.com": PORTFOLIO / "01-gearuptofit" / "site_guard" / "site_guard.py"}

# Published pages a site leaves out of its sitemaps on purpose; never flagged as "missing from sitemap".
INTENTIONAL_OUT_OF_SITEMAP = {
    # gearuptofit Worker EXCLUDED_PAGE_SITEMAP_PATHS: hub pages whose canonical home is the category (checked 23 Oct 2026)
    "https://gearuptofit.com/weight-loss/", "https://gearuptofit.com/video-workout/",
}

# Sites whose published-but-redirected posts are documented as deliberate (gearuptofit AGENTS.md: 33 legacy URLs).
DELIBERATE_REDIRECT_SITES = {"gearuptofit.com"}

# Manual "Request indexing" in the Search Console UI has no API and a small daily cap per property.
MANUAL_QUEUE_PER_SITE = 10       # Search Console's own limit is about 10 manual requests a day per property
MANUAL_QUEUE_TOTAL = 10          # across all sites: the owner's daily list (dashboard setting manual_queue_total)
MANUAL_REQUEUE_DAYS = 14

# ---------------------------------------------------------------- growth engine (Dec 2026)
# Search equity (engine/equity.py): a page that earned this much on Google over ~16 months is worth protecting.
EQUITY_MIN_IMPR = 100
EQUITY_MIN_CLICKS = 3
EQUITY_HIGH_CLICKS = 10         # ... and this much makes losing it urgent
EQUITY_HIGH_IMPR = 1000
EQUITY_REFRESH_DAYS = 7         # one Search Analytics call per property per week
EQUITY_PROBE_PER_SITE = 40      # live reads per run of equity pages the audit does not read
EQUITY_SOURCE_PER_SITE = 20     # Yoast head reads per run (which layer serves a noindex)
EQUITY_EVIDENCE_DAYS = 14       # an answer older than this is read again live before it is trusted
# Content churn (engine/churn.py): saves by writers other than this engine, per site, over CHURN_DAYS.
CHURN_DAYS = 7
CHURN_MIN_POSTS = 20            # fewer posts changed than this is ordinary editing
CHURN_WARN_SHARE = 0.05         # share of the site's published posts rewritten in CHURN_DAYS
CHURN_HIGH_SHARE = 0.25
CHURN_OWN_SAVE_MINUTES = 15     # a save this close after one of the engine's own changes to the post is the engine's
# Interventions made outside the engine (engine/interventions.py): one JSON record per change, kept on this PC.
# Encrypted state snapshots (engine/statebackup.py): the AES key, kept with the other credentials and never in git.
BACKUP_KEY_FILE = Path(os.environ.get("INDEX_ENGINE_BACKUP_KEY_FILE", PORTFOLIO / "Index-Engine-Backup-Key.txt"))
# The portfolio's shared URL write lock store (engine/sharedlocks.py): one line "<github://owner/repo@branch> <token>".
LOCKS_FILE = Path(os.environ.get("INDEX_ENGINE_LOCKS_FILE", PORTFOLIO / "Index-Engine-Locks.txt"))
INTERVENTIONS_DIR = Path(os.environ.get("INDEX_ENGINE_INTERVENTIONS_DIR", PORTFOLIO / "Index-Engine-Interventions"))
# Per-URL writer coordination (engine/coordination.py, contracts/): a lease is held this long at most, and a page another
# writer changed (recorded intervention, or a save discovery saw) is left alone this long.
COORD_LEASE_MINUTES = 10      # renewed every third while a batch runs (engine/coordination.py Leases)
COORD_COOLDOWN_HOURS = 72
COORD_MAX_HOLD_MINUTES = 30    # contracts/lease.v1: never held longer; renewal stops then, so a hung write lets go
# 'enforce': no site write unless the shared folder works (engine/coordination.py operational()). 'off' only for tests
# and read-only tools (INDEX_ENGINE_COORDINATION=off).
COORD_MODE = "enforce"
# DataforSEO ranking history (engine/dataforseo.py): opt-in. Off unless the credential file (login on the first line,
# password on the second) or DATAFORSEO_LOGIN and DATAFORSEO_PASSWORD exist. Paid per call: capped per calendar month.
DATAFORSEO_FILE = Path(os.environ.get("INDEX_ENGINE_DATAFORSEO_FILE", PORTFOLIO / "Index-Engine-DataforSEO.txt"))
DATAFORSEO_MONTHLY_USD = float(os.environ.get("INDEX_ENGINE_DATAFORSEO_MONTHLY_USD", "1.0"))
DATAFORSEO_REFRESH_DAYS = 28
# Reserved before a call whose cost is not known yet (a fresh install, or above the largest cost seen recently). Set
# above the ~$0.01 that one historical_rank_overview answer has stated, so a first call never passes the cap.
DATAFORSEO_EST_COST_USD = float(os.environ.get("INDEX_ENGINE_DATAFORSEO_EST_COST_USD", "0.02"))
DATAFORSEO_STALE_RESERVATION_MIN = 60   # a reservation still open after this was left by a crashed run
DATAFORSEO_LOCATION = 2840      # United States
DATAFORSEO_LANGUAGE = "en"


DOMAIN_RE = re.compile(r"^(?=.{4,80}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}$")


def clean_domain(value):
    """'https://www.Example.com/path' -> 'www.example.com'; None when it is not a plain public domain name."""
    d = str(value or "").strip().lower()
    d = re.sub(r"^[a-z]+://", "", d).split("/")[0].split("?")[0].split("#")[0].split(":")[0].rstrip(".")
    return d if DOMAIN_RE.match(d) else None


def add_sites(extra):
    """Websites the owner added in the dashboard (Settings > Websites), appended to SITES in place so every module that
    reads config.SITES sees them. Returns the ones added now."""
    added = []
    for v in extra or []:
        d = clean_domain(v)
        if d and d not in SITES and (d[4:] if d.startswith("www.") else "www." + d) not in SITES:
            SITES.append(d)
            added.append(d)
    return added


def site_base(site):
    """'example.com' -> 'https://example.com'; a full base URL is kept as is (used by the selftest)."""
    site = site.rstrip("/")
    return site if "://" in site else "https://" + site
