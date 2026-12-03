-- Dismiss and snooze for the recommendations that are not queue rows (the Actions page, public/actions.js): one row per
-- card key. 'dismissed' stays until the owner restores it; 'snoozed' hides the card until 'until'. An urgent card is
-- never hidden whatever its row says (public/actions-model.js). Written only by POST /api/action; the engine never reads it.
CREATE TABLE IF NOT EXISTS action_state (
  key        TEXT PRIMARY KEY,
  site       TEXT,
  status     TEXT NOT NULL CHECK (status IN ('dismissed', 'snoozed')),
  until      TEXT,
  note       TEXT,
  updated_at TEXT NOT NULL
);

-- A change here is a change to /api/state (migration 0007's version), so the other devices pick it up at their next poll.
CREATE TRIGGER IF NOT EXISTS sv_action_state_i AFTER INSERT ON action_state BEGIN UPDATE state_version SET n = n + 1 WHERE id = 1; END;
CREATE TRIGGER IF NOT EXISTS sv_action_state_u AFTER UPDATE ON action_state BEGIN UPDATE state_version SET n = n + 1 WHERE id = 1; END;
CREATE TRIGGER IF NOT EXISTS sv_action_state_d AFTER DELETE ON action_state BEGIN UPDATE state_version SET n = n + 1 WHERE id = 1; END;
