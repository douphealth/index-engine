-- One engine runner at a time, wherever it runs (the owner's PC, a hosted runner), with fencing; a shared quota ledger;
-- and an index of the encrypted state snapshots. docs/hosted-runner.md has the full contract.

-- The runner lease. One row per scope ('engine'). `fence` grows by one on every change of holder, never on a renewal,
-- so a request that carries an older fence comes from a runner that lost the lease (lib/runner.js).
CREATE TABLE IF NOT EXISTS runner_lease (
  scope       TEXT PRIMARY KEY,
  runner_id   TEXT NOT NULL,
  kind        TEXT NOT NULL,                 -- pc | hosted
  fence       INTEGER NOT NULL,
  acquired_at TEXT NOT NULL,
  renewed_at  TEXT NOT NULL,
  expires_at  TEXT NOT NULL
);

-- Every change of holder and every refused request, newest kept (lib/runner.js trims it), for the dashboard and audits.
CREATE TABLE IF NOT EXISTS runner_events (
  id        INTEGER PRIMARY KEY AUTOINCREMENT,
  at        TEXT NOT NULL,
  scope     TEXT NOT NULL,
  event     TEXT NOT NULL,                   -- acquired | took_over | released | refused | fence_rejected | fence_observed
  runner_id TEXT,
  kind      TEXT,
  fence     INTEGER,
  detail    TEXT
);
CREATE INDEX IF NOT EXISTS runner_events_at ON runner_events (at);

-- Commands: who claimed one under which fence, until when the claim holds, and how often it was tried.
ALTER TABLE commands ADD COLUMN claim_fence INTEGER;
ALTER TABLE commands ADD COLUMN lease_until TEXT;
ALTER TABLE commands ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0;

-- Quota shared by every runner of this engine: one row per (operation, property, day). Google's URL Inspection quota
-- is 2,000 a day per property; a runner reserves before it calls and settles what it used afterwards.
CREATE TABLE IF NOT EXISTS quota_ledger (
  op         TEXT NOT NULL,                  -- inspect
  property   TEXT NOT NULL,
  day        TEXT NOT NULL,                  -- the quota's own day (Pacific time for Google)
  used       INTEGER NOT NULL DEFAULT 0,     -- settled calls
  reserved   INTEGER NOT NULL DEFAULT 0,     -- open reservations
  external   INTEGER NOT NULL DEFAULT 0,     -- what sibling engines said they spent (portfolio-coord/1 usage)
  updated_at TEXT NOT NULL,
  PRIMARY KEY (op, property, day)
);
CREATE TABLE IF NOT EXISTS quota_reservations (
  id         TEXT PRIMARY KEY,               -- random, from the runner
  op         TEXT NOT NULL,
  property   TEXT NOT NULL,
  day        TEXT NOT NULL,
  runner_id  TEXT NOT NULL,
  fence      INTEGER,
  granted    INTEGER NOT NULL,
  used       INTEGER,
  status     TEXT NOT NULL,                  -- open | settled | expired
  counted    INTEGER NOT NULL DEFAULT 0,     -- 1 once added to quota_ledger.reserved (a retried reserve adds nothing)
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS quota_reservations_open ON quota_reservations (status, expires_at);

-- Encrypted state snapshots (engine/statebackup.py). The bytes are in KV under backup:<id>:<part>; the runner encrypts
-- them before upload, so the dashboard never holds a readable copy. `generation` grows with every snapshot a lease
-- holder takes, so a runner can tell a stale copy from the latest.
CREATE TABLE IF NOT EXISTS state_backups (
  id          TEXT PRIMARY KEY,
  generation  INTEGER NOT NULL,
  runner_id   TEXT NOT NULL,
  fence       INTEGER,
  created_at  TEXT NOT NULL,
  taken_at    TEXT NOT NULL,                 -- when the runner took the snapshot
  bytes       INTEGER NOT NULL,
  parts       INTEGER NOT NULL,
  sha256      TEXT NOT NULL,                 -- of the encrypted bytes
  status      TEXT NOT NULL                  -- uploading | complete
);
CREATE INDEX IF NOT EXISTS state_backups_gen ON state_backups (status, generation);
