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

from engine import config, crawl, publish, store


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

    def test_the_first_39_columns_keep_their_places_and_the_diagnosis_is_appended(self):
        self.assertEqual(len(publish.COLS), 43)
        self.assertEqual(publish.COLS[:39], PR16_COLS)
        self.assertEqual(publish.COLS[39:], ["cls", "cause", "confidence", "cause_action"])
        row = self.exported()
        for key in publish.COLS[39:]:
            self.assertEqual(row[key], "")                  # diagnose has not run: nothing, never a guess
        self.db.execute("UPDATE triage SET cls='content', cause='THIN', confidence='low', cause_action='Expand it'")
        row = self.exported()
        self.assertEqual([row[k] for k in publish.COLS[39:]], ["content", "THIN", "low", "Expand it"])

    def test_a_quick_tick_summary_keeps_the_previous_full_run_time(self):
        store.set_meta(self.db, '__engine__', full_run_at='2026-11-27T09:00:00+00:00', full_run_trigger='schedule')
        summary, _, _ = publish.build(self.db, self.results, '2026-11-30T13:01:00+00:00')
        self.assertEqual(summary['generated_at'], '2026-11-30T13:01:00+00:00')
        self.assertEqual((summary['full_run_at'], summary['full_run_trigger']), ('2026-11-27T09:00:00+00:00', 'schedule'))
        self.assertEqual(summary['sites'][0]['table_at'], '2026-11-30T13:01:00+00:00')


PR16_COLS = ["url", "bucket", "flags", "reason", "action", "value", "google", "bing", "kind", "in_sitemap", "words", "title",
             "odds", "why", "trust", "checked_at", "http_status", "canonical_state", "canonical", "robots_google", "noindex",
             "inspected_at", "google_verdict", "google_coverage", "google_error", "google_canonical", "last_crawl",
             "gsc_clicks", "gsc_impr", "gsc_at", "bing_clicks", "bing_impr", "bing_at", "linked_at", "gsc_link",
             "googlebot_last", "googlebot_7d", "googlebot_30d", "bingbot_last"]


