import os
import tempfile
import unittest
from datetime import date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import common
import commute_learning as learning


class CommuteLearningTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        storage = patch.object(common, 'DATA', Path(directory.name))
        storage.start()
        self.addCleanup(storage.stop)
        env = patch.dict(os.environ, {'COMMUTE_LEARNING': '1', 'POLESTAR_VIN': '', 'POLESTAR_CLIENT_ID': 'client',
                                     'POLESTAR_CLIENT_SECRET': 'secret', 'POLESTAR_ACCOUNT_ID': 'account'})
        env.start()
        self.addCleanup(env.stop)
        common.init_db()
        self.config = SimpleNamespace(days={0, 1, 2, 3, 4}, departure=8 * 60, school_arrival=8 * 60 + 50,
                                      school_departure=17 * 60, returned=18 * 60, outbound_km=45.0,
                                      return_km=46.0, base_kwh_per_100km=22.0)
        self.monday = date(2026, 12, 7)

    def _at(self, clock, weekday=0):
        return datetime.combine(self.monday + timedelta(days=weekday), time.fromisoformat(clock), common.TZ)

    def _observe(self, clock, soc, weekday=0, **changes):
        at = self._at(clock, weekday)
        reading = dict(soc=soc, updated=common.stamp(at), source='Polestar Data Portal',
                       charger_connected=False)
        learning.observe_battery(reading | changes, at, self.config)

    def _round_trip(self, weekday=0, *, school_departure=52):
        self._observe('07:57', 70, weekday)
        self._observe('08:51', 53, weekday)
        self._observe('16:56', school_departure, weekday)
        self._observe('18:04', 36, weekday)

    def _finish(self, weekday, baseline=(10.0, 10.0)):
        estimates = Mock(return_value=baseline)
        reading = Mock(return_value=None)
        at = self._at('18:30', weekday)
        learning.poll(at, self.config, battery_kwh=75, commute_estimates=estimates, read_vehicle=reading)
        reading.assert_not_called()
        return estimates

    def test_round_trip_excludes_daytime_idle_loss_and_waits_for_five_days(self):
        for day in range(5):
            self._round_trip(day)
            estimates = self._finish(day)
            estimates.assert_called_once_with(self.monday + timedelta(days=day), self.config, self._at('08:00', day))
            self._finish(day).assert_not_called()
            at = self._at('18:35', day)
            factor = learning.adjustment(at, self.config, 75)
            if day < 4:
                self.assertEqual(factor, 1)
        with common.db() as c:
            sample = c.execute('SELECT outbound_soc,return_soc,factor FROM commute_battery_samples LIMIT 1').fetchone()
        self.assertEqual(tuple(sample), (17, 16, 1.2375))
        self.assertAlmostEqual(factor, 1 + 5 / 17 * .2375)
        self.assertEqual(learning.adjustment(self._at('15:00', 4), self.config, 75), 1)
        self.config.base_kwh_per_100km = 24.0
        self.assertEqual(learning.adjustment(at, self.config, 75), 1)

    def test_rejects_school_charging_rise_and_missing_arrival(self):
        self._round_trip(0)
        self._observe('12:00', 53, charging='Smart charging')
        self._finish(0).assert_not_called()
        self._round_trip(1, school_departure=57)
        self._finish(1).assert_not_called()
        self._observe('07:57', 70, 2)
        self._observe('16:56', 52, 2)
        self._observe('18:04', 36, 2)
        self._finish(2).assert_not_called()
        with common.db() as c:
            self.assertEqual(c.execute('SELECT COUNT(*) FROM commute_battery_samples').fetchone()[0], 0)

    def test_rejects_future_stale_and_non_polestar_readings(self):
        at = self._at('08:00')
        recent = common.stamp(at)
        self._observe('08:00', 60, updated=recent + 60)
        self._observe('08:00', 60, updated=recent - 21 * 60)
        self._observe('08:00', 60, source='manual')
        self._observe('08:00', 60, source='Home Assistant')
        with common.db() as c:
            self.assertEqual(c.execute('SELECT COUNT(*) FROM commute_battery_readings').fetchone()[0], 0)

    def test_conflicting_duplicates_cannot_enter_calibration(self):
        self._round_trip()
        self._observe('08:51', 52)
        self._observe('08:51', 53)
        self._finish(0).assert_not_called()
        with common.db() as c:
            count = c.execute('SELECT COUNT(*) FROM commute_battery_readings').fetchone()[0]
        self.assertEqual(count, 4)

    def test_skips_calibration_when_weather_is_unavailable(self):
        self._round_trip()
        self._finish(0, None).assert_called_once()
        with common.db() as c:
            self.assertEqual(c.execute('SELECT COUNT(*) FROM commute_battery_samples').fetchone()[0], 0)

    def test_scheduler_uses_bounded_daily_windows_and_polls_once_per_slot(self):
        reader = Mock(return_value=None)
        estimates = Mock(return_value=None)

        def scheduled(clock, day=0):
            learning.poll(self._at(clock, day), self.config, battery_kwh=75,
                          commute_estimates=estimates, read_vehicle=reader)

        scheduled('02:00')
        reader.assert_not_called()
        scheduled('07:40')
        scheduled('07:41')
        scheduled('07:50')
        scheduled('20:00')
        scheduled('08:00', 5)
        self.assertEqual(reader.call_count, 2)
        with patch.dict(os.environ, {'COMMUTE_LEARNING': 'off'}):
            scheduled('08:00', 1)
            self._observe('08:00', 60, 1)
        with patch.dict(os.environ, {'POLESTAR_ACCOUNT_ID': ''}):
            scheduled('08:00', 1)
        self.assertEqual(reader.call_count, 2)
        with common.db() as c:
            self.assertEqual(c.execute('SELECT COUNT(*) FROM commute_battery_readings').fetchone()[0], 0)

    def test_daemon_collects_readings_and_scores_against_the_earlier_route_forecast(self):
        from main import tick

        issued = common.stamp(self._at('19:00', -1))
        outbound = common.stamp(self._at('08:00'))
        inbound = common.stamp(self._at('17:00'))
        with common.db() as c:
            c.executemany('INSERT INTO commute_weather VALUES(?,?,?,?,?,?)', [
                (issued, outbound, 20, 0, 0, 0),
                (issued, inbound, 20, 0, 0, 0),
                (common.stamp(self._at('15:30')), inbound, 0, 0, 15, 3),
            ])
        common.set_state('daily_attempt', dict(day=self.monday.isoformat(),
                                              at=common.stamp(self._at('15:30')), complete=True))
        battery = iter((70, 56, 55, 41))

        def direct_read(at):
            return dict(soc=next(battery), updated=common.stamp(at), source='Polestar Data Portal',
                        charger_connected=False)

        settings = {'COMMUTE_DAYS': '0,1,2,3,4', 'DEPARTURE_TIME': '08:00', 'RETURN_TIME': '18:00',
                    'SCHOOL_ARRIVAL_TIME': '08:50', 'SCHOOL_DEPARTURE_TIME': '17:00',
                    'CAR_USABLE_KWH': '75', 'CAR_KWH_PER_100KM': '22',
                    'COMMUTE_OUTBOUND_KM': '45', 'COMMUTE_RETURN_KM': '46', 'NOTIFICATION_CHANNEL': 'off'}
        with (patch.dict(os.environ, settings), patch('car.read_battery', side_effect=direct_read) as reader,
              patch('notify.advice_rows', return_value=[]), patch('notify.cheap_alert')):
            for time_of_day in ('07:50', '08:50', '16:50', '18:00', '18:30'):
                tick(self._at(time_of_day))

        self.assertEqual(reader.call_count, 4)
        self.assertEqual(common.get_state('car_soc')['soc'], 41)
        with common.db() as c:
            sample = c.execute('SELECT outbound_soc,return_soc,factor FROM commute_battery_samples').fetchone()
        self.assertEqual(tuple(sample)[:2], (14, 14))
        self.assertAlmostEqual(sample['factor'], 21 / (91 * .22))


if __name__ == '__main__':
    unittest.main()
