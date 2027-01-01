# Running the engine without the PC: hosted runner, runner lease, shared claims

Until this change the engine ran only on the owner's Windows PC (Task Scheduler, `indexengine.py tick` every 10
minutes). With the PC off, nothing ran: queued dashboard commands waited (and expired after a day), no URL was
inspected or submitted, and the dashboard watchdog could only report the silence. The sibling engines could not see
what this engine did either. On 2026-12-11 AEO Optimization's coordination reports
(`douphealth/aeo-optimization` `data/coord/report/<site>.json`) listed `douphealth/index-engine` as `unknown` for
bing, indexnow, inspect and edit on all nine sites, because AEO reads `data/coord/<site>.json` from this repository
and the file did not exist.

This page is the design, the staged migration and the rollback. The lease contract is in
`contracts/runner-lease.v1.md`; the claim format in `contracts/portfolio-coord.v1.schema.json`.

## What runs where

```
owner's PC (Task Scheduler, 10 min)           GitHub Actions on this public repo (10 min, free)
  indexengine.py tick                           .github/workflows/hosted-runner.yml (off until HOSTED_RUNNER is set)
    takes the runner lease ───────┐   ┌───────── indexengine.py lease (probe) → restore state → canary → tick
                                  ▼   ▼
                 dashboard Worker (Cloudflare): runner_lease (D1) ── one holder, a fence per holder
                   every engine write carries X-Runner-Id / X-Runner-Fence (observe | enforce)
                   commands: claim lease, retry once, closed only by the claimant
                   quota_ledger: URL Inspection reservations shared by both runners (+ siblings' usage)
                   state_backups: AES-256-GCM snapshots of the engine database (ciphertext only)
                   coord:<site>: this engine's portfolio-coord/1 claims
                                  │
          .github/workflows/coord-publish.yml (hourly) → data/coord/<site>.json on main → read by the siblings
```

## Guarantees and how each is tested

| Property | Mechanism | Test |
|---|---|---|
| Never two runners at once | One-statement upsert on `runner_lease`; nobody takes a live lease | `runner-lease.test.cjs` "concurrent acquires", E2E 1–4 |
| A runner that lost the lease stops writing | Local deadline = expiry − 90 s; a refused renewal closes the gate; `changes_allowed`, submit and inspections ask `runner.writes_blocked()` | `test_runner_lease.py` LossTests, GateTests; E2E 4 |
| A stale runner's writes are refused | Middleware checks the fence on every engine write (`enforce`) or records it (`observe`, default) | `runner-lease.test.cjs` "fencing"; E2E 4 |
| PC outage → fallback | Standby (hosted) takes the lease only after 30 min without a PC renewal | `runner-lease.test.cjs` "PC outage"; E2E 3 |
| No duplicate command runs | Atomic claim with fence; reclaim only by the same runner within 2 min; close only by claimant | `runner-lease.test.cjs` "duplicate claims"; E2E 5 |
| Dead runner's command is retried, not lost | `lease_until` lapses → pending once (2 attempts), then failed | "a claim whose runner died"; E2E 6 |
| Inspection quota is not double-spent | Reservations in `quota_ledger`, net of siblings' published usage; unsettled grants expire as used | quota tests; `InspectQuotaTests`; E2E 7 |
| State survives the machine | Encrypted snapshot, hash-checked, integrity-checked before replacing anything; `.pre-restore` kept | `test_statebackup.py`; E2E 8 |
| No replay after restoring old state | A snapshot older than 1 h holds submissions and site changes for 24 h | `test_an_old_snapshot_holds_...` |
| Handoff never acts on uncertain state | Every snapshot records the runner and fence it was taken under; the lease grant names the previous holder. State is trusted only when it is that holder's last word (same runner and fence, taken after its last renewal, fences consecutive). Otherwise, or when the dashboard cannot be read, 24 h quiet. A quiet period is carried inside later snapshots | `test_statebackup.py` Continuity, Handoff; E2E 3 |
| PC handback without a manual restore | When the PC takes the lease back from a hosted job it installs that job's last snapshot if it is continuous and newer, else keeps its database and goes quiet | `test_pc_handback_...` |
| Snapshots keep up with a late scheduler | The hosted job uploads whenever the dashboard's newest snapshot is an hour old (no clock window), still under its own lease and fence, then releases | workflow; `test_upload_due_...`; `KeepLeaseTests` |
| Shared quota fails closed | When another runner may spend the quota (`runner_hosted` standby/primary, or a hosted job), an unreachable ledger grants 0 inspections; a single PC keeps its local count. Fresh-page inspections (`only_urls`) count the siblings' spend too; a sibling whose file is unreadable, foreign (`repo` mismatch) or older than 7 days holds back 100 calls instead of counting as zero | `LedgerFailClosedTests`; `test_portfolio_coord.py` |
| Fence at the WordPress write boundary | `WPClient.update` refuses (nothing saved) when this runner lost its lease, before and right after the shared-lock check | `test_a_runner_that_lost_its_lease_saves_nothing` |
| Lease covers the whole hosted job | 30-minute lease for restore and canary; the tick renews it; the snapshot step takes it again and records the fence it really holds | workflow; `LeaseCommandTests` |
| Hosted job never starts from nothing | The workflow stops when no snapshot exists (a fresh database would resubmit every URL) | workflow step "Install the newest state" |
| Siblings see this engine | portfolio-coord/1 export, read by AEO's own `parse_coord` | `test_portfolio_coord.py`; E2E 9 (AEO parser) |
| Siblings' inspections are not repeated | Skip a URL a sibling inspected ≤ 7 days ago while our own reading is ≤ 14 days old | `test_portfolio_coord.py` Import |

