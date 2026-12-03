"""Behavioral regression tests: all use isolated SQLite, no live credentials."""
import json
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import common
import train
from common import TZ, db, get_state, init_db, local, midnight, quarters, stamp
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
                             'HA_URL':'','HA_TOKEN':'','HA_SOC_ENTITY':''})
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
        rows=forecast(bundle,prices,weather,stamp(self.at),date(2027,3,26))
        self.assertEqual(len(rows),668)  # includes the 92-quarter spring day
        self.assertTrue(all(r['p10']<=r['p50']<=r['p90'] for r in rows))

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
        from car import commute_kwh, plan, record_soc
        self.assertGreater(commute_kwh(-5,8),commute_kwh(20,1))
        at=datetime(2026,12,6,18,0,tzinfo=TZ) # Sunday before commute week
        record_soc(40,at)
        rows=[]
        for i in range(7*96):
            ts=stamp(at)+900*i
            p=.1 if local(ts).date()<=date(2026,12,7) and local(ts).hour<7 else .6
            rows.append(dict(ts=ts,p10=p,p50=p,p90=p,source='published'))
        result=plan(rows,at)
        self.assertEqual(result['status'],'ok')
        early=[s for s in result['sessions'] if s['start']<stamp(midnight(date(2026,12,7)))+7*3600]
        self.assertTrue(early)
        self.assertGreater(max(s['target_soc'] for s in early),85)
        self.assertTrue(all(s['target_soc']<=90.001 for s in result['sessions']))
        stale=plan(rows,at+timedelta(hours=13))
        self.assertIn('stale',stale['status'])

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


if __name__=='__main__':
    unittest.main()
