-- Per-site autonomy windows, the alert lifecycle, the engine heartbeat, idempotent command claims and cheap polling.

-- Cleanups that touch sections only the owner may remove (sources, disclaimers, safety notes...). The engine never
-- applies them on its own, so they stay out of the Autonomous-mode work list (functions/api/engine/state.js).
ALTER TABLE cleanup_proposals ADD COLUMN owner_only INTEGER NOT NULL DEFAULT 0;

-- Was a change made by Autonomous mode / the link autopilot (1) or after the owner's approval (0)? NULL: not known
-- (applied before this column existed). Set when the engine reports 'applied' (functions/api/engine/{link,cleanup}.js).
ALTER TABLE link_proposals ADD COLUMN auto INTEGER;
ALTER TABLE cleanup_proposals ADD COLUMN auto INTEGER;

-- Alerts close by themselves when the engine sees the problem has cleared.
ALTER TABLE alerts ADD COLUMN resolved_at TEXT;
ALTER TABLE alerts ADD COLUMN resolved_reason TEXT;
CREATE INDEX IF NOT EXISTS alerts_inbox ON alerts (acked, resolved_at, severity, at);

-- One row per engine heartbeat (kept 14 days) for the uptime strip on the Runs page.
CREATE TABLE IF NOT EXISTS heartbeats (
  at      TEXT NOT NULL,
  outcome TEXT,                              -- the last tick's outcome: idle | fresh | run | locked | error ...
  busy    INTEGER NOT NULL DEFAULT 0         -- 1 while a run holds the PC's lock
);
CREATE INDEX IF NOT EXISTS heartbeats_at ON heartbeats (at);

-- Which PC claimed a command, so a retried claim from the same PC is not refused. The status index keeps the sweep
-- and the engine's pull (every tick) from reading the whole command history.
ALTER TABLE commands ADD COLUMN picked_by TEXT;
CREATE INDEX IF NOT EXISTS commands_status ON commands (status);

-- The activity feed reads changes by time.
CREATE INDEX IF NOT EXISTS runs_started ON runs (started_at);
CREATE INDEX IF NOT EXISTS link_proposals_applied ON link_proposals (applied_at);
CREATE INDEX IF NOT EXISTS cleanup_proposals_applied ON cleanup_proposals (applied_at);
CREATE INDEX IF NOT EXISTS prune_proposals_applied ON prune_proposals (applied_at);

-- A version number for everything /api/state returns. Every insert, update or delete in those tables adds one (the
-- triggers below), so a poll compares one row instead of reading every table: /api/state answers an unchanged poll
-- with an empty 304 and /api/status costs a few row reads. The engine's heartbeat (settings engine_last_seen and
-- engine_health) is not part of it. counts caches /api/status's counts for version counts_n.
CREATE TABLE IF NOT EXISTS state_version (
  id       INTEGER PRIMARY KEY CHECK (id = 1),
  n        INTEGER NOT NULL DEFAULT 0,
  epoch    TEXT NOT NULL,
  counts_n INTEGER,
  counts   TEXT
);
INSERT OR IGNORE INTO state_version (id, n, epoch) VALUES (1, 0, lower(hex(randomblob(8))));

CREATE TRIGGER IF NOT EXISTS sv_settings_i AFTER INSERT ON settings
  WHEN NEW.key NOT IN ('engine_last_seen', 'engine_health', 'notify_state')
  BEGIN UPDATE state_version SET n = n + 1 WHERE id = 1; END;
CREATE TRIGGER IF NOT EXISTS sv_settings_u AFTER UPDATE ON settings
  WHEN NEW.key NOT IN ('engine_last_seen', 'engine_health', 'notify_state')
  BEGIN UPDATE state_version SET n = n + 1 WHERE id = 1; END;
CREATE TRIGGER IF NOT EXISTS sv_settings_d AFTER DELETE ON settings
  WHEN OLD.key NOT IN ('engine_last_seen', 'engine_health', 'notify_state')
  BEGIN UPDATE state_version SET n = n + 1 WHERE id = 1; END;