Everything is backward compatible: an engine from before this change sends no fence and is accepted in `observe`
mode; an engine with this change talking to an older dashboard gets 404 from the lease API and keeps working as the
only runner while `runner_hosted` is `off`.

## Staged migration (each stage needs the owner's go-ahead; none is automatic)

**Stage 0: merge.** The dashboard deploys (migration 0011) and the PC adopts the code after its own tests. Nothing
changes in behaviour: the PC takes the lease each tick, fencing observes. Check: `GET /api/runner` (signed in) shows
the PC holding the lease, and the PC's ticks keep their usual outcomes.

**Stage 1: publish the claims (fixes AEO's blind spot).** Add two repository secrets (Settings → Secrets and
variables → Actions): `DASHBOARD_URL` and `ENGINE_TOKEN` (the values in `Index-Engine-Dashboard.json`). Run "Publish
coordination claims" once by hand. Check: `data/coord/<site>.json` appears on main, and AEO's next coordination
report shows `douphealth/index-engine` with `state: ok` instead of `none`. Do this only after the PC runs this
version: an older engine would treat each data commit as a code update.
Until both secrets exist the hourly run ends green with a "Not set up" notice; one without the other is a red run.
Rollback: delete both secrets (the workflow then does nothing) and, if wanted, `data/coord/`.

**Stage 2: state snapshots.** On the PC: `pip install cryptography`, then
`python indexengine.py backup --new-key` (creates `D:\Claude\SEO-Setup\Index-Engine-Backup-Key.txt`; keep a copy
somewhere safe: without it no snapshot can be read) and `python indexengine.py backup --upload`. After that the PC
uploads one snapshot after each daily run. Check: `GET /api/runner` lists generation 1.
Rollback: delete the key file (backups stop); snapshots expire by retention (7 kept).

**Stage 3: hosted standby (the PC's monitored fallback).** Create the environment `hosted-runner` (Settings →
Environments; deployment branch: main only; no required reviewers, or scheduled runs would wait) with secrets
`GSC_BING` (the content of `GSC-Bing.txt`), `DASHBOARD_URL`, `ENGINE_TOKEN`, `INDEX_ENGINE_BACKUP_KEY` (the key file's
line), optionally `INDEXNOW_KEYS_JSON` and `WP_CREDENTIALS_JSON` (`{"site.com": "<that site's credentials.txt>"}`;
without it the hosted runner measures and submits but changes no WordPress page). Then set the repository variable
`HOSTED_RUNNER=standby` and the dashboard setting `runner_hosted` to `standby`.
Drill (recommended before relying on it): disable the PC's scheduled task for 45 minutes. Expected: a hosted job takes
the lease 30–40 minutes after the PC's last tick (`runner_events`: `took_over`), runs ticks, and when the task is
re-enabled the PC waits until the current hosted job ends, then takes the lease back and installs the hosted
runner's last snapshot by itself (ticks-YYYYMMDD.txt: "state handback: ..."). If that snapshot is not the hosted
runner's last word the PC keeps its own database and holds submissions and site changes for 24 hours instead.
Rollback: set `HOSTED_RUNNER` to anything else (jobs are skipped) and `runner_hosted` to `off`.

