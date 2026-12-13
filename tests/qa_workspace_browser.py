"""Credential-free browser regression of the Pages view (#/pages, the former /workspace): synthetic fixtures only,
never live APIs. The real index.html and its scripts are served under the production Content-Security-Policy.
Run: python tests/qa_workspace_browser.py [--browser /usr/bin/chromium]
Requires Playwright; output screenshots are explicitly test fixtures.
"""
import argparse
import csv
import datetime as dt
import json
import re
from pathlib import Path
from urllib.parse import urlsplit
from playwright.sync_api import sync_playwright, expect

ROOT = Path(__file__).resolve().parents[1]
PUBLIC = ROOT / 'dashboard' / 'public'
OUTPUT = ROOT / 'qa-output'
ORIGIN = 'https://workspace.test'
CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; "
       "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
TYPES = {'.html': 'text/html', '.css': 'text/css', '.js': 'application/javascript', '.svg': 'image/svg+xml',
         '.png': 'image/png', '.webmanifest': 'application/manifest+json', '.json': 'application/json'}


def fixtures():
    now = dt.datetime.now(dt.timezone.utc)
    stamp = now.isoformat()
    cols = ['url', 'bucket', 'title', 'flags', 'in_sitemap', 'checked_at', 'inspected_at', 'google_verdict', 'gsc_clicks', 'gsc_at',
            'http_status', 'reason', 'action']

    def row(slug, bucket, title=None, clicks=0, flags='', in_sitemap=1):
        data = dict(url='https://one.example/' + slug, bucket=bucket, title=title or slug, flags=flags, in_sitemap=in_sitemap,
                    checked_at=stamp, inspected_at=stamp, google_verdict='PASS' if bucket == 'INDEXED' else 'NEUTRAL', gsc_clicks=clicks,
                    gsc_at=stamp, http_status=404 if bucket == 'BROKEN' else 200,
                    reason='Synthetic test fixture; not production analytics.', action='Review the recorded evidence before changing this page.')
        return [data.get(k, '') for k in cols]
    rows = [row('recover', 'BROKEN', 'Recover this historically valuable page', 150), row('private', 'NOINDEX', 'Review an intentional exclusion', in_sitemap=0),
            row('safe', 'INDEXED', 'Healthy page'), row('unsafe-title', 'CRAWLED_NOT_INDEXED', '<img src=x onerror=window.injected=1>'),
            row('twin', 'CRAWLED_NOT_INDEXED', 'A near-copy of another guide', flags='NEAR_DUPLICATE')]
    rows += [row('guide-' + str(i), 'CRAWLED_NOT_INDEXED', 'Useful guide ' + str(i)) for i in range(45)]
    counts = {'BROKEN': 1, 'NOINDEX': 1, 'INDEXED': 1, 'CRAWLED_NOT_INDEXED': 47}
    summary = {'generated_at': stamp, 'sites': [{'site': 'one.example', 'gsc_property': 'sc-domain:one.example', 'urls': 50, 'counts': counts, 'conflicts': 1},
                                                {'site': 'two.example', 'urls': 0, 'counts': {}}]}
    owner = {'settings': {'engine_last_seen': {'value': {'at': stamp}, 'updated_at': stamp}, 'sites_disabled': {'value': []}},
             'url_state': [], 'commands': [], 'runs': [], 'alerts': [], 'links': [], 'cleanups': [], 'prunes': [], 'fixes': []}
    tables = {'one.example': {'site': 'one.example', 'generated_at': stamp, 'cols': cols, 'rows': rows},
              'two.example': {'site': 'two.example', 'generated_at': stamp, 'cols': cols, 'rows': []}}
    # 6,000 URLs on one site, for the bounded list: the page keeps only the rows near the screen.
    big = {'site': 'big.example', 'generated_at': stamp, 'cols': cols,
           'rows': [[x.replace('one.example', 'big.example') if isinstance(x, str) else x for x in row('big-' + str(i), 'CRAWLED_NOT_INDEXED', 'Big guide ' + str(i), i % 7)]
                    for i in range(6000)]}
    return stamp, summary, owner, tables, big


