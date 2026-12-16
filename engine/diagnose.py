# -*- coding: utf-8 -*-
"""Stage 5b - one primary cause per URL, with the evidence behind it.

Triage (engine/triage.py) decides the bucket and the flags. This adds what triage does not weigh: Google's inspection
history, verified crawler telemetry (crawl_hits holds only requests from Google's and Bing's published ranges), search
performance on both engines, the owner's own exclusions, and how old each source is. Every URL gets a class, a cause, a
confidence, an evidence chain (source, when it was observed, the fact, and whether it supports the cause, argues against
it or is context), when each source was last read (triage.fresh: timestamps, never ages, so an unchanged diagnosis
stays byte-identical from one run to the next; the dashboard computes the ages) and one action, or 'none: intentional'.

Rules this module keeps:
  * no network and no submission: it reads the local database and writes only triage's six diagnosis columns;
  * every age it weighs is in whole days between UTC dates, so on unchanged data its answer changes only when the UTC
    date does, never between two runs of one day;
  * a contradiction (Google's verdict older than other evidence) is acted on by a re-inspection, which is a read
    (google.inspection_candidates), never by a submission;
  * a submission never counts as indexed;
  * the engine never guesses intent: a noindex is intentional only with an applied, owner-approved prune or an owner
    attestation at most 90 days old (engine/incident.py; since 16 Dec 2026 age alone never makes it intentional: an
    old unexplained one is NOINDEX_UNATTESTED, technical); a recent unexplained one goes to the owner, and so does a
    recent one on a page with clicks even when attested. An intentional exclusion that still earns clicks is low
    confidence and asks the owner to confirm it.

Classes: technical | intentional | insufficient | content | indexed_ok. The causes and the thresholds come from the
indexation audit of 3 Dec 2026 (10,977 URLs)."""
import datetime as dt
import json
from collections import Counter, defaultdict
from urllib.parse import urlsplit

from . import config, crawl, incident
from .google import state_of
from .triage import BLOCKERS, FAILED_ANSWERS, KNOWN_BUCKETS, passing_outage, site_judgment
from .util import log, parse_ts

CLASSES = ("technical", "intentional", "insufficient", "content", "indexed_ok")
LEVELS = ("low", "medium", "high")
CAUSES = {
    "indexed_ok": ("INDEXED_CONFIRMED", "INDEXED_BY_IMPRESSIONS"),
    "intentional": ("PRUNED_WITH_APPROVAL", "OWNER_NOINDEX", "STANDING_NOINDEX", "DOCUMENTED_REDIRECT", "MERGED_BY_REDIRECT",
                    "CANONICAL_ELSEWHERE", "ROBOTS_BLOCKED", "NOT_HTML"),
    "technical": ("PAGE_FAILS", "TRANSIENT_FAILURE", "NOINDEX_IN_SITEMAP", "NOINDEX_RECENT_CHANGE", "NOINDEX_UNATTESTED",
                  "SITEMAP_LISTS_REDIRECT",
                  "REDIRECT_TO_HOME", "CANONICAL_ELSEWHERE_IN_SITEMAP", "ROBOTS_BLOCKED_IN_SITEMAP", "NOT_HTML_IN_SITEMAP",
                  "FAILURE_FIXED_RECRAWLED", "FAILURE_FIXED_NOT_RECRAWLED", "NOT_IN_SITEMAP", "SITEMAP_NOT_READ",
                  "WEAK_INTERNAL_LINKS"),
    "insufficient": ("NO_GOOGLE_VERDICT", "NOT_AUDITED", "VERDICT_OUTDATED", "TOO_NEW", "AGE_UNKNOWN",
                     "CANONICAL_CHANGED_SINCE"),
    "content": ("DROPPED_FROM_INDEX", "QUALITY_<FLAG>", "LOW_PRIORITY_<FLAG>", "SITE_WIDE_JUDGMENT", "GOOGLE_DECLINED",
                "LOW_PRIORITY", "GOOGLE_CHOSE_OTHER_COPY"),
}
NONE = "none: intentional"

# Days from a URL's first listing to Google's first verdict other than 'unknown': p90 over 874 URLs, Oct-Dec 2026.
DISCOVERY_DAYS = 30
# Crawled-not-indexed verdicts this far apart are a settled judgment, not a passing state (= the re-inspection interval).
PERSIST_DAYS = config.REINSPECT_DAYS.get("crawled", 14)
RECENT_BLOCK_DAYS = 30     # a noindex that appeared within this many days is a change, not a standing setting
# A quality flag names the cause only when it is at least this many times as common among the site's not-indexed pages
# as among its indexed ones (or the site has under FLAG_MIN_INDEXED indexed pages to compare with): on tenderatlas.shop
# 67% of the indexed pages are near-duplicates too, so the flag explains nothing there.
FLAG_LIFT = 2.0
FLAG_MIN_INDEXED = 20
# Days after which a source no longer counts as current: the audit re-reads a page weekly; search data and crawler
# telemetry are pulled daily and lag 2 days; Bing's URL info is re-read monthly at best. An inspection is stale after
# twice its re-inspection interval for the state it reported (inspection_stale_after).
STALE = {"audit": config.AUDIT_MAX_AGE_DAYS + 1, "google_search": 4, "bing_search": 4, "crawler": 3, "bing_crawl": 31}
# Sites whose owner runs a documented exclusion of their own (prune.EXCLUDED says why the engine's prune is off there).
OWNER_NOINDEX_SITES = {"gearuptofit.com": "the owner's own prune (child theme gutf_prune_noindex_ids)"}

# CANNIBAL first: a page that competes with an indexed page of the same site (engine/cannibal.py) is a merge decision,
# and the other remedies (links, more words) would only feed the competition.
QUALITY = ("CANNIBAL", "SOFT_404", "THIN", "NEAR_DUPLICATE", "TEMPLATE_ARTIFACT", "TRUST_RISK", "DUPLICATE_TITLE", "HEAVY_PAGE")
QUALITY_WORDS = {"CANNIBAL": "competes with a page Google already indexes", "SOFT_404": "reads like an error page", "THIN": "thin main content", "NEAR_DUPLICATE": "near-copy of another page",
                 "TEMPLATE_ARTIFACT": "templated leftovers", "TRUST_RISK": "unverified first-hand claims",
                 "DUPLICATE_TITLE": "duplicate title", "HEAVY_PAGE": "very heavy HTML"}
