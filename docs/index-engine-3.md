# Index Engine 3.0: correctness, safety and coordination

Ten fixes to the engine as it stood at e43830f (PR 23). Each one started with a failing regression test. Every fix keeps
the behaviour that already worked. This page gives the defect, the fix and its evidence for each item, then migration,
risks and rollback.

## What changed

| # | Defect | Fix | Regression tests |
|---|--------|-----|------------------|
| 1 | `equity.py` called a page "back" on any 200 or when the audit was stale. It picked the audit even when a newer live read existed. It missed redirects to the home page or to a broken/noindex/canonical-elsewhere target. A timeout or 5xx was read as "gone". | `evidence()` takes the newer of the audit and the live read. `classify()` returns one of: unverified, gone, redirect_offsite, redirect_home, redirect_broken, noindex, canonical_other. Transient answers stay `unverified`. `page_back()` needs definitive evidence newer than the alert. | `tests/test_equity_v3.py` |
| 2 | Each weekly pull replaced the 16-month equity table, so a short or failed pull erased history. Nothing recorded when the data started. | Snapshots are insert-only (`equity_snapshots`, `equity_rows`) and versioned by method. Each records `coverage_start` (the first day of Google data). A pull below 20% of the current snapshot's rows or impressions is rejected. `page_equity` is built from the current snapshot. | `tests/test_equity_v3.py` (history) |
| 3 | A change synced within a day used Google's newest inspection as its baseline, even when that inspection came after the change. The same applied to audits. Clean effect estimates included pages that another change touched within the same window. | The baseline uses the last inspection before the change. An audit taken after the change is dropped (`audit_after_change`). `summary()` leaves out cells where another ledger row (other lead) or someone else's save falls in (t, t+H]. It counts them as `confounded`, and the Results page says so. | `tests/test_ledger_v3.py` |
| 4 | `submit.py` sent URLs on any audit, however old, even when the page had changed since. | A URL is submitted only on an audit from the last `SUBMIT_EVIDENCE_DAYS` (8) of the version the sitemap lists now. The rest wait for the audit stage, and the log says how many. Quotas, IndexNow/Bing order, gates and the "ignored" rule are unchanged. | `tests/test_submit_fresh_evidence.py`, selftest |
| 5 | Self-update adopted a commit after unit tests and selftest only. Nothing ran the candidate against real data, and site writes resumed straight away. | Phases go candidate → verified → promoted → confirmed (or rolled_back). The candidate runs `indexengine.py canary --db <copy>` on a SQLite online-backup copy of the live DB. The canary checks migrations, integrity, triage, equity, ledger and submit eligibility, with no network and no writes outside the copy. While a version is promoted but unconfirmed, WordPress changes and submissions wait (`update.writes_held()`). | `tests/test_update_canary.py` |
| 6 | The DataForSEO cap assumed each call cost what the last one did ($0 on a fresh install). Two processes could both pass the check. A timed-out call was never counted. | The `dataforseo_spend` ledger reserves the estimate (`DATAFORSEO_EST_COST_USD`, $0.02, or the largest recent cost) under `BEGIN IMMEDIATE` before each call. Afterwards the row is settled at the stated cost, released on a refused request, or kept as `unknown` when the outcome is unknown. `reconcile()` closes reservations a crash left open. Spend recorded in site_meta before this is carried over once. | `tests/test_dataforseo_budget.py` |
| 7 | Live reads of equity pages ran one site after another, with no backoff and no memory between runs. | Sites are read in parallel through `util.fetched`, one request at a time per site. Per-host backoff is 2h·2^(k−1), capped at 48h, and honours a site's own Retry-After. The resumable `equity_queue` re-reads a page 14 days after a success or 2^(k−1)h after a failure. | `tests/test_equity_v3.py` (probes) |
| 8 | A site's table and its parts were separate KV writes. A broken upload left a site mixed, and a reader could get the table from one run and a part from another. | Uploads carry `X-Generation`. Ingest stores them under `v:<gen>:<key>`, invisible to readers. The engine POSTs `/api/engine/commit` only for sites whose every value arrived, and does so before the summary. One `manifest` write switches each such site. The previous version stays readable through `?at=<table_at>`, which app.js now sends. Unreferenced versioned keys older than 48h are collected. An unversioned upload (an older engine, e.g. after a rollback) takes its site out of the manifest. | `dashboard/tests/generations.test.cjs`, `tests/test_publish_generations.py` |
| 9 | Value and ranking used the last 90 days only. A page that earned for a year and then fell out ranked like one that never earned. | `value_score` adds demand earned over the 16-month window and no longer earned, at weight 0.5. This feeds triage, the inspection order and the submission order. The ranked work gains `recover_equity` items: the page's own past clicks per 28 days with 90% Garwood bounds, "if it earns what it did". Clicks only, so no money unless the site's value is known. | `tests/test_equity_value.py` |
| 10 | Four automations wrote the same pages with no coordination. | Contracts `contracts/intervention.v1.schema.json` (records now carry `writer`, `kind`, `schema`) and `contracts/lease.v1.schema.json`. Before writing, the engine skips any page that another writer has leased, recorded a change to, or saved within the last 72h. It holds an O_EXCL lease file per page while applying (`engine/coordination.py`). | `tests/test_coordination.py` |

