import datetime as dt
import json
import sqlite3
import unittest
from unittest.mock import patch

import numpy as np

from engine import model, modeleval, store


class SiteRateValidationTests(unittest.TestCase):
    def test_fold_features_and_predictions_ignore_validation_labels(self):
        sites = np.array(['a', 'a', 'c', 'a', 'a', 'b', 'b', 'd'])
        y = np.array([1, 0, 1, 1, 0, 1, 0, 1])
        folds = np.array([0, 0, 0, 1, 1, 1, 2, 2])
        # Deliberately poisoned input demonstrates that site_rate is rebuilt.
        X = np.zeros((len(y), len(model.NAMES)))
        X[:, 0] = 999
        X[:, 1] = np.arange(len(y)) / 10
        original = X.copy()
        real_fit, real_predict = model.fit, model.predict

        def run(labels):
            captured = []
            def fit_spy(train_x, train_y):
                result = real_fit(train_x, train_y)
                captured.append([train_x.copy(), train_y.copy(), result])
                return result
            def predict_spy(fitted, test_x):
                predictions = real_predict(fitted, test_x)
                captured[-1].extend([test_x.copy(), predictions.copy()])
                return predictions
            with patch.object(model, 'fit', side_effect=fit_spy), patch.object(model, 'predict', side_effect=predict_spy):
                scores = model.cross_validate(X, labels, sites, folds)
            return scores, captured

        scores, first = run(y)
        changed = y.copy()
        changed[folds == 0] = 1 - changed[folds == 0]
        _, second = run(changed)
        self.assertIsNotNone(scores[0])
        train_x, train_y, fitted, test_x, predictions = first[0]
        np.testing.assert_allclose(train_x[:, 0], [1/5, 2/5, 1/5, 2/5, .2])
        np.testing.assert_allclose(test_x[:, 0], [2/6, 2/6, .2])
        np.testing.assert_array_equal(train_y, y[folds != 0])
        for i in (0, 1, 3, 4):
            np.testing.assert_allclose(first[0][i], second[0][i])
        for key in ('w', 'mu', 'sd'):
            np.testing.assert_allclose(fitted[key], second[0][2][key])
        np.testing.assert_array_equal(X, original)

    def test_every_fold_excludes_its_validation_labels(self):
        sites = np.array(['a', 'a', 'a', 'b', 'b', 'b', 'c', 'c', 'c'])
        y = np.array([1, 0, 1, 0, 1, 0, 1, 0, 1])
        folds = np.tile([0, 1, 2], 3)
        X = np.full((len(y), len(model.NAMES)), 44.0)
        calls = []
        real_fit, real_predict = model.fit, model.predict
        def fit_spy(x, labels):
            calls.append([x.copy(), labels.copy()])
            return real_fit(x, labels)
        def predict_spy(m, x):
            calls[-1].append(x.copy())
            return real_predict(m, x)
        with patch.object(model, 'fit', side_effect=fit_spy), patch.object(model, 'predict', side_effect=predict_spy):
            model.cross_validate(X, y, sites, folds)
        self.assertEqual(len(calls), 3)
        for fold, (train_x, train_y, test_x) in enumerate(calls):
            train = folds != fold
            for j, site in enumerate(sites[train]):
                others = (sites[train] == site)
                n = int(others.sum()) - 1
                positives = int(train_y[others].sum()) - int(train_y[j])
                self.assertAlmostEqual(train_x[j, 0], (positives + 1)/(n + 4) if n else .2)
            for j, site in enumerate(sites[~train]):
                same = sites[train] == site
                n = int(same.sum())
                self.assertAlmostEqual(test_x[j, 0], (int(train_y[same].sum()) + 1)/(n + 4) if n else .2)

    def test_frame_excludes_own_label_but_inference_uses_all_known_labels(self):
        def make_frame(first_bucket):
            db = sqlite3.connect(':memory:')
            db.row_factory = sqlite3.Row
            db.executescript('''
                CREATE TABLE triage(url, site, bucket, flags, value);
                CREATE TABLE urls(url, in_sitemap, kind, published, first_seen, lastmod);
                CREATE TABLE audits(url, words, title, status, hops);
                CREATE TABLE perf(url, bing_impr, bing_clicks);
                CREATE TABLE gsc(url, last_crawl);
                CREATE TABLE links(src, dst, in_content);
            ''')
            data = [('p', 'a', first_bucket), ('n', 'a', 'CRAWLED_NOT_INDEXED'),
                    ('u', 'a', 'NOT_INSPECTED'), ('s', 'b', 'INDEXED'),
                    ('v', 'b', 'GOOGLE_STALE'), ('z', 'unseen', 'NOT_INSPECTED')]
            for url, site, bucket in data:
                db.execute('INSERT INTO triage VALUES (?, ?, ?, ?, ?)', (url, site, bucket, '', 1))
                db.execute('INSERT INTO urls VALUES (?, 0, ?, NULL, NULL, NULL)', (url, 'post'))
            return {r['url']: r['raw']['site_rate'] for r in model.frame(db)}
        positive = make_frame('INDEXED')
        negative = make_frame('CRAWLED_NOT_INDEXED')
        self.assertAlmostEqual(positive['p'], 1/5)
        self.assertEqual(positive['p'], negative['p'])
        self.assertAlmostEqual(positive['n'], 2/5)
        self.assertAlmostEqual(positive['u'], 2/6)
        self.assertAlmostEqual(negative['u'], 1/6)
        self.assertEqual(positive['s'], .2)
        self.assertAlmostEqual(positive['v'], 2/5)
        self.assertEqual(positive['z'], .2)

    def test_final_fit_rebuilds_leave_one_out_even_for_poisoned_records(self):
        raw = dict(site_rate=999, inl_indexed=0, inl_body=0, inl_all=0, words=0,
                   near_dup=0, thin=0, trust=0, bing_impr=0, bing_click=0,
                   age=0, depth=0, in_sitemap=0, is_post=0)
        records = [dict(url=str(i), site='a' if i < 39 else 'singleton',
                        bucket='INDEXED' if i < 20 else 'CRAWLED_NOT_INDEXED', raw=raw.copy())
                   for i in range(40)]
        captured = []
        real_fit = model.fit
        def fit_spy(x, y):
            captured.append((x.copy(), y.copy()))
            return real_fit(x, y)
        with patch.object(model, 'cross_validate', return_value=(.7, None)), patch.object(model, 'fit', side_effect=fit_spy):
            fitted, meta = model.train(records)
        self.assertIsNotNone(fitted)
        self.assertEqual(meta['quality'], 'fair')
        x, y = captured[0]
        np.testing.assert_allclose(x[:20, 0], 20/42)
        np.testing.assert_allclose(x[20:39, 0], 21/42)
        self.assertEqual(x[39, 0], .2)
        self.assertEqual(sum(y), 20)
        self.assertEqual(records[0]['raw']['site_rate'], 999)

    def test_small_or_invalid_fold_samples_are_insufficient(self):
        m, meta = model.train([{'bucket': 'INDEXED'}, {'bucket': 'CRAWLED_NOT_INDEXED'}])
        self.assertIsNone(m)
        self.assertEqual(meta['quality'], 'insufficient')
        X = np.zeros((4, len(model.NAMES)))
        y = np.array([1, 1, 0, 0])
        sites = np.array(['a'] * 4)
        self.assertEqual(model.cross_validate(X, y, sites, np.zeros(4)), (None, None))
        self.assertEqual(model.cross_validate(X, y, sites, np.array([0, 0, 1, 1])), (None, None))



