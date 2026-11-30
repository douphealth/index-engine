"""Evidence dates must be the original observations, never the upload time; the summary carries each site's setup
gaps and the time of the last real full run."""
import json
import os
import sqlite3
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

from engine import config, publish, store


class PublishEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = store.connect(Path(self.tmp.name) / 'state.db')
        self.site, self.url = 'example.com', 'https://example.com/page/'
        self.db.execute('INSERT INTO urls(url,site,kind,in_sitemap) VALUES(?,?,?,?)', (self.url, self.site, 'post', 1))
        self.db.execute('INSERT INTO triage(url,site,bucket,value) VALUES(?,?,?,?)', (self.url, self.site, 'INDEXED', 10))
        self.results = {self.site: {'meta': {}, 'snapshot': {'total': 1, 'bing_earners': 0}, 'counts': {'INDEXED': 1},
                                  'diagnosis': [], 'plan': [], 'dups': {}, 'manual': []}}

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def exported(self):
        _, tables, _ = publish.build(self.db, self.results, '2026-10-30T12:00:00Z')
        table = tables[self.site]
        return dict(zip(table['cols'], table['rows'][0]))

    def test_missing_evidence_remains_missing_even_when_bucket_is_indexed(self):
        row = self.exported()
        self.assertEqual(row['bucket'], 'INDEXED')
        for key in ('checked_at', 'inspected_at', 'google_verdict', 'gsc_clicks', 'bing_clicks', 'linked_at'):
            self.assertEqual(row[key], '')

    def test_upload_does_not_replace_observation_dates(self):
        self.db.execute('INSERT INTO audits(url,checked_at,status,canonical,robots_google) VALUES(?,?,?,?,?)',
                        (self.url, '2026-10-20T08:00:00Z', 200, self.url, 1))
        self.db.execute('INSERT INTO gsc(url,inspected_at,verdict,coverage,error) VALUES(?,?,?,?,?)',
                        (self.url, '2026-10-21T09:00:00Z', 'PASS', 'Submitted and indexed', 'HTTP 503'))
        row = self.exported()
        self.assertEqual(row['checked_at'], '2026-10-20T08:00:00Z')
        self.assertEqual(row['inspected_at'], '2026-10-21T09:00:00Z')
        self.assertEqual(row['google_error'], 'HTTP 503')
        self.assertEqual(row['http_status'], 200)

    def test_unconnected_source_is_not_reported_as_zero_clicks(self):
        self.db.execute('INSERT INTO perf(url,site,bing_clicks,bing_at) VALUES(?,?,?,?)',
                        (self.url, self.site, 7, '2026-10-28T08:00:00Z'))
        row = self.exported()
        self.assertEqual(row['bing_clicks'], 7)
        self.assertEqual(row['gsc_clicks'], '')

    def test_latest_applied_link_excludes_undone_links(self):
        for id_, status, date in [('a', 'applied', '2026-10-22'), ('b', 'applied', '2026-10-23'), ('c', 'undone', '2026-10-24')]:
            self.db.execute('INSERT INTO link_ops(id,target,status,applied_at) VALUES(?,?,?,?)', (id_, self.url, status, date))
        self.assertEqual(self.exported()['linked_at'], '2026-10-23')

    def test_legacy_column_order_is_unchanged(self):
        self.assertEqual(publish.COLS[:15], ['url', 'bucket', 'flags', 'reason', 'action', 'value', 'google', 'bing',
                                          'kind', 'in_sitemap', 'words', 'title', 'odds', 'why', 'trust'])

    def test_a_quick_tick_summary_keeps_the_previous_full_run_time(self):
        store.set_meta(self.db, '__engine__', full_run_at='2026-11-27T09:00:00+00:00', full_run_trigger='schedule')
        summary, _, _ = publish.build(self.db, self.results, '2026-11-30T13:01:00+00:00')
        self.assertEqual(summary['generated_at'], '2026-11-30T13:01:00+00:00')
        self.assertEqual((summary['full_run_at'], summary['full_run_trigger']), ('2026-11-27T09:00:00+00:00', 'schedule'))
        self.assertEqual(summary['sites'][0]['table_at'], '2026-11-30T13:01:00+00:00')


