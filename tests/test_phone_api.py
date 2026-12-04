"""Exercise the local phone API without contacting any external service."""
import json
import os
import secrets
import tempfile
import threading
import unittest
from datetime import datetime, timedelta
from http.client import HTTPConnection
from pathlib import Path
from unittest.mock import patch

import common
import phone_api
from car import plan as car_plan
from common import UTC, get_state, init_db, set_state, stamp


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
        self.assertIsNone(data['forecast']['summary'])
        plan.assert_not_called()

    def test_current_battery_uses_cached_forecast_and_has_a_target(self):
        self.seed_reading()
        issued = self.at - timedelta(hours=2)
        session = {'start': stamp(self.at + timedelta(hours=9)),
                   'end': stamp(self.at + timedelta(hours=12)),
                   'target_soc': 80, 'grid_kwh': 25, 'cost': 5}
        rows = [{'ts': stamp(self.at)}]
        planned = {'status': 'ok', 'sessions': [session], 'reason': 'Charge ahead: two expensive days.'}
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
        self.assertIn('03:00–06:00', data['plan']['window'])
        self.assertIn('€5.00', data['plan']['summary'])
        self.assertEqual(data['forecast'], {'issued_at': phone_api.iso_utc(issued),
                                           'summary': 'Outlook\n€0.200/kWh'})
        plan.assert_called_once()
        vehicle.assert_not_called()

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

    def test_below_reserve_charges_immediately_even_when_later_is_cheaper(self):
        start = self.at + timedelta(minutes=15)
        rows = [dict(ts=stamp(start) + 900*i, p50=.40 if i == 0 else .10, p10=.10, p90=.40)
                for i in range(12)]
        settings = {'CAR_USABLE_KWH': '75', 'CHARGER_KW': '10.6', 'CHARGE_EFFICIENCY': '.90',
                    'RESERVE_SOC': '20', 'MAX_SOC': '90', 'COMMUTE_DAYS': '0,1,2,3,4',
                    'DEPARTURE_TIME': '08:00', 'RETURN_TIME': '18:00'}
        with patch.dict(os.environ, settings):
            result = car_plan(rows, start, reading={'soc': 5, 'stale': False})

        self.assertEqual(result['status'], 'ok')
        self.assertEqual(result['sessions'][0]['start'], stamp(start))
        self.assertAlmostEqual(result['sessions'][0]['target_soc'], 20)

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
                auth = {'Authorization': f'Bearer {token}'}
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
