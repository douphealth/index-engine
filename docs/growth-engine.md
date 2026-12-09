# Growth engine

The portfolio growth loop (observe, diagnose, prioritize, back up, implement, validate, measure, learn) runs inside the
Index Engine. It is not a separate app. This page maps each step of the loop to the code that does it. It also covers
the four checks added on 9 Dec 2026 and what stays manual.

## The loop, mapped to the engine

| Step | Where it runs | Notes |
|---|---|---|
| Observe | `discover`, `audit`, `google`, `bing`, `traffic`, `queries`, `crawl`, `ga4`, `revenue`, **`equity`**, **`dataforseo`** | Each daily run. Search equity covers 16 months, once a week |
| Diagnose | `triage`, `diagnose`, `recovery`, `revival`, `cannibal`, `neardup`, `aeo`, **`equity.source`**, **`churn`** | URL-level states, site-level collapse, lost clicks, scaled content |
| Prioritize | `model.score`, `opportunities`, `actioncards`, dashboard Today (`guide.js`) | Ranked by expected gain. Site-wide problems come before page work |
| Back up | `out/backups/` (cleanups), the prune helper's single option, `wp.update(expect=...)` | A save is refused if someone else changed the post since it was read |
| Implement | links, cleanups (approval or Autonomous mode), prunes (approval only), submissions | Never automatic: noindex/redirect, merges, rewrites, Search Console's Request indexing |
| Validate | live re-read after every write; `fixcheck`; crawler refetch | Undo works from the dashboard |
| Measure | `ledger` (7/28/56 days against comparable untouched pages), `holdout` (randomized), `results` | Now also changes made outside the engine (`external`) |
| Learn | `results.calibration`, `modeleval` (daily out-of-time check, gated model promotion) | Only the engine's own kinds move its rankings |

## Added 9 Dec 2026

### Search equity at risk (`engine/equity.py`)
- **Data.** Once a week per Search Console property, one Search Analytics call by page over the ~16 months Google
  keeps, stored in `page_equity`.
- **Candidates.** Any page with at least `EQUITY_MIN_IMPR` (100) impressions or `EQUITY_MIN_CLICKS` (3) clicks.
- **Check.** Each candidate is judged from its latest audit. A page the audit does not read is read live, at most 40
  per site per run and at most weekly per page, without following redirects. Out of search means noindex, 404/410, a
  redirect to the home page, or a canonical pointing elsewhere.
- **Left out.** Pages the prune queue handled (owner-approved) and pages the owner ignored on the dashboard.
- **Noindex source.** Yoast's public `get_head` endpoint is asked for its robots output, at most 20 pages per site per
  run. If Yoast says `index` while the page is served with `noindex`, the tag comes from outside Yoast.
- **Output.** One grouped `equity_at_risk` alert per site, urgent from 10 clicks or 1,000 impressions, plus
  `out/equity_at_risk.csv`. The alert clears when every listed page is back in search or was handled.
- **Nothing is changed automatically.** Re-indexing a page is an index-policy decision.

### Content churn (`engine/churn.py`)
- **Data.** Discovery already lists every published post with `modified_gmt`. Each distinct save is now kept in
  `post_saves`, at no extra request.
- **Not counted.** New posts (saved within an hour of publication) and saves within 15 minutes after one of this
  engine's own changes to the page.
- **Alert.** `content_churn` when other writers rewrote at least 20 posts and at least 5% of a site's posts in 7
  days. It is urgent from 25%, names the busiest days and clears when a later week falls below the limit.
- **Ledger.** A measured ledger cell gets `others_saved: true` when someone else saved the page between the change and
  the horizon. The result then mixes two changes.
- **Limit.** The engine cannot tell who saved a post, because revisions need a login.

### Interventions made outside the engine (`engine/interventions.py`)
A change made by hand, by a Claude session or by another engine gets one JSON file in
`D:\Claude\SEO-Setup\Index-Engine-Interventions\` (or `INDEX_ENGINE_INTERVENTIONS_DIR`). The folder is not in git.

```json
{
  "id": "2026-12-09-openclaw-404-recovery",
  "site": "openclaw-skillshub.com",
  "urls": ["https://openclaw-skillshub.com/use-cases/safe-openclaw-skills/"],
  "executed_at": "2026-12-09T12:59:00Z",
  "change": "what was changed, exactly",
  "hypothesis": "why it should help",
  "expected": "up",
  "actor": "claude-thread",
  "ref": "https://github.com/douphealth/claw-skills-hub/pull/20",
  "backup": "where the pre-change copy is",
  "rollback": "how to undo it",
  "status": "live"
}
```

- **Required fields.** `id`, `site`, `urls` (1 to 200 pages of that site), `executed_at` (with a time zone), `change`
  and `hypothesis`.
- **Optional fields.** `expected` is up, down or neutral (default up). `status` is live or rolled_back; a rolled_back
  record needs `rolled_back_at`.
- **Measurement.** Each run reads the folder. The action ledger then measures every page as kind `external`: Google's
  verdict at its first look after 7, 28 and 56 days, the Googlebot refetch within 7 days, and Google impressions and
  clicks at 28 and 56 days, each against comparable untouched pages.
- **Rankings.** These results never change the engine's own rankings.
- **Invalid records.** They are logged and shown by `python indexengine.py interventions`.

### Ranking history (`engine/dataforseo.py`, opt-in)
- **Off by default.** It runs only with `Index-Engine-DataforSEO.txt` (login on the first line, API password on the
  second) or `DATAFORSEO_LOGIN`/`DATAFORSEO_PASSWORD`.
- **Data.** One `historical_rank_overview` call per site every 28 days, stored by month in `rank_history`.
- **Budget.** The cost DataforSEO states for each call is summed per calendar month. A call that would take the month
  past `INDEX_ENGINE_DATAFORSEO_MONTHLY_USD` (default $1) is not made.
- **Alert.** `rankings_collapsed` (warn) fires when the last complete month keeps under 20% of the best of the 12
  before it. The alert says it is a third-party estimate.

## Known blockers (9 Dec 2026)
- **gearuptofit.com and affiliatemarketingforsuccess.com have no WordPress application password on the PC.** Links,
  cleanups and the stored post content work only where `credentials.txt` exists. Equity, the noindex source and churn
  use public endpoints and work without one.
- **gearuptofit.com's host firewall answers HTTP 503 to a browser POST that carries PHP.** Theme edits such as removing
  IDs from `gutf_prune_noindex_ids()` need SFTP or the host's file manager from an allowed route.
- **Other automations rewrite posts** (Hermes plugins, agent-added Code Snippets). The engine's writes refuse to
  overwrite a concurrent save, but measured results on a churning site are confounded until the writer is paused.
