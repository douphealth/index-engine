# Issue register, 2026-12-11 (branch claude/project-thread-26vrz5)

Inspected: main at b83a3fb (PRs 25-32 plus two direct commits), workflows, engine write paths, equity/traffic
retention, runner fencing, shared locks, submissions. Baseline before changes: 1,453 Python tests OK (3 skipped),
selftest 134/134, dashboard 404/404 + Worker build OK, hosted-runner e2e 25/25.
Not reachable from the build container: the production dashboard (egress 403), the PC, GitHub secrets. Nothing
below claims production behaviour that was not observed.

Deduplicated against PRs 25-32: runner lease/fencing, shared quota, encrypted snapshots, sibling claims, state
handoff, the ACE lock in WPClient.update, quota fail-closed and the measurement-gap rules are already on main and are
not repeated here.

| # | Pri | Where | Root cause | Impact | Fix (commit) | Acceptance test |
|---|-----|-------|-----------|--------|--------------|-----------------|
| 1 | P1 | engine/prune.py `_wp`, `_apply_one`, `_undo`, `install_helper` | Prune noindex/301 rules and the helper snippet are written straight to REST routes; the fence and shared lock added in PR 31/32 live only in `WPClient.update` | A runner that lost its lease mid-batch kept writing index-policy rules; enforce mode did not stop a rule on a page another engine held | Fence on every non-GET (`Fenced`), `sharedlocks.guard(url)` around rule writes; safety rollbacks exempt (042b27f) | tests/test_prune_fence_lock.py: 6 tests, 5 fail on the old code |
| 2 | P1 | engine/submit.py `run` | Fence checked once at tick start, not per send | Overlapping PC/hosted runners could both send IndexNow/Bing batches (duplicate external mutations, Bing quota) | `_fenced()` per site, before IndexNow and each Bing batch (c7d95cb) | tests/test_submit_fence.py: 3 tests, 2 fail on the old code |
| 3 | P1 | engine/equity.py `pull`, `due` | `equity_at` (success time) set after a rejected snapshot; failures recorded nothing | Rejected answers waited a week while the site looked refreshed; a failing 16-month report was re-sent every 10-minute tick | Attempt vs success split, bounded backoff (rejected 1/2/4 d, failed 6/12/24 h, cap 7 d) (0483384) | tests/test_equity_refresh.py |
| 4 | P1 | engine/recovery.py `site_evidence` | Equity was `known` whenever any current snapshot existed, however old | `prune_plan` treats a missing equity row as a true zero only while `known`: a months-old snapshot could back a destructive decision | `stale` after 21 days -> decision becomes `review` (0483384) | `test_an_old_current_snapshot_is_stale_evidence` |
| 5 | P2 | engine/traffic.py `pull` | Deleted `traffic_daily`/`bing_crawl` rows older than 540 days | Destroyed the only copy of Search Console history Google drops after 16 months | Keep (one row per site/engine/day; readers bound their windows) (0483384, fac1818) | `test_old_rows_are_kept_past_googles_16_months` |
| 6 | P2 | .github/workflows/* | Actions referenced by moving tags | A moved tag changes code that runs beside WP credentials, backup key, dashboard token | Pinned to the SHAs the tags resolve to today + Dependabot monthly (9c8e2ea) | tests/test_workflow_pins.py |
| 7 | P3 | engine/google.py `submit_sitemap` | No per-call fence | Idempotent PUT; a duplicate costs one call | Not changed (no measurable benefit) | - |

## Open, needs the owner or other repositories (not done here)

- Hosted runner rollout (docs/hosted-runner.md stages 1-4): repo secrets DASHBOARD_URL + ENGINE_TOKEN, backup key on
  the PC, first snapshot upload, `HOSTED_RUNNER=standby`, the 45-minute PC-off drill, then `runner_fencing=enforce`.
  RPO/RTO cannot be measured until standby runs; GitHub cron is best effort, so no scheduler timing is promised.
- Shared lock store (INDEX_ENGINE_LOCKS_URL/TOKEN, same as ACE_LOCKS_URL) and AEO taking the same lock: needs
  douphealth/aeo-optimization in this project. Until every writer takes it, keep INDEX_ENGINE_SHARED_LOCKS=observe.
- PC-only intervention folder -> durable shared storage: design depends on the lock store choice above.
- SHA-pinning in the sibling repositories.
- Model work (point-in-time feature snapshots, baseline benchmarks): modeleval.py already does out-of-time splits,
  cluster bootstrap and a two-pass promotion rule; no leakage defect was reproduced in this pass, so nothing changed.

## Performance

No hot path was changed. Measured here: unit suite 100.7 s before, 92.1 s after (noise; 15 tests added); selftest
16.4 s. Keeping traffic history adds about 6,600 rows a year across nine sites.
