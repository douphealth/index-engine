# Runner lease v1 (one engine runner at a time)

Implemented by `dashboard/lib/runner.js` (authority) and `engine/runner.py` (client). Tests:
`dashboard/tests/runner-lease.test.cjs`, `tests/test_runner_lease.py`, `tests/e2e_hosted_runner.py`.

- **Authority.** One row per scope (`engine`) in the dashboard's D1 (`runner_lease`). Every decision is one SQL
  statement (an upsert with a `WHERE`), so two runners asking at once cannot both win.
- **API.** `POST /api/engine/lease` with the engine token: `{action: acquire|renew|release, runner_id, kind: pc|hosted,
  fence, ttl_s}`. Acquire answers `200 {lease: {fence, expires_at, ...}, primary}` or `409 {holder, why}`.
- **Fence.** Grows by one each time the holder changes or a lapsed lease is taken again; never on a renewal. Every
  engine write sends `X-Runner-Id` and `X-Runner-Fence`. With `runner_fencing: enforce` a write whose fence is not the
  live holder's is refused (`409 fenced`); with `observe` (default) it is recorded in `runner_events`.
- **Who may take it.** `runner_hosted` (owner setting): `off` = hosted runners are refused; `standby` = the PC is
  primary; `primary` = the hosted runner is primary. A primary takes an expired lease at once. A standby takes an
  expired lease from a runner of its own kind at once, from the primary only after 30 minutes without a renewal.
  Nobody takes a live lease.
- **TTL.** 15 minutes (max 30), renewed every third. The client's local deadline is the expiry minus 90 seconds, so a
  runner that cannot renew stops writing before the dashboard can give the lease away.
- **Client gate.** `runner.writes_blocked()` closes WordPress changes, submissions and URL inspections when the lease
  was refused, lost, or not renewed in time. A PC with no lease system (no dashboard, or one without this API) keeps
  working only while the owner's last known `runner_hosted` is `off`. A hosted runner never works without the lease.
- **Commands.** A claim records `picked_by`, `claim_fence`, `lease_until` (extended by renewals) and `attempts`. A
  lapsed claim returns to pending once (two attempts in all), then fails. Only the claimant under its fence closes it.
- **Quota.** `POST /api/engine/quota` reserves calls per (op, property, day) under a limit, net of sibling usage
  (`external`); unsettled reservations expire as fully used.
