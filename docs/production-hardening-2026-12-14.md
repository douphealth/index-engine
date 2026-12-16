# Production hardening — 2026-12-14

Base: main 63753b5. No credentials, website changes, autonomous mode switches or deployments are performed by this PR.

- A restored hosted job may only renew its original fence. Losing it is terminal for that job's state publication, even if the same runner ID can later acquire a lease. An authentication/transport failure in the initial lease probe is not a benign standby result.
- Snapshot publication requires a successful restore and canary, a tick that ran, and a renewed original fence. Cache save requires a successful snapshot.
- Claim publishing fails the scheduled health gate for missing configuration, empty inventories or partial data, after committing any valid partial updates. Public claims are checked for complete coverage, valid usage, and canonical URLs without credentials, queries or fragments.
- An explicit additive expected-publisher registry prevents first-run 404s from being interpreted as no spend. The AEO seed is its nine published domains observed on 2026-12-14. Set INDEX_ENGINE_COORD_EXPECTED on the PC and in repository variables to a JSON mapping of domain -> list of known sibling repository names; e.g. {"gearuptofit.com":["douphealth/amazon-optimization"]} only after confirming that sibling is meant to publish there. Invalid configuration is conservative. This is not a real-time shared quota service.
- Hosted execution can optionally provision scoped CF_ANALYTICS_TOKEN and paired DATAFORSEO_LOGIN/DATAFORSEO_PASSWORD environment secrets; configuration summary contains booleans only. Shared external interventions and revenue feeds are still not provisioned. Do not copy broadly scoped credentials. **Removed 16 Dec 2026: DataForSEO is forbidden; a DATAFORSEO_* secret now fails the hosted run.**
- Holdout results publish mature counts and per-arm missingness and worst-case ITT bounds. A randomized estimate is no longer ready for calibration if either arm's observed coverage is below 80% or the difference exceeds 10 percentage points. These are conservative proposed policy thresholds, not empirical portfolio optima. The existing observational fallback remains separately labelled.
- Counterfactual inference is bounded and batched, preserving the existing eligibility and action ordering. Predictions carry estimate_basis and causal=false; this does not implement a causal learner.

## Release gate

Run existing CI plus new production-hardening regressions. Confirm main-branch workflow permissions, configure DASHBOARD_URL and ENGINE_TOKEN securely, validate all expected domains are published. Provision encrypted backups and the hosted environment; test standby with PC off, then restore and handback. Require original-fence loss injection between restore and tick and between tick and snapshot; no stale snapshot must be published or cached. Enable fencing only after PC and hosted compatibility is proven.

Live WordPress CAS, shared intervention/revenue storage, full causal policy learning, dynamic inspection allocation, and PR #39 integration remain separate changes requiring live capability or additional regression evidence. Do not advertise configuration presence as connectivity or results. Rollback: revert this PR, keep hosted mode off/standby as appropriate, and never relabel a restored snapshot with a newly acquired fence.
