"""Credential-free browser regression of the Decision Center (#/actions), Today's shared cards and the long queue lists:
synthetic fixtures only (800 prunes, 150 cleanups, 120 links, 80 actions, 10 decisions), never live APIs. The real
index.html and its scripts are served under the production Content-Security-Policy.
Run: python tests/qa_actions_browser.py [--browser /path/to/chrome] [--payloads DIR]
--payloads DIR uses summary.json and state.json from DIR (a local copy of the dashboard's own answers) instead of the
synthetic fixture, for the size and timing checks only. Requires Playwright; screenshots go to qa-output/.
"""
import argparse
import datetime as dt
import json
import statistics
from pathlib import Path
from urllib.parse import urlsplit
from playwright.sync_api import sync_playwright, expect

ROOT = Path(__file__).resolve().parents[1]
PUBLIC = ROOT / 'dashboard' / 'public'
OUTPUT = ROOT / 'qa-output'
ORIGIN = 'https://actions.test'
CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; "
       "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
TYPES = {'.html': 'text/html', '.css': 'text/css', '.js': 'application/javascript', '.svg': 'image/svg+xml',
         '.png': 'image/png', '.webmanifest': 'application/manifest+json', '.json': 'application/json'}
MAX_APP_NODES = 1500


def iso(t):
    return t.isoformat().replace('+00:00', 'Z')