# The fresh-dict source each rule leans on -> the evidence source naming it.
SOURCE_OF = {"audit": "audit", "inspection": "google_inspection", "google_search": "google_search",
             "bing_search": "bing_search", "crawler": "crawler", "bing_crawl": "bing_crawl"}
# Intentional causes in plain words, for the site rollup.
QUIET_WORDS = {"PRUNED_WITH_APPROVAL": "pruned with your approval", "OWNER_NOINDEX": "noindexed by your own prune",
               "STANDING_NOINDEX": "long-standing noindex", "DOCUMENTED_REDIRECT": "documented redirects",
               "MERGED_BY_REDIRECT": "merged into other pages", "CANONICAL_ELSEWHERE": "pointing to another page as the main copy",
               "ROBOTS_BLOCKED": "blocked in robots.txt", "NOT_HTML": "files that are not web pages"}
MISSING_WORDS = {"plugin or theme file": "plugin or theme files", "image or file": "images or files",
                 "archive page past the end": "archive pages past the end", "page": "pages"}
COVER_SHARE = 0.20         # site rollup: verified Googlebot fetched under this share of the listed pages ...
COVER_MIN_LISTED = 50      # ... of at least this many
COVER_DAYS = 30            # ... over the last this many days of telemetry (the crawler keeps a few more)
RECENT_NOINDEX_MIN = 5     # site rollup and decision: this many recent unexplained noindexes


def ev(src, at, fact, d="+"):
    return {"src": src, "at": str(at)[:19] if at else None, "fact": fact, "dir": d}


def _day(ts):
    return str(ts)[:10] if ts else None


def _today(now):
    """The UTC date of now (an aware datetime; a naive one is taken as UTC)."""
    return (now if now.tzinfo else now.replace(tzinfo=dt.timezone.utc)).astimezone(dt.timezone.utc).date()


def _days(ts, today):
    """Whole days from ts's UTC date to today (a date), or None. It is the same all day long, so the diagnosis of
    unchanged data changes only when the UTC date does."""
    d = parse_ts(ts)
    return None if d is None else (today - d.date()).days


def _stamp(ts):
    """When a source was read, for triage.fresh: a UTC time 'YYYY-MM-DDTHH:MM:SSZ', a bare day 'YYYY-MM-DD' as given,
    or None."""
    d = parse_ts(ts)
    if d is None:
        return None
    return str(ts).strip()[:10] if len(str(ts).strip()) == 10 else d.strftime("%Y-%m-%dT%H:%M:%SZ")


def inspection_stale_after(state):
    return 2 * config.REINSPECT_DAYS.get(state or "other", 10)


def last_impression_day(r, x):
    """The latest day the page's Google impressions can be on (a date), or None when nothing places them. Two bounds:
    page_trend's end (impr_end: the end of the last 28-day window the page had impressions in), and the end of the 90
    days of Search data (pulled at gsc_at, ending two days before the pull's local date, so at most the day before its
    UTC date), less the last EVIDENCE_DAYS when those hold none."""
    out = []
    try:
        if r["impr_end"]:
            out.append(dt.date.fromisoformat(str(r["impr_end"])[:10]))
    except ValueError:
        pass
    pulled = parse_ts(x.get("gsc_at"))
    if pulled:
        end = pulled.date() - dt.timedelta(days=1)
        out.append(end if r["recent"] else end - dt.timedelta(days=config.EVIDENCE_DAYS))
    return min(out) if out else None


def impressions_after(r, x, inspected_at):
    """True when the page's Google impressions can be from a day after its inspection: only those contradict the
    verdict (GR5). Impressions that all predate it are older news than the verdict."""
    last, seen = last_impression_day(r, x), parse_ts(inspected_at)
    return bool(last and seen and last > seen.date())


def repeated(hist, inspected_at, st):
    """True when the inspection before the latest one gave the same verdict (st): Google was asked again and said the
    same, so impressions no longer make the verdict outdated and the page is not re-inspected every day for them."""
    seen = parse_ts(inspected_at)
    before = [cov for at, cov in hist if seen and parse_ts(at) and parse_ts(at) < seen]
    return bool(before) and state_of(before[-1]) == st


# ---------------------------------------------------------------- what the site knows (one read per source)

def history(db, site):
    """{url: [(inspected_at, coverage), ...]} oldest first, for the site's URLs."""
    h = defaultdict(list)
    for url, at, cov in db.execute("""SELECT h.url, h.inspected_at, h.coverage FROM gsc_history h JOIN urls u ON u.url=h.url
                                      WHERE u.site=? ORDER BY h.url, h.inspected_at""", (site,)):
        h[url].append((at, cov or ""))
    return h


def recent_blocks(db, site):
    """{url: the last time the engine saw it stop being indexable} from the audit's alerts, single and grouped."""
    out = {}
    for url, at, data in db.execute("SELECT url, at, data FROM alerts WHERE site=? AND kind IN ('became_blocked', 'pages_blocked')",
                                    (site,)):
        if url:
            urls = [url]
        else:
            try:
                items = (json.loads(data or "{}") or {}).get("items") or []
            except (TypeError, ValueError):
                items = []
            urls = [it.get("url") for it in items if isinstance(it, dict)]
        for u in urls:
            if u and at and (u not in out or at > out[u]):
                out[u] = at
    return out


