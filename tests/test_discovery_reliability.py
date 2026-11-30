import contextlib
import datetime as dt
import io
import sqlite3
import time
import unittest
import xml.etree.ElementTree as ET
from unittest.mock import patch

from engine import discover, sitemaps, store

SITE = 'example.test'
BASE = 'https://' + SITE
ROOT = BASE + '/sitemap.xml'
NS = 'http://www.sitemaps.org/schemas/sitemap/0.9'


class Response:
    def __init__(self, body='', status=200, items=None, total=None, content_type='application/json'):
        self.status_code = status
        self.text = body
        self.content = body.encode()
        self.items = items
        self.headers = {'Content-Type': content_type}
        if total is not None:
            self.headers['X-WP-TotalPages'] = str(total)

    def json(self):
        if isinstance(self.items, Exception):
            raise self.items
        return self.items


def urlset(*urls):
    return f'<urlset xmlns="{NS}">' + ''.join(f'<url><loc>{url}</loc></url>' for url in urls) + '</urlset>'


def index(*urls):
    return f'<sitemapindex xmlns="{NS}">' + ''.join(f'<sitemap><loc>{url}</loc></sitemap>' for url in urls) + '</sitemapindex>'


def wp(*urls, total=1):
    return Response(items=[{'link': url} for url in urls], total=total)


