# -*- coding: utf-8 -*-
"""Read-only, daily crawler-access evidence for each site.

robots.txt expresses crawl preferences, not proof of actual access. A user-agent
probe comes from the owner's computer, not the crawler's verified network.
Distinguish a known robots rule, a successful probe, a suspected edge block,
and missing evidence. Training preferences are independent of search access.
"""
import time
from urllib import robotparser

import requests

from . import alerts, config
from .util import fetched, log, now_iso

BOTS = [   # (name, role, User-Agent used for the live request or None for robots.txt only)
    ("Googlebot", "search", None),
    ("bingbot", "search", None),
    ("OAI-SearchBot", "search",
     "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko); compatible; OAI-SearchBot/1.0; +https://openai.com/searchbot"),
    ("ChatGPT-User", "search",
     "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko); compatible; ChatGPT-User/1.0; +https://openai.com/bot"),
    ("Claude-SearchBot", "search", None),
    ("Claude-User", "search", None),
    ("PerplexityBot", "search",
     "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; PerplexityBot/1.0; +https://perplexity.ai/perplexitybot)"),
    ("Perplexity-User", "search", None),
    ("GPTBot", "training",
     "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko); compatible; GPTBot/1.1; +https://openai.com/gptbot"),
    ("ClaudeBot", "training",
     "Mozilla/5.0 AppleWebKit/537.36 (KHTML, like Gecko; compatible; ClaudeBot/1.0; +claudebot@anthropic.com)"),
    ("Google-Extended", "training", None),
    ("Applebot-Extended", "training", None),
    ("CCBot", "training", None),
    ("meta-externalagent", "training", None),
]
BROWSER = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"
PAUSE_S = 0.3
BLOCKED = {"blocked_robots", "blocked_edge"}
POSITIVE = {"allowed", "robots_only"}


def _get(session, url, ua):
    try:
        r = session.get(url, headers={"User-Agent": ua}, timeout=30, allow_redirects=True)
    except requests.RequestException:
        return None, False
    challenged = bool(r.headers.get("cf-mitigated")) or (r.status_code in (403, 429, 503) and b"Just a moment" in r.content[:5000])
    return r.status_code, challenged


def state_of(robots_ok, http, challenged, baseline_ok, probe_expected=True):
    """Classify evidence, without converting an unavailable check into permission."""
    if robots_ok is False:
        return "blocked_robots"
    if robots_ok is None or not baseline_ok:
        return "unknown"
    if not probe_expected:
        return "robots_only"
    if challenged or http in (401, 403, 429, 503):
        return "blocked_edge"
    if http == 200:
        return "allowed"
    return "unknown"


def _robots(session, base):
    """Return parsed rules or None when an access decision cannot be supported."""
    try:
        r = session.get(base + "robots.txt", headers={"User-Agent": config.UA}, timeout=30)
    except requests.RequestException:
        return None
    if r.headers.get("cf-mitigated"):
        return None
    if r.status_code in (404, 410):
        txt = ""                              # explicit missing file, not a transient failure
    elif r.status_code == 200:
        txt = r.text
        if txt.lstrip("\ufeff \r\n\t").startswith("<") or "text/html" in r.headers.get("Content-Type", "").lower():
            return None                       # HTML shell/challenge in place of robots.txt
    else:
        return None
    rp = robotparser.RobotFileParser()
    rp.parse(txt.lstrip("\ufeff").splitlines())
    return rp


def check_site(site, session=None):
    """[{bot, role, robots_ok, http, state}] for one site's home page."""
    session = session or requests.Session()
    base = config.site_base(site).rstrip("/") + "/"
    rp = _robots(session, base)
    baseline, baseline_challenge = _get(session, base, BROWSER)
    baseline_ok = baseline == 200 and not baseline_challenge
    out = []
    for name, role, ua in BOTS:
        robots_ok = rp.can_fetch(name, base) if rp is not None else None
        http, challenged = (None, False)
        if ua and robots_ok is True and baseline_ok:
            http, challenged = _get(session, base, ua)
            time.sleep(PAUSE_S)
        out.append({"bot": name, "role": role, "robots_ok": None if robots_ok is None else int(robots_ok),
                    "http": http, "state": state_of(robots_ok, http, challenged, baseline_ok, bool(ua))})
    return out, baseline_ok