def extras(db, site):
    """{url: {first_seen, user_canonical, fetch_state, gsc_at, bing_at, pruned_at}} for the URLs triage reads."""
    rows = db.execute("""SELECT u.url, u.first_seen, g.user_canonical, g.fetch_state, p.gsc_at, p.bing_at, o.pruned_at
                         FROM urls u LEFT JOIN gsc g ON g.url=u.url LEFT JOIN perf p ON p.url=u.url
                         LEFT JOIN (SELECT url, MAX(applied_at) AS pruned_at FROM prune_ops WHERE status='applied'
                                    GROUP BY url) o ON o.url=u.url
                         WHERE u.site=? AND (u.in_sitemap=1 OR u.in_wp=1)""", (site,))
    keys = ("first_seen", "user_canonical", "fetch_state", "gsc_at", "bing_at", "pruned_at")
    return {r[0]: dict(zip(keys, r[1:])) for r in rows}


def crawl_cover(db, site, rows, fetched=None, span=None):
    """How much of the site verified Googlebot reads in the last COVER_DAYS days read: {listed, fetched, days, last,
    hits, errors, error_kind}, or None without telemetry. listed: the pages triage reads; fetched: those Googlebot
    fetched in the window (crawl.pages g_last); errors: its fetches answered 400 or more, any path; error_kind: the
    kind of address most of those errors were for (crawl.missing_kind)."""
    last, days = span or crawl.telemetry_span(db, site)
    if not days:
        return None
    fetched = crawl.pages(db, site) if fetched is None else fetched
    since = (dt.date.fromisoformat(last) - dt.timedelta(days=COVER_DAYS - 1)).isoformat()
    days = db.execute("SELECT COUNT(*) FROM crawl_days WHERE site=? AND day>=?", (site, since)).fetchone()[0]
    hits = errors = 0
    kinds = Counter()
    for path, n, bad in db.execute("""SELECT path, SUM(hits), SUM(CASE WHEN status>=400 THEN hits ELSE 0 END)
                                      FROM crawl_hits WHERE site=? AND bot='google' AND day>=? GROUP BY path""", (site, since)):
        hits += n or 0
        errors += bad or 0
        if bad:
            kinds[crawl.missing_kind(path)] += bad
    return {"listed": len(rows), "fetched": sum(1 for r in rows if ((fetched.get(r["url"]) or {}).get("g_last") or "") >= since),
            "days": days, "last": last, "hits": hits, "errors": errors,
            "error_kind": kinds.most_common(1)[0][0] if kinds else None}


def site_context(db, site, res, now=None, span=None):
    """Everything decide() needs about the site, read once: Google's indexed rate and site-wide judgment, the onboarding
    day, the newest sitemap read, verified Googlebot per URL and the telemetry span, a passing outage, the inspection
    history, recent blocks, per-URL extras and each quality flag's lift."""
    now = now or dt.datetime.now(dt.timezone.utc)
    counts = res.get("counts") or {}
    meta = res.get("meta") or {}
    known = sum(counts.get(b, 0) for b in KNOWN_BUCKETS)
    rate = counts.get("INDEXED", 0) / known if known >= 20 else None
    reads = [sm.get("lastDownloaded") for sm in meta.get("gsc_sitemaps") or [] if sm.get("lastDownloaded")]
    vis = (((res.get("recovery") or {}).get("visibility") or {}).get("google") or {}).get("state")
    span = span or crawl.telemetry_span(db, site)
    fetched = crawl.pages(db, site, last=span[0]) if span[1] else {}
    onboarded = db.execute("SELECT MIN(first_seen) FROM urls WHERE site=?", (site,)).fetchone()[0]
    # How common each quality flag is among the site's indexed vs not-indexed pages: a flag Google indexes just as often
    # explains nothing.
    idx = [f for b, f in res["buckets"].values() if b == "INDEXED"]
    non = [f for b, f in res["buckets"].values() if b in ("CRAWLED_NOT_INDEXED", "DISCOVERED_NOT_INDEXED", "UNKNOWN_TO_GOOGLE")]
    lift = {q: (sum(q in f for f in non) / len(non) if non else 0, sum(q in f for f in idx) / len(idx) if idx else 0, len(idx))
            for q in QUALITY}
    return {"site": site, "now": now, "rate": rate, "known": known, "onboarded": _day(onboarded),
            "sitewide": site_judgment(counts, meta) or vis in ("collapsed", "severe_drop"), "visibility": vis,
            "lift": lift, "sitemap_read": max(reads) if reads else None,
            "crawl": fetched, "crawl_last": span[0], "crawl_days": span[1],
            "cover": crawl_cover(db, site, res["rows"], fetched, span),
            "outage": passing_outage(res["rows"], res["buckets"]),
            "history": history(db, site), "blocks": recent_blocks(db, site), "extra": extras(db, site),
            "attest": incident.attestations(now)}


def _quality(flags, lift=None):
    """The page's quality flags that set it apart on its site (see FLAG_LIFT). Without lift: every quality flag it has."""
    out = []
    for f in QUALITY:
        if f not in flags:
            continue
        non, idx, n_idx = (lift or {}).get(f, (1, 0, 0))
        if n_idx < FLAG_MIN_INDEXED or idx == 0 or non / idx >= FLAG_LIFT:
            out.append(f)
    return out


# ---------------------------------------------------------------- one URL