class V3PayloadTests(unittest.TestCase):
    """The v3 additions: the crawl summary read once per site, the diagnosis evidence as its own part, the AEO result."""

    SITE = "example.com"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = store.connect(Path(self.tmp.name) / "state.db")
        crawl._migrate(self.db)
        rows = [("one", "INDEXED", "indexed_ok", "INDEXED_CONFIRMED", "high"),
                ("two", "CRAWLED_NOT_INDEXED", "content", "THIN_CONTENT", "low"),
                ("three", "DISCOVERED_NOT_INDEXED", "technical", "NOINDEX", "high"),
                ("four", "INDEXED", None, None, None)]
        for i, (path, bucket, cls, cause, conf) in enumerate(rows):
            url = f"https://{self.SITE}/{path}/"
            evidence = json.dumps([{"src": "audit", "at": "2026-11-20T08:00:00+00:00", "fact": "noindex in the page", "dir": "-"},
                                   {"src": "google_inspection", "at": None, "fact": "not inspected", "dir": "0"}])
            fresh = json.dumps({"audit": "2026-11-20T08:00:00Z", "inspection": None, "google_search": "2026-12-01T08:34:12Z",
                                "bing_search": None, "crawler": "2026-12-01", "bing_crawl": None})
            self.db.execute("INSERT INTO urls(url,site,kind,in_sitemap) VALUES(?,?,?,?)", (url, self.SITE, "post", 1))
            self.db.execute("INSERT INTO triage(url,site,bucket,value,cls,cause,confidence,cause_action,evidence,fresh) "
                            "VALUES(?,?,?,?,?,?,?,?,?,?)", (url, self.SITE, bucket, 10 - i, cls, cause, conf,
                                                            "none: intentional" if cls == "technical" else "Expand it",
                                                            evidence if cls else None, fresh if cls else None))
            self.db.execute("INSERT INTO crawl_hits(site, day, bot, path, status, hits) VALUES(?,?,?,?,?,?)",
                            (self.SITE, "2026-12-01", "google", f"/{path}/", 200, i + 1))
        self.db.execute("INSERT INTO crawl_days(site, day, read_at, rows, verified) VALUES(?,?,?,?,1)",
                        (self.SITE, "2026-12-01", "2026-12-02T00:00:00+00:00", 4))
        self.db.commit()
        self.results = {self.SITE: {"meta": {}, "snapshot": {"total": 4, "bing_earners": 0}, "counts": {"INDEXED": 2},
                                    "diagnosis": [["noindex", "1 page is noindex"]], "plan": [], "dups": {}, "manual": []}}

    def tearDown(self):
        self.db.close()
        self.tmp.cleanup()

    def build(self):
        return publish.build(self.db, self.results, "2026-12-03T12:00:00+00:00")

    def test_crawl_pages_is_read_once_per_site_and_the_summaries_are_unchanged(self):
        real = crawl.pages
        with patch.object(publish.crawl, "pages", side_effect=real) as pages:
            summary, tables, _ = self.build()
        self.assertEqual(pages.call_count, 1)
        old = crawl.site_summary(self.db, self.SITE)                 # the pr16 call pattern
        self.assertIsNotNone(old)
        self.assertEqual(tables[self.SITE]["crawl"], old)
        self.assertEqual(summary["sites"][0]["crawl"], {k: v for k, v in old.items() if k != "series"})
        idx = publish.COLS.index("googlebot_30d")
        self.assertEqual([r[idx] for r in tables[self.SITE]["rows"]], [1, 2, 3, 4])

    def test_the_diagnosis_part_holds_the_pages_not_confirmed_indexed_with_their_own_dates(self):
        summary, tables, _ = self.build()
        part = publish.parts(tables[self.SITE])["diagnosis"]
        self.assertEqual((part["part"], part["site"], part["generated_at"], part["schema_version"]),
                         ("diagnosis", self.SITE, "2026-12-03T12:00:00+00:00", 2))
        self.assertEqual(sorted(part["rows"]), [f"https://{self.SITE}/three/", f"https://{self.SITE}/two/"])
        row = part["rows"][f"https://{self.SITE}/two/"]
        self.assertEqual(row["e"], [["audit", "2026-11-20T08:00:00+00:00", "-", "noindex in the page"],
                                    ["google_inspection", None, "0", "not inspected"]])
        self.assertEqual(row["f"], {"audit": "2026-11-20T08:00:00Z", "inspection": None, "google_search": "2026-12-01T08:34:12Z",
                                    "bing_search": None, "crawler": "2026-12-01", "bing_crawl": None},
                         "when each source was read, as diagnose stored it: the page computes the ages")
        self.assertNotIn("2026-12-03", json.dumps(part["rows"]))       # never the upload time

    def test_the_full_site_table_never_carries_the_evidence(self):
        _, tables, _ = self.build()
        dash = Recorder()
        publish.Upload(dash).site("site:example.com", tables[self.SITE])
        self.assertNotIn("_diagnosis", dash.bodies["site:example.com"])
        self.assertIn("site:example.com:diagnosis", dash.bodies)
        self.assertNotIn("_diagnosis", publish.full_table(tables[self.SITE]))

    def test_the_site_diagnosis_list_stays_and_the_mix_is_separate(self):
        summary, _, _ = self.build()
        site = summary["sites"][0]
        self.assertEqual(site["diagnosis"], [["noindex", "1 page is noindex"]])
        self.assertEqual(site["diagnosis_mix"], {"classes": {"content": 1, "indexed_ok": 1, "technical": 1},
                                                 "causes": {"INDEXED_CONFIRMED": 1, "NOINDEX": 1, "THIN_CONTENT": 1},
                                                 "low_confidence": 1})
        self.db.execute("UPDATE triage SET cls=NULL")
        summary, tables, _ = self.build()
        self.assertIsNone(summary["sites"][0]["diagnosis_mix"])
        self.assertNotIn("diagnosis", publish.parts(tables[self.SITE]))

    def test_the_aeo_result_travels_in_the_table_its_part_and_the_summary(self):
        summary, tables, _ = self.build()
        self.assertIsNone(summary["sites"][0]["aeo"])
        self.assertNotIn("aeo", tables[self.SITE])
        self.assertNotIn("aeo", publish.parts(tables[self.SITE]))
        self.results[self.SITE]["aeo"] = {"version": "aeo-1", "median": 41, "summary": {"version": "aeo-1", "median": 41}}
        summary, tables, _ = self.build()
        self.assertEqual(summary["sites"][0]["aeo"], {"version": "aeo-1", "median": 41})
        self.assertEqual(tables[self.SITE]["aeo"]["median"], 41)
        self.assertEqual(publish.parts(tables[self.SITE])["aeo"]["aeo"]["median"], 41)


class Recorder:
    def __init__(self):
        self.bodies = {}

    def put(self, key, body):
        self.bodies[key] = body
        return {"ok": True}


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

    def test_ga4_that_cannot_be_read_is_a_setup_gap_with_its_fix(self):
        meta = {'gsc_property': 'p', 'bing_site': 'b', 'ga4': {'state': 'api_disabled', 'why': 'HTTP 403 SERVICE_DISABLED'}}
        rows = [r for r in publish.setup_gaps('x.com', meta) if r['kind'] == 'ga4']
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['status'], 'failed')
        self.assertEqual(rows[0]['fix'], 'Enable the Google Analytics Data API in the Google Cloud project of the engine '
                                         'service account')
        self.assertEqual(set(rows[0]), {'kind', 'status', 'detail', 'fix'})
        for state, status, fix in (('no_property', 'missing', 'No GA4 property visible'),
                                   ('no_access', 'failed', 'Give the engine service account Viewer access'),
                                   ('ambiguous', 'failed', 'Index-Engine-Revenue/ga4_properties.json'),
                                   ('error', 'failed', 'GA4 could not be read: timeout')):
            row = publish.setup_gaps('x.com', dict(meta, ga4={'state': state, 'why': 'timeout'}))[-1]
            self.assertEqual((row['kind'], row['status']), ('ga4', status), state)
            self.assertIn(fix, row['fix'])
        self.assertEqual(publish.setup_gaps('x.com', dict(meta, ga4={'state': 'ok'})), [])
        self.assertEqual(publish.setup_gaps('x.com', {'gsc_property': 'p', 'bing_site': 'b'}), [])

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
