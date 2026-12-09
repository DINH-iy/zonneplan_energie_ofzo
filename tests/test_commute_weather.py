"""Check route wind projection and forecast timestamps on the DST transition."""

import unittest
from datetime import datetime, timedelta

from common import TZ, midnight, stamp
from fetch import COMMUTE_WEATHER_SECTIONS, parse_commute_weather


class CommuteWeatherTests(unittest.TestCase):
    def test_signed_headwind_and_precipitation_for_hour_start(self):
        at = datetime(2026, 10, 25, 15, 30, tzinfo=TZ)
        start = stamp(midnight(at.date()))
        end = stamp(midnight(at.date() + timedelta(days=8)))
        times = list(range(start, end + 3600, 3600))
        hours = len(times)
        payload = [dict(location_id=idx, hourly={
            'time': times,
            'temperature_2m': [-3.0 + idx] * hours,
            'wind_speed_10m': [6.0] * hours,
            'wind_direction_10m': [180.0] * hours,
            'precipitation': [9.0, idx, *([0.0] * (hours - 2))],
        }) for idx, _ in enumerate(COMMUTE_WEATHER_SECTIONS)]

        rows, complete = parse_commute_weather(payload, at)

        self.assertTrue(complete)
        self.assertEqual(len(rows), 8 * 24 + 1)
        issued, ts, temperature, outbound, returning, precipitation = rows[0]
        self.assertEqual((issued, ts, temperature, precipitation), (stamp(at), start, -2.0, 1.0))
        self.assertGreater(outbound, 0)
        self.assertLess(returning, 0)
        self.assertEqual(rows[1][-1], 0.0)

        # A missing direction should restore only that hour's Almere fallback.
        payload[1]['hourly']['wind_direction_10m'][1] = None
        rows, complete = parse_commute_weather(payload, at)
        self.assertFalse(complete)
        self.assertNotIn(start + 3600, {row[1] for row in rows})
        self.assertIn(start + 7200, {row[1] for row in rows})