def decide(r, flags, x, ctx):
    """The primary cause for one URL. Pure: everything comes from the arguments.
    r: a triage.load_site row as a dict, plus 'bucket' and 'action' (triage's); flags: triage's flags; x: extras() for
    the URL; ctx: site_context(). Returns {cls, cause, confidence, summary, action, evidence, fresh}: fresh holds when
    each source was last read (_stamp), never an age, so the stored row does not move with the clock."""
    b = r["bucket"]
    url = r["url"]
    today = _today(ctx["now"])
    c = ctx["crawl"].get(url) if ctx["crawl_days"] else None
    c = c if c and c.get("g_30d") else None              # bingbot only: nothing from Googlebot
    hist = ctx["history"].get(url, [])
    clicks = (r["gsc_clicks"] or 0) + (r["bing_clicks"] or 0)
    age = lambda ts: _days(ts, today)                    # noqa: E731
    stamps = {"audit": r["checked_at"], "inspection": r["inspected_at"], "google_search": x.get("gsc_at"),
              "bing_search": x.get("bing_at"), "crawler": ctx["crawl_last"] if ctx["crawl_days"] else None,
              "bing_crawl": r["bing_checked"]}
    fresh = {k: _stamp(v) for k, v in stamps.items()}
    st = state_of(r["coverage"], r["verdict"])
    insp_day = _day(r["inspected_at"])
    E = []
    if r["checked_at"]:
        live = (f"HTTP {r['status']}" if r["status"] else f"no answer ({(r['aerr'] or '')[:40]})") + \
               (f", redirects to {r['final_url']}" if r["hops"] else "") + (f", noindex ({r['noindex_src']})" if r["noindex"] else "") + \
               (", canonical elsewhere" if r["canonical_state"] == "other" else "") + ("" if r["in_sitemap"] else ", not in any sitemap")
        E.append(ev("audit", r["checked_at"], "Live page: " + live))
    if r["inspected_at"]:
        seen = f"Google: {r['coverage'] or r['verdict']}" + (f"; last crawl {_day(r['last_crawl'])}" if r["last_crawl"] else "; never crawled")
        if x.get("fetch_state") and x["fetch_state"] not in ("SUCCESSFUL", "FETCH_STATE_UNSPECIFIED"):
            seen += f"; Google's fetch: {x['fetch_state'].lower().replace('_', ' ')}"
        if x.get("user_canonical") and x["user_canonical"].rstrip("/") != url.rstrip("/"):
            seen += f"; it read the page's canonical as {x['user_canonical']}"
        E.append(ev("google_inspection", r["inspected_at"], seen))
    if len({cov for _, cov in hist}) > 1:
        E.append(ev("google_history", hist[-1][0], "Inspections: " + " > ".join(dict.fromkeys(cov for _, cov in hist[-4:]))))
    if c:
        E.append(ev("crawler", c["g_last"], f"Verified Googlebot fetched it {c['g_30d']}x in {ctx['crawl_days']} days; last {c['g_last']}"
                    + (f"; error answers on {', '.join(f'{d} ({s})' for d, s in sorted(c['g_bad'].items())[-3:])}" if c["g_bad"] else "")))
    elif ctx["crawl_days"]:
        E.append(ev("crawler", ctx["crawl_last"], f"No verified Googlebot request in the {ctx['crawl_days']} days read, "
                                                  f"up to {ctx['crawl_last']}", "0"))
    else:                                               # no data, so no date: never the time of the run
        E.append(ev("crawler", None, "No crawler telemetry for this site: Googlebot's visits are not known", "0"))
    if r["gsc_impr"] or r["gsc_clicks"]:
        E.append(ev("google_search", x.get("gsc_at") or r["impr_end"],
                    f"{r['gsc_clicks']} clicks, {r['gsc_impr']} impressions on Google in {config.PERF_DAYS} days"
                    + (f" ({r['recent']} impressions in the last {config.EVIDENCE_DAYS})" if r["recent"] else "")))
    if r["bing_clicks"] or r["bing_impr"]:
        E.append(ev("bing_search", x.get("bing_at"), f"{r['bing_clicks']} clicks, {r['bing_impr']} impressions on Bing"))

    def out(cls, cause, conf, summary, action, primary=None, against=(), extra=()):
        items = E + [ev(s, a, f) for s, a, f in extra] + [ev(s, a, f, "-") for s, a, f in against]
        lvl = LEVELS.index(conf)
        limit = inspection_stale_after(st) if primary == "inspection" else STALE.get(primary)
        days = age(stamps[primary]) if primary else None
        if limit is not None and days is not None and days > limit:
            lvl -= 1                                    # worded by its limit, not its age: the same text every day
            items.append(ev(SOURCE_OF[primary], stamps[primary], f"Stale: over {limit} days old", "-"))
        lvl -= len(against)
        if cls == "intentional" and clicks:
            lvl = 0                                     # clicks are at stake: the owner confirms it
            if action == NONE:
                action = f"Confirm it should stay out: it still earns {clicks} clicks."
        return {"cls": cls, "cause": cause, "confidence": LEVELS[max(0, lvl)], "summary": summary, "action": action,
                "evidence": items, "fresh": fresh}

    seen_after = bool(c and c["g_ok_last"] and insp_day and c["g_ok_last"] > insp_day)

    # ---- indexed (Google's own report or its impressions; a submission never counts)
    if b == "INDEXED":
        if st == "indexed":
            return out("indexed_ok", "INDEXED_CONFIRMED", "high", f"Google lists it (inspected {insp_day}).", "none", "inspection")
        return out("indexed_ok", "INDEXED_BY_IMPRESSIONS", "medium",
                   f"{r['recent']} Google impressions in the last {config.EVIDENCE_DAYS} days: Google shows it.", "none", "google_search")

    # ---- the page itself blocks indexing
    if b in BLOCKERS:
        equity = ([("google_search" if r["gsc_clicks"] else "bing_search", x.get("gsc_at") if r["gsc_clicks"] else x.get("bing_at"),
                    f"Earned {clicks} clicks: this exclusion costs search traffic")] if clicks else [])
        blocked_at = ctx["blocks"].get(url)
        recent = bool(blocked_at) and (age(blocked_at) if age(blocked_at) is not None else 99) <= RECENT_BLOCK_DAYS
        if x.get("pruned_at"):
            return out("intentional", "PRUNED_WITH_APPROVAL", "high", f"The owner approved this in the prune queue ({_day(x['pruned_at'])}).",
                       NONE, "audit", equity, [("owner", x["pruned_at"], "You approved this change in the prune queue")])
        if b in FAILED_ANSWERS:
            o = ctx["outage"]
            day = _day(r["checked_at"])
            if o and day == o["day"]:
                return out("technical", "TRANSIENT_FAILURE", "medium", f"The audit got {r['status'] or 'no answer'} on {day}, "
                           "during a passing outage of the site.",
                           "None yet: the audit re-reads failed pages within the hour; act only if the failure repeats.", "audit", (),
                           [("audit", o["day"], f"{o['n']} listed pages failed on {o['day']}; the {o['later']} fetched since answered normally")])
            if c and c["g_ok_last"] and day and c["g_ok_last"] > day:
                return out("technical", "TRANSIENT_FAILURE", "medium", f"The audit got {r['status'] or 'no answer'} on {day}, "
                           "but verified Googlebot got a normal answer since.",
                           "None yet: the audit re-reads failed pages within the hour; act only if the failure repeats.", "audit", (),
                           [("crawler", c["g_ok_last"], f"Verified Googlebot got a normal answer on {c['g_ok_last']}, after the failed audit")])
            return out("technical", "PAGE_FAILS", "high", f"The page answers {r['status'] or 'nothing'} (audit {day}).",
                       "Restore the page, or 301 it to its closest live page after checking both engines' clicks; drop it from the sitemap.",
                       "audit", equity)
        if b == "NOINDEX":
            if r["in_sitemap"]:
                return out("technical", "NOINDEX_IN_SITEMAP", "high", "Noindexed, yet a sitemap lists it: mixed signals.",
                           "Decide: remove the noindex if it should rank, else drop it from the sitemap.", "audit", equity)
            # A noindex is intentional only with an approved prune (above) or the owner's attestation, at most
            # incident.ATTEST_MAX_DAYS old (P0, 16 Dec 2026): age alone never makes it intentional, and a hard-coded
            # "the owner runs a prune here" is not an attestation. A recent one on a page that still earned clicks is
            # put to the owner even when attested (a prompt to confirm, never an action) (GR8).
            att = incident.attested(ctx.get("attest"), ctx["site"], url)
            if att and not (recent and clicks):
                cause = "OWNER_NOINDEX" if ctx["site"] in OWNER_NOINDEX_SITES else "STANDING_NOINDEX"
                return out("intentional", cause, "high", f"Noindexed on purpose: the owner attested it on {att['attested_at']}"
                           + (f" ({att['reason']})" if att["reason"] else "") + "; the sitemap leaves it out too.",
                           NONE, "audit", equity,
                           [("owner", att["attested_at"], f"Owner attestation of {att['attested_at']} (expires after "
                                                          f"{incident.ATTEST_MAX_DAYS} days)")])
            if recent:
                return out("technical", "NOINDEX_RECENT_CHANGE", "medium", f"Was indexable, noindexed since {_day(blocked_at)}; "
                           "nothing on record says it was deliberate.",
                           "Confirm the noindex was set on purpose; if not, remove it (check its clicks first).", "audit", equity,
                           [("audit", blocked_at, f"Was indexable before; seen noindexed from {_day(blocked_at)}, with no approved prune")])
            known = f" ({OWNER_NOINDEX_SITES[ctx['site']]})" if ctx["site"] in OWNER_NOINDEX_SITES else ""
            return out("technical", "NOINDEX_UNATTESTED", "medium",
                       f"Noindexed{known}, with no approved prune and no current owner attestation on record.",
                       "Remove the noindex if the page should rank; if it is deliberate, attest it in "
                       "Index-Engine-Noindex-Attestations.json (expires after 90 days).", "audit", equity,
                       [("audit", blocked_at or r["checked_at"],
                         f"Noindexed since {_day(blocked_at)}, over {RECENT_BLOCK_DAYS} days ago" if blocked_at else
                         "Noindexed whenever the engine read it; nothing on record says it is deliberate")])
        if b == "REDIRECTS":
            if r["in_sitemap"]:
                return out("technical", "SITEMAP_LISTS_REDIRECT", "high", f"A sitemap lists it, but it redirects to {r['final_url']}.",
                           "List the final URL in the sitemap instead.", "audit", equity)
            if ctx["site"] in config.DELIBERATE_REDIRECT_SITES:
                return out("intentional", "DOCUMENTED_REDIRECT", "high", f"Documented legacy redirect to {r['final_url']}.", NONE,
                           "audit", equity, [("owner", r["checked_at"], "The site's own notes keep its old addresses as deliberate redirects")])
            if urlsplit(r["final_url"] or "").path in ("", "/"):
                return out("technical", "REDIRECT_TO_HOME", "medium", "Redirects to the home page: reads as a soft 404 to Google.",
                           "Redirect to the closest related page instead, or restore it.", "audit", equity)
            published = "PUBLISHED_BUT_REDIRECTED" in flags
            return out("intentional", "MERGED_BY_REDIRECT", "low" if published else "medium",
                       f"Redirects to {r['final_url']} and the sitemap leaves it out: a merge.",
                       "Still published in WordPress: move it to draft if the merge is wanted, or remove the redirect."
                       if published else NONE, "audit", equity)
        if r["in_sitemap"]:
            return out("technical", b + "_IN_SITEMAP", "high", f"{b.replace('_', ' ').capitalize()}, yet a sitemap lists it.",
                       r["action"] or "Fix the page or drop it from the sitemap.", "audit", equity)
        return out("intentional", b, "medium", f"{b.replace('_', ' ').capitalize()}; the sitemap leaves it out too.", NONE, "audit", equity)

    # ---- Google's verdict is about an older state of the page
    if b == "GOOGLE_STALE":
        crawled = _day(r["last_crawl"])
        bad_then = bool(c and crawled and crawled in c["g_bad"])
        if c and c["g_ok_last"] and crawled and c["g_ok_last"] > crawled:
            return out("technical", "FAILURE_FIXED_RECRAWLED", "high", f"Google saw '{r['coverage']}' on {crawled}; verified "
                       f"Googlebot got a normal answer on {c['g_ok_last']}, so the report should clear by itself.",
                       "Wait for the next inspection; no request needed.", "crawler", (),
                       [("crawler", c["g_ok_last"], f"Verified Googlebot got a normal answer on {c['g_ok_last']}, after Google's crawl of {crawled}")])
        return out("technical", "FAILURE_FIXED_NOT_RECRAWLED", "high" if bad_then else "medium",
                   f"Google saw '{r['coverage']}' on {crawled}"
                   + (" (verified Googlebot got that error the same day)" if bad_then else "") + "; the live page answers normally now.",
                   "Request indexing (it is on the daily list when it ranks there); fix the cause if it may recur.", "audit")

    if b == "GOOGLE_PICKED_OTHER":
        if "alternate" in (r["coverage"] or "").lower() and r["canonical_state"] == "self":
            return out("insufficient", "CANONICAL_CHANGED_SINCE", "low", "Google saw it point to another canonical; it is "
                       "self-canonical now.", "Wait for Google to re-crawl it; re-inspect after the next crawl.", "inspection")
        return out("content", "GOOGLE_CHOSE_OTHER_COPY", "medium", f"Google treats it as a copy of {r['google_canonical'] or 'another page'}.",
                   r["action"] or "Make it clearly different, or merge the two (owner decision).", "inspection")

    if b == "NOT_INSPECTED":
        return out("insufficient", "NO_GOOGLE_VERDICT", "low", "No Google verdict yet.",
                   "Nothing yet: the engine asks Google about it on a coming run.", None)
    if b == "NOT_CHECKED":
        return out("insufficient", "NOT_AUDITED", "low", "Not fetched yet.", "Nothing yet: the engine fetches it on a coming run.", None)

    # ---- indexable, Google has not indexed it: crawled / discovered / unknown
    contra = []
    if seen_after:
        contra.append(("crawler", c["g_ok_last"], f"Verified Googlebot fetched it on {c['g_ok_last']}, after the inspection of {insp_day}"))
    if (st in ("unknown", "discovered") and r["gsc_impr"] and impressions_after(r, x, r["inspected_at"])
            and not repeated(hist, r["inspected_at"], st)):
        contra.append(("google_search", x.get("gsc_at") or r["impr_end"],
                       f"{r['gsc_impr']} Google impressions in {config.PERF_DAYS} days, up to "
                       f"{last_impression_day(r, x)}, contradict '{r['coverage']}'"))
    if contra:                                          # the contradictions are this cause's own evidence
        return out("insufficient", "VERDICT_OUTDATED", "medium", "Google's last verdict is older than other Google evidence.",
                   "Re-inspect it before acting (no submission).", "inspection", (), contra)
    # Newness needs positive evidence: a publish date, or a first listing after the engine began watching the site (the
    # URLs it found on its first day may be years old). Search traffic proves the opposite.
    fs = x.get("first_seen")
    if r["published"]:
        known_for = age(r["published"])
    elif fs and _day(fs) > (ctx["onboarded"] or ""):
        known_for = age(fs)                             # first listed after the engine began watching the site
    else:
        lower = age(ctx["onboarded"])                   # listed on the first day: at least this old
        known_for = lower if lower is not None and lower >= DISCOVERY_DAYS else None
    if r["bing_clicks"] or r["bing_impr"] or r["gsc_impr"]:
        known_for = DISCOVERY_DAYS                      # search engines already show it: established, not new
    q = _quality(flags, ctx.get("lift"))
    common = [f for f in _quality(flags) if f not in q]
    if common:
        E.append(ev("content", r["checked_at"], "Flagged " + ", ".join(QUALITY_WORDS[f] for f in common)
                    + ", but as common among this site's indexed pages: not what holds it back", "0"))
    found = [("content", r["checked_at"], "Our checks find: " + ", ".join(QUALITY_WORDS[f] for f in q))] if q else []
    bing = [("bing_search", x.get("bing_at"), f"Earns {r['bing_clicks']} Bing clicks: the page is useful somewhere")] if r["bing_clicks"] else []
    note = f" (Google indexes {ctx['rate']:.0%} of the site's checked pages)" if ctx["rate"] is not None else ""

    if st == "crawled":
        verdicts = [parse_ts(at) for at, cov in hist if cov.lower().startswith("crawled")]
        verdicts = [v for v in verdicts if v]
        settled = len(verdicts) >= 2 and (verdicts[-1] - verdicts[0]).days >= PERSIST_DAYS
        if any(state_of(cov) == "indexed" for _, cov in hist):
            return out("content", "DROPPED_FROM_INDEX", "high", "Google indexed it before and dropped it.",
                       "Compare it with what ranks for its queries; improve or merge (owner decision). Requests will not help.",
                       "inspection", bing)
        if q:
            return out("content", "QUALITY_" + q[0], "high" if settled else "medium",
                       "Google read it and declined it; our checks find: " + ", ".join(QUALITY_WORDS[f] for f in q) + ".",
                       r["action"], "inspection", bing, found)
        if ctx["sitewide"]:
            return out("content", "SITE_WIDE_JUDGMENT", "medium" if settled else "low",
                       "Google read it and declined it, as it does most of this site" + note + "; no page-specific defect found.",
                       "Site-level work (the site's Recovery plan); no page-level request or resubmission.", "inspection", bing)
        return out("content", "GOOGLE_DECLINED", "medium" if settled else "low",
                   "Google read it and declined it; our checks find no specific defect.",
                   "Add what only this page offers, link it from indexed pages, or merge it (owner decision). Do not resubmit.",
                   "inspection", bing)

    # discovered / unknown
    if known_for is None and r["in_sitemap"]:
        return out("insufficient", "AGE_UNKNOWN", "low", f"Listed since the engine began watching the site on {ctx['onboarded']}; "
                   "its age is unknown and Google may not have got to it yet.",
                   f"Nothing yet; judged from {DISCOVERY_DAYS} days after {ctx['onboarded']}.", "inspection")
    if known_for is not None and known_for < DISCOVERY_DAYS and r["in_sitemap"]:
        return out("insufficient", "TOO_NEW", "medium", f"Listed {known_for:.0f} days ago; Google takes up to {DISCOVERY_DAYS} days "
                   "to get to most new URLs here.", "Nothing yet; keep it linked from indexed pages.", "inspection")
    if not r["in_sitemap"]:
        return out("technical", "NOT_IN_SITEMAP", "high" if "ORPHAN" in flags else "medium",
                   "Published but in no sitemap" + (" and no page links to it" if "ORPHAN" in flags else "") + ".",
                   "Fix the sitemap plugin for this post type; link it from indexed pages.", "audit")
    if ctx["sitemap_read"] is None or (age(ctx["sitemap_read"]) if age(ctx["sitemap_read"]) is not None else 99) > 30:
        return out("technical", "SITEMAP_NOT_READ", "medium", "Google has not read the site's sitemap in 30 days.",
                   "Resubmit the sitemap in Search Console.", "inspection")
    if q and q[0] == "CANNIBAL":                        # links would feed the indexed competitor: the merge comes first
        return out("content", "LOW_PRIORITY_CANNIBAL", "medium", "Not crawled yet, and it competes with a page of the site "
                   "Google already indexes" + note + ".", r["action"], "inspection", bing, found)
    if "ORPHAN" in flags or "NO_BODY_LINKS" in flags:
        return out("technical", "WEAK_INTERNAL_LINKS", "medium",
                   "No page on the site links to it." if "ORPHAN" in flags else "Linked only from menus, never from article text.",
                   "Add 2-3 contextual links from related indexed pages (Links page).", "audit")
    if q:
        return out("content", "LOW_PRIORITY_" + q[0], "medium", "Listed, read by Google's sitemap fetch and linked, yet not crawled"
                   + note + "; our checks find: " + ", ".join(QUALITY_WORDS[f] for f in q) + ".", r["action"], "inspection", bing, found)
    if ctx["sitewide"]:
        return out("content", "SITE_WIDE_JUDGMENT", "medium", "Google passes over most of this site" + note
                   + ", this page included; nothing specific to this page explains it.",
                   "Site-level work (the site's Recovery plan); no page-level request or resubmission.", "inspection", bing)
    return out("content", "LOW_PRIORITY", "low", "Listed, sitemap read and linked, yet Google has not crawled it" + note + ".",
               "Links from pages Google already indexes; fewer, stronger pages site-wide. Resubmitting does not help.", "inspection", bing)


