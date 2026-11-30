import sqlite3
import unittest
from datetime import datetime, timedelta, timezone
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

    def test_one_failing_page_does_not_hold_up_the_sites_other_pages(self):
        """net-4: tenderatlas.shop's Greek pages answer 503 (Retry-After 3600) once its read cap is hit, while its other
        pages answer. The ones that answered go on and are acknowledged once; the failing one waits on its own (at least
        30 min, or its Retry-After), and the owner is not told the site stopped answering."""
        from collections import Counter
        from test_fresh_sitemap import BASE, ROOT, SITE, Resp, Server, urlset
        new = [BASE + f"/new{i}/" for i in range(10)]
        bad = BASE + "/tenders/gr/x/"
        store.set_meta(self.db, SITE, wp=False, base=BASE, sitemap_roots=[ROOT])
        body = urlset(*[(u, f"2026-11-30T1{i}:00:00+00:00") for i, u in enumerate(new)], (bad, "2026-11-30T05:00:00+00:00"))
        server, fetches = Server({ROOT: Resp(200, body, etag='"v1"')}), Counter()

        def fetch_page(url, rp):
            fetches[url] += 1
            if url == bad:
                return {"url": url, "status": 503, "hold": 3600, "error": "asked to come back later"}
            return {"url": url, "status": 200, "final_url": url}
        with patch.object(fresh, "get", server.get), patch.object(audit, "fetch_page", side_effect=fetch_page), \
                patch.object(audit, "save"):
            for _ in range(6):                    # an hour of 10-minute ticks
                changes = fresh.changed(self.db, [SITE])
                fresh.ingest(self.db, changes)
                fresh.acknowledge(self.db, changes)
            self.assertEqual({fetches[u] for u in new}, {1}, "a page that answered is fetched once")
            self.assertEqual(fetches[bad], 2, "the failing page waits its Retry-After (one try, done twice)")
            meta = store.get_meta(self.db, SITE)
            self.assertFalse(meta.get("fresh_failures"))
            # The daily audit's failed re-reads of the site also wait for that Retry-After (meta audit_back_at).
            back = datetime.fromisoformat(meta["audit_back_at"]) - datetime.now(timezone.utc)
            self.assertTrue(timedelta(minutes=50) < back <= timedelta(hours=1), back)
            self.assertEqual(self.db.execute("SELECT COUNT(*) FROM alerts WHERE kind='fresh_site_unreachable'").fetchone()[0], 0)
            self.assertEqual([x[0] for x in meta["fresh_retry"]], [bad])
            self.assertIsNone(meta.get("fresh_sitemap_pending"), "the sitemap state moved on for what was processed")
            # Once its wait is over it is offered again, and forgotten when it answers.
            self.db.execute("UPDATE site_meta SET data=json_set(data, '$.fresh_retry[0][4]', '2000-01-01T00:00:00+00:00') "
                            "WHERE site=?", (SITE,))
            fetches.clear()
            with patch.object(audit, "fetch_page", return_value={"url": bad, "status": 200, "final_url": bad}):
                changes = fresh.changed(self.db, [SITE])
                self.assertEqual([x[0] for x in changes[SITE]], [bad])
                self.assertEqual(fresh.ingest(self.db, changes), [bad])
            self.assertIsNone(store.get_meta(self.db, SITE).get("fresh_retry"))

    def test_a_wordpress_site_keeps_its_failing_post_after_the_watermark_moves(self):
        older, newer = 'https://example.test/older/', 'https://example.test/newer/'
        items = [(older, 'post', '2026-01-02T00:00:00+00:00', None), (newer, 'post', '2026-01-03T00:00:00+00:00', None)]
        with patch.object(audit, 'fetch_page', side_effect=lambda url, rp: {'status': 503 if url == older else 200}), \
                patch.object(audit, 'save'):
            changes = {self.site: list(items)}
            self.assertEqual(fresh.ingest(self.db, changes), [newer])
        fresh.acknowledge(self.db, changes)
        meta = store.get_meta(self.db, self.site)
        self.assertEqual(meta['fresh_watermark'], '2026-01-03T00:00:00+00:00')
        self.assertEqual([x[0] for x in meta['fresh_retry']], [older], 'the older post is not lost behind the watermark')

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
        # Since 30 Nov 2026 a failed answer is read again after an hour (config.AUDIT_RECHECK_FAILED_MINUTES), not at
        # once: a site that just failed gets time to recover.
        two_hours_ago = (datetime.now(timezone.utc) - timedelta(hours=2)).replace(microsecond=0).isoformat()
        for error, status, expected in [('Timeout', None, True), ('bot challenge', 403, True),
                                        (None, 503, True), (None, 429, True),
                                        (None, 404, False), (None, 200, False)]:
            for checked, due in ((two_hours_ago, expected), (now_iso(), False)):
                with self.subTest(error=error, status=status, checked=checked):
                    self.db.execute('UPDATE audits SET error=?, status=?, checked_at=?, lastmod_at_check=? WHERE url=?',
                                    (error, status, checked, self.old, self.url))
                    self.db.execute('UPDATE urls SET lastmod=? WHERE url=?', (self.old, self.url))
                    self.assertEqual(bool(audit.due_rows(self.db, [self.site]).get(self.site)), due)


if __name__ == '__main__':
    unittest.main()
