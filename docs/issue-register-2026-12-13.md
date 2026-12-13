# Issue register, 2026-12-13 (branch claude/project-thread-4pgnzy)

Inspected: main at e9fd280 (PRs 25-33), open PRs (#13 AXIOM, superseded; #34 Dependabot), the last 15 Actions runs,
engine write paths, sibling claims, model evaluation, dashboard generations, initial page scripts.
Baseline before changes (Python 3.12): 1,468 unit tests OK (3 skipped), selftest 134/134, dashboard 404/404,
hosted-runner e2e 25/25. After: 1,498 OK (3 skipped), selftest 134/134, dashboard 409/409, Worker build OK, hosted
e2e 25/25, shared-lock tests OK, browser QA (tests/qa_workspace_browser.py, Chromium) OK, ruff F clean.
Not reachable from the build container: the production dashboard (egress 403), the PC, repository secrets and
variables (the Actions secrets API is refused through the proxy). Nothing below claims production behaviour that was
not observed.

| # | Pri | Where | Root cause (reproduced) | Fix | Acceptance test |
|---|-----|-------|-------------------------|-----|-----------------|
| 1 | P0 | .github/workflows/coord-publish.yml, tools/coord_publish.py:90 | Every hourly run since #28 failed: secrets unset -> script exits 0 -> commit step runs `git add data/coord` on a folder that does not exist (exit 128, run 2026-12-12T23:08Z). A configured run that got 401/5xx also exited 0 silently per domain. | Script reports `status`/`changed` via GITHUB_OUTPUT; commit step runs only when files changed; unconfigured = green + ::warning::; 401/unreachable/no valid domain = exit 1 + ::error::; https required; documents validated for `updated` freshness (<=2 days, not future), claim days, usage shape, host. | tests/test_coord_publish.py (7) |
| 2 | P0 | engine/portfolio_coord.py:190 `parse`, :272 `_expected` | A sibling file with no/garbage/future `updated` was trusted; a future-dated claim kept a URL "recently inspected"; a file that inspects but does not cover `inspect` was complete; a sibling that stopped publishing (404) read as "spent nothing". | All of these make the sibling *unknown* (100-call holdback, nothing skipped); future claims ignored; publishers seen within 14 days are expected (memory in site_meta `__coord_seen__`). | tests/test_portfolio_coord.py `Hardening` (4) |
| 3 | P0 | engine/runner.py:158 `writes_blocked` | A process without a runner lease was allowed to write (fail open). | Blocked while coordination is enforced; `local_context()` for the selftest's own fixtures; tests/CI/updater run with coordination off as before. | tests/test_fail_closed.py `RunnerContext`, tests/test_coordination.py `test_without_a_runner_context_nothing_is_applied` |
| 4 | P0 | engine/sharedlocks.py:317 `guard.__enter__` | enforce with no page URL -> no lock taken, save went ahead; enforce with an unusable store URL (e.g. `s3://`) -> locker None but the "not configured" check passed -> save went ahead. | Both refused in enforce (logged in observe). | `SharedLockIdentity` (4) |
| 5 | P0 | engine/wp.py:297 `update`, :348 `_verify` | No base content -> no compare; a post id that no longer names the page was saved; a retried save whose first attempt landed raised a conflict; what WordPress stored was never compared with what was sent. | expect required while enforced; link identity check; idempotent no-op when the post already holds the change; post-write verification from the update answer (`context=edit`), rollback to the read content only while the post still holds exactly what this save stored (CAS on content), `WriteUnverified(rolled_back)`. Callers keep their own backups (links: raw_before file; cleanup: before). | `WordPressWrites` (7) |
| 6 | P1 | engine/model.py:229-258, engine/modeleval.py:352 `Spec.X`, :485 `_Data.pit` | Out-of-time evaluation used today's words, flags, sitemap, links, graph and Bing demand for rows judged before the cut; Bing impressions largely follow indexing, so the forecast looked better than it was. Age was today's age. | `feature_hist` records PIT inputs on change (in `model.score`); evaluation reads them strictly before the cut, Bing demand = none where no snapshot exists; age at verdict (train) / at cut (test). Coverage logged. | tests/test_model_pit.py: leaky synthetic feature AUC >0.95 legacy vs ~0.5 point-in-time |
| 7 | P1 | dashboard/lib/manifest.js:54 `mergedChecked`, functions/api/engine/commit.js | A late commit of an older generation (PC back after a hosted run) replaced a newer site version. | Older groups skipped (409 when nothing applies); equal generation idempotent. Engine reports stale sites (engine/publish.py:448). | generations.test.cjs (+3) |
| 8 | P1 | dashboard/functions/api/data/[[path]].js | A committed versioned value that was not readable fell back to the plain key (possibly a pre-generation upload): a mixed version. A pinned `?at=` that matched neither version was served the current one unlabelled. | Served only from a committed group (the other one whole if needed), else 503 Retry-After; `X-Table-At`/`X-Generation` on every site read; app.js does not cache a different version as the one asked for. | generations.test.cjs |
| 9 | P2 | dashboard/public/index.html, panels.js:29 `ensure` | Every page load parsed the five area modules (63 KB) even on Today. | Loaded after first paint / on first slot request; one redraw on `ie-panels-ready`. | panels-lazy.test.cjs, browser QA |

## Measurements (this container, synthetic production-shaped data; tools/bench_hardening.py)

| Scale | Pages | First snapshot | Daily snapshot (2% changed) | As-of read | Stored | Sibling file parse |
|---|---|---|---|---|---|---|
| 1x | 3,000 | 0.033 s | 0.030 s (62 rows) | 0.016 s | 0.48 MB | 1,482 claims 0.008 s |
| 10x | 30,000 | 0.31 s | 0.33 s (588 rows) | 0.20 s | 4.8 MB | 14,820 claims 0.08 s |
| 100x | 300,000 | 3.3 s | 3.6 s (5,996 rows) | 1.9 s | 48 MB | 148,200 claims 0.92 s |

Initial page scripts (index.html): 550,621 -> 489,674 bytes raw; 173,895 -> 151,995 bytes gzip -9 (-12.6%). The
>=60% target is NOT met: app.js alone is 68 KB gzip and the Today screen needs guide.js (26 KB); reaching it needs
app.js split into route modules, which was not done here. LCP was not measured (production not reachable).

## Not done here (open)

- Owner steps (cannot be done from here): docs/hosted-runner.md stages 1-4. Exact commands below.
- Treatment-effect learning from holdouts/ledger, uncertainty-aware budget allocation, drift detection: not changed.
  The existing promotion rule (modeleval two-pass, cluster bootstrap) is unchanged; it now judges on PIT inputs.
- app.js / guide.js route split and the five-workspace navigation: not started (needs its own PR with browser QA).
- AEO and the other writers taking the shared lock; replacing the PC-only intervention folder with shared storage:
  depend on the lock store (owner decision, other repositories).

## Owner commands (run on the PC, with gh signed in as the repository owner)

    # Stage 1: claims for the siblings (after this PR is merged and the PC runs it)
    # Index-Engine-Dashboard.json is the PC's dashboard credentials file ({"url", "token"}), next to the other credentials
    python -c "import json;print(json.load(open(r'D:\Claude\SEO-Setup\Index-Engine-Dashboard.json'))['url'],end='')" | gh secret set DASHBOARD_URL -R douphealth/index-engine
    python -c "import json;print(json.load(open(r'D:\Claude\SEO-Setup\Index-Engine-Dashboard.json'))['token'],end='')" | gh secret set ENGINE_TOKEN -R douphealth/index-engine
    gh workflow run coord-publish.yml -R douphealth/index-engine
    # Stage 2: encrypted state
    pip install cryptography && python indexengine.py backup --new-key && python indexengine.py backup --upload
    # Stage 3: hosted standby (environment + secrets per docs/hosted-runner.md), then
    gh variable set HOSTED_RUNNER -R douphealth/index-engine --body standby
    # Drill: disable the PC task 45 min; expect runner_events took_over, then handback.