CREATE TRIGGER IF NOT EXISTS sv_url_state_i AFTER INSERT ON url_state BEGIN UPDATE state_version SET n = n + 1 WHERE id = 1; END;
CREATE TRIGGER IF NOT EXISTS sv_url_state_u AFTER UPDATE ON url_state BEGIN UPDATE state_version SET n = n + 1 WHERE id = 1; END;
CREATE TRIGGER IF NOT EXISTS sv_url_state_d AFTER DELETE ON url_state BEGIN UPDATE state_version SET n = n + 1 WHERE id = 1; END;

CREATE TRIGGER IF NOT EXISTS sv_fixes_i AFTER INSERT ON fixes BEGIN UPDATE state_version SET n = n + 1 WHERE id = 1; END;
CREATE TRIGGER IF NOT EXISTS sv_fixes_u AFTER UPDATE ON fixes BEGIN UPDATE state_version SET n = n + 1 WHERE id = 1; END;
CREATE TRIGGER IF NOT EXISTS sv_fixes_d AFTER DELETE ON fixes BEGIN UPDATE state_version SET n = n + 1 WHERE id = 1; END;

CREATE TRIGGER IF NOT EXISTS sv_commands_i AFTER INSERT ON commands BEGIN UPDATE state_version SET n = n + 1 WHERE id = 1; END;
CREATE TRIGGER IF NOT EXISTS sv_commands_u AFTER UPDATE ON commands BEGIN UPDATE state_version SET n = n + 1 WHERE id = 1; END;
CREATE TRIGGER IF NOT EXISTS sv_commands_d AFTER DELETE ON commands BEGIN UPDATE state_version SET n = n + 1 WHERE id = 1; END;

CREATE TRIGGER IF NOT EXISTS sv_runs_i AFTER INSERT ON runs BEGIN UPDATE state_version SET n = n + 1 WHERE id = 1; END;
CREATE TRIGGER IF NOT EXISTS sv_runs_u AFTER UPDATE ON runs BEGIN UPDATE state_version SET n = n + 1 WHERE id = 1; END;
CREATE TRIGGER IF NOT EXISTS sv_runs_d AFTER DELETE ON runs BEGIN UPDATE state_version SET n = n + 1 WHERE id = 1; END;

CREATE TRIGGER IF NOT EXISTS sv_alerts_i AFTER INSERT ON alerts BEGIN UPDATE state_version SET n = n + 1 WHERE id = 1; END;
CREATE TRIGGER IF NOT EXISTS sv_alerts_u AFTER UPDATE ON alerts BEGIN UPDATE state_version SET n = n + 1 WHERE id = 1; END;
CREATE TRIGGER IF NOT EXISTS sv_alerts_d AFTER DELETE ON alerts BEGIN UPDATE state_version SET n = n + 1 WHERE id = 1; END;

CREATE TRIGGER IF NOT EXISTS sv_links_i AFTER INSERT ON link_proposals BEGIN UPDATE state_version SET n = n + 1 WHERE id = 1; END;
CREATE TRIGGER IF NOT EXISTS sv_links_u AFTER UPDATE ON link_proposals BEGIN UPDATE state_version SET n = n + 1 WHERE id = 1; END;
CREATE TRIGGER IF NOT EXISTS sv_links_d AFTER DELETE ON link_proposals BEGIN UPDATE state_version SET n = n + 1 WHERE id = 1; END;

CREATE TRIGGER IF NOT EXISTS sv_cleanups_i AFTER INSERT ON cleanup_proposals BEGIN UPDATE state_version SET n = n + 1 WHERE id = 1; END;
CREATE TRIGGER IF NOT EXISTS sv_cleanups_u AFTER UPDATE ON cleanup_proposals BEGIN UPDATE state_version SET n = n + 1 WHERE id = 1; END;
CREATE TRIGGER IF NOT EXISTS sv_cleanups_d AFTER DELETE ON cleanup_proposals BEGIN UPDATE state_version SET n = n + 1 WHERE id = 1; END;

CREATE TRIGGER IF NOT EXISTS sv_prunes_i AFTER INSERT ON prune_proposals BEGIN UPDATE state_version SET n = n + 1 WHERE id = 1; END;
CREATE TRIGGER IF NOT EXISTS sv_prunes_u AFTER UPDATE ON prune_proposals BEGIN UPDATE state_version SET n = n + 1 WHERE id = 1; END;
CREATE TRIGGER IF NOT EXISTS sv_prunes_d AFTER DELETE ON prune_proposals BEGIN UPDATE state_version SET n = n + 1 WHERE id = 1; END;