def main():
    args = argparse.ArgumentParser()
    args.add_argument('--browser')
    opts = args.parse_args()
    stamp, summary, owner, tables, big = fixtures()
    switches = {'note_failure': False, 'partial': False, 'unauthorized': False}
    posts, errors, reads = [], [], []
    OUTPUT.mkdir(exist_ok=True)
    checks = []

    def api(r, path):
        def reply(data, code=200):
            r.fulfill(status=code, content_type='application/json', headers={'Content-Security-Policy': CSP}, body=json.dumps(data))
        if switches['unauthorized']:
            return reply({'error': 'unauthorized'}, 401)
        if r.request.method == 'POST':
            body = r.request.post_data_json
            posts.append((path, body))
            if path == '/api/command':
                return reply({'ok': True, 'id': 11, 'status': 'pending'})
            if path == '/api/url':
                if body['action'] == 'note' and switches['note_failure']:
                    return reply({'error': 'Synthetic save failure'}, 500)
                current = next((x for x in owner['url_state'] if x['url'] == body['url']), {'url': body['url'], 'site': body['site']})
                if body['action'] == 'note':
                    current['note'] = body['note']
                elif body['action'] in ('ignore', 'unignore'):
                    current['ignored'] = int(body['action'] == 'ignore')
                elif body['action'] == 'requested':
                    current['requested_at'] = stamp
                elif body['action'] == 'unrequested':
                    current['requested_at'] = None
                owner['url_state'] = [x for x in owner['url_state'] if x['url'] != body['url']] + [current]
                return reply({'ok': True, 'url_state': current})
            return reply({'error': 'Unexpected write'}, 400)
        reads.append(path)
        if path == '/api/data/summary':
            return reply(summary)
        if path == '/api/state':
            return reply(owner)
        if path == '/api/status':
            return reply({'engine_last_seen': owner['settings']['engine_last_seen']['value'], 'engine_health': None, 'state_etag': None,
                          'counts': {'alerts_high': 0, 'alerts_warn': 0, 'prunes_proposed': 0, 'cleanups_proposed': 0, 'links_proposed': 0,
                                     'strict_waiting': 0, 'undo_failed': 0, 'fixes_open': 0}})
        if path == '/api/data/health':
            return reply({'checked_at': stamp, 'sources': {}})
        if path.startswith('/api/data/site/'):
            site = path.rsplit('/', 1)[1]
            if switches['partial'] and site == 'two.example':
                return reply({'error': 'no data yet'}, 404)
            return reply(tables[site])
        return reply({'error': 'not found'}, 404)        # endpoints this test does not cover (activity, push): the pages cope

    def serve(r):
        path = urlsplit(r.request.url).path
        if urlsplit(r.request.url).netloc != 'workspace.test':
            return r.abort()
        if path.startswith('/api/'):
            return api(r, path)
        if path == '/login':
            return r.fulfill(content_type='text/html', body='<html><body>Test login required</body></html>')
        name = 'index.html' if path == '/' else 'workspace.html' if path == '/workspace' else path.lstrip('/')
        target = PUBLIC / name
        if target.parent != PUBLIC or not target.is_file():
            return r.fulfill(status=404, body='Not found')
        r.fulfill(status=200, content_type=TYPES.get(target.suffix, 'application/octet-stream'), body=target.read_bytes(),
                  headers={'Content-Security-Policy': CSP})

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True, executable_path=opts.browser or None, args=['--no-sandbox'])

        def open_context(**kw):
            context = browser.new_context(service_workers='block', **kw)
            page = context.new_page()
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.on('console', lambda m: errors.append(m.text) if m.type == 'error' and 'Content Security Policy' in m.text else None)
            page.on('dialog', lambda dialog: dialog.accept())
            page.route('**/*', serve)
            return context, page

        context, page = open_context(viewport={'width': 1440, 'height': 1000})
        page.goto(ORIGIN + '/#/')
        expect(page.locator('#app .cc-heading h1')).to_have_text('Command center')
        expect(page.locator('#app .cc-kpi')).to_have_count(4)
        expect(page.locator('#app .os-analytics')).to_be_visible()
        expect(page.locator('#app .os-ring')).to_be_visible()
        assert page.locator('html').get_attribute('data-theme') == 'dark'
        page.screenshot(path=str(OUTPUT / 'growth-os-command-center-desktop.png'), full_page=True)
        page.set_viewport_size({'width': 375, 'height': 850})
        page.screenshot(path=str(OUTPUT / 'growth-os-command-center-mobile.png'), full_page=True)
        page.set_viewport_size({'width': 1440, 'height': 1000})
        expect(page.locator('#primary-tabs a')).to_have_count(5)
        assert not page.locator('.cc-tool-directory').evaluate('(d) => d.open')
        assert page.locator('#app .cc-decision').count() <= 3
        assert page.locator('#app .cc-mission').count() <= 3
        assert not page.locator('#app .cc-fold').first.evaluate('(d) => d.open')
        assert not any(r.startswith('/api/activity') for r in reads), reads
        assert not errors, errors
        for width in (375, 768, 1440):
            page.set_viewport_size({'width': width, 'height': 850})
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 2'), str(width)
        page.set_viewport_size({'width': 1440, 'height': 1000})
        checks.append('command center: 5 workspaces, bounded priorities, evidence KPIs, collapsed tools and no initial activity request')
        page.goto(ORIGIN + '/workspace')
        page.wait_for_url('**/#/pages')
        checks.append('/workspace redirects to #/pages')
        expect(page.locator('#page-title')).to_have_text('Pages')
        expect(page.locator('#app [role=status]')).to_contain_text('one.example: 50 URLs')
        assert reads.count('/api/data/site/one.example') == 1 and '/api/data/site/two.example' not in reads, reads
        checks.append('one site table loads by default, not every site')
        tiles = page.locator('#app button.kpi-tile')
        expect(tiles).to_have_count(3)
        expect(tiles.nth(0)).to_contain_text('1')
        expect(tiles.nth(0)).to_contain_text('Broken')
        expect(tiles.nth(1)).to_contain_text('Conflicts')
        expect(tiles.nth(2)).to_contain_text('Your decision')
        assert 'need review' not in page.locator('#app').inner_text()
        checks.append('actionable counts (broken, conflicts, your decision) replace one review total')
        assert not errors, errors
        assert '\nnull\n' not in page.locator('body').inner_text()
        page.screenshot(path=str(OUTPUT / 'workspace-desktop-fixture.png'), full_page=True)
        for width in [375, 768, 1440]:
            page.set_viewport_size({'width': width, 'height': 1000})
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 2'), str(width)
        page.set_viewport_size({'width': 1440, 'height': 1000})
        checks.append('375px / 768px / 1440px without page overflow, under the production CSP')

        expect(page.locator('#app article.qcard')).to_have_count(20)
        page.get_by_role('button', name='Show 20 more', exact=True).click()
        expect(page.locator('#app article.qcard')).to_have_count(40)
        checks.append('the list shows 20, then 20 more')

        tiles.nth(0).click()
        expect(page.locator('#app article.qcard')).to_have_count(1)
        tiles.nth(0).click()
        checks.append('a count filters the list to its pages')

        page.locator('#pages-search').fill('recover')
        expect(page.locator('#app .page-head .muted')).to_have_text('1 URLs')
        page.locator('#app article.qcard button[aria-expanded]').first.click()
        page.get_by_role('button', name='Re-audit website', exact=True).click()
        expect(page.locator('.toast')).to_contain_text('Your PC picks it up')
        assert posts[-1] == ('/api/command', {'kind': 'run', 'options': {'site': 'one.example', 'no_submit': True, 'force_audit': True}}), posts[-1]
        checks.append('measure-only action sends exact safe options')

        note = page.get_by_label('Note for this URL')
        note.fill('Preserve this note on failed save')
        switches['note_failure'] = True
        page.get_by_role('button', name='Save note', exact=True).click()
        expect(page.locator('.toast')).to_contain_text('Synthetic save failure')
        expect(note).to_have_value('Preserve this note on failed save')
        expect(page.get_by_role('button', name='Save note', exact=True)).to_be_enabled()
        switches['note_failure'] = False
        page.get_by_role('button', name='Save note', exact=True).click()
        expect(page.locator('.toast')).to_have_text('Note saved.')
        expect(page.get_by_label('Note for this URL')).to_have_value('Preserve this note on failed save')
        checks.append('failed-save recovery preserves edits and re-enables retry')

        page.get_by_role('button', name='Record manual request', exact=True).click()
        expect(page.locator('#app')).to_contain_text('Awaiting a later Google inspection')
        checks.append('manual request never becomes verified indexed')

        page.get_by_role('button', name='Ignore this URL', exact=True).click()
        expect(page.locator('#app .page-head .muted')).to_have_text('0 URLs')
        page.get_by_label('Include ignored').check()
        expect(page.locator('#app .page-head .muted')).to_have_text('1 URLs')
        page.locator('#app article.qcard button[aria-expanded]').first.click()
        page.get_by_role('button', name='Stop ignoring', exact=True).click()
        expect(page.get_by_role('button', name='Ignore this URL', exact=True)).to_be_visible()
        checks.append('reversible persistent ignore decision')

        page.locator('#pages-search').fill('unsafe-title')
        expect(page.locator('#app .page-head .muted')).to_have_text('1 URLs')
        assert page.evaluate('window.injected === undefined')
        checks.append('untrusted title remains inert text')
        page.locator('#pages-search').fill('')

        switches['partial'] = True
        page.get_by_label('Website', exact=True).select_option('')
        expect(page.locator('#app [role=status]')).to_contain_text('1 of 2 sites loaded; unavailable: two.example')
        assert reads.count('/api/data/site/one.example') == 1, 'the loaded table is reused, not downloaded again'
        checks.append('All sites loads the tables one after another; partial coverage remains explicit')
        assert not errors, errors

        # The phone: 44px buttons inside the screen, no sideways scroll.
        context.close()
        context, page = open_context(viewport={'width': 375, 'height': 812}, is_mobile=True, has_touch=True)
        page.goto(ORIGIN + '/#/pages?site=one.example')
        # 50 rows is over 4 x 10 on a phone, so the list is windowed: only the cards near the screen are in the page.
        expect(page.locator('#app article.qcard').first).to_be_visible()
        drawn = page.locator('#app article.qcard').count()
        assert 0 < drawn < 50, drawn
        assert page.get_by_role('button', name='Show 10 more', exact=True).count() == 0
        checks.append(f'375px: 50 rows windowed ({drawn} cards in the page), no Show-more pager')
        page.locator('#app article.qcard button[aria-expanded]').first.click()
        boxes = page.evaluate("""[...document.querySelectorAll('#app .qcard-actions > .btn')].filter(b => b.offsetParent)
            .map(b => { const r = b.getBoundingClientRect(); return [b.textContent, r.right, r.height]; })""")
        assert boxes and all(right <= 375 and height >= 44 for _, right, height in boxes), boxes
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 2')
        assert page.evaluate("[...document.querySelectorAll('.tablewrap')].every(t => t.scrollWidth <= t.clientWidth + 1)")
        page.screenshot(path=str(OUTPUT / 'workspace-mobile-fixture.png'), full_page=True)
        checks.append('375px: 44px buttons inside the screen')

        switches['unauthorized'] = True
        # Started, not awaited: the 401 sends the page to /login, and a navigation while evaluate() still waits for
        # refresh()'s promise destroys its context ('Execution context was destroyed'), failing CI on a correct redirect.
        page.evaluate('setTimeout(() => refresh(), 0)')
        # Polled, not wait_for_url: two calls answering 401 at once each start the same redirect, and the first one
        # aborted made wait_for_url fail now and then (net::ERR_ABORTED) on the unchanged code as well.
        expect(page).to_have_url(re.compile(r'/login'))
        checks.append('expired session returns to login')
        assert not errors, errors
        context.close()

        # 6,000 rows: windowed. Scrolled to the very end the page stays under 2,000 elements; the CSV has every row.
        switches['unauthorized'] = False
        summary['sites'].append({'site': 'big.example', 'urls': 6000, 'counts': {'CRAWLED_NOT_INDEXED': 6000}})
        tables['big.example'] = big
        context, page = open_context(viewport={'width': 1440, 'height': 1000}, accept_downloads=True)
        page.goto(ORIGIN + '/#/pages?site=big.example&mode=all')
        expect(page.locator('#app .page-head .muted')).to_have_text('6,000 URLs')
        ms = page.evaluate("""async () => { const t0 = performance.now(); await render();
            await new Promise(r => requestAnimationFrame(() => setTimeout(r, 0))); return Math.round(performance.now() - t0); }""")
        # Open the first row and type a note without saving: the open row is kept, not rebuilt, when it scrolls away.
        page.locator('#app article.qcard button[aria-expanded]').first.click()
        page.get_by_label('Note for this URL').fill('Typed, not saved yet')
        page.evaluate("document.querySelector('#app article.qcard[data-vi=\"0\"]').dataset.kept = 'yes'")
        # WD1: while the note is being typed, a scroll that moves the window keeps the focus in it (so a poll never redraws).
        last = "[...document.querySelectorAll('#app [data-vi]')].pop().getAttribute('data-vi')"
        before = page.evaluate(last)
        page.mouse.move(700, 600)
        page.mouse.wheel(0, 400)
        page.wait_for_timeout(250)
        assert page.evaluate(last) != before, 'the window moved'
        focused = page.evaluate("document.activeElement && document.activeElement.getAttribute('aria-label')")
        assert focused == 'Note for this URL', focused
        checks.append('typing a note, a scroll that moves the windowed list keeps the focus in the note')
        most = page.evaluate("document.getElementsByTagName('*').length")
        for _ in range(60):
            page.evaluate('window.scrollTo(0, document.documentElement.scrollHeight)')
            page.wait_for_timeout(60)
            most = max(most, page.evaluate("document.getElementsByTagName('*').length"))
            if page.locator('#app [data-vi="5999"]').count():
                break
        expect(page.locator('#app [data-vi="5999"]')).to_have_count(1)
        assert most < 2000, most
        checks.append(f'6,000 rows: drawn in {ms} ms, at most {most} elements in the page scrolled to the end (under 2,000)')
        # A small scroll up from the end stays where it was put: browser scroll anchoring once made it run away upwards.
        at = page.evaluate('window.scrollBy(0, -220), scrollY')
        page.wait_for_timeout(600)
        drift = abs(page.evaluate('scrollY') - at)
        assert drift < 50, drift
        checks.append(f'a scroll up from the end stays put ({drift:.0f} px drift)')
        with page.expect_download() as got:
            page.get_by_role('button', name='Export CSV', exact=True).click()
        with open(got.value.path(), encoding='utf-8-sig', newline='') as f:
            lines = list(csv.reader(f))
        assert len(lines) == 6001, len(lines)
        checks.append('the CSV export still has all 6,000 rows (plus its header)')
        page.evaluate('window.scrollTo(0, 0)')
        expect(page.locator('#app article.qcard[data-vi="0"]')).to_have_attribute('data-kept', 'yes')
        expect(page.get_by_label('Note for this URL')).to_have_value('Typed, not saved yet')
        checks.append('the open row stays mounted: scrolled away and back, it is the same card with its unsaved note')
        assert not errors, errors
        browser.close()
    print(json.dumps({'passed': len(checks), 'checks': checks, 'scope': 'Synthetic fixtures, not authenticated production data'}, indent=2))


if __name__ == '__main__':
    main()