# ---------------------------------------------------------------- specs, the live model and calibrated odds
NOW = dt.datetime(2026, 12, 3, 16, 0, tzinfo=dt.timezone.utc)


def portfolio_db(n=240, seed=5):
    """A small portfolio the model can learn: long pages with links from indexed pages tend to be indexed."""
    rng = np.random.default_rng(seed)
    db = sqlite3.connect(':memory:')
    db.row_factory = sqlite3.Row
    db.executescript(store.SCHEMA)
    for sql in store.MIGRATIONS:
        try:
            db.execute(sql)
        except sqlite3.OperationalError:
            pass
    buckets = ['INDEXED', 'CRAWLED_NOT_INDEXED', 'DISCOVERED_NOT_INDEXED', 'UNKNOWN_TO_GOOGLE']
    hub = 'https://a.test/hub/'
    for i in range(n):
        site = 'a.test' if i % 2 else 'b.test'
        url = f'https://{site}/p{i}/'
        good = rng.uniform() < 0.5
        bucket = 'INDEXED' if (good and rng.uniform() < 0.85) or (not good and rng.uniform() < 0.1) else buckets[1 + i % 3]
        words = max(50, int(rng.normal(1600 if good else 350, 150)))
        day = (NOW - dt.timedelta(days=int(rng.integers(1, 20)))).isoformat()
        db.execute('INSERT INTO urls(url, site, kind, in_sitemap, first_seen, lastmod) VALUES(?,?,?,?,?,?)',
                   (url, site, 'post' if i % 3 else 'page', 1, f'2026-{1 + i % 11:02d}-{1 + i % 27:02d}T00:00:00+00:00',
                    '2026-11-01T00:00:00+00:00'))
        db.execute('INSERT INTO triage(url, site, bucket, flags, value) VALUES(?,?,?,?,?)', (url, site, bucket, '', 3.0))
        db.execute('INSERT INTO audits(url, status, hops, words, title) VALUES(?,?,?,?,?)', (url, 200, 0, words, f'Page {i}'))
        db.execute('INSERT INTO gsc(url, last_crawl) VALUES(?,?)', (url, '2026-11-20T00:00:00+00:00'))
        db.execute('INSERT INTO gsc_history(url, inspected_at, coverage) VALUES(?,?,?)',
                   (url, day, {'INDEXED': 'Submitted and indexed', 'CRAWLED_NOT_INDEXED': 'Crawled - currently not indexed',
                               'DISCOVERED_NOT_INDEXED': 'Discovered - currently not indexed',
                               'UNKNOWN_TO_GOOGLE': 'URL is unknown to Google'}[bucket]))
        if good:
            db.execute('INSERT OR IGNORE INTO links(src, dst, in_content) VALUES(?,?,1)', (hub, url))
    db.execute('INSERT INTO audits(url, status, hops, words) VALUES(?,?,?,?)', (hub, 200, 0, 900))
    db.execute("INSERT INTO triage(url, site, bucket, flags, value) VALUES(?, 'a.test', 'INDEXED', '', 1)", (hub,))
    db.commit()
    return db