**Stage 4: enforce fencing.** Once every runner sends fences (the PC's heartbeat shows this version), set
`runner_fencing` to `enforce`. Rollback: set it back to `observe`.

**Stage 5 (optional): hosted primary.** `HOSTED_RUNNER=primary` and `runner_hosted=primary`; the PC becomes the
fallback, taking over after 30 minutes without a hosted renewal. Rollback: both back to `standby`.

## Costs

- GitHub-hosted standard runners are free in public repositories
  ([GitHub docs](https://docs.github.com/en/billing/concepts/product-billing/github-actions), checked 2026-12-11).
  The Actions cache (10 GB per repository) holds the encrypted state between jobs.
- Cloudflare: per PC tick two D1 writes for the lease (~300 a day); per daily run one snapshot (KV writes = parts, a
  part per 12 MB); claims at most every 6 hours per changed site. Within the free tier's daily limits (D1 100,000 rows
  written, KV 1,000 writes) unless the account already uses most of them: not verified from here.

## Known limits (residual risks)

- **Public logs.** This repository is public, so its Actions logs are. The hosted job writes the engine's output to
  a file and the dashboard only; secrets are masked by GitHub. A future step that echoes engine output would leak site
  data: keep the pattern.
- **Scheduled workflows** can start late at busy times, and GitHub disables them after 60 days without repository
  activity. The coord-publish commits keep the repository active; the dashboard watchdog still reports a silent engine.
- **Interventions folder.** `Index-Engine-Interventions` (owner/Claude change records, file leases) lives on the PC.
  The hosted runner starts with an empty one, so its 72-hour cooldown sees others' changes only through WordPress
  saves (`post_saves`), not through records. Hand-made changes recorded only in that folder are invisible to it.
- **Firewalls.** A site's firewall may treat GitHub's IP ranges differently from the PC. AEO and Amazon Optimization
  already read and write these WordPress sites from GitHub Actions (aeo `docs/coordination.md`), so it is likely but
  not verified for this engine's writes: the first standby period shows it in the run logs.
- **Clock.** Lease times come from the Worker's clock; the client's 90-second margin covers skew and latency.
- **State age (RPO).** After a PC failure the hosted runner starts from the newest snapshot: the PC's last daily
  run (up to 24 h old) or the hosted cache. That handoff is never continuous (the PC kept ticking after its daily
  snapshot), so the first hosted day is quiet: measurements and inspections continue, submissions and site changes
  wait. Hosted job to hosted job is continuous through the Actions cache (RPO: none). Hosted to PC is continuous when
  the hosted runner's hourly upload was its last job's (RPO up to an hour otherwise, then quiet). RTO: 30–40 minutes
  (the standby grace plus the scheduler's delay). Not yet measured in production.
- **Cross-engine write locks.** The owner chose amazon-optimization's lock protocol (`ace/locks.py`) as the one
  authority (2026-12-11); draft PR #13 (AXIOM refs) is superseded. `engine/sharedlocks.py` speaks it byte for byte
  (CI runs it against ACE's own `Locker`), and every `WPClient.update` takes the page's lock first. It is inert until a
  store is configured: `INDEX_ENGINE_LOCKS_URL` + `INDEX_ENGINE_LOCKS_TOKEN` (the hosted runner's secrets of the same
  names) or the PC file `Index-Engine-Locks.txt` (`<github://owner/repo@branch> <token>`), using the SAME store as
  ACE's `ACE_LOCKS_URL`, with a fine-grained token that can write only that branch. `INDEX_ENGINE_SHARED_LOCKS`
  defaults to `observe` (logs what it would refuse, never blocks); `enforce` refuses a page another engine holds and
  fails closed when the store is down. AEO does not take these locks yet: it still sees our edits only through the
  published claims and WordPress saves.
- **Actions pinning.** The workflows use GitHub's own actions by major tag (`actions/checkout@v4` and the like), no
  third-party actions. Pinning them to commit SHAs is a later hardening step.