## Evidence

- `python -m unittest discover -s tests` on Python 3.12: 1,317 tests pass (2 skipped). This also passes with a site-packages `tests` package shadowing the repo's, which is what the PC has.
- `python indexengine.py selftest`: 134 of 134 checks pass.
- Dashboard: 383 node tests pass, `node --check` passes on every public/*.js file, and `npm run build` compiles the Worker.
- `ruff check engine indexengine.py tests --select F`: clean.
- Benchmarks on this container (scripts in the PR description):
  - Equity live reads, 4 sites × 30 pages at 50 ms each: 6.03 s → 1.52 s (×4.0).
  - `ledger.summary` over 6,000 rows: 265 → 233 ms. This is no slower; 23 confounded cells are now excluded.
  - Canary on a production-shaped DB (9 sites, 4,050 URLs, 5 MB) built with main's schema: snapshot 0.01 s, canary 0.35 s, all six checks pass, and the live file's hash is unchanged.
- Cost: each site read on the dashboard adds one KV read (the manifest).

## Migration

- Schema: new tables `equity_snapshots`, `equity_rows`, `equity_queue` and `dataforseo_spend`, plus new `equity_probe` columns. `store.connect()` migrates automatically, and the canary proves it on a copy first. Nothing is dropped.
- Dashboard: deploys with the workflow. Before the new engine runs, the old one keeps writing plain keys, and those still win. Engine and Worker can be deployed in either order.
- The PC: there are no new Python dependencies. Leases need the existing `Index-Engine-Interventions` folder; without it they are off.
- Other engines (AEO Optimization, Amazon Optimization, Backlink Command Center): to coordinate, each must write intervention.v1 records and take lease.v1 leases in that folder. Until they do, the engine still holds back on their saves that WordPress discovery sees (`post_saves`).

## Risks

- Fresh-evidence submission (4) and the 72h cooldown (10) slow some sends and writes by design. On a site with heavy churn (gearuptofit.com), engine writes wait while another writer keeps saving a page.
- Writes held after an update (5) wait until one run of the new version succeeds. That is normally the next tick.
- Ranking changes (9) reorder inspections and submissions toward pages with lost equity.

## Rollback

- Engine: revert the merge commit on main. The PC adopts the revert after its tests pass, or run `git reset --keep <previous>` on the PC. The new tables are ignored by older code.
- Dashboard: redeploy the previous Worker. The old engine's plain uploads remove sites from the manifest, so plain keys are served again. `manifest` and `v:*` keys can then be deleted from KV.