def odds_of(db):
    return {r['url']: r['odds'] for r in db.execute('SELECT url, odds FROM triage WHERE odds IS NOT NULL')}


CAL = {'a': 0.4, 'b': -0.9, 'from': '2026-11-26', 'to': '2026-12-03', 'n': 900, 'indexed': 80}


class SpecTests(unittest.TestCase):
    RAW = dict(site_rate=0.3, inl_indexed=2, inl_body=2, inl_all=4, words=900, near_dup=0, thin=0, trust=0,
               bing_impr=0, bing_click=0, age=99, depth=2, in_sitemap=1, is_post=1)

    def test_vector_with_an_interaction_has_15_columns(self):
        v = model.vector(self.RAW, (('is_post', 'log_age'),))
        self.assertEqual(len(v), 15)
        self.assertAlmostEqual(v[-1], np.log1p(99))
        sim = model.vector(model.simulate(dict(self.RAW, is_post=0), 'add_links'), (('is_post', 'log_age'),))
        self.assertEqual(sim[-1], 0.0, 'the product follows the simulated page')
        self.assertEqual(model.vector(self.RAW), model.vector(self.RAW, ())[:14])

    def test_explain_with_an_interaction_model_names_at_most_three_features(self):
        k = len(model.NAMES) + 1
        m = {'w': [0.0] + [-1.0] * k, 'mu': [0.0] * k, 'sd': [1.0] * k,
             'spec': {'name': 'agepost-v1', 'inter': [['is_post', 'log_age']]}}
        x = [5.0] * k                                     # every feature far above the mean, the product too
        out = model.explain(m, x)
        self.assertLessEqual(len(out), 3)
        self.assertTrue(all(isinstance(p, str) for p in out))
        self.assertEqual(model.explain(dict(m, w=[0.0] * (k + 1)), x), [])

    def test_train_stores_the_spec_and_out_of_fold_quality(self):
        db = portfolio_db()
        recs = model.frame(db)
        m, meta = model.train(recs, 'agepost-v1')
        self.assertEqual(m['spec'], {'name': 'agepost-v1', 'inter': [['is_post', 'log_age']]})
        self.assertEqual(len(m['w']), len(model.NAMES) + 2)
        self.assertEqual(meta['spec'], 'agepost-v1')
        self.assertEqual(set(meta['oof']), {'brier', 'ece'})
        self.assertTrue(0 < meta['oof']['brier'] < 0.25)
        m0, meta0 = model.train(recs)
        self.assertEqual(m0['spec']['name'], 'base-v1')
        self.assertEqual(m0['names'], model.NAMES)

    def test_forecast_quality_words(self):
        # ST4: the check compares with ONE flat rate for every page of every site, never each site's own average
        self.assertEqual(model.forecast_quality(None), 'not checked yet')
        self.assertEqual(model.forecast_quality(0.05), 'better than a flat guess')
        self.assertEqual(model.forecast_quality(0.02), 'about the same as a flat guess')
        self.assertEqual(model.forecast_quality(0.001), 'about the same as a flat guess')
        self.assertEqual(model.forecast_quality(0.0), 'no better than a flat guess')
        self.assertEqual(model.forecast_quality(-0.032), 'no better than a flat guess')
        for skill in (None, 0.05, 0.01, -0.2):
            self.assertNotIn('site', model.forecast_quality(skill))