# ---------------------------------------------------------------- every URL

class Tally(Counter):
    """{(cls, cause, confidence): pages} for one site, plus what the site rollup and the decisions need:
    quiet: {cause: pages} of intentional exclusions needing no action; causes: {cause: {n, first, audit, inspected,
    coverage, urls}} for the causes a decision can name; cover: crawl_cover() for the site."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.quiet = Counter()
        self.causes = {}
        self.cover = None

    def note(self, r, d, blocked_at):
        self[(d["cls"], d["cause"], d["confidence"])] += 1
        if d["cls"] == "intentional" and d["action"] == NONE:
            self.quiet[d["cause"]] += 1
        if d["cause"] not in DECISIONS:
            return
        x = self.causes.setdefault(d["cause"], {"n": 0, "first": None, "audit": None, "inspected": None, "coverage": None,
                                                "urls": []})
        x["n"] += 1
        if blocked_at and (x["first"] is None or blocked_at < x["first"]):
            x["first"] = blocked_at
        if r["checked_at"] and (x["audit"] is None or r["checked_at"] > x["audit"]):
            x["audit"] = r["checked_at"]
        if r["inspected_at"] and (x["inspected"] is None or r["inspected_at"] > x["inspected"]):
            x["inspected"], x["coverage"] = r["inspected_at"], r["coverage"] or r["verdict"]
        if len(x["urls"]) < 3:
            x["urls"].append(r["url"])

    def classes(self):
        out = Counter()
        for (cls, _cause, _conf), n in self.items():
            out[cls] += n
        return out


def run(db, results, now=None):
    """Diagnose every URL of every site in triage.run's results and write triage's six diagnosis columns (one
    executemany per site). Reads the local database only. Returns {site: Tally}; leaves each site's crawl.pages() read
    in results[site]["crawl_pages"] for publish.build."""
    now = now or dt.datetime.now(dt.timezone.utc)
    tallies = {}
    spans = crawl.telemetry_spans(db)
    for site, res in results.items():
        ctx = site_context(db, site, res, now, span=spans.get(site, (None, 0)))
        res["crawl_pages"] = ctx["crawl"]               # publish.build's per-URL crawl cells: crawl.pull writes before analysis
        actions = res.get("actions")
        if actions is None:                             # results from an older triage.run
            actions = {u: a for u, a in db.execute("SELECT url, action FROM triage WHERE site=?", (site,))}
        t = Tally()
        t.cover = ctx["cover"]
        rows = []
        for r in res["rows"]:
            bucket, flags = res["buckets"][r["url"]]
            row = dict(r)
            row["bucket"], row["action"] = bucket, actions.get(r["url"]) or ""
            d = decide(row, flags, ctx["extra"].get(r["url"], {}), ctx)
            t.note(row, d, ctx["blocks"].get(r["url"]))
            rows.append((d["cls"], d["cause"], d["confidence"], d["action"], json.dumps(d["evidence"], ensure_ascii=False),
                         json.dumps(d["fresh"]), r["url"]))
        db.executemany("UPDATE triage SET cls=?, cause=?, confidence=?, cause_action=?, evidence=?, fresh=? WHERE url=?", rows)
        tallies[site] = t
        k = t.classes()
        log(f"[diagnose] {site}: " + ", ".join(f"{cls} {k.get(cls, 0)}" for cls in CLASSES))
    db.commit()
    return tallies


# ---------------------------------------------------------------- the site: messages and decisions

def site_rollup(db, results, diag):
    """{site: [(kind, message)]} for the site diagnosis: how little of the site verified Googlebot reads, the pages
    excluded on purpose (no action), and a burst of unexplained noindexes. Every diagnosed site has an entry (an empty
    list when there is nothing to say), so brain.analyze gathers each site's decisions in the same loop."""
    out = {}
    for site, res in results.items():
        t = (diag or {}).get(site)
        if t is None:
            continue
        msgs = []
        cover = getattr(t, "cover", None)
        if cover is None and not isinstance(t, Tally):
            cover = crawl_cover(db, site, res["rows"])
        if cover and cover["listed"] >= COVER_MIN_LISTED and cover["fetched"] < COVER_SHARE * cover["listed"]:
            msg = f"Verified Googlebot fetched {cover['fetched']:,} of {cover['listed']:,} listed pages in {cover['days']} days"
            if cover["hits"]:
                msg += f"; {cover['errors'] / cover['hits']:.0%} of its fetches answered errors"
                if cover["errors"] and cover["error_kind"]:
                    msg += f" (mostly {MISSING_WORDS.get(cover['error_kind'], cover['error_kind'])})"
            msgs.append(("site", msg + ". Google spends little time on this site: links from the pages it already "
                                       "reads, and fewer missing files, help it reach the rest."))
        quiet = getattr(t, "quiet", None)
        if quiet is None:
            quiet = Counter()
            for (cls, cause, conf), n in t.items():
                if cls == "intentional" and conf != "low":
                    quiet[cause] += n
        n_quiet = sum(quiet.values())
        if n_quiet:
            parts = ", ".join(f"{n:,} {QUIET_WORDS.get(cause, cause.replace('_', ' ').lower())}" for cause, n in quiet.most_common())
            msgs.append(("info", f"{n_quiet:,} {'page' if n_quiet == 1 else 'pages'} excluded on purpose ({parts}) "
                                 f"{'needs' if n_quiet == 1 else 'need'} no action."))
        recent = sum(n for (cls, cause, conf), n in t.items() if cause == "NOINDEX_RECENT_CHANGE")
        if recent >= RECENT_NOINDEX_MIN:
            msgs.append(("fix", f"{recent:,} pages became noindex in the last {RECENT_BLOCK_DAYS} days with nothing on record saying "
                                "it was deliberate. Confirm it was on purpose; if not, remove the noindex (check each page's "
                                f"clicks first). {incident.rules_note(db, site)}"))
        out[site] = msgs
    return out