class DiscoveryReliabilityTests(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.db.executescript(store.SCHEMA)
        for migration in store.MIGRATIONS:
            self.db.execute(migration)
        self.addCleanup(self.db.close)
        self.old = BASE + '/old/'
        self.new = BASE + '/new/'
        self.db.execute('INSERT INTO urls(url, site, in_sitemap, in_wp) VALUES (?, ?, 1, 1)', (self.old, SITE))
        self.db.commit()

    def scan(self, responses, use_wp=True, robots=True):
        def get(url, params=None, **kwargs):
            if url == BASE + '/robots.txt':
                return Response('Sitemap: ' + ROOT if robots else '')
            key = (url, params['page']) if params else url
            response = responses.get(key)
            if response is None:
                raise AssertionError(f'unexpected request: {key}')
            if isinstance(response, Exception):
                raise response
            return response
        with patch.object(discover, 'get', side_effect=get):
            discover.run(self.db, [SITE], use_wp=use_wp)

    def members(self, column):
        return {r['url'] for r in self.db.execute(f'SELECT url FROM urls WHERE site=? AND {column}=1', (SITE,))}

    def test_child_failure_preserves_sitemap_and_adds_partial_results(self):
        good, bad = BASE + '/good.xml', BASE + '/bad.xml'
        self.scan({ROOT: Response(index(good, bad)), good: Response(urlset(self.new)), bad: OSError('failed')}, use_wp=False)
        self.assertEqual(self.members('in_sitemap'), {self.old, self.new})
        meta = store.get_meta(self.db, SITE)
        self.assertFalse(meta['sitemap_complete'])
        self.assertEqual(meta['sitemap_count'], 2)
        self.assertTrue(meta['sitemap_errors'])
        self.assertEqual(self.members('in_wp'), {self.old})

    def test_later_wp_page_failure_preserves_wp_but_replaces_sitemap(self):
        self.scan({ROOT: Response(urlset(self.new)),
                   (BASE + '/wp-json/wp/v2/posts', 1): wp(self.new, total=2),
                   (BASE + '/wp-json/wp/v2/posts', 2): Response(status=503)})
        self.assertEqual(self.members('in_wp'), {self.old, self.new})
        self.assertEqual(self.members('in_sitemap'), {self.new})
        meta = store.get_meta(self.db, SITE)
        self.assertFalse(meta['wp_complete'])
        self.assertEqual(meta['wp_count'], 2)
        self.assertEqual(meta['missing_from_sitemap'], 1)

    def test_failed_sitemap_does_not_block_successful_wp_replacement(self):
        child = BASE + '/broken.xml'
        self.scan({ROOT: Response(index(child)), child: OSError('failed'),
                   (BASE + '/wp-json/wp/v2/posts', 1): wp(self.new),
                   (BASE + '/wp-json/wp/v2/pages', 1): wp(total=0)})
        self.assertEqual(self.members('in_sitemap'), {self.old})
        self.assertEqual(self.members('in_wp'), {self.new})

    def test_successful_scans_replace_both_memberships(self):
        self.scan({ROOT: Response(urlset(self.new)),
                   (BASE + '/wp-json/wp/v2/posts', 1): wp(self.new),
                   (BASE + '/wp-json/wp/v2/pages', 1): wp(total=0)})
        self.assertEqual(self.members('in_sitemap'), {self.new})
        self.assertEqual(self.members('in_wp'), {self.new})
        self.assertTrue(store.get_meta(self.db, SITE)['wp_complete'])

    def test_successful_empty_sources_replace_with_empty(self):
        self.scan({ROOT: Response(urlset()),
                   (BASE + '/wp-json/wp/v2/posts', 1): wp(total=0),
                   (BASE + '/wp-json/wp/v2/pages', 1): wp(total=0)})
        self.assertEqual(self.members('in_sitemap'), set())
        self.assertEqual(self.members('in_wp'), set())
        meta = store.get_meta(self.db, SITE)
        self.assertTrue(meta['sitemap_complete'])
        self.assertTrue(meta['wp_complete'])
        self.assertEqual((meta['sitemap_count'], meta['wp_count']), (0, 0))

    def test_first_wp_collection_empty_still_reads_pages(self):
        self.scan({ROOT: Response(urlset()),
                   (BASE + '/wp-json/wp/v2/posts', 1): wp(total=0),
                   (BASE + '/wp-json/wp/v2/pages', 1): wp(self.new)})
        self.assertEqual(self.members('in_wp'), {self.new})

    def test_no_sitemap_roots_and_failed_wp_preserve_inventory(self):
        self.scan({(BASE + '/wp-json/wp/v2/posts', 1): Response(status=503)}, robots=False)
        self.assertEqual(self.members('in_sitemap'), {self.old})
        self.assertEqual(self.members('in_wp'), {self.old})
        meta = store.get_meta(self.db, SITE)
        self.assertFalse(meta['sitemap_complete'])
        self.assertFalse(meta['wp_complete'])

    def test_wp_status_survives_incomplete_or_disabled_scan(self):
        store.set_meta(self.db, SITE, wp=True)
        self.scan({ROOT: Response(urlset(self.old)),
                   (BASE + '/wp-json/wp/v2/posts', 1): Response(status=503)})
        self.assertTrue(store.get_meta(self.db, SITE)['wp'])
        self.assertFalse(store.get_meta(self.db, SITE)['wp_complete'])
        self.scan({ROOT: Response(urlset(self.old))}, use_wp=False)
        self.assertTrue(store.get_meta(self.db, SITE)['wp'])

    def test_empty_wp_page_before_declared_end_is_incomplete(self):
        self.scan({ROOT: Response(urlset(self.new)),
                   (BASE + '/wp-json/wp/v2/posts', 1): wp(self.new, total=3),
                   (BASE + '/wp-json/wp/v2/posts', 2): wp(total=3)})
        self.assertEqual(self.members('in_wp'), {self.old, self.new})
        self.assertFalse(store.get_meta(self.db, SITE)['wp_complete'])

    def test_sitemap_cap_records_incomplete(self):
        child = BASE + '/child.xml'
        with patch.object(discover, '_xml', return_value=ET.fromstring(index(child))):
            found, read, errors = discover.walk_sitemaps(BASE, [ROOT], SITE, cap=1)
        self.assertEqual(read, [ROOT])
        self.assertFalse(found)
        self.assertTrue(errors)

    def test_wp_page_cap_and_bad_page_count_are_incomplete(self):
        for response in (wp(self.new, total=2), wp(self.new, total='bad')):
            with self.subTest(total=response.headers['X-WP-TotalPages']):
                with patch.object(discover, 'get', return_value=response):
                    found, complete = discover._wp_published_scan(BASE, SITE, max_pages=1)
                self.assertFalse(complete)
                self.assertIn(self.new, found)

    def test_unexpected_sitemap_xml_does_not_clear(self):
        self.scan({ROOT: Response('<html/>')}, use_wp=False)
        self.assertEqual(self.members('in_sitemap'), {self.old})
        self.assertFalse(store.get_meta(self.db, SITE)['sitemap_complete'])


class Site:
    """A fake site on the network: robots.txt, sitemaps and (optionally) a WordPress REST API, on its own host."""

    def __init__(self, host, sitemap_host=None, wp_host=None, slow=0.0):
        self.host, self.slow = host, slow
        self.sm = f'https://{sitemap_host or host}/post-sitemap.xml'
        self.wp_host = wp_host
        self.requests = []

    def answer(self, url, params=None):
        self.requests.append(url)
        if self.slow:
            time.sleep(self.slow)
        if url == f'https://{self.host}/robots.txt':
            return Response(f'Sitemap: https://{self.host}/sitemap.xml')
        if url == f'https://{self.host}/sitemap.xml':
            return Response(index(self.sm))
        if url == self.sm:
            return Response(urlset(f'https://{self.host}/a-post/'))
        if url.endswith('/wp-json/wp/v2/posts') and self.wp_host and url.startswith(f'https://{self.wp_host}/'):
            return wp(f'https://www.{self.host}/a-post/')
        if url.endswith('/wp-json/wp/v2/pages') and self.wp_host and url.startswith(f'https://{self.wp_host}/'):
            return wp(total=0)
        return Response('<html>Not found</html>', status=404, content_type='text/html')


class DiscoveryLogAndProbes(unittest.TestCase):
    """The run log puts each site's lines under its own header; '(incomplete)' means a WordPress scan cut short; a site
    that is not WordPress is probed weekly; a REST API that answers only on www. is found (outdoormisting.com)."""

    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.db.row_factory = sqlite3.Row
        self.db.executescript(store.SCHEMA)
        for migration in store.MIGRATIONS:
            self.db.execute(migration)
        self.addCleanup(self.db.close)
        p = patch.object(sitemaps, 'detect_feed', lambda base, host: {'url': base + '/feed/', 'ok': False, 'why': 'test'})
        p.start()
        self.addCleanup(p.stop)

    def run_sites(self, *sites):
        by_host = {s.host: s for s in sites}

        def get(url, params=None, **kwargs):
            host = url.split('/')[2]
            site = by_host.get(host) or by_host.get(host[4:])
            return site.answer(url, params)

        out = io.StringIO()
        with patch.object(discover, 'get', side_effect=get), contextlib.redirect_stdout(out):
            discover.run(self.db, [s.host for s in sites])
        return out.getvalue().splitlines()

    def test_each_sites_lines_follow_its_own_header(self):
        slow, fast = Site('slow.example', slow=0.05), Site('fast.example')
        lines = self.run_sites(slow, fast)
        heads = [i for i, x in enumerate(lines) if x.startswith('[discover]')]
        self.assertEqual([lines[i] for i in heads], ['[discover] slow.example', '[discover] fast.example'])
        first, second = lines[heads[0]:heads[1]], lines[heads[1]:]
        self.assertTrue(first and all('fast.example' not in x for x in first), first)
        self.assertTrue([x for x in second if 'sitemaps read=' in x])

    def test_a_site_that_is_not_wordpress_is_said_so_and_probed_weekly(self):
        site = Site('cf.example')
        lines = self.run_sites(site)
        self.assertFalse([x for x in lines if '(incomplete)' in x], lines)
        self.assertTrue([x for x in lines if 'not WordPress (no /wp-json)' in x], lines)
        self.run_sites(site)
        self.assertEqual(len([u for u in site.requests if '/wp-json/' in u]), 1, 'one probe in 7 days')
        meta = store.get_meta(self.db, 'cf.example')
        self.assertFalse(meta['wp'])
        old = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=8)).isoformat()
        store.set_meta(self.db, 'cf.example', wp_checked_at=old)
        self.run_sites(site)
        self.assertEqual(len([u for u in site.requests if '/wp-json/' in u]), 2, 'probed again after a week')

    def test_a_wordpress_api_that_answers_only_on_www_is_found(self):
        site = Site('misting.example', sitemap_host='www.misting.example', wp_host='www.misting.example')
        lines = self.run_sites(site)
        meta = store.get_meta(self.db, 'misting.example')
        self.assertTrue(meta['wp'])
        self.assertTrue(meta['wp_complete'])
        self.assertEqual(meta['wp_base'], 'https://www.misting.example')
        self.assertFalse([x for x in lines if '(incomplete)' in x], lines)
        wp_calls = [u for u in site.requests if '/wp-json/' in u]
        self.assertEqual(wp_calls[0], 'https://misting.example/wp-json/wp/v2/posts')
        self.assertTrue(wp_calls[1].startswith('https://www.misting.example/'))
        before = len(site.requests)
        self.run_sites(site)
        self.assertTrue(all(u.startswith('https://www.') for u in site.requests[before:] if '/wp-json/' in u),
                        'the next run asks www. first')

    def test_a_wordpress_scan_cut_short_is_still_incomplete(self):
        store.set_meta(self.db, 'wp.example', wp=True)
        lines = self.run_sites(Site('wp.example'))
        self.assertTrue([x for x in lines if 'WP observed=0' in x and '(incomplete)' in x], lines)
        self.assertTrue(store.get_meta(self.db, 'wp.example')['wp'])


if __name__ == '__main__':
    unittest.main()