def fixtures():
    now = dt.datetime.now(dt.timezone.utc)
    ago = lambda **kw: iso(now - dt.timedelta(**kw))
    prune_sites = {'alpha.example': 300, 'beta.example': 250, 'gamma.example': 200, 'delta.example': 30, 'epsilon.example': 20}
    prunes = [{'id': f'{site[:2]}-{i}', 'site': site, 'url': f'https://{site}/old-{i}/', 'title': f'Old page {i}', 'action': 'noindex', 'target': None,
               'why': 'No clicks in 90 days on either engine.', 'status': 'proposed', 'created_at': ago(hours=2), 'updated_at': ago(hours=2),
               'applied_at': None, 'result': None,
               'evidence': {'bucket': 'CRAWLED_NOT_INDEXED', 'google_impr_90d': i % 7, 'bing_impr': 1, 'words': 700, 'age_days': 200, 'inbound_links': 0}}
              for site, n in prune_sites.items() for i in range(n)]
    sections = [{'heading': 'Use-case notes #1', 'kind': 'numbered', 'words': 120, 'excerpt': 'Synthetic fixture text.'}]
    cleanups = [{'id': f'c{i}', 'site': ['alpha.example', 'beta.example', 'gearuptofit.com'][i % 3], 'url': f'https://x.example/post-{i}/', 'title': f'Post {i}',
                 'sections': sections, 'words': 120, 'status': 'proposed' if i < 140 else 'applied', 'created_at': ago(hours=3), 'updated_at': ago(hours=3),
                 'applied_at': ago(days=2) if i >= 140 else None, 'result': None, 'owner_only': 0, 'auto': 0} for i in range(150)]
    for c in cleanups:
        c['url'] = f"https://{c['site']}/post-{c['id']}/"
    links = [{'id': f'l{i}', 'site': 'gearuptofit.com' if i < 20 else ['alpha.example', 'beta.example'][i % 2], 'status': 'proposed' if i < 110 else 'applied',
              'target': f'https://alpha.example/t{i}/', 'source': f'https://alpha.example/s{i}/', 'anchor': f'anchor {i}', 'gain': 0.05,
              'created_at': ago(hours=4), 'updated_at': ago(hours=4), 'applied_at': ago(days=3) if i >= 110 else None, 'result': None} for i in range(120)]
    for l in links:
        l['target'] = f"https://{l['site']}/t{l['id']}/"
        l['source'] = f"https://{l['site']}/s{l['id']}/"
    sites = ['alpha.example', 'beta.example', 'gamma.example', 'delta.example', 'epsilon.example', 'gearuptofit.com']
    fresh = {'gsc_at': ago(days=1), 'bing_at': ago(days=1), 'audit_at': ago(days=2), 'inspection_none': 0, 'inspection_over_14d': 3}
    summary_sites = [{'site': s, 'urls': 900, 'counts': {'INDEXED': 400, 'CRAWLED_NOT_INDEXED': 300, 'UNKNOWN_TO_GOOGLE': 200}, 'conflicts': 0,
                      'gsc_property': f'sc-domain:{s}', 'bing_site': f'https://{s}/', 'freshness': fresh, 'setup': [], 'table_at': ago(minutes=10)} for s in sites]
    # One setup gap, so Today has a card that can be dismissed (the Setup card).
    summary_sites[1]['setup'] = [{'kind': 'wp_login', 'status': 'missing', 'detail': 'No WordPress login on the PC for this site',
                                  'fix': 'Create an Application Password for the engine'}]
    summary_sites[0]['opportunities'] = {'close_to_top': 4, 'low_ctr': 2, 'long_tail': 3, 'gain': 120, 'engine_gap': 0,
                                         'top': [{'kind': 'close_to_top', 'src': 'google', 'url': 'https://alpha.example/guide/', 'query': 'synthetic query',
                                                  'pos': 7.2, 'impr': 640, 'gain': 60}]}
    actions = [{'site': sites[i % 5], 'url': f'https://{sites[i % 5]}/a{i}/', 'title': f'Page {i}', 'bucket': 'UNKNOWN_TO_GOOGLE', 'action': 'add_links',
                'label': 'Add 3 contextual links from related pages Google already indexes', 'p_now': 0.3, 'p_after': 0.4, 'gain': 0.1,
                'evidence_at': {'inspection': ago(days=20 if i % 4 == 0 else 3), 'audit': ago(days=2), 'gsc': ago(days=1), 'bing': None}} for i in range(80)]
    requests = [{'site': 'alpha.example', 'url': f'https://alpha.example/r{i}/', 'bucket': 'UNKNOWN_TO_GOOGLE', 'value': 2, 'odds': 0.1, 'title': f'Request {i}',
                 'evidence_at': {'inspection': ago(days=20), 'audit': ago(days=2), 'gsc': None, 'bing': None}} for i in range(5)]

    def decision(producer, i, site, kind, unit):
        return {'id': f'{producer}:{site}:item-{i}', 'producer': producer, 'kind': kind, 'tier': 2 + (i % 2), 'site': site,
                'url': f'https://{site}/d{i}/', 'title': f'Synthetic {kind} decision {i}', 'why': 'Synthetic test fixture; not production analytics.',
                'evidence': [{'label': 'Google checked', 'value': 'not indexed', 'source': 'gsc_inspection', 'at': ago(days=4 + i), 'href': None}],
                'impact': {'value': 1.5 + i, 'unit': unit, 'low': None, 'high': None, 'confidence': 'low', 'basis': 'synthetic basis'},
                'revenue': None, 'effort_minutes': 15, 'risk': 'low', 'reversible': True, 'execution': 'manual', 'queue_ids': [], 'href': None,
                'owner_only': site == 'gearuptofit.com'}
    decisions = [decision('diagnose', i, sites[i % 4], 'indexation', 'pages_indexed') for i in range(4)] + \
                [decision('aeo', i, sites[i % 3], 'aeo', 'ai_citations_28d') for i in range(3)] + \
                [decision('keywords', i, sites[i % 2], 'keyword', 'clicks_28d') for i in range(3)]
    verification = {'at': ago(minutes=10), 'cols': ['kind', 'id', 'site', 'url', 'applied_at', 'status', 'live', 'inspected_at', 'google'],
                    'rows': [['link', l['id'], l['site'], l['target'], l['applied_at'], 'applied', 1, ago(days=1) if i % 2 else None, 'indexed' if i % 2 else None]
                             for i, l in enumerate(x for x in links if x['status'] == 'applied')] +
                            [['cleanup', c['id'], c['site'], c['url'], c['applied_at'], 'applied', 1, None, None] for c in cleanups if c['status'] == 'applied']}
    summary = {'generated_at': ago(minutes=10), 'full_run_at': ago(hours=1), 'sites': summary_sites, 'actions': actions, 'requests': requests,
               'decisions_schema': 1, 'decisions': decisions, 'verification': verification,
               'model': {'quality': 'fair', 'used_for_actions': True, 'trained_at': ago(hours=1)},
               'experiment': {'cleanup': {'treat': {'n': 0}, 'hold': {'n': 0}, 'next': '2026-12-28'}}}
    owner = {'settings': {'engine_last_seen': {'value': {'at': ago(minutes=2), 'version': 'qa'}, 'updated_at': ago(minutes=2)},
                          'sites_disabled': {'value': []}, 'link_autopilot': {'value': False, 'updated_at': ago(days=5)}},
             'runs': [{'id': 2, 'trigger': 'schedule', 'status': 'ok', 'started_at': ago(hours=1), 'finished_at': ago(minutes=50)}],
             'url_state': [], 'commands': [], 'alerts': [], 'links': links, 'cleanups': cleanups, 'prunes': prunes, 'fixes': [], 'action_state': []}
    return summary, owner