# cause -> (minimum pages, tier, risk, impact basis, title(n), why(n))
DECISIONS = {
    "NOINDEX_RECENT_CHANGE": (RECENT_NOINDEX_MIN, 2, "medium", "not estimated: confirm intent first",
                              lambda n: f"{n:,} pages were recently hidden from Google (noindex)",
                              lambda n: f"These pages could be found on Google before and were switched to noindex in the last "
                                        f"{RECENT_BLOCK_DAYS} days. Nothing on record (no approved prune) says it was on purpose. "
                                        "Confirm it was deliberate; if not, remove the noindex, checking each page's clicks first."),
    "NOINDEX_UNATTESTED": (1, 2, "medium", "not estimated: confirm intent first",
                           lambda n: f"{n:,} {'page is' if n == 1 else 'pages are'} noindexed with nothing on record saying why",
                           lambda n: "No approved prune and no current owner attestation explains these noindexes. An old "
                                     "noindex is not a deliberate one. Remove it where the page should rank; where it is "
                                     "deliberate, attest it (Index-Engine-Noindex-Attestations.json, 90-day expiry)."),
    "NOINDEX_IN_SITEMAP": (1, 2, "medium", "not estimated: confirm intent first",
                           lambda n: f"{n:,} {'page is' if n == 1 else 'pages are'} hidden from Google (noindex) but listed in the sitemap",
                           lambda n: "A noindex tells Google to leave the page out, while the sitemap asks it to index the "
                                     "page: mixed signals. Decide per page: remove the noindex if it should rank, otherwise "
                                     "take it out of the sitemap."),
    "SITEMAP_LISTS_REDIRECT": (1, 3, "low", "not estimated",
                               lambda n: f"The sitemap lists {n:,} {'address' if n == 1 else 'addresses'} that redirect elsewhere",
                               lambda n: "The sitemap names addresses that forward visitors to another page. List the final "
                                         "address instead, so search engines read the page you want found."),
    "PAGE_FAILS": (1, 1, "medium", "not estimated",
                   lambda n: f"{n:,} listed {'page fails' if n == 1 else 'pages fail'} to load",
                   lambda n: "These pages answered an error when the engine last checked, and nothing points to a passing "
                             "outage. Restore each page, or redirect it to its closest live page after checking its clicks "
                             "on both search engines, then take it out of the sitemap."),
}


