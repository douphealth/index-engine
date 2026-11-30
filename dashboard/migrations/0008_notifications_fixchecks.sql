-- Phone notifications from the Worker's watchdog (a cron every 15 minutes, worker-entry.js) and fixes that close
-- themselves once the engine's data shows the problem is gone.

-- Phones (browsers) that asked for Web Push. The push carries no text: the service worker fetches /api/notifications.
-- A subscription the push service reports gone (404/410), or that failed 10 times in a row, is deleted.
CREATE TABLE IF NOT EXISTS push_subscriptions (
  endpoint   TEXT PRIMARY KEY,
  p256dh     TEXT NOT NULL,
  auth       TEXT NOT NULL,
  label      TEXT,
  created_at TEXT NOT NULL,
  last_ok_at TEXT,
  fail_count INTEGER NOT NULL DEFAULT 0
);

-- Every notification the watchdog decided to send (kept 30 days). dedupe_key makes each one go out once, even when
-- two cron runs overlap or the watchdog's own state (settings notify_state) was lost.
-- kind: engine_silent | engine_back | daily_run_missing | run_failed | high_alerts | digest | test
-- channels: where it went, e.g. 'push:2,ntfy' ('' when no phone and no ntfy topic is set up).
CREATE TABLE IF NOT EXISTS notifications (
  id         INTEGER PRIMARY KEY,
  at         TEXT NOT NULL,
  kind       TEXT NOT NULL,
  severity   TEXT NOT NULL,
  title      TEXT NOT NULL,
  body       TEXT,
  url        TEXT,
  dedupe_key TEXT UNIQUE,
  sent_at    TEXT,
  channels   TEXT
);
CREATE INDEX IF NOT EXISTS notifications_at ON notifications (at);

-- A machine-checkable condition per fix (lib/fixcheck.js): {site, expect: {conflicts: 0}} reads the summary,
-- {url, expect: {in_sitemap: 0}} reads the site's URL table. After 2 passes in a row the watchdog marks the fix done
-- with verified_at and verified_note; a fail resets check_passes. It only reads the engine's data: nothing on any site
-- changes. A fix the owner reopens after it was verified is left to the owner.
ALTER TABLE fixes ADD COLUMN check_json TEXT;
ALTER TABLE fixes ADD COLUMN verified_at TEXT;
ALTER TABLE fixes ADD COLUMN verified_note TEXT;
ALTER TABLE fixes ADD COLUMN check_passes INTEGER NOT NULL DEFAULT 0;

UPDATE fixes SET check_json = '{"site":"mysticaldigits.com","expect":{"conflicts":0}}' WHERE id = 'md-3-noindex-in-sitemap';
UPDATE fixes SET check_json = '{"site":"frenchyfab.com","expect":{"conflicts":0}}' WHERE id = 'ff-redirect-tag-author';
UPDATE fixes SET check_json = '{"url":"https://micegoneguide.com/rodent-proofing-for-new-constructions/","expect":{"in_sitemap":0}}'
  WHERE id = 'mgg-rodent-proofing-consolidation';
UPDATE fixes SET check_json = '{"url":"https://efficientgptprompts.com/shop/","expect":{"in_sitemap":0}}' WHERE id = 'egp-shop-noindex';
-- gutf-stale-origin-sitemap (a cache purge on gearuptofit.com) has no check: it stays the owner's to close.