def main():
    args = argparse.ArgumentParser()
    args.add_argument('--browser')
    args.add_argument('--payloads', help='a folder with summary.json and state.json to use instead of the synthetic fixture')
    opts = args.parse_args()
    if opts.payloads:
        folder = Path(opts.payloads)
        summary = json.loads((folder / 'summary.json').read_text(encoding='utf-8'))
        owner = json.loads((folder / 'state.json').read_text(encoding='utf-8'))
        owner.setdefault('action_state', [])
    else:
        summary, owner = fixtures()
    posts, errors, checks, measured = [], [], [], {}
    OUTPUT.mkdir(exist_ok=True)
    tag = 'payloads' if opts.payloads else 'fixture'

    def api(r, path):
        def reply(data, code=200):
            r.fulfill(status=code, content_type='application/json', headers={'Content-Security-Policy': CSP}, body=json.dumps(data))
        if r.request.method == 'POST':
            body = r.request.post_data_json
            posts.append((path, body))
            if path == '/api/action':
                rest = [a for a in owner['action_state'] if a['key'] != body['key']]
                if body['action'] != 'restore':
                    until = iso(dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=body.get('days', 7))) if body['action'] == 'snooze' else None
                    rest.append({'key': body['key'], 'site': body.get('site'), 'status': 'snoozed' if body['action'] == 'snooze' else 'dismissed',
                                 'until': until, 'updated_at': iso(dt.datetime.now(dt.timezone.utc))})
                owner['action_state'] = rest
                return reply({'ok': True, 'action_state': rest})
            if path in ('/api/prune', '/api/cleanup', '/api/link'):
                return reply({'ok': True, 'changed': len(body.get('ids', []))})
            return reply({'error': 'Unexpected write'}, 400)
        if path == '/api/data/summary':
            return reply(summary)
        if path == '/api/state':
            return reply(owner)
        if path == '/api/status':
            return reply({'engine_last_seen': owner['settings'].get('engine_last_seen', {}).get('value'), 'engine_health': None, 'state_etag': None,
                          'counts': {}})
        if path == '/api/data/health':
            return r.fulfill(status=204, headers={'Content-Security-Policy': CSP})
        if path == '/api/push/key':                       # as the real endpoint answers when push is not configured
            return reply({'publicKey': None, 'ntfy': False})
        if path == '/api/activity':                       # not covered here: Today counts from the state instead
            return r.fulfill(status=204, headers={'Content-Security-Policy': CSP})
        if path.startswith('/api/data/site/') and opts.payloads:
            table = Path(opts.payloads) / f"site_{path.rsplit('/', 1)[1]}.json"
            return reply(json.loads(table.read_text(encoding='utf-8'))) if table.is_file() else reply({'error': 'no data yet'}, 404)
        return reply({'error': 'not found'}, 404)

    def serve(r):
        url = urlsplit(r.request.url)
        if url.netloc != 'actions.test':
            return r.abort()
        if url.path.startswith('/api/'):
            return api(r, url.path)
        if url.path == '/login':
            return r.fulfill(content_type='text/html', body='<html><body>Test login required</body></html>')
        target = PUBLIC / ('index.html' if url.path == '/' else url.path.lstrip('/'))
        if target.parent != PUBLIC or not target.is_file():
            return r.fulfill(status=404, body='Not found')
        r.fulfill(status=200, content_type=TYPES.get(target.suffix, 'application/octet-stream'), body=target.read_bytes(),
                  headers={'Content-Security-Policy': CSP})

    def app_nodes(page, whole=False):
        return page.evaluate("document.getElementsByTagName('*').length" if whole else "document.querySelectorAll('#app *').length")

    def scroll_to_end(page, whole=False):
        """Scrolls in screen-sized steps to the bottom, as a person would; returns the largest #app element count seen
        (whole=True: every element in the document, as the audit counted)."""
        most = 0
        for _ in range(2000 if whole else 400):
            most = max(most, app_nodes(page, whole))
            at_end = page.evaluate("innerHeight + scrollY >= document.documentElement.scrollHeight - 2")
            if at_end:
                break
            page.mouse.wheel(0, 900)
            page.wait_for_timeout(30)
        page.wait_for_timeout(120)
        return max(most, app_nodes(page, whole))

    def honest_labels(page):
        """On the payload copy: no currency symbol on any main page, and no blocked-crawler task from a check older than
        48 hours (D5)."""
        routes = ['#/', '#/actions', '#/approvals', '#/growth', '#/prune', '#/cleanups', '#/links', '#/sites', '#/plan',
                  '#/pages?site=tenderatlas.shop', '#/site/tenderatlas.shop']   # pages whose site tables the copy holds
        found = {}
        for route in routes:
            page.evaluate('async (r) => { location.hash = r; await render(); }', route)
            page.wait_for_timeout(150)
            hits = page.evaluate(r"(document.getElementById('app').innerText.match(/.{0,30}[$€£¥].{0,30}/g) || []).slice(0, 3)")
            if hits:
                found[route] = hits
        assert not found, found
        stale = page.evaluate("""() => IndexGuide.priorities(S.summary, S.st, Date.now()).filter((p) => ['bots', 'ai'].includes(p.kind))
            .map((p) => [p.key, (S.summary.sites.find((s) => s.site === p.site).ai_access || {}).checked_at])
            .filter(([, at]) => !(Date.now() - Date.parse(at || '') <= 48 * 3600000))""")
        assert not stale, stale
        checks.append(f'no currency symbol on {len(routes)} pages and no blocked-crawler task from a check over 48 h old')

    def long_lists(page):
        """The audit's probe of the two longest lists, on the local payload copy: Pages for tenderatlas.shop in 'All loaded
        URLs' (6,243 rows; baseline 50,300 elements, 2,852-3,068 ms) and the prune queue (601 rows; baseline 7,370
        elements fully drawn). Same timing as the audit: render() plus one frame."""
        probe = """async ([key, route]) => {
          location.hash = route; await render();
          const v = S.view[key]; v.shown = 100000; v.mode = 'all';
          const t0 = performance.now(); await render(); await new Promise(r => requestAnimationFrame(() => setTimeout(r, 0)));
          return [Math.round(performance.now() - t0), document.getElementsByTagName('*').length];
        }"""
        runs = [page.evaluate(probe, ['__pages', '#/pages?site=tenderatlas.shop']) for _ in range(3)]
        expect(page.locator('#app .page-head .muted')).to_contain_text('URLs')
        measured['pages_tenderatlas_ms_1440'] = sorted(r[0] for r in runs)
        measured['pages_tenderatlas_nodes_drawn'] = max(r[1] for r in runs)
        measured['pages_tenderatlas_nodes_scrolled_end'] = scroll_to_end(page, whole=True)
        assert max(measured['pages_tenderatlas_ms_1440']) <= 400, measured
        assert measured['pages_tenderatlas_nodes_scrolled_end'] <= 2000, measured
        checks.append(f"Pages, tenderatlas.shop, all loaded URLs: drawn in {measured['pages_tenderatlas_ms_1440']} ms, "
                      f"at most {measured['pages_tenderatlas_nodes_scrolled_end']} elements scrolled to the end")
        page.evaluate('scrollTo(0, 0)')
        page.evaluate(probe, ['__prune', '#/prune'])
        measured['prune_nodes_scrolled_end'] = scroll_to_end(page, whole=True)
        assert measured['prune_nodes_scrolled_end'] <= 1500, measured
        checks.append(f"#/prune with {len(owner['prunes'])} rows: at most {measured['prune_nodes_scrolled_end']} elements in the document scrolled to the end")
        page.evaluate('scrollTo(0, 0)')

    def first_paint(page, hash_):
        """[ms until the first card is in the page, ms until it is painted (two animation frames later)] after the hash change."""
        return page.evaluate("""(hash) => new Promise((done) => {
            const t0 = performance.now();
            let inDom = null;
            new MutationObserver((m, o) => { if (document.querySelector('#app article.ac-card')) { inDom = performance.now() - t0; o.disconnect(); } })
              .observe(document.getElementById('app'), { childList: true, subtree: true });
            location.hash = hash;
            const tick = () => document.querySelector('#app article.ac-card')
              ? requestAnimationFrame(() => requestAnimationFrame(() => done([inDom, performance.now() - t0]))) : requestAnimationFrame(tick);
            requestAnimationFrame(tick);
        })""", hash_)

    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(headless=True, executable_path=opts.browser or None, args=['--no-sandbox'])
        except Exception:                      # no Chromium download and no --browser: the installed Edge
            browser = p.chromium.launch(headless=True, channel='msedge')

        def open_context(**kw):
            context = browser.new_context(service_workers='block', **kw)
            page = context.new_page()
            page.on('pageerror', lambda error: errors.append(f'pageerror: {error}'))
            page.on('console', lambda m: errors.append(f'console: {m.text} {m.location.get("url", "")}') if m.type == 'error' else None)
            page.on('dialog', lambda dialog: dialog.accept())
            page.route('**/*', serve)
            return context, page

        # ---- desktop, 1440 x 900
        context, page = open_context(viewport={'width': 1440, 'height': 900})
        page.goto(ORIGIN + '/#/')
        expect(page.locator('.verdict-text')).to_be_visible()
        need_text = page.locator('.verdict-text').inner_text()
        verdict = page.evaluate("""IndexGuide.verdict(S.summary, S.st, Date.now(),
            ActionModel.visibleNeeds(ActionsUI.model(), IndexGuide.needsYou(S.summary, S.st, null, Date.now()))).text""")
        assert need_text == verdict, (need_text, verdict)
        checks.append(f"Today's verdict equals IndexGuide.verdict ({need_text!r})")
        page.wait_for_load_state('networkidle')
        times = []
        for _ in range(5):
            page.evaluate("location.hash = '#/'")
            expect(page.locator('.verdict-text')).to_be_visible()
            page.wait_for_timeout(200)
            times.append(first_paint(page, '#/actions'))
        painted = [t[1] for t in times]
        measured['first_list_paint_ms_1440'] = {'in_dom_median': round(statistics.median(t[0] for t in times)), 'painted_median': round(statistics.median(painted)),
                                                'painted_max': round(max(painted)), 'runs': [[round(a), round(b)] for a, b in times]}
        assert statistics.median(painted) <= 300, measured
        expect(page.locator('#page-title')).to_have_text('Actions')
        cards = page.locator('#app article.ac-card')
        expect(cards.first).to_be_visible()
        expect(page.locator('#app .ac-status button')).to_have_count(5)
        assert 'Revenue unknown' in page.locator('#app').inner_text()
        expect(page.locator('.ac-pane section')).to_be_visible()
        checks.append('1440px: five status tabs, chips, "Revenue unknown", the sticky evidence pane')
        page.screenshot(path=str(OUTPUT / f'actions-1440-{tag}.png'))
        queue_rows = page.evaluate("['prunes','cleanups','links'].reduce((n, k) => n + (S.st[k] || []).length, 0)")
        measured['queue_rows'] = queue_rows
        measured['app_nodes_1440_top'] = app_nodes(page)
        measured['app_nodes_1440_end'] = scroll_to_end(page)
        assert measured['app_nodes_1440_end'] <= MAX_APP_NODES, measured
        checks.append(f"1440px: #app holds {measured['app_nodes_1440_end']} elements at most while scrolling to the end ({queue_rows} queue rows)")
        page.evaluate('scrollTo(0, 0)')

        # Keyboard: from the status tabs, Tab reaches the first card's Approve, then its Evidence.
        if not opts.payloads:
            page.locator('#app .ac-status button').first.focus()
            seen = []
            for _ in range(40):
                page.keyboard.press('Tab')
                info = page.evaluate("""(() => { const a = document.activeElement; const card = a && a.closest('article.ac-card');
                    return [a ? a.textContent.trim() : '', card ? [...document.querySelectorAll('#app article.ac-card')].indexOf(card) : -1]; })()""")
                seen.append(info)
                if info[1] == 0 and info[0] == 'Evidence':
                    break
            first = [t for t, i in seen if i == 0]
            assert any(t.startswith('Approve') for t in first) and 'Evidence' in first, seen
            checks.append('Tab reaches Approve and then Evidence on the first card')

            # Dismiss a growth card on this device: it leaves To decide; Restore brings it back.
            page.goto(ORIGIN + '/#/actions?kind=growth')
            card = page.locator('#app article.ac-card[data-key="opps:alpha.example"]')
            expect(card).to_be_visible()
            card.get_by_role('button', name='Dismiss', exact=True).click()
            expect(page.locator('#app article.ac-card[data-key="opps:alpha.example"]')).to_have_count(0)
            assert posts[-1] == ('/api/action', {'key': 'opps:alpha.example', 'site': 'alpha.example', 'action': 'dismiss'}), posts[-1]
            page.locator('#app .ac-status button', has_text='Reverted & closed').click()
            page.locator('#app article.ac-card[data-key="opps:alpha.example"]').get_by_role('button', name='Restore', exact=True).click()
            page.locator('#app .ac-status button', has_text='To decide').click()
            page.get_by_label('Kind', exact=True).select_option('growth')
            expect(page.locator('#app article.ac-card[data-key="opps:alpha.example"]')).to_have_count(1)
            checks.append('Dismiss posts /api/action, hides the card; Restore brings it back')

            # GR4: a decision about one page is dismissed by its key; the page itself is never ignored (no /api/url write).
            page.goto(ORIGIN + '/#/actions?kind=indexation')
            key = 'diagnose:alpha.example:item-0'
            card = page.locator(f'#app article.ac-card[data-key="{key}"]')
            expect(card).to_be_visible()
            assert card.get_by_role('button', name='Ignore this page').count() == 0
            card.get_by_role('button', name='Dismiss', exact=True).click()
            expect(page.locator(f'#app article.ac-card[data-key="{key}"]')).to_have_count(0)
            assert posts[-1] == ('/api/action', {'key': key, 'site': 'alpha.example', 'action': 'dismiss'}), posts[-1]
            assert not any(p == '/api/url' for p, _ in posts), posts
            owner['action_state'] = []
            checks.append('a decision about one page is dismissed by its key through /api/action; no /api/url write')

            # WD2: the Setup card dismissed in Actions leaves Today, and Today's verdict and badge count one less.
            def today_counts():
                page.goto(ORIGIN + '/#/')
                expect(page.locator('.verdict-text')).to_be_visible()
                page.evaluate('async () => { S.view.__today.all = true; await render(); }')
                return (page.locator('.verdict-text').inner_text(), page.locator('#b-today').inner_text(),
                        page.locator('#app article[data-key="setup"]').count())
            before = today_counts()
            assert before[2] == 1, before
            page.goto(ORIGIN + '/#/actions?kind=setup')
            page.locator('#app article.ac-card[data-key="setup"]').get_by_role('button', name='Dismiss', exact=True).click()
            expect(page.locator('#app article.ac-card[data-key="setup"]')).to_have_count(0)
            assert posts[-1] == ('/api/action', {'key': 'setup', 'site': None, 'action': 'dismiss'}), posts[-1]
            after = today_counts()
            n = int(before[1])
            assert after == (f'{n - 1} things need you.', str(n - 1), 0) and before[0] == f'{n} things need you.', (before, after)
            owner['action_state'] = []
            checks.append(f'a card dismissed in Actions leaves Today: {before[0]!r} -> {after[0]!r}, the badge too')

            # The prune queue (ops.js) with 800 rows: bounded while scrolled to the end.
            page.goto(ORIGIN + '/#/prune')
            expect(page.locator('#app article.qcard').first).to_be_visible()
            # WD1: a focused button in a card that stays on screen keeps the focus when the windowed list moves.
            page.mouse.move(700, 450)
            page.mouse.wheel(0, 1500)
            page.wait_for_timeout(250)
            start = page.evaluate("""() => {
                const cards = [...document.querySelectorAll('#app [data-vi]')];
                const mid = cards.find((c) => c.getBoundingClientRect().top > innerHeight * 0.5) || cards[Math.floor(cards.length / 2)];
                mid.querySelector('button').focus();
                return [mid.getAttribute('data-vi'), cards[0].getAttribute('data-vi'), cards[cards.length - 1].getAttribute('data-vi')];
            }""")
            page.mouse.wheel(0, 300)
            page.wait_for_timeout(250)
            end = page.evaluate("""() => { const cards = [...document.querySelectorAll('#app [data-vi]')], a = document.activeElement;
                return [a && a.closest('[data-vi]') ? a.closest('[data-vi]').getAttribute('data-vi') : (a ? a.tagName : null),
                        cards[0].getAttribute('data-vi'), cards[cards.length - 1].getAttribute('data-vi')]; }""")
            assert end[1:] != start[1:], ('the window did not move', start, end)
            assert end[0] == start[0], ('focus lost', start, end)
            checks.append(f'#/prune: card {start[0]} keeps the focus while the window moves from {start[1]}-{start[2]} to {end[1]}-{end[2]}')
            page.evaluate('scrollTo(0, 0)')
            measured['prune_nodes_1440_end'] = scroll_to_end(page)
            assert measured['prune_nodes_1440_end'] <= MAX_APP_NODES, measured
            checks.append(f"#/prune with {len(owner['prunes'])} rows: at most {measured['prune_nodes_1440_end']} elements while scrolling to the end")
            page.evaluate('scrollTo(0, 0)')
        else:
            long_lists(page)
            honest_labels(page)

        for width in [375, 768, 1440]:
            page.set_viewport_size({'width': width, 'height': 900})
            page.goto(ORIGIN + '/#/actions')
            expect(page.locator('#app article.ac-card').first).to_be_visible()
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), width
        checks.append('375px / 768px / 1440px: #/actions without sideways scroll')
        context.close()

        # ---- phone, 375 x 812
        context, page = open_context(viewport={'width': 375, 'height': 812}, is_mobile=True, has_touch=True)
        page.goto(ORIGIN + '/#/actions')
        expect(page.locator('#app article.ac-card').first).to_be_visible()
        assert page.evaluate('document.documentElement.scrollWidth === innerWidth')
        page.screenshot(path=str(OUTPUT / f'actions-375-{tag}.png'))
        boxes = page.evaluate("""[...document.querySelectorAll('#app article.ac-card')].slice(0, 3).flatMap(a => [...a.querySelectorAll('.qcard-actions > .btn')])
            .filter(b => b.offsetParent).map(b => { const r = b.getBoundingClientRect(); return [b.textContent, r.right, r.height]; })""")
        assert boxes and all(right <= 375 and height >= 44 for _, right, height in boxes), boxes
        checks.append('375px: buttons are 44px tall and inside the screen')
        measured['app_nodes_375_end'] = scroll_to_end(page)
        assert measured['app_nodes_375_end'] <= MAX_APP_NODES, measured
        checks.append(f"375px: #app holds {measured['app_nodes_375_end']} elements at most while scrolling to the end")
        page.evaluate('scrollTo(0, 0)')
        page.locator('#app article.ac-card').first.get_by_role('button', name='Evidence', exact=True).click()
        expect(page.locator('dialog.sheet [data-evidence]')).to_be_visible()
        page.screenshot(path=str(OUTPUT / f'actions-375-evidence-{tag}.png'))
        page.keyboard.press('Escape')
        checks.append('375px: Evidence opens as a bottom sheet')
        if not opts.payloads:
            page.goto(ORIGIN + '/#/prune')
            expect(page.locator('#app article.qcard').first).to_be_visible()
            measured['prune_nodes_375_end'] = scroll_to_end(page)
            assert measured['prune_nodes_375_end'] <= MAX_APP_NODES, measured
            assert page.evaluate('document.documentElement.scrollWidth === innerWidth')
            checks.append(f"375px #/prune: at most {measured['prune_nodes_375_end']} elements while scrolling to the end")
        page.goto(ORIGIN + '/#/')
        expect(page.locator('.verdict-text')).to_be_visible()
        page.screenshot(path=str(OUTPUT / f'today-375-{tag}.png'))
        context.close()
        assert not errors, errors
        checks.append('0 console errors and 0 page errors under the production CSP')
        browser.close()
    print(json.dumps({'passed': len(checks), 'checks': checks, 'measured': measured,
                      'scope': 'Local payload copy' if opts.payloads else 'Synthetic fixtures, not authenticated production data'}, indent=2))


if __name__ == '__main__':
    main()
