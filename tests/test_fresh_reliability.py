import sqlite3
import unittest
from unittest.mock import patch

from engine import audit, fresh, store
from engine.util import now_iso


class FreshReliabilityTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.db.executescript(store.SCHEMA)
        for migration in store.MIGRATIONS:
            self.db.execute(migration)
        self.site = 'example.test'
        self.url = 'https://example.test/post/'
        self.old = '2026-01-01T00:00:00+00:00'
        self.changed = '2026-01-02T00:00:00+00:00'
        store.set_meta(self.db, self.site, wp=True, fresh_watermark=self.old)
        self.db.execute('INSERT INTO urls(url, site, in_wp, lastmod) VALUES(?,?,1,?)',
                        (self.url, self.site, self.old))
        self.db.execute('INSERT INTO audits(url, status, title, checked_at, lastmod_at_check) VALUES(?,?,?,?,?)',
                        (self.url, 200, 'previous audit', now_iso(), self.old))
        self.db.commit()
        self.changes = {self.site: [(self.url, 'post', self.changed, None)]}
        self.sleeps = []
        for name, value in (('_sleep', self.sleeps.append), ('log', lambda *a, **k: None)):
            p = patch.object(fresh, name, value)
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        self.db.close()

    def test_transient_fetch_failure_drops_the_site_and_preserves_audit_and_watermark(self):
        for rec in ({'status': None, 'error': 'Timeout'},
                    {'status': 503, 'error': None},
                    {'status': 429, 'error': None},
                    {'status': 403, 'error': 'bot challenge'},
                    {'status': 200, 'error': 'parse: invalid'}):
            with self.subTest(rec=rec), patch.object(audit, 'fetch_page', return_value=rec) as fetch:
                changes = {self.site: list(self.changes[self.site])}
                self.assertEqual(fresh.ingest(self.db, changes), [])          # no exception escapes
                self.assertEqual(changes, {}, 'the failed site is removed from the changes in place')
                self.assertEqual(fetch.call_count, 2, 'one more try before giving up')
                fresh.acknowledge(self.db, changes)
                row = self.db.execute('SELECT status, title FROM audits WHERE url=?', (self.url,)).fetchone()
                self.assertEqual((row['status'], row['title']), (200, 'previous audit'))
                self.assertEqual(store.get_meta(self.db, self.site)['fresh_watermark'], self.old)
                self.assertEqual(len(audit.due_rows(self.db, [self.site])[self.site]), 1)
        self.assertTrue(all(5 <= s <= 10 for s in self.sleeps), self.sleeps)

    def test_one_unreachable_site_does_not_hold_up_the_others(self):
        store.set_meta(self.db, 'b.test', wp=True, fresh_watermark=self.old)
        good = 'https://b.test/new-post/'
        changes = {self.site: [(self.url, 'post', self.changed, None)], 'b.test': [(good, 'post', self.changed, None)]}

        def fetch(url, rp):
            if url == self.url:
                return {'status': None, 'error': 'ConnectTimeout'}
            return {'status': 200, 'error': None, 'url': url}

        with patch.object(audit, 'fetch_page', side_effect=fetch), patch.object(audit, 'save') as save:
            self.assertEqual(fresh.ingest(self.db, changes), [good])
        self.assertEqual(list(changes), ['b.test'])
        self.assertEqual(save.call_count, 1)
        fresh.acknowledge(self.db, changes)
        self.assertEqual(store.get_meta(self.db, 'b.test')['fresh_watermark'], self.changed)
        self.assertEqual(store.get_meta(self.db, self.site)['fresh_watermark'], self.old)

    def test_a_page_that_answers_on_the_second_try_is_processed(self):
        answers = iter([{'status': 502, 'error': None}, {'status': 200, 'error': None}])
        with patch.object(audit, 'fetch_page', side_effect=lambda url, rp: next(answers)), patch.object(audit, 'save'):
            changes = {self.site: list(self.changes[self.site])}
            self.assertEqual(fresh.ingest(self.db, changes), [self.url])
        self.assertIn(self.site, changes)

    def test_six_failed_ticks_in_a_row_raise_one_alert_and_a_success_resets_the_count(self):
        with patch.object(audit, 'fetch_page', return_value={'status': 503, 'error': None}):
            for tick in range(1, 8):
                fresh.ingest(self.db, {self.site: list(self.changes[self.site])})
                n = self.db.execute("SELECT COUNT(*) FROM alerts WHERE kind='fresh_site_unreachable'").fetchone()[0]
                self.assertEqual(n, 0 if tick < 6 else 1, tick)
        self.assertEqual(store.get_meta(self.db, self.site)['fresh_failures'], 7)
        msg = self.db.execute("SELECT site, severity, message FROM alerts WHERE kind='fresh_site_unreachable'").fetchone()
        self.assertEqual((msg['site'], msg['severity']), (self.site, 'warn'))
        self.assertIn('has not answered the fresh check for an hour', msg['message'])
        with patch.object(audit, 'fetch_page', return_value={'status': 200, 'error': None}), patch.object(audit, 'save'):
            fresh.ingest(self.db, {self.site: list(self.changes[self.site])})
        self.assertEqual(store.get_meta(self.db, self.site)['fresh_failures'], 0)

    def test_database_errors_still_raise(self):
        self.db.execute('DROP TABLE urls')
        with patch.object(audit, 'fetch_page', return_value={'status': 200, 'error': None}):
            with self.assertRaises(sqlite3.OperationalError):
                fresh.ingest(self.db, {self.site: list(self.changes[self.site])})

    def test_success_and_permanent_404_are_processed(self):
        for status in (200, 404):
            with self.subTest(status=status), patch.object(audit, 'fetch_page', return_value={'status': status, 'error': None}), \
                    patch.object(audit, 'save') as save:
                self.assertEqual(fresh.ingest(self.db, self.changes), [self.url])
                save.assert_called_once()
        fresh.acknowledge(self.db, self.changes)
        self.assertEqual(store.get_meta(self.db, self.site)['fresh_watermark'], self.changed)

    def test_failed_daily_audits_remain_due_even_when_fresh(self):
        for error, status, expected in [('Timeout', None, True), ('bot challenge', 403, True),
                                        (None, 503, True), (None, 429, True),
                                        (None, 404, False), (None, 200, False)]:
            with self.subTest(error=error, status=status):
                self.db.execute('UPDATE audits SET error=?, status=?, checked_at=?, lastmod_at_check=? WHERE url=?',
                                (error, status, now_iso(), self.old, self.url))
                self.db.execute('UPDATE urls SET lastmod=? WHERE url=?', (self.old, self.url))
                self.assertEqual(bool(audit.due_rows(self.db, [self.site]).get(self.site)), expected)


if __name__ == '__main__':
    unittest.main()