def decisions(site, counter):
    """The owner decisions (shared contracts section 5) for one site's diagnosis: a burst of recent unexplained noindexes,
    noindexed pages a sitemap lists, sitemap entries that redirect and pages that fail. Each is manual: it never queues
    or submits anything."""
    if not counter:
        return []
    causes = getattr(counter, "causes", {}) or {}
    out = []
    for cause, (least, tier, risk, basis, title, why) in DECISIONS.items():
        n = sum(k for (cls, c, conf), k in counter.items() if c == cause)
        if n < least:
            continue
        x = causes.get(cause) or {}
        evidence = []
        if x.get("first"):
            evidence.append({"label": "First seen noindexed" if cause.startswith("NOINDEX") else "First seen blocked",
                             "value": f"{n:,} pages, the first on {_day(x['first'])}", "source": "audit",
                             "at": str(x["first"])[:19], "href": f"#/site/{site}"})
        elif x.get("audit"):
            evidence.append({"label": "Latest audit", "value": f"{n:,} {'page' if n == 1 else 'pages'}, read {_day(x['audit'])}",
                             "source": "audit", "at": str(x["audit"])[:19], "href": f"#/site/{site}"})
        if x.get("inspected"):
            evidence.append({"label": "Latest Google inspection", "value": (x.get("coverage") or "inspected")[:120],
                             "source": "gsc_inspection", "at": str(x["inspected"])[:19], "href": None})
        if not evidence:
            evidence.append({"label": "Pages", "value": f"{n:,}", "source": "audit", "at": None, "href": f"#/site/{site}"})
        urls = x.get("urls") or []
        url = urls[0] if n == 1 and urls and str(urls[0]).startswith("https://") else None
        out.append({"id": f"diagnose:{site}:{cause}", "producer": "diagnose", "kind": "technical", "tier": tier, "site": site,
                    "url": url, "title": title(n), "why": why(n), "evidence": evidence,
                    "impact": {"value": None, "unit": None, "low": None, "high": None, "confidence": "low", "basis": basis},
                    "revenue": None, "effort_minutes": None, "risk": risk, "reversible": True, "execution": "manual",
                    "queue_ids": [], "href": f"#/site/{site}"})
    return out