def run(db, sites, session=None):
    """Store the latest evidence, including indeterminate checks, and alert on meaningful changes."""
    for site, got, err in fetched(sites, lambda s: check_site(s, session)):
        if err:
            log(f"[ai-access] {site}: check failed ({type(err).__name__}); crawler access not judged this run")
            continue
        rows, baseline_ok = got
        if not baseline_ok:
            log(f"[ai-access] {site}: home page did not answer normally; live crawler probes inconclusive")
        prev = {r["bot"]: r["state"] for r in db.execute("SELECT bot, state FROM ai_access WHERE site=?", (site,))}
        now = now_iso()
        newly_blocked, unblocked, training = [], [], []
        for r in rows:
            db.execute("INSERT OR REPLACE INTO ai_access(site, bot, role, robots_ok, http, state, checked_at) VALUES(?,?,?,?,?,?,?)",
                       (site, r["bot"], r["role"], r["robots_ok"], r["http"], r["state"], now))
            before, after = prev.get(r["bot"]), r["state"]
            if before is None or before == after or after == "unknown":
                continue
            if r["role"] == "training":
                if (before in BLOCKED and after in POSITIVE) or (before in POSITIVE and after in BLOCKED):
                    training.append(r)
            elif after in BLOCKED:
                newly_blocked.append(r)
            elif before in BLOCKED and after in POSITIVE:
                unblocked.append(r)
        if newly_blocked:
            parts = [f"{r['bot']} ({_engine(r['bot'])}): {'robots.txt disallows the home page' if r['state'] == 'blocked_robots' else 'edge probe suggests a block'}"
                     for r in newly_blocked]
            alerts.add(db, site, None, "ai_search_blocked", "high",
                       "Crawler access issues: " + "; ".join(parts) + ". "
                       "Check robots.txt and Cloudflare Security > Bots / AI Crawl Control. "
                       "User-agent probes do not establish how the real crawler is treated.")
        if unblocked:
            alerts.add(db, site, None, "ai_search_unblocked", "good",
                       "Previously observed crawler restrictions no longer detected: " + ", ".join(r["bot"] for r in unblocked) +
                       ". This is not proof of crawling or citation.")
        if training:
            alerts.add(db, site, None, "ai_training_access", "info",
                       "Training-crawler access evidence changed: "
                       + ", ".join(f"{r['bot']} now {r['state']}" for r in training) + ".")
        blocked = [r["bot"] for r in rows if r["role"] == "search" and r["state"] in BLOCKED]
        unknown = [r["bot"] for r in rows if r["role"] == "search" and r["state"] == "unknown"]
        robots_only = [r["bot"] for r in rows if r["role"] == "search" and r["state"] == "robots_only"]
        log(f"[ai-access] {site}: " + (f"possible restrictions: {', '.join(blocked)}" if blocked else "no restrictions detected")
            + f"; {len(unknown)} inconclusive, {len(robots_only)} robots-only; training restrictions: "
            + str(sum(1 for r in rows if r["role"] == "training" and r["state"] in BLOCKED)))
    db.commit()


def _engine(bot):
    return {"Googlebot": "Google Search and AI Overviews", "bingbot": "Bing, Copilot and ChatGPT search results from Bing",
            "OAI-SearchBot": "ChatGPT search", "ChatGPT-User": "ChatGPT browsing", "Claude-SearchBot": "Claude's web search",
            "Claude-User": "Claude's web browsing", "PerplexityBot": "Perplexity answers",
            "Perplexity-User": "Perplexity browsing"}.get(bot, "search answers")


def summary(db, site):
    rows = db.execute("SELECT bot, role, robots_ok, http, state, checked_at FROM ai_access WHERE site=? ORDER BY role, bot",
                      (site,)).fetchall()
    if not rows:
        return None
    bots = [dict(r) for r in rows]
    # Old versions also reported failed and missing probes as allowed. Be conservative until refreshed.
    for bot in bots:
        if bot["state"] == "allowed" and bot["http"] != 200:
            bot["state"] = "unknown"
    return {"checked_at": max(r["checked_at"] for r in bots),
            "search_blocked": [r["bot"] for r in bots if r["role"] == "search" and r["state"] in BLOCKED],
            "search_unknown": [r["bot"] for r in bots if r["role"] == "search" and r["state"] == "unknown"],
            "search_robots_only": [r["bot"] for r in bots if r["role"] == "search" and r["state"] == "robots_only"],
            "training_blocked": [r["bot"] for r in bots if r["role"] == "training" and r["state"] in BLOCKED],
            "training_unknown": [r["bot"] for r in bots if r["role"] == "training" and r["state"] == "unknown"],
            "bots": bots}