class SetupGapTests(unittest.TestCase):
    """summary.sites[].setup: what each site still lacks, with the one thing to do about it."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = store.connect(Path(self.tmp.name) / 'state.db')

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def summary_site(self, site, meta, folder='folder'):
        results = {site: {'meta': meta, 'snapshot': {'total': 0, 'bing_earners': 0}, 'counts': {},
                          'diagnosis': [], 'plan': [], 'dups': {}, 'manual': []}}
        with patch('engine.doctor.credentials_dir', return_value=Path(self.tmp.name) / folder if folder else None):
            summary, _, _ = publish.build(self.db, results, '2026-11-30T12:00:00Z')
        return summary['sites'][0]

    def test_every_recorded_gap_becomes_a_row(self):
        meta = {'wp': True, 'base': 'https://frenchyfab.com',
                'cf_purge_denied': {'at': '2026-11-29T10:21:22+00:00', 'why': 'not permitted (add Cache Purge to the app token)'},
                'indexnow': 'no key file found', 'wp_login': {'ok': False, 'at': '2026-11-30T10:00:00Z', 'why': 'HTTP 401 for every saved login'},
                'gsc_property': None, 'bing_site': None,
                'onboarding': {'google': {'state': 'waiting', 'note': 'TXT record not visible yet', 'at': '2026-11-30'}}}
        s = self.summary_site('frenchyfab.com', meta)
        rows = {r['kind']: r for r in s['setup']}
        self.assertEqual(sorted(rows), ['bing_access', 'cache_purge', 'gsc_access', 'indexnow_key', 'wp_login'])
        self.assertEqual(rows['cache_purge']['status'], 'missing')
        self.assertEqual(rows['cache_purge']['fix'], 'Add Zone > Cache Purge to the Index Engine Cloudflare token')
        self.assertEqual((rows['indexnow_key']['status'], rows['indexnow_key']['path']),
                         ('missing', 'https://frenchyfab.com/<key>.txt'))
        self.assertIn('indexnow_keys.json', rows['indexnow_key']['fix'])
        self.assertEqual((rows['wp_login']['status'], rows['wp_login']['detail']), ('failed', 'HTTP 401 for every saved login'))
        self.assertIn('Application Passwords', rows['wp_login']['fix'])
        self.assertTrue(rows['wp_login']['path'].endswith('credentials.txt'))
        self.assertEqual(rows['gsc_access']['status'], 'waiting')
        self.assertIn('TXT record not visible yet', rows['gsc_access']['detail'])
        self.assertEqual(rows['bing_access']['status'], 'missing')
        self.assertIs(s['wp_login'], False)
        for r in s['setup']:
            self.assertEqual(set(r) - {'path'}, {'kind', 'status', 'detail', 'fix'})
            self.assertTrue(r['fix'] and r['detail'])

    def test_a_waiting_onboarding_says_since_when(self):
        meta = {'gsc_property': None, 'bing_site': 'https://w.com/',
                'onboarding': {'google': {'state': 'waiting', 'note': 'Google does not see the TXT record yet',
                                          'at': '2026-11-30T20:00:00+00:00', 'since': '2026-11-27T08:00:00+00:00'}}}
        row = publish.setup_gaps('w.com', meta)[0]
        self.assertEqual((row['kind'], row['status'], row['since']), ('gsc_access', 'waiting', '2026-11-27T08:00:00+00:00'))
        meta['onboarding']['google']['state'] = 'missing'
        self.assertNotIn('since', publish.setup_gaps('w.com', meta)[0])

    def test_a_wordpress_site_without_a_credentials_folder(self):
        s = self.summary_site('outdoormisting.com', {'gsc_property': 'sc-domain:outdoormisting.com',
                                                     'bing_site': 'https://outdoormisting.com/'}, folder=None)
        self.assertEqual([(r['kind'], r['status']) for r in s['setup']], [('wp_login', 'missing')])
        self.assertIn('outdoormisting', s['setup'][0]['path'])
        self.assertIn('outdoormisting', s['setup'][0]['fix'])
        self.assertIsNone(s['wp_login'])

    def test_a_healthy_site_has_no_rows(self):
        meta = {'wp': True, 'indexnow': 'ok', 'gsc_property': 'sc-domain:x.com', 'bing_site': 'https://x.com/',
                'wp_login': {'ok': True}, 'cf_purge_denied': {'at': '2026-11-30', 'why': 'failed (ConnectionError)'}}
        s = self.summary_site('x.com', meta)
        self.assertEqual(s['setup'], [])
        self.assertIs(s['wp_login'], True)

    def test_a_login_tried_after_the_analysis_is_what_the_summary_says(self):
        store.set_meta(self.db, 'frenchyfab.com', wp_login={'ok': False, 'at': '2026-11-30T10:40:00Z', 'why': 'HTTP 401'})
        s = self.summary_site('frenchyfab.com', {'wp': True, 'gsc_property': 'p', 'bing_site': 'b'})
        self.assertIs(s['wp_login'], False)
        self.assertEqual([(r['kind'], r['status'], r['detail']) for r in s['setup']], [('wp_login', 'failed', 'HTTP 401')])

    def test_lost_search_console_access_is_a_failure(self):
        s = self.summary_site('y.com', {'gsc_property': None, 'gsc_lost_at': '2026-11-29T08:00:00Z',
                                        'bing_site': 'https://y.com/'})
        self.assertEqual([(r['kind'], r['status']) for r in s['setup']], [('gsc_access', 'failed')])
        self.assertIn('2026-11-29', s['setup'][0]['detail'])

    @unittest.skipUnless(os.environ.get('INDEX_ENGINE_DB_COPY'), 'set INDEX_ENGINE_DB_COPY to a copy of out/index_engine.db')
    def test_against_a_copy_of_the_live_database(self):
        """The 30 Nov 2026 copy: 8 sites lack Cache Purge, 6 an IndexNow key file, outdoormisting.com a login."""
        db = sqlite3.connect(f"file:{Path(os.environ['INDEX_ENGINE_DB_COPY']).as_posix()}?mode=ro", uri=True)
        metas = {s: json.loads(d) for s, d in db.execute('SELECT site, data FROM site_meta')}
        db.close()
        rows = [(s, r) for s in config.SITES for r in publish.setup_gaps(s, metas.get(s) or {})]
        kinds = Counter((r['kind'], r['status']) for _, r in rows)
        self.assertEqual(kinds[('cache_purge', 'missing')], 8)
        self.assertEqual(kinds[('indexnow_key', 'missing')], 6)
        self.assertEqual([s for s, r in rows if r['kind'] == 'wp_login'], ['outdoormisting.com'])
        self.assertEqual([r['status'] for s, r in rows if r['kind'] == 'wp_login'], ['missing'])


if __name__ == '__main__':
    unittest.main()
