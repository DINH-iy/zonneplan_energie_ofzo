"""Behavioral regression tests: all use isolated SQLite, no live credentials."""
import json
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from random import Random
from unittest.mock import patch

import common
import train
from common import TZ, day_ahead_cutoff, db, get_state, init_db, local, midnight, quarters, stamp
from fetch import parse_prices
from model import fit, forecast
from notify import cheap_alert, daily, window
from score import accuracy, score


class AppTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old_data, self.old_model = common.DATA, train.MODEL_PATH
        common.DATA = Path(self.tmp.name)
        train.MODEL_PATH = common.DATA / 'model.pkl'
        self.at = datetime(2026, 12, 3, 15, 30, tzinfo=TZ)
        self.env = patch.dict(os.environ, {'CHARGER_KW':'10.6','CAR_USABLE_KWH':'75',
                             'COMMUTE_ONE_WAY_KM':'65','MAX_SOC':'90','CHARGE_HOURS':'3',
                             'NOTIFICATION_CHANNEL':'discord',
                             'HA_URL':'','HA_TOKEN':'','HA_SOC_ENTITY':'',
                             'POLESTAR_CLIENT_ID':'','POLESTAR_CLIENT_SECRET':'',
                             'POLESTAR_ACCOUNT_ID':'','POLESTAR_VIN':''})
        self.env.start()
        init_db()

    def tearDown(self):
        self.env.stop()
        common.DATA, train.MODEL_PATH = self.old_data, self.old_model
        self.tmp.cleanup()

    def seed(self, days=30):
        today = self.at.date()
        with db() as c:
            rows = []
            for d in range(days, -2, -1):
                day = today-timedelta(days=d)
                for ts in quarters(day):
                    # A predictable time-of-day signal with varying quarter prices.
                    p = .20 + local(ts).hour*.004 + (local(ts).minute//15)*.001
                    seen = stamp(midnight(day-timedelta(days=1)))+15*3600
                    rows.append((ts,p,seen))
            c.executemany('INSERT OR REPLACE INTO prices VALUES(?,?,?)',rows)

    def test_dst_days_and_unique_repeated_quarters(self):
        self.assertEqual(len(quarters(date(2026,3,29))),92)
        fall=quarters(date(2026,10,25))
        self.assertEqual(len(fall),100)
        self.assertEqual(len(set(fall)),100)
        self.assertEqual(len([t for t in fall if local(t).hour==2]),8)

    def test_api_schema_preserves_all_in_and_negative_prices(self):
        ts=quarters(self.at.date())[0]
        payload={'today':[{'t':datetime.fromtimestamp(ts,TZ).isoformat(),'price':-.012}],
                 'tomorrow':[],'energy_tax':.15}
        self.assertEqual(parse_prices(payload,self.at),{ts:-.012})
        payload['today'][0]['t']='2020-01-01T00:00:00Z'
        with self.assertRaises(ValueError):
            parse_prices(payload,self.at)

    def test_regional_weather_aligns_solar_and_wind_on_clock_change(self):
        from fetch import MARKET_WEATHER_GROUPS, parse_market_weather
        at = datetime(2026, 3, 28, 15, 30, tzinfo=TZ)
        start = stamp(midnight(at.date()+timedelta(days=1)))
        end = stamp(midnight(at.date()+timedelta(days=8)))
        times = list(range(start, end+3600, 3600))
        payload = []
        for field, sites in MARKET_WEATHER_GROUPS:
            for site in sites:
                index = len(payload)
                values = [10*index + hour for hour in range(len(times))]
                payload.append({'hourly': {'time': times, field: values}})
        rows, complete = parse_market_weather(payload, at)
        self.assertTrue(complete)
        self.assertEqual(len(rows), 167)
        self.assertEqual(rows[0], (stamp(at), start, 11., 35., 60.))
        payload[0]['hourly']['shortwave_radiation'][1] = None
        rows, complete = parse_market_weather(payload, at)
        self.assertFalse(complete)
        self.assertEqual(rows[0], (stamp(at), start, None, 35., 60.))

    def test_scoring_uses_previous_day_blind_forecast_not_published_prices(self):
        self.seed(3)
        day=self.at.date()-timedelta(days=1)
        issue=stamp(midnight(day-timedelta(days=1)))+15*3600
        with db() as c:
            actual=c.execute('SELECT ts,price FROM prices').fetchall()
            for r in actual:
                if local(r['ts']).date()==day:
                    p=r['price']
                    c.execute('INSERT INTO forecasts VALUES(?,?,?,?,?,?)',
                              (issue,r['ts'],p-.1,p+.04,p+.1,'baseline'))
                    c.execute('INSERT INTO forecasts VALUES(?,?,?,?,?,?)',
                              (issue,r['ts'],p,p,p,'published'))
        score(self.at)
        self.assertAlmostEqual(accuracy(1,self.at),.04)
        score(self.at)
        with db() as c:
            self.assertEqual(c.execute('SELECT COUNT(*) FROM scores').fetchone()[0],1)

    def test_daily_error_scores_yesterdays_forecast_for_today(self):
        from notify import format_daily

        self.seed(3)
        today = self.at.date()
        earlier = day_ahead_cutoff(today) - 60
        latest = day_ahead_cutoff(today)
        times = quarters(today)
        for issued, error in ((earlier, .08), (latest, .03)):
            with db() as c:
                actual = c.execute('SELECT ts,price FROM prices WHERE ts>=? AND ts<?',
                                   (times[0], times[-1]+900)).fetchall()
                c.executemany('INSERT INTO forecasts VALUES(?,?,?,?,?,?)',
                              [(issued, ts, p-.1, p+error, p+.1, 'baseline') for ts, p in actual])
            score(self.at)
        self.assertAlmostEqual(accuracy(1, self.at, include_today=True), .03)
        self.assertIsNone(accuracy(1, self.at))
        tomorrow = quarters(today + timedelta(days=1))
        rows = [dict(ts=ts, p10=.2, p50=.2, p90=.2, source='published') for ts in tomorrow]
        self.assertIn('Yesterday’s forecast for today missed by €0.030/kWh',
                      format_daily(rows, self.at, include_car=False))

    def test_quality_checks_live_estimates_and_pairs_with_as_of_baseline(self):
        from score import forecast_quality
        self.seed(12)
        delivery = self.at.date()-timedelta(days=1)
        times = quarters(delivery)
        issue = stamp(midnight(delivery-timedelta(days=2)))+15*3600
        old = stamp(midnight(delivery-timedelta(days=7)))+15*3600
        with db() as c:
            c.execute('UPDATE prices SET price=.4 WHERE ts>=? AND ts<?', (times[0], times[-1]+900))
            # The second weekly reference only entered the history after issue.
            c.execute('UPDATE prices SET first_seen=? WHERE ts=?',
                      (issue+1, quarters(delivery-timedelta(days=7))[2]))
            c.executemany('INSERT INTO forecasts VALUES(?,?,?,?,?,?)', [
                (issue, times[0], .25, .35, .45, 'estimate'),
                (issue, times[1], .4, .4, .4, 'published'),
                (issue, times[2], .15, .20, .25, 'estimate'),
                (issue-1, times[0], .1, .1, .1, 'estimate'),
                (issue, times[0], .05, .1, .15, 'model'),
                (old, times[0], .3, .35, .4, 'estimate'),
            ])
            report = forecast_quality(c, at=self.at)
        self.assertEqual(set(report), {2, 7})
        self.assertEqual(report[2]['quarters'], 2)
        self.assertAlmostEqual(report[2]['mae'], .125)
        self.assertAlmostEqual(report[2]['coverage'], .5)
        self.assertEqual(report[2]['paired_quarters'], 1)
        self.assertAlmostEqual(report[2]['paired_mae'], .05)
        self.assertAlmostEqual(report[2]['weekly_baseline_mae'], .2)
        self.assertEqual(report[7]['paired_quarters'], 1)

    def test_crossed_forecast_bounds_preserve_the_fixed_median(self):
        from unittest.mock import Mock
        day = self.at.date()+timedelta(days=1)
        def fixed_model(value):
            return Mock(predict=Mock(return_value=[value]*len(quarters(day))))
        bundle = dict(models={.1: fixed_model(.35), .5: fixed_model(.2), .9: fixed_model(.18)},
                      center=.2, spread=.1)
        rows = forecast(bundle, {}, [], stamp(self.at), day, days=1)
        self.assertEqual({(r['p10'], r['p50'], r['p90']) for r in rows}, {(.2, .2, .2)})

    def test_no_future_actual_lags_in_blind_recursive_forecast(self):
        tomorrow=self.at.date()+timedelta(days=1)
        history={t:.2 for t in quarters(self.at.date())}
        history.update({t:9. for t in quarters(tomorrow)})
        bundle=fit({t:.2 for t in quarters(self.at.date())},[],stamp(midnight(tomorrow)),None)
        rows=forecast(bundle,history,[],stamp(self.at),tomorrow)
        self.assertEqual(len(rows),672)
        self.assertTrue(all(abs(r['p50']-.2)<1e-8 for r in rows))
        self.assertTrue(all(r['p10']<=r['p50']<=r['p90'] for r in rows))

    def test_training_excludes_tomorrow_labels(self):
        self.seed(3)
        tomorrow=self.at.date()+timedelta(days=1)
        with db() as c:
            c.execute('UPDATE prices SET price=100 WHERE ts>=?',(stamp(midnight(tomorrow)),))
        bundle=train.train(self.at)
        self.assertLess(bundle['center'],1)
        self.assertFalse(bundle['models'])

    def test_external_benchmark_snapshots_only_full_unpublished_hours(self):
        from predict import benchmark_prices

        at = self.at.replace(hour=11)
        first = quarters(at.date() + timedelta(days=1))[0]
        rows = [dict(ts=first + i*900, p50=.20 + .01*i) for i in range(8)]
        with db() as c:
            c.execute('INSERT INTO prices VALUES(?,?,?)', (first + 900, .29, stamp(at)))
        bundle = {'issued': stamp(at) - 1}
        with patch('predict.load_model', return_value=bundle), patch('predict.forecast', return_value=rows):
            hours = benchmark_prices(at)
        self.assertEqual(list(hours), [first + 3600])
        self.assertAlmostEqual(hours[first + 3600], .255)
        with db() as c:
            self.assertEqual(c.execute('SELECT count(*) FROM forecasts').fetchone()[0], 0)

    def test_external_benchmark_is_due_before_day_ahead_prices(self):
        from main import tick
        from predict import benchmark_prices

        at = self.at.replace(hour=11, minute=30)
        with patch('main.daily_job'), patch('notify.advice_rows', return_value=[]), \
                patch('notify.cheap_alert'), patch('notify.flush'), \
                patch('external_benchmark.fetch_benchmark') as benchmark, \
                patch.dict(os.environ, {'NOTIFICATION_CHANNEL': 'off'}):
            tick(at - timedelta(minutes=1))
            tick(at)
            tick(at + timedelta(minutes=30))
        benchmark.assert_called_once_with(at, own_prices=benchmark_prices)

    def test_fourteen_day_gate_retains_better_incumbent(self):
        self.seed(30)
        bundle=train.train(self.at)
        with db() as c:
            comparison=c.execute('SELECT * FROM comparisons').fetchone()
        self.assertEqual(comparison['days'],14)
        self.assertIsNotNone(comparison['old_mae'])
        self.assertIsNotNone(comparison['new_mae'])
        # This synthetic profile repeats exactly, so the baseline already wins.
        self.assertEqual(comparison['selected'],'incumbent retained')
        self.assertFalse(bundle['models'])

    def test_backtest_replays_scheduled_published_lags_and_scores_estimates(self):
        day = self.at.date()
        origin = day_ahead_cutoff(day)
        first, late = quarters(day)[:2]
        following = quarters(day + timedelta(days=1))[0]
        previous = quarters(day - timedelta(days=1))[-1]
        archive_day = quarters(day - timedelta(days=20))
        prices = {ts: .20 for offset in range(1, 17) for ts in quarters(day - timedelta(days=offset))}
        prices.update({first: .4, late: .6, following: .5})
        seen = dict.fromkeys(prices, origin - 1)
        seen.update({first: origin, late: origin + 1, following: origin + 2, previous: origin + 1})
        predicted = [dict(ts=first, p50=9), dict(ts=late, p50=.4), dict(ts=following, p50=.4)]
        archive = {archive_day[0]: (.13, origin), archive_day[1]: (.15, origin + 1),
                   previous: (.16, origin + 1), following: (.68, origin - 1)}
        with patch('train.fit', return_value={}) as fit_trial, \
                patch('train.forecast', side_effect=(predicted, [])) as forecast_trial:
            error = train.backtest(None, prices, [], seen, [day, day + timedelta(days=1)], archive=archive)
        self.assertAlmostEqual(error, .15)
        first_training = fit_trial.call_args_list[0].args[0]
        self.assertEqual(first_training[archive_day[0]], .13)
        self.assertNotIn(archive_day[1], first_training)
        self.assertNotIn(previous, first_training)
        self.assertNotIn(following, first_training)
        call = forecast_trial.call_args_list[0]
        self.assertEqual(local(call.args[3]).strftime('%H:%M:%S'), '15:30:59')
        self.assertEqual(call.kwargs['known'], {first: .4})

    def test_forecast_saves_separate_published_and_blind_series(self):
        self.seed(3)
        import predict
        bundle=train.train(self.at)
        with patch.object(predict,'DATA',common.DATA):
            rows=predict.predict(bundle,self.at)
        self.assertEqual(len(rows),672)
        tomorrow=self.at.date()+timedelta(days=1)
        self.assertTrue(all(r['source']=='published' for r in rows if local(r['ts']).date()==tomorrow))
        with db() as c:
            kinds={r[0] for r in c.execute('SELECT DISTINCT source FROM forecasts')}
        self.assertEqual(kinds,{'baseline','published','estimate'})
        self.assertTrue((common.DATA/'forecast.json').exists())

    def test_trained_quantile_path_and_full_dst_horizon(self):
        self.seed(16)
        from model import load_history
        prices, weather=load_history(stamp(self.at))
        bundle=fit(prices,weather,stamp(midnight(self.at.date()+timedelta(days=1))),
                   {'max_leaf_nodes':15,'l2_regularization':1.})
        self.assertEqual(set(bundle['models']),{.1,.5,.9})
        # A saved model from before the regional features has no layout flag.
        bundle.pop('market_weather')
        rows=forecast(bundle,prices,weather,stamp(self.at),date(2027,3,26))
        self.assertEqual(len(rows),668)  # includes the 92-quarter spring day
        self.assertTrue(all(r['p10']<=r['p50']<=r['p90'] for r in rows))

    def test_regional_model_requires_as_issued_history_and_learns_solar_signal(self):
        from common import set_state
        from model import load_history
        from predict import predict

        random = Random(23)
        price_rows, weather_rows = [], []
        for offset in range(31, -1, -1):
            day = self.at.date()-timedelta(days=offset)
            issued = day_ahead_cutoff(day)-20
            hours = sorted({ts // 3600 * 3600 for ts in quarters(day)})
            for hour in hours:
                # The synthetic price reacts to an irregular solar signal, so
                # hour-of-day and price lag features cannot explain it alone.
                sunny = random.choice([False, True])
                weather_rows.append((issued, hour, 800. if sunny else 0., 8., 10.))
                price_rows.extend((ts, .12 if sunny else .45, issued)
                                  for ts in range(hour, hour+3600, 900))
        with db() as c:
            c.executemany('INSERT INTO prices VALUES(?,?,?)', price_rows)
            # Later revisions for prior days cannot count at historical origins.
            c.executemany('INSERT INTO market_weather VALUES(?,?,?,?,?)',
                          [(stamp(self.at), *row[1:]) for row in weather_rows])
        incumbent = {'max_leaf_nodes': 15, 'l2_regularization': 1.0}
        set_state('champion_params', incumbent)
        with patch('train.backtest', return_value=.2) as backtest:
            waiting = train.train(self.at)
        self.assertFalse(waiting['market_weather'])
        self.assertFalse(any(call.args[0].get('market_weather') for call in backtest.call_args_list))

        with db() as c:
            c.executemany('INSERT INTO market_weather VALUES(?,?,?,?,?)', weather_rows)
        bundle = train.train(self.at)
        self.assertTrue(bundle['market_weather'])
        self.assertEqual(get_state('champion_params'), dict(incumbent, market_weather=True))
        with db() as c:
            comparison = c.execute('SELECT * FROM comparisons').fetchone()
        self.assertLess(comparison['new_mae'], comparison['old_mae'])

        prices, weather = load_history(stamp(self.at))
        tomorrow = self.at.date()+timedelta(days=1)
        hour = quarters(tomorrow)[0]
        regional = dict(issued=stamp(self.at), ts=hour, dutch_solar=0.,
                        north_sea_wind=8., northern_german_wind=10.)
        sunny = dict(regional, dutch_solar=800.)
        late = dict(sunny, issued=stamp(self.at)+1)
        cloudy_forecast = forecast(bundle, prices, weather, stamp(self.at), tomorrow,
                                   days=1, market_rows=[regional, late])
        with db() as c:
            c.execute('INSERT INTO market_weather VALUES(?,?,?,?,?)', tuple(sunny.values()))
        with patch('predict.DATA', common.DATA):
            live = predict(bundle, self.at)
        self.assertGreater(cloudy_forecast[0]['p50']-live[0]['p50'], .2)
        exported = json.loads((common.DATA/'forecast.json').read_text(encoding='utf-8'))
        self.assertTrue(exported['regional_weather_in_model'])

    def test_daily_failure_streak_dedup_and_recovery(self):
        from main import failure_tracking
        for offset in range(3):
            at=self.at+timedelta(days=offset)
            failure_tracking({'prices':False},at)
            failure_tracking({'prices':False},at)
        self.assertEqual(get_state('fetch_health:prices')['count'],3)
        with db() as c:
            self.assertEqual(c.execute('SELECT COUNT(*) FROM outbox').fetchone()[0],1)
        failure_tracking({'prices':True},self.at+timedelta(days=2,hours=1))
        self.assertEqual(get_state('fetch_health:prices')['count'],0)

    def test_cheap_alert_historical_threshold_and_daily_cap(self):
        self.seed(30)
        start=(stamp(self.at)+3600)//900*900
        rows=[dict(ts=start+i*900,p10=.08,p50=.10,p90=.12,source='estimate') for i in range(12)]
        cheap_alert(rows,self.at)
        cheap_alert(rows,self.at)
        with db() as c:
            self.assertEqual(c.execute('SELECT COUNT(*) FROM outbox').fetchone()[0],1)

    def test_windows_cannot_bridge_data_gap(self):
        rows=[dict(ts=i*900,p10=.1,p50=.2,p90=.3,source='estimate') for i in [0,1,3,4]]
        self.assertIsNone(window(rows,4))

    def test_commute_weather_and_charge_ahead_of_expensive_days(self):
        from car import COMMUTE_ENERGY_BUFFER, commute_configuration, commute_kwh, plan, record_soc
        cfg = commute_configuration()
        self.assertGreater(commute_kwh(-5, 55, 22, headwind=8, rain=1),
                           commute_kwh(20, 55, 22, headwind=-5))
        at=datetime(2026,12,6,18,0,tzinfo=TZ) # Sunday before commute week
        record_soc(40,at)
        monday = at.date()+timedelta(days=1)
        hours = [stamp(midnight(monday))+h*3600 for h in (7, 8, 17, 18)]
        with db() as c:
            c.executemany('INSERT INTO weather VALUES(?,?,?,?,?,?)',
                          [(stamp(at), ts, 10., 3., 0., 100.) for ts in hours])
            c.executemany('INSERT INTO market_weather VALUES(?,?,?,?,?)',
                          [(stamp(at), ts, 0., 30., 30.) for ts in hours])
            c.executemany('INSERT INTO commute_weather VALUES(?,?,?,?,?,?)', [
                (stamp(at), hours[0], 10., 4., -2., 0.),
                (stamp(at), hours[1], 10., 4., -2., 0.),
                (stamp(at), hours[2], 15., 3., -4., 1.),
                (stamp(at), hours[3], -10., 15., 20., 5.),
            ])
        rows=[]
        for i in range(7*96):
            ts=stamp(at)+900*i
            p=.1 if local(ts).date()<=date(2026,12,7) and local(ts).hour<7 else .6
            rows.append(dict(ts=ts,p10=p,p50=p,p90=p,source='published'))
        result=plan(rows,at)
        self.assertEqual(result['status'],'ok')
        out = commute_kwh(10, cfg.outbound_km, cfg.base_kwh_per_100km, headwind=4)
        back = commute_kwh(15, cfg.return_km, cfg.base_kwh_per_100km, headwind=-4, rain=1)
        self.assertAlmostEqual(result['tomorrow_roundtrip_kwh'], (out + back) * COMMUTE_ENERGY_BUFFER)
        early=[s for s in result['sessions'] if s['start']<stamp(midnight(date(2026,12,7)))+7*3600]
        self.assertTrue(early)
        self.assertGreater(max(s['target_soc'] for s in early),85)
        self.assertTrue(all(s['target_soc']<=90.001 for s in result['sessions']))
        self.assertTrue(all(s['end'] - s['start'] >= 3600 for s in result['sessions']))
        stale=plan(rows,at+timedelta(hours=13))
        self.assertIn('out of date',stale['status'])

    def test_charging_prefers_a_cheap_published_hour_to_isolated_low_prices(self):
        from car import plan

        at = datetime(2026, 12, 6, 22, 45, tzinfo=TZ)
        published_hour = stamp(at.replace(day=7, hour=3, minute=0))
        estimated_hour = published_hour - 7200
        rows = []
        for i in range(96):
            ts = stamp(at) + i * 900
            published = not estimated_hour <= ts < estimated_hour + 3600
            if estimated_hour <= ts < estimated_hour + 3600 or published_hour <= ts < published_hour + 3600:
                price = .20
            else:
                price = .05 if i == 0 else .42
            rows.append(dict(ts=ts, p10=price, p50=price, p90=price, source='published' if published else 'estimate'))
        settings = {'COMMUTE_DAYS': '0', 'DEPARTURE_TIME': '08:00', 'RETURN_TIME': '18:00', 'RESERVE_SOC': '20'}
        with patch.dict(os.environ, settings), patch('car.planning_commute', return_value=(4, 4)):
            result = plan(rows, at, reading={'soc': 20, 'stale': False})
            rows[1]['source'] = 'estimate'
            unconfirmed = plan(rows, at, reading={'soc': 20, 'stale': False})

        self.assertEqual(result['status'], 'ok')
        self.assertEqual(len(result['sessions']), 1)
        first = result['sessions'][0]
        self.assertEqual((first['start'], first['end']), (published_hour, published_hour + 3600))
        self.assertAlmostEqual(first['grid_kwh'], 10.6)
        self.assertEqual(result['saving_vs_now'], 1.35)
        self.assertIsNone(unconfirmed['saving_vs_now'])

    def test_charging_with_less_than_an_hour_before_a_trip_has_no_normal_target(self):
        from car import plan

        at = datetime(2026, 12, 7, 7, 15, tzinfo=TZ)
        rows = [dict(ts=stamp(at) + 900*i, p10=.30, p50=.30, p90=.30, source='published') for i in range(96)]
        settings = {'COMMUTE_DAYS': '0', 'DEPARTURE_TIME': '08:00', 'RETURN_TIME': '18:00', 'RESERVE_SOC': '20'}
        with patch.dict(os.environ, settings), patch('car.planning_commute', return_value=(3, 3)):
            result = plan(rows, at, reading={'soc': 20, 'stale': False})

        self.assertIn('unavailable before the next trip', result['status'])
        self.assertNotIn('sessions', result)

    def test_charging_does_not_make_an_hour_by_exceeding_headroom(self):
        from car import plan

        at = datetime(2026, 12, 6, 23, 0, tzinfo=TZ)
        rows = [dict(ts=stamp(at) + 900*i, p10=.30, p50=.30, p90=.30, source='published') for i in range(96)]
        settings = {'COMMUTE_DAYS': '0', 'DEPARTURE_TIME': '08:00', 'RETURN_TIME': '18:00',
                    'RESERVE_SOC': '20', 'MAX_SOC': '25'}
        with patch.dict(os.environ, settings), patch('car.planning_commute', return_value=(1.7, 1.7)):
            result = plan(rows, at, reading={'soc': 21, 'stale': False})

        self.assertIn('No safe one-hour charging plan', result['status'])
        self.assertNotIn('sessions', result)

    def test_scheduler_still_runs_at_1530_after_early_boot(self):
        from main import tick
        from common import set_state
        early=self.at.replace(hour=10)
        set_state('daily_attempt',dict(day=early.date().isoformat(),at=stamp(early),complete=True))
        with patch('main.daily_job') as job, patch('notify.advice_rows',return_value=[]), \
             patch('notify.cheap_alert'),patch('notify.flush'):
            tick(self.at)
        job.assert_called_once()

    def test_discord_delivery_remembers_success_and_hides_mentions(self):
        from notify import enqueue, flush
        enqueue('test','@everyone test',self.at+timedelta(hours=1),self.at)
        with patch.dict(os.environ,{'DISCORD_WEBHOOK_URL':'https://discord.com/api/webhooks/123/fake'}):
            with patch('notify.requests.post') as post:
                post.return_value.raise_for_status.return_value=None
                flush(self.at)
                flush(self.at)
                self.assertEqual(post.call_count,1)
                self.assertEqual(post.call_args.kwargs['json']['allowed_mentions'],{'parse':[]})

    def test_daily_preview_once_per_window_without_icons(self):
        from notify import format_daily

        at = datetime(2026, 12, 4, 15, 30, tzinfo=TZ)
        rows = []
        for ts in quarters(at.date()+timedelta(days=1)):
            hour, minute = local(ts).hour, local(ts).minute
            mins = 60*hour + minute
            price = .399 if 180 <= mins < 360 else .546 if 1035 <= mins < 1095 else .46
            rows.append(dict(ts=ts, p10=price, p50=price, p90=price, source='published'))
        text = format_daily(rows, at)
        self.assertIn('**Saturday, 5 December**\n', text)
        self.assertIn('**Cheapest 3 h** 03:00–06:00 at €0.399/kWh', text)
        self.assertIn('**Most expensive hour** 17:15–18:15 at €0.546/kWh', text)
        self.assertEqual(text.count('03:00–06:00'), 1)
        self.assertIn('**Polestar**\nBattery reading unavailable.', text)
        self.assertNotRegex(text, '[⚡🚗👍👎]')

    def test_weekly_accuracy_waits_for_complete_delivery_days_by_lead(self):
        from notify import format_weekly, weekly

        self.seed(30)
        forecasts = []
        for offset in range(1, 15):
            delivery = self.at.date()-timedelta(days=offset)
            for lead in (2, 7):
                issue = stamp(midnight(delivery-timedelta(days=lead)))+15*3600
                times = quarters(delivery)
                if offset == 14 and lead == 7:
                    times = times[:-1]  # A partial D+7 estimate cannot finish the warmup.
                forecasts.extend((issue, ts, .10, .25, .40, 'estimate') for ts in times)
        with db() as c:
            c.executemany('INSERT INTO forecasts VALUES(?,?,?,?,?,?)', forecasts)
        rows = [dict(ts=ts, p10=.10, p50=.25, p90=.40, source='estimate')
                for offset in range(1, 8) for ts in quarters(self.at.date()+timedelta(days=offset))]
        text = format_weekly(rows, self.at)
        for offset in range(1, 8):
            day = self.at.date()+timedelta(days=offset)
            self.assertIn(f'{day:%a %d %b}', text)
        self.assertIn('2 days ahead: €', text)
        self.assertIn('7 days ahead: collecting data (13/14 days).', text)
        self.assertLess(len(text), 1950)
        self.assertNotRegex(text, '[📊👍👎]')
        weekly(rows, self.at)
        with patch('notify.format_weekly') as format_again:
            weekly(rows, self.at+timedelta(minutes=1))
        format_again.assert_not_called()

    def test_webhook_records_and_refreshes_aggregate_feedback(self):
        from feedback import poll
        from notify import enqueue, flush

        config = {'DISCORD_WEBHOOK_URL': 'https://discord.com/api/webhooks/123/fake', 'DISCORD_FEEDBACK': '1'}
        enqueue('daily:sample', 'A forecast', self.at+timedelta(hours=1), self.at)
        with patch.dict(os.environ, config), patch('notify.requests.post') as post, patch('feedback.requests.get') as get:
            post.return_value.json.return_value = {'id': '456'}
            get.return_value.status_code = 200
            get.return_value.json.return_value = {'reactions': [
                {'emoji': {'name': '👍🏻'}, 'count': 2}, {'emoji': {'name': '👎'}, 'count': 1},
                {'emoji': {'name': 'unrelated'}, 'count': 500}]}
            flush(self.at)
            poll(self.at)
            poll(self.at+timedelta(minutes=1))
            get.assert_called_once()
            self.assertTrue(get.call_args.args[0].endswith('/messages/456'))
        with db() as c:
            self.assertEqual(tuple(c.execute('SELECT thumbs_up,thumbs_down FROM feedback').fetchone()), (2, 1))

    def test_polestar_reads_official_battery_measurement_and_keeps_newer_manual_value(self):
        from car import record_soc, vehicle
        from polestar import BASE_URL, read_battery

        config = {'POLESTAR_CLIENT_ID': 'client-id', 'POLESTAR_CLIENT_SECRET': 'fake-secret',
                  'POLESTAR_ACCOUNT_ID': 'account-id', 'POLESTAR_VIN': ''}
        vin = 'LPSVSEDE1ML000001'
        measured = self.at-timedelta(hours=2)
        with patch.dict(os.environ, config), patch('polestar.requests.post') as post, patch('polestar.requests.get') as get:
            post.return_value.status_code = get.return_value.status_code = 200
            post.return_value.json.return_value = {'accessToken': 'fake-token'}
            get.return_value.json.side_effect = [{'data': [vin]}, {'data': {
                'timestamp': {'seconds': str(stamp(measured))}, 'batteryChargeLevelPercentage': 42,
                'estimatedDistanceToEmptyKm': 140, 'chargingStatusV2': 'CHARGING_STATUS_V2_CHARGING',
                'estimatedChargingTimeToFullMinutes': 95,
            }}]
            reading = read_battery(self.at)
            self.assertEqual((reading['soc'], reading['updated'], reading['charging']), (42, stamp(measured), 'Charging'))
            self.assertTrue(post.call_args.args[0].startswith(BASE_URL))
            self.assertEqual(post.call_args.kwargs['json']['scope'], 'pdp-telemetry/battery')
            self.assertEqual(get.call_args.kwargs['headers']['x-client-id'], 'account-id')
        record_soc(55, self.at-timedelta(hours=1))
        with patch('car.read_battery', return_value=reading):
            self.assertEqual(vehicle(self.at)['soc'], 55)


if __name__=='__main__':
    unittest.main()