class ScoreTests(unittest.TestCase):
    def score(self, db, ev=None, **kw):
        with patch.object(modeleval, 'daily', return_value=ev):
            return model.score(db, now=kw.pop('now', NOW), **kw)

    def test_absent_live_row_means_base_v1(self):
        db = portfolio_db()
        meta, actions, gains, _ = self.score(db)
        self.assertEqual(meta['live']['name'], 'base-v1')
        self.assertFalse(meta['live']['calibrated'])
        self.assertTrue(meta['live']['why'])
        self.assertEqual(json.loads(db.execute('SELECT data FROM model').fetchone()[0])['model']['spec']['name'], 'base-v1')
        self.assertEqual(store.get_meta(db, model.LIVE_META), {}, 'nothing is written while base-v1 stays live')
        self.assertEqual(meta['forecast_quality'], 'not checked yet')
        self.assertIsNone(meta['forecast'])
        self.assertEqual(meta['shadow'], [])

    def test_a_promotion_is_recorded_and_used_by_the_next_run(self):
        db = portfolio_db()
        ev = {'evaluated_at': NOW.isoformat(), 'promote': 'agepost-v1', 'promote_reason': 'Brier 0.12 vs 0.14',
              'calibrator': None, 'candidates': [{'name': 'agepost-v1', 'n': 1500, 'cut': '2026-11-26'}]}
        with patch.object(model, 'log') as logged:
            meta, *_ = self.score(db, ev)
        live = store.get_meta(db, model.LIVE_META)
        self.assertEqual((live['spec'], live['previous'], live['since']), ('agepost-v1', 'base-v1', NOW.isoformat()))
        self.assertIn('1500 pages', live['why'])
        self.assertIn('agepost-v1 replaces base-v1', logged.call_args_list[0][0][0])
        self.assertEqual(meta['live']['name'], 'agepost-v1')
        meta2, *_ = self.score(db, None, now=NOW + dt.timedelta(days=1))
        self.assertEqual(meta2['live']['name'], 'agepost-v1')
        self.assertEqual(json.loads(db.execute('SELECT data FROM model').fetchone()[0])['model']['spec']['inter'],
                         [['is_post', 'log_age']])

    def test_a_passing_calibrated_spec_is_not_promoted_without_the_owner(self):
        db = portfolio_db()
        specs = {'base-v1': model.SPECS['base-v1'], 'calib-v1': model.SPECS['calib-v1']}
        first = (NOW - dt.timedelta(days=6)).isoformat()                 # its first pass, on the verdicts before
        db.execute("INSERT INTO model_eval(evaluated_at, spec, role, registered_at, decision) VALUES(?,?,?,?,?)",
                   (first, 'calib-v1', 'candidate', model.SPECS['calib-v1']['registered_at'], 'confirming'))
        with patch.object(model, 'SPECS', specs), patch.object(model, 'AUTO_PROMOTE_CALIBRATED', False), \
                patch.object(modeleval, 'too_small', return_value=None), \
                patch.object(modeleval, 'decide', return_value=(True, 'fine')), \
                patch.object(modeleval, 'temporal_platt', return_value=CAL), patch.object(modeleval, 'first_judging_day', return_value=None):
            meta, *_ = model.score(db, now=NOW)
        self.assertEqual(meta['live']['name'], 'base-v1')
        self.assertEqual([(c['name'], c['decision']) for c in meta['shadow']], [('calib-v1', 'passed_needs_owner')])
        self.assertNotIn('spec', store.get_meta(db, model.LIVE_META))
        self.assertIsNotNone(meta['forecast'], 'the live forecast row is read back')
        self.assertIn(meta['forecast_quality'], ('better than a flat guess', 'about the same as a flat guess',
                                                 'no better than a flat guess'))

    def test_the_shadow_test_reads_no_links_of_its_own(self):
        # PF5: score() reads the links table for the model (frame) and hands what it read to the shadow test
        reads, odds = [], []
        for real in (True, False):
            db = portfolio_db()
            seen = []
            db.set_trace_callback(lambda s, seen=seen: seen.append(s) if 'FROM links' in s else None)
            stub = patch.object(modeleval, 'daily', wraps=modeleval.daily) if real else                 patch.object(modeleval, 'daily', return_value=None)
            with stub as daily:
                model.score(db, now=NOW)
            db.set_trace_callback(None)
            self.assertEqual(daily.call_count, 1)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM model_eval WHERE role='live'").fetchone()[0], int(real),
                             'the real shadow test scored the live model')
            reads.append(len(seen))
            odds.append(odds_of(db))
        self.assertEqual(reads[0], reads[1], 'the shadow test reads the links table no more than score() without it')
        self.assertEqual(odds[0], odds[1])

    def test_a_failing_shadow_test_does_not_stop_the_odds(self):
        db = portfolio_db()
        with patch.object(modeleval, 'daily', side_effect=RuntimeError('boom')), patch.object(model, 'log') as logged:
            meta, actions, *_ = model.score(db, now=NOW)
        self.assertEqual(meta['live']['name'], 'base-v1')
        self.assertTrue(actions)
        self.assertIn('[model] shadow test failed: RuntimeError: boom', logged.call_args_list[0][0][0])

    def test_calibrated_odds_are_monotone_and_shared_by_now_and_after(self):
        db = portfolio_db()
        frozen = dt.datetime.now(dt.timezone.utc)      # page ages count from one instant in both runs, however slow
        clock = patch.object(model, 'days_since', lambda s: (frozen - model.parse_ts(s)).total_seconds() / 86400
                             if model.parse_ts(s) else None)
        with clock:
            _, raw_actions, *_ = self.score(db, max_actions=500, per_site=500)
        raw = odds_of(db)
        store.set_meta(db, model.LIVE_META, spec='calib-v1', since='2026-12-01T00:00:00+00:00', why='test',
                       calibrator=CAL, calibrated_on=(NOW - dt.timedelta(hours=5)).isoformat(), calibrator_spec='calib-v1')
        with clock:
            meta, actions, *_ = self.score(db, max_actions=500, per_site=500)
        cal = odds_of(db)
        self.assertTrue(meta['live']['calibrated'])
        self.assertEqual(meta['live']['calibrator'], CAL)
        urls = sorted(raw, key=lambda u: raw[u])
        expect = modeleval.apply_calibrator(CAL, np.array([raw[u] for u in urls]))
        np.testing.assert_allclose([cal[u] for u in urls], expect, atol=2e-4)
        self.assertTrue(all(np.diff([cal[u] for u in urls]) >= -2e-4),    # odds are stored to 4 decimals: ties may swap
                        'the order of the odds is kept')
        before = {(a['url'], a['action']): a for a in raw_actions}
        both = [(before[(a['url'], a['action'])], a) for a in actions if (a['url'], a['action']) in before and a['action'] != 'request'
                and 0.02 < before[(a['url'], a['action'])]['p_now'] and before[(a['url'], a['action'])]['p_after'] < 0.95]   # 3-decimal rounding
        self.assertTrue(both)
        for b, a in both:
            self.assertAlmostEqual(a['p_now'], float(modeleval.apply_calibrator(CAL, np.array([b['p_now']]))[0]), delta=3e-3)
            self.assertAlmostEqual(a['p_after'], float(modeleval.apply_calibrator(CAL, np.array([b['p_after']]))[0]), delta=3e-3)

    def test_a_stale_calibrator_is_not_applied(self):
        db = portfolio_db()
        self.score(db)
        raw = odds_of(db)
        store.set_meta(db, model.LIVE_META, spec='calib-v1', since='2026-11-01T00:00:00+00:00', why='test',
                       calibrator=CAL, calibrated_on=(NOW - dt.timedelta(days=4)).isoformat(), calibrator_spec='calib-v1')
        meta, *_ = self.score(db)
        self.assertFalse(meta['live']['calibrated'])
        self.assertIsNone(meta['live']['calibrator'])
        stale = odds_of(db)
        self.assertEqual(set(stale), set(raw))
        for u in raw:
            self.assertAlmostEqual(stale[u], raw[u], delta=1e-4)

    def test_the_index_multiplier_scales_link_gains(self):
        db = portfolio_db()
        _, full, gains, _ = self.score(db, max_actions=500, per_site=500)
        _, half, gains_half, _ = self.score(db, max_actions=500, per_site=500, calibration={'index': 0.5, 'request': 1.0})
        g = {(a['url'], a['action']): a['gain'] for a in full}
        links = [a for a in half if a['action'] == 'add_links']
        self.assertTrue(links)
        for a in half:
            want = g[(a['url'], a['action'])] * (0.5 if a['action'] == 'add_links' else 1.0)
            self.assertAlmostEqual(a['gain'], want, delta=1e-4)
        self.assertEqual(set(gains_half['add_links']), set(gains['add_links']))
        for u, g in gains['add_links'].items():
            self.assertAlmostEqual(gains_half['add_links'][u], g, places=6, msg='links.propose applies the multiplier itself')

    def test_the_shadow_test_knows_when_the_live_model_went_live(self):
        db = portfolio_db()
        store.set_meta(db, model.LIVE_META, spec='agepost-v1', since='2026-11-20T10:00:00+00:00', why='test')
        with patch.object(modeleval, 'daily', return_value=None) as daily:
            model.score(db, now=NOW)
        self.assertEqual(daily.call_args.kwargs.get('since'), '2026-11-20T10:00:00+00:00')
        self.assertEqual(daily.call_args.args[2], 'agepost-v1')

    def test_a_candidate_waiting_on_one_site_is_flagged(self):
        db = portfolio_db()
        why = modeleval.too_small(5000, 800, 140, 14.2, ('tenderatlas.shop', 0.7))
        db.execute("INSERT INTO model_eval(evaluated_at, spec, role, registered_at, decision, reason, n_test) "
                   "VALUES('2026-12-02T10:00:00+00:00', 'agepost-v1', 'candidate', '2026-12-03', 'waiting', ?, 5000)", (why,))
        db.execute("INSERT INTO model_eval(evaluated_at, spec, role, registered_at, decision, reason, n_test) "
                   "VALUES('2026-12-02T10:00:00+00:00', 'calib-v1', 'candidate', '2026-12-03', 'waiting', "
                   "'not enough later verdicts yet (10, ...)', 10)")
        meta, *_ = self.score(db)
        self.assertEqual({c['name']: c['one_site'] for c in meta['shadow']}, {'agepost-v1': True, 'calib-v1': False})

    def test_meta_reads_the_latest_evaluation_back(self):
        db = portfolio_db()
        rows = [('2026-12-02T10:00:00+00:00', 'base-v1', 'live', None, '2026-11-25', 4000, 1200, 100, 40, 0.15, 0.1, 0.6, 0.55, 0.7,
                 None, None, None, 'live', None, None),
                ('2026-12-02T10:00:00+00:00', 'baseline', 'baseline', None, '2026-11-25', 4000, 1200, 100, 40, 0.145, 0.05, None,
                 None, None, None, None, None, 'baseline', None, None),
                ('2026-12-02T10:00:00+00:00', 'agepost-v1', 'candidate', '2026-12-03', '2026-12-04', 4000, 0, 0, 0, None, None,
                 None, None, None, None, None, None, 'waiting', 'not enough later verdicts yet (0, ...)', None)]
        db.executemany('INSERT INTO model_eval VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)', rows)
        meta, *_ = self.score(db)
        f = meta['forecast']
        self.assertEqual((f['n'], f['cut'], f['base_rate_brier']), (1200, '2026-11-25', 0.145))
        self.assertAlmostEqual(f['skill'], round(1 - 0.15 / 0.145, 4))
        self.assertEqual(meta['forecast_quality'], 'no better than a flat guess')
        self.assertEqual(meta['shadow'][0]['name'], 'agepost-v1')
        self.assertEqual(meta['shadow'][0]['decision'], 'waiting')


if __name__ == '__main__':
    unittest.main()
