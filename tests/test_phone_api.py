"""Exercise the local phone API without contacting any external service."""
import json
import os
import secrets
import tempfile
import threading
import unittest
from datetime import date, datetime, timedelta
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

import common
import phone_api
from car import plan as car_plan
from common import TZ, UTC, db, get_state, init_db, midnight, quarters, set_state, stamp


class PhoneApiTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        data = patch.object(common, 'DATA', Path(scratch.name))
        data.start()
        self.addCleanup(data.stop)
        env = patch.dict(os.environ, {'SOC_MAX_AGE_HOURS': '12'})
        env.start()
        self.addCleanup(env.stop)
        init_db()
        self.at = datetime(2026, 12, 4, 17, tzinfo=UTC)
        self.status = phone_api.PhoneStatus()

    def seed_reading(self, hours_ago=1):
        measured = self.at - timedelta(hours=hours_ago)
        set_state('car_soc', {'soc': 42, 'updated': stamp(measured), 'source': 'manual',
                              'range_km': 140, 'minutes_to_full': 120, 'charging': 'Charging'})
        return measured

    def test_expired_battery_remains_visible_without_a_target(self):
        measured = self.seed_reading(hours_ago=13)
        with patch('phone_api.latest', return_value=None), patch('phone_api.calculate_plan') as plan:
            data = self.status.snapshot(self.at)

        self.assertEqual(data['battery']['soc'], 42)
        self.assertEqual(data['battery']['observed_at'], phone_api.iso_utc(measured))
        self.assertTrue(data['battery']['stale'])
        self.assertIsNone(data['plan']['target_soc'])
        for field in ('start_at', 'end_at', 'duration_minutes', 'price_status',
                      'average_price', 'session_cost', 'grid_kwh', 'saving_vs_now'):
            self.assertIsNone(data['plan'][field])
        self.assertIsNone(data['forecast']['summary'])
        plan.assert_not_called()

    def test_current_battery_uses_cached_forecast_and_has_a_target(self):
        self.seed_reading()
        issued = self.at - timedelta(hours=2)
        session = {'start': stamp(self.at + timedelta(hours=9)),
                   'end': stamp(self.at + timedelta(hours=12)),
                   'target_soc': 80, 'grid_kwh': 25, 'cost': 5}
        rows = [{'ts': ts, 'source': 'published'} for ts in range(session['start'], session['end'], 900)]
        planned = {'status': 'ok', 'sessions': [session], 'reason': 'Charge ahead: two expensive days.',
                   'saving_vs_now': 1.25, 'commute': {'departure': session['end'],
                                                    'consumption_soc': 31.7, 'arrival_soc_without_charge': 10.3,
                                                    'arrival_reserve_soc': 5}}
        with patch('phone_api.latest', return_value={'issued': issued.isoformat()}), \
                patch('phone_api.advice_rows', return_value=rows), \
                patch('phone_api.format_weekly', return_value='**Outlook**\n€0.200/kWh\nReact to rate.'), \
                patch('phone_api.calculate_plan', return_value=planned) as plan, \
                patch('phone_api.vehicle') as vehicle:
            data = self.status.snapshot(self.at)
            again = self.status.snapshot(self.at)

        self.assertEqual(data, again)
        self.assertEqual(data['battery']['range_km'], 140)
        self.assertFalse(data['battery']['stale'])
        self.assertEqual(data['plan']['target_soc'], 80)
        self.assertEqual(data['battery']['expires_at'], phone_api.iso_utc(self.at + timedelta(hours=11)))
        self.assertEqual(data['plan']['valid_until'], data['battery']['expires_at'])
        self.assertEqual(data['plan']['start_at'], phone_api.iso_utc(self.at + timedelta(hours=9)))
        self.assertEqual(data['plan']['end_at'], phone_api.iso_utc(self.at + timedelta(hours=12)))
        self.assertEqual(data['plan']['duration_minutes'], 180)
        self.assertEqual(data['plan']['price_status'], 'published')
        self.assertAlmostEqual(data['plan']['average_price'], .20)
        self.assertEqual((data['plan']['session_cost'], data['plan']['grid_kwh'], data['plan']['saving_vs_now']),
                         (5, 25, 1.25))
        self.assertIn('03:00–06:00', data['plan']['window'])
        self.assertIn('€5.00', data['plan']['summary'])
        self.assertEqual(data['commute'], {'departure_at': data['plan']['end_at'], 'consumption_soc': 31.7,
                                           'arrival_soc_without_charge': 10.3, 'arrival_reserve_soc': 5})
        self.assertEqual(data['forecast'], {'issued_at': phone_api.iso_utc(issued),
                                           'summary': 'Outlook\n€0.200/kWh'})
        plan.assert_called_once()
        vehicle.assert_not_called()

    def test_charge_window_elapsed_minutes_across_clock_change_with_an_estimate(self):
        # 02:45 CEST to 02:15 CET spans two quarters across the autumn clock change.
        start = datetime(2026, 10, 25, 0, 45, tzinfo=UTC)
        end = start + timedelta(minutes=30)
        session = {'start': stamp(start), 'end': stamp(end), 'target_soc': 45, 'grid_kwh': 5, 'cost': 1}
        rows = [{'ts': stamp(start), 'source': 'published'},
                {'ts': stamp(start + timedelta(minutes=15)), 'source': 'estimate'}]
        reading = {'stale': False, 'expires': stamp(end)}
        with patch('phone_api.calculate_plan', return_value={'status': 'ok', 'sessions': [session], 'reason': ''}):
            plan = phone_api.charging_forecast(rows, start, reading, end)
        self.assertEqual((plan['start_at'], plan['end_at'], plan['duration_minutes'], plan['price_status']),
                         ('2026-10-25T00:45:00Z', '2026-10-25T01:15:00Z', 30, 'estimate'))

    def test_refresh_failure_retains_the_reading_and_limits_retries(self):
        self.seed_reading()
        with patch('phone_api.latest', return_value=None), patch('phone_api.now', return_value=self.at), \
                patch('phone_api.time.monotonic', side_effect=(100, 105, 161)), \
                patch('phone_api.vehicle', side_effect=RuntimeError('sensitive provider text')) as vehicle, \
                self.assertLogs('phone_api', level='WARNING') as logs:
            readings = [self.status.refresh()['battery']['soc'] for _ in range(3)]

        self.assertEqual(readings, [42, 42, 42])
        self.assertEqual(vehicle.call_count, 2)
        self.assertNotIn('sensitive provider text', '\n'.join(logs.output))

    def test_parked_below_reserve_can_wait_and_charge_for_both_commute_legs(self):
        start = datetime(2026, 12, 6, 23, tzinfo=TZ)
        cheap = stamp(start + timedelta(hours=5, minutes=15))
        # Include the 08:00 departure, but deliberately stop before the return.
        times = range(stamp(start), stamp(start + timedelta(hours=9, minutes=15)), 900)
        rows = []
        for ts in times:
            price = .10 if cheap <= ts < cheap + 3600 else .40
            rows.append(dict(ts=ts, p50=price, p10=price, p90=price, source='published'))
        settings = {'CAR_USABLE_KWH': '75', 'CHARGER_KW': '10.6', 'CHARGE_EFFICIENCY': '.90',
                    'RESERVE_SOC': '20', 'MAX_SOC': '90', 'COMMUTE_DAYS': '0,1,2,3,4',
                    'DEPARTURE_TIME': '08:00', 'RETURN_TIME': '18:00'}
        with patch.dict(os.environ, settings), patch('car.planning_commute', return_value=(4, 4)):
            result = car_plan(rows, start, reading={'soc': 18, 'stale': False})

        self.assertEqual(result['status'], 'ok')
        self.assertEqual(result['first_reason'], 'commute_reserve')
        session, = result['sessions']
        self.assertEqual((session['start'], session['end']), (cheap, cheap + 3600))
        self.assertGreaterEqual(session['target_soc'], 20 + 8/75*100)
        self.assertAlmostEqual(result['saving_vs_now'], 3.18)

    def test_below_reserve_while_parked_without_upcoming_trips_does_not_force_charging(self):
        start = datetime(2026, 12, 5, 21, tzinfo=TZ)
        rows = [dict(ts=stamp(start) + 900*i, p50=.40, p10=.40, p90=.40, source='published')
                for i in range(12)]
        with patch.dict(os.environ, {'COMMUTE_DAYS': '0,1,2,3,4'}):
            result = car_plan(rows, start, reading={'soc': 5, 'stale': False})
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(result['sessions'], [])

    def test_arrival_reserve_allows_waiting_if_both_legs_leave_enough(self):
        start = datetime(2026, 12, 6, 23, tzinfo=TZ)
        rows = [dict(ts=stamp(start) + 900*i, p50=.40, p10=.40, p90=.40, source='published')
                for i in range(84)]
        settings = {'COMMUTE_DAYS': '0', 'DEPARTURE_TIME': '08:00', 'RETURN_TIME': '18:00',
                    'CAR_USABLE_KWH': '75', 'RESERVE_SOC': '5',
                    'COMMUTE_OUTBOUND_KM': '43', 'COMMUTE_RETURN_KM': '47'}
        with (
            patch.dict(os.environ, settings),
            patch('car.planning_commute', side_effect=lambda day, cfg, *_: (cfg.outbound_km * .1, cfg.return_km * .1)),
        ):
            safe = car_plan(rows, start, reading={'soc': 20, 'stale': False})
            below_floor = car_plan(rows, start, reading={'soc': 16, 'stale': False})

        self.assertEqual(safe['status'], 'ok')
        self.assertEqual(safe['sessions'], [])
        self.assertEqual(safe['commute'], dict(departure=stamp(start + timedelta(hours=9)), consumption_soc=12.,
                                               arrival_soc_without_charge=8., arrival_reserve_soc=5.))
        self.assertEqual(below_floor['status'], 'ok')
        self.assertEqual(below_floor['commute']['arrival_soc_without_charge'], 4.)
        self.assertTrue(below_floor['sessions'])
        self.assertTrue(all(session['end'] <= safe['commute']['departure'] for session in below_floor['sessions']))

    def test_insufficient_return_energy_does_not_offer_charging_while_away(self):
        start = datetime(2026, 12, 7, 12, tzinfo=TZ)
        rows = [dict(ts=stamp(start) + 900*i, p50=.40, p10=.40, p90=.40, source='published')
                for i in range(48)]
        settings = {'COMMUTE_DAYS': '0', 'DEPARTURE_TIME': '08:00', 'RETURN_TIME': '18:00', 'RESERVE_SOC': '20'}
        with patch.dict(os.environ, settings), patch('car.planning_commute', return_value=(4, 4)):
            result = car_plan(rows, start, reading={'soc': 18, 'stale': False})
        self.assertIn('remaining commute plus reserve', result['status'])
        self.assertNotIn('sessions', result)

    def test_exact_five_percent_can_wait_until_cheaper_power_after_getting_home(self):
        start = datetime(2026, 12, 6, 22, tzinfo=TZ)
        cheap = stamp(start.replace(day=7, hour=20))
        end = stamp(start.replace(day=8, hour=8, minute=15))
        rows = [dict(ts=ts, p50=.10 if cheap <= ts < cheap + 7200 else .40,
                     p10=.10 if cheap <= ts < cheap + 7200 else .40,
                     p90=.10 if cheap <= ts < cheap + 7200 else .40, source='published')
                for ts in range(stamp(start), end, 900)]
        settings = {'COMMUTE_DAYS': '0,1', 'DEPARTURE_TIME': '08:00', 'RETURN_TIME': '18:00',
                    'CAR_USABLE_KWH': '75', 'RESERVE_SOC': '5'}
        with patch.dict(os.environ, settings), patch('car.planning_commute', return_value=(4.5, 4.5)):
            enough = car_plan(rows, start, reading={'soc': 17.0, 'stale': False})
            below = car_plan(rows, start, reading={'soc': 16.9, 'stale': False})

        self.assertEqual(enough['status'], 'ok')
        self.assertEqual(enough['commute']['arrival_soc_without_charge'], 5.0)
        self.assertGreaterEqual(enough['sessions'][0]['start'], cheap)
        self.assertIsNone(enough['first_reason'])
        self.assertEqual(below['status'], 'ok')
        self.assertEqual(below['commute']['arrival_soc_without_charge'], 4.9)
        self.assertLessEqual(below['sessions'][0]['end'], below['commute']['departure'])
        self.assertEqual(below['first_reason'], 'commute_reserve')

    def test_mid_drive_reading_waits_until_parked_for_plan(self):
        at = datetime(2026, 12, 7, 8, 10, tzinfo=TZ)
        settings = {'COMMUTE_DAYS': '0', 'DEPARTURE_TIME': '08:00', 'SCHOOL_ARRIVAL_TIME': '08:50'}
        with patch.dict(os.environ, settings):
            result = car_plan([], at, reading={'soc': 40, 'stale': False, 'updated': stamp(at)})
        self.assertIn('Refresh once parked', result['status'])
        self.assertNotIn('sessions', result)

    def test_reading_predating_an_elapsed_trip_requires_refresh(self):
        at = datetime(2026, 12, 7, 9, tzinfo=TZ)
        settings = {'COMMUTE_DAYS': '0', 'DEPARTURE_TIME': '08:00', 'RETURN_TIME': '18:00'}
        with patch.dict(os.environ, settings):
            result = car_plan([], at, reading={'soc': 40, 'stale': False, 'updated': stamp(at-timedelta(hours=2))})
        self.assertIn('before a scheduled trip', result['status'])
        self.assertNotIn('sessions', result)

    def test_price_ranges_use_observed_prices_and_recent_estimates(self):
        # Amsterdam is on the next date while UTC is still Sunday.
        at = datetime(2026, 10, 25, 23, 30, tzinfo=UTC)
        today = at.astimezone(TZ).date()
        yesterday = today - timedelta(days=1)
        tomorrow = today + timedelta(days=1)
        week_end = today + timedelta(days=7)
        observed, estimated, stale, blind = quarters(tomorrow)[:4]
        historical, past_estimate = quarters(yesterday)[8:10]
        final = quarters(week_end)[-1]
        issued = stamp(at - timedelta(hours=5))
        with db() as c:
            c.executemany('INSERT INTO prices VALUES(?,?,?)', [(observed, -.01, issued), (historical, .2, issued)])
            c.executemany('INSERT INTO forecasts VALUES(?,?,?,?,?,?)', [
                (issued, observed, .05, .06, .07, 'estimate'),
                (issued - 900, estimated, .12, .13, .14, 'estimate'),
                (issued, estimated, .09, .11, .13, 'estimate'),
                (stamp(at - timedelta(hours=37)), stale, .16, .17, .18, 'estimate'),
                (issued, blind, .14, .15, .16, 'model'),
                (issued, past_estimate, .19, .20, .21, 'estimate'),
                (issued, final, .30, .40, .50, 'estimate'),
            ])

        self.assertEqual(phone_api.price_data('/v1/prices', '', at)['date'], today.isoformat())
        with patch.dict(os.environ, {'CHARGE_HOURS': '2.5'}):
            series = phone_api.price_data('/v1/prices', f'date={tomorrow}&days=7', at)
        self.assertEqual(series['charge_quarters'], 10)
        self.assertEqual(series['date'], tomorrow.isoformat())
        self.assertEqual(series['quarters'], [
            {'ts': observed, 'p10': -.01, 'p50': -.01, 'p90': -.01, 'source': 'published'},
            {'ts': estimated, 'p10': .09, 'p50': .11, 'p90': .13, 'source': 'estimated'},
            {'ts': final, 'p10': .30, 'p50': .40, 'p90': .50, 'source': 'estimated'},
        ])
        previous = phone_api.price_data('/v1/prices', f'date={yesterday}', at)
        self.assertEqual([r['ts'] for r in previous['quarters']], [historical])
        for invalid in [f'date={today + timedelta(days=2)}&days=7', 'date=2026-02-31',
                        f'date={today - timedelta(days=91)}', 'date=2026-10-26&date=2026-10-27']:
            with self.assertRaises(ValueError):
                phone_api.price_data('/v1/prices', invalid, at)

    def test_history_preserves_dst_counts_missing_days_and_complete_scores(self):
        autumn = date(2026, 10, 25)
        previous = autumn - timedelta(days=1)
        earlier = previous - timedelta(days=1)
        at = midnight(autumn + timedelta(days=1)) + timedelta(hours=8)
        earlier_issue = stamp(midnight(previous) + timedelta(hours=16))
        latest_issue = earlier_issue + 3600
        with db() as c:
            c.executemany('INSERT INTO prices VALUES(?,?,?)', [
                *((ts, .2, earlier_issue) for ts in quarters(autumn)),
                (quarters(previous)[72], -.10, earlier_issue),
                (quarters(previous)[73], .30, earlier_issue),
                (quarters(autumn + timedelta(days=1))[0], 5.0, latest_issue),
            ])
            c.executemany('INSERT INTO scores VALUES(?,?,?,?,?)', [
                (autumn.isoformat(), earlier_issue, .04, 100, .8),
                (autumn.isoformat(), latest_issue, .03, 100, .8),
                (autumn.isoformat(), stamp(midnight(autumn)), .00, 100, .8),
                (previous.isoformat(), stamp(midnight(earlier)), .21, 2, .5),
            ])

        days = phone_api.price_data('/v1/history', 'days=7', at)['days']
        self.assertEqual(len(days), 7)
        self.assertEqual(days[0]['date'], (autumn - timedelta(days=6)).isoformat())
        self.assertEqual(days[-3], {'date': earlier.isoformat(), 'mean': None, 'min': None, 'max': None,
                                    'observed': 0, 'expected': 96, 'mae': None})
        self.assertAlmostEqual(days[-2]['mean'], .10)
        self.assertEqual((days[-2]['min'], days[-2]['max'], days[-2]['observed'], days[-2]['mae']),
                         (-.10, .30, 2, None))
        self.assertAlmostEqual(days[-1]['mean'], .20)
        self.assertEqual((days[-1]['date'], days[-1]['expected'], days[-1]['observed'], days[-1]['mae']),
                         (autumn.isoformat(), 100, 100, .03))
        spring = date(2026, 3, 29)
        spring_at = midnight(spring + timedelta(days=1)) + timedelta(hours=8)
        spring_history = phone_api.price_data('/v1/history', '', spring_at)['days']
        self.assertEqual(len(spring_history), 30)
        self.assertEqual((spring_history[-1]['date'], spring_history[-1]['expected']), (spring.isoformat(), 92))

    def test_accuracy_pairs_exact_leads_and_preserves_autumn_quarters(self):
        delivery = date(2026, 10, 25)
        at = midnight(delivery + timedelta(days=1)) + timedelta(hours=8)
        times = quarters(delivery)
        yesterday_run = stamp(midnight(delivery - timedelta(days=1)) + timedelta(hours=16))
        earlier_run = stamp(midnight(delivery - timedelta(days=2)) + timedelta(hours=16))
        with db() as c:
            c.executemany('INSERT INTO prices VALUES(?,?,?)',
                          [(ts, -.10 if index == 0 else .30, yesterday_run) for index, ts in enumerate(times)])
            c.executemany('INSERT INTO forecasts VALUES(?,?,?,?,?,?)', [
                *((yesterday_run, ts, .30, .40, .50, 'baseline') for ts in times),
                *((yesterday_run, ts, .30, .30, .30, 'published') for ts in times),
                *((earlier_run, ts, .30, .40, .50, 'estimate') for ts in times),
                *((earlier_run + 3600, ts, .10, .20, .30, 'estimate') for ts in times),
                *((yesterday_run, ts, .40, .50, .60, 'estimate') for ts in times),
                (yesterday_run + 3600, times[1], .60, .70, .80, 'model'),
            ])

        blind = phone_api.price_data('/v1/accuracy', 'days=1&lead=1', at)
        self.assertEqual(blind['lead'], 1)
        self.assertEqual([r['date'] for r in blind['days']], [delivery.isoformat()])
        self.assertAlmostEqual(blind['days'][0]['mae'], .104)
        self.assertEqual(blind['days'][0]['quarters'][0],
                         {'ts': times[0], 'actual': -.10, 'p50': .40, 'p10': .30, 'p90': .50})

        advice = phone_api.price_data('/v1/accuracy', 'days=14&lead=2', at)
        self.assertEqual((advice['lead'], advice['unit'], advice['timezone']), (2, 'EUR/kWh all-in', 'Europe/Amsterdam'))
        self.assertEqual([r['date'] for r in advice['days']], [delivery.isoformat()])
        self.assertAlmostEqual(advice['days'][0]['mae'], .102)
        self.assertEqual([r['ts'] for r in advice['days'][0]['quarters']], times)
        self.assertEqual(len(times), 100)
        self.assertTrue(all(r['p50'] == .20 for r in advice['days'][0]['quarters']))
        self.assertEqual(phone_api.price_data('/v1/accuracy', 'days=14&lead=3', at)['days'], [])

    def test_accuracy_requires_complete_actuals_and_latest_estimate_run(self):
        spring = date(2026, 3, 29)
        at = midnight(spring + timedelta(days=2)) + timedelta(hours=8)
        with db() as c:
            for gap in range(-2, 2):
                day = spring + timedelta(days=gap)
                times = quarters(day)
                issue = stamp(midnight(day - timedelta(days=2)) + timedelta(hours=16))
                actual = times[:-1] if gap == -2 else times
                estimates = times[1:] if gap == -1 else times
                c.executemany('INSERT INTO prices VALUES(?,?,?)', [(ts, .30, issue) for ts in actual])
                c.executemany('INSERT INTO forecasts VALUES(?,?,?,?,?,?)',
                              [(issue, ts, .20, .29, .40, 'estimate') for ts in estimates])
                if gap == -2:
                    c.execute('INSERT INTO training_price_archive VALUES(?,?,?,?)',
                              (times[-1], .30, issue, 'reconstructed'))
                if gap == 1:
                    # The latest same-issue-day run three hours later did not estimate this delivery day.
                    c.execute('INSERT INTO forecasts VALUES(?,?,?,?,?,?)',
                              (issue + 3 * 3600, times[0], .30, .30, .30, 'published'))

        accuracy = phone_api.price_data('/v1/accuracy', '', at)
        self.assertEqual([day['date'] for day in accuracy['days']], [spring.isoformat()])
        self.assertEqual(len(accuracy['days'][0]['quarters']), 92)
        self.assertAlmostEqual(accuracy['days'][0]['mae'], .01)
        self.assertEqual(phone_api.price_data('/v1/accuracy', 'days=1&lead=2', at)['days'], [])

    def test_phone_charge_timer_reports_local_capability(self):
        with patch('phone_api.latest', return_value=None), patch('phone_api.charge_timer.configured') as enabled:
            enabled.return_value = False
            self.assertIs(self.status.snapshot(self.at)['charge_timer_available'], False)
            enabled.return_value = True
            self.assertIs(self.status.snapshot(self.at)['charge_timer_available'], True)

    def test_phone_server_starts_and_signals_charge_timer_cleanup(self):
        with patch('phone_api.make_server'), patch('phone_api.init_db'), patch('phone_api.logging.basicConfig'), \
                patch('phone_api.threading.Thread') as thread:
            self.assertEqual(phone_api.main(), 0)
        cleanup = thread.call_args.kwargs
        self.assertIs(cleanup['target'], phone_api.charge_timer.cleanup_loop)
        self.assertTrue(cleanup['daemon'])
        self.assertTrue(cleanup['args'][0].is_set())
        thread.return_value.start.assert_called_once()

    def test_charge_timer_requires_current_exact_window_and_reports_provider_status(self):
        token = secrets.token_urlsafe(32)
        start, end = self.at + timedelta(hours=2), self.at + timedelta(hours=3)
        window = {'start_at': phone_api.iso_utc(start), 'end_at': phone_api.iso_utc(end)}
        payload = json.dumps(window)
        plan = dict(window, valid_until=phone_api.iso_utc(end))
        headers = {'Authorization': f'Bearer {token}', 'Content-Type': 'application/json'}
        with phone_api.make_server(token, port=0, status=self.status) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                def request(body=payload, *, request_headers=headers, method='POST'):
                    connection = HTTPConnection(*server.server_address, timeout=5)
                    try:
                        connection.request(method, '/v1/charge-timer', body=body, headers=request_headers)
                        response = connection.getresponse()
                        return response.status, json.load(response)
                    finally:
                        connection.close()

                with patch('phone_api.now', return_value=self.at), \
                        patch.object(self.status, 'snapshot', return_value={'plan': plan}), \
                        patch('phone_api.charge_timer.configured', return_value=False) as enabled, \
                        patch('phone_api.charge_timer.apply_window') as apply:
                    self.assertEqual(request(body=None, request_headers={})[0], 401)
                    self.assertEqual(request(request_headers={'Authorization': f'Bearer {token}'})[0], 415)
                    self.assertEqual(request(body=None, method='GET')[0], 400)
                    malformed = (json.dumps(dict(window, vin='secret')), payload[:-1] + ', "start_at": "duplicate"}',
                                 payload.replace('Z', '+00:00'), json.dumps(dict(window, end_at=window['start_at'])),
                                 '{', b'\xff')
                    for body in malformed:
                        self.assertEqual(request(body)[0], 400)
                    self.assertEqual(request(body=None, request_headers=dict(headers, **{'Content-Length': '257'}))[0], 413)
                    self.assertEqual(request()[0], 503)
                    apply.assert_not_called()

                    enabled.return_value = True
                    different = dict(window, end_at=phone_api.iso_utc(end + timedelta(minutes=15)))
                    self.assertEqual(request(json.dumps(different))[0], 409)
                    with patch.dict(plan, {'valid_until': phone_api.iso_utc(self.at)}):
                        self.assertEqual(request()[0], 409)
                    with patch('phone_api.now', side_effect=(self.at, start)):
                        self.assertEqual(request()[0], 409)
                    with server.charge_timer_lock:
                        self.assertEqual(request()[0], 409)
                    apply.assert_not_called()

                    for status, code in [('verified', 200), ('already_saved', 200), ('unverified', 200),
                                         ('conflict', 409), ('unavailable', 503)]:
                        apply.return_value = {'status': status, 'message': 'Safe result', 'private': 'hidden'}
                        self.assertEqual(request(), (code, {'status': status, 'message': 'Safe result'}))
                        apply.assert_called_with(start, end, self.at)

                    apply.side_effect = RuntimeError('sensitive provider text')
                    with self.assertLogs('phone_api', level='WARNING') as logs:
                        status, result = request()
                    self.assertEqual((status, result['status']), (200, 'unverified'))
                    self.assertNotIn('sensitive provider text', '\n'.join(logs.output) + str(result))
            finally:
                server.shutdown()
                thread.join(timeout=5)

    def test_loopback_endpoints_require_bearer_and_validate_device_token(self):
        token = secrets.token_urlsafe(32)
        with self.assertRaises(ValueError):
            phone_api.make_server('short', port=0)
        with phone_api.make_server(token, port=0, status=self.status) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                def request(method, path, *, headers=None, body=None):
                    with_connection = HTTPConnection(*server.server_address, timeout=5)
                    try:
                        with_connection.request(method, path, body=body, headers=headers or {})
                        response = with_connection.getresponse()
                        return response.status, response.getheader('Cache-Control'), json.load(response)
                    finally:
                        with_connection.close()

                self.assertEqual(server.server_address[0], '127.0.0.1')
                self.assertEqual(request('GET', '/v1/status')[0], 401)
                self.assertEqual(request('GET', '/v1/status', headers={'Authorization': 'Bearer wrong'})[0], 401)
                self.assertEqual(request('GET', '/v1/prices?date=2026-12-05')[0], 401)
                self.assertEqual(request('GET', '/v1/history?days=7')[0], 401)
                self.assertEqual(request('GET', '/v1/accuracy?days=14&lead=2')[0], 401)
                auth = {'Authorization': f'Bearer {token}'}
                with patch('phone_api.now', return_value=self.at):
                    result, cache, prices = request('GET', '/v1/prices?date=2026-12-05', headers=auth)
                    self.assertEqual((result, cache, prices['quarters']), (200, 'no-store', []))
                    result, cache, history = request('GET', '/v1/history?days=90', headers=auth)
                    self.assertEqual((result, cache, len(history['days'])), (200, 'no-store', 90))
                    self.assertEqual(request('GET', '/v1/history?days=365', headers=auth)[0], 400)
                    self.assertEqual(request('GET', '/v1/prices?token=bogus', headers=auth)[0], 400)
                    self.assertEqual(request('POST', '/v1/prices', headers=auth)[0], 400)
                    result, cache, accuracy = request('GET', '/v1/accuracy?days=14&lead=2', headers=auth)
                    self.assertEqual((result, cache, accuracy), (200, 'no-store', {
                        'days': [], 'lead': 2, 'unit': 'EUR/kWh all-in', 'timezone': 'Europe/Amsterdam'}))
                    for query in ('days=15', 'days=0', 'lead=0', 'lead=8', 'lead=2&lead=3', 'source=published'):
                        self.assertEqual(request('GET', f'/v1/accuracy?{query}', headers=auth)[0], 400)
                    self.assertEqual(request('POST', '/v1/accuracy', headers=auth)[0], 400)
                with patch('phone_api.latest', return_value=None), \
                        patch('phone_api.vehicle') as vehicle:
                    result, cache, data = request('GET', '/v1/status', headers=auth)
                    self.assertEqual((result, cache), (200, 'no-store'))
                    self.assertTrue(data['battery']['stale'])
                    self.assertIsNone(data['battery']['soc'])
                    vehicle.assert_not_called()
                    self.assertEqual(request('POST', '/v1/refresh', headers=auth)[0], 200)
                    vehicle.assert_called_once()

                saved = 'dummy-fcm-registration-token'
                body = json.dumps({'token': saved})
                self.assertEqual(request('PUT', '/v1/device', headers=auth, body=body)[0], 415)
                content = dict(auth, **{'Content-Type': 'application/json'})
                self.assertEqual(request('PUT', '/v1/device', headers=content, body='{"token":1}')[0], 400)
                oversized = dict(content, **{'Content-Length': '4200'})
                self.assertEqual(request('PUT', '/v1/device', headers=oversized)[0], 413)
                self.assertIsNone(get_state(phone_api.DEVICE_TOKEN_KEY))
                self.assertEqual(request('PUT', '/v1/device', headers=content, body=body),
                                 (200, 'no-store', {'registered': True}))
                self.assertEqual(get_state(phone_api.DEVICE_TOKEN_KEY), saved)
            finally:
                server.shutdown()
                thread.join(timeout=5)
