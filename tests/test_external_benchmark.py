import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import requests

import common
import external_benchmark as benchmark


def hour(at, value=.31, *, forecast=True):
    return dict(tijd=at.isoformat(), prijs=.15, allin=value, voorspelling=forecast)


def payload(at, *rows):
    return dict(abonnement='basis', eenheid='EUR/kWh', gegenereerd=at.isoformat(), data=list(rows))


def reply(document, code=200):
    response = MagicMock()
    response.status_code = code
    response.iter_content.return_value = iter([json.dumps(document).encode()])
    response.__enter__.return_value = response
    return response


class BenchmarkTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        patcher = patch.object(common, 'DATA', Path(scratch.name))
        patcher.start()
        self.addCleanup(patcher.stop)
        config = patch.dict(os.environ, {benchmark.API_KEY: 'test-key', benchmark.API_SECRET: 'test-secret'})
        config.start()
        self.addCleanup(config.stop)
        self.at = datetime(2026, 12, 5, 11, 30, tzinfo=common.TZ)
        self.delivery = (self.at + timedelta(days=1)).replace(hour=2, minute=0)
        common.init_db()

    def test_no_credentials_means_no_call_or_claim(self):
        with patch.dict(os.environ, {benchmark.API_SECRET: ''}), patch('requests.get') as request:
            self.assertEqual('disabled', benchmark.fetch_benchmark(self.at))
            request.assert_not_called()
        with common.db() as c:
            self.assertEqual(0, c.execute('SELECT COUNT(*) FROM external_benchmark_runs').fetchone()[0])

    def test_claim_survives_transport_failures_and_later_delays(self):
        with patch('requests.get', side_effect=requests.Timeout('Never log this body')) as request:
            with self.assertLogs(benchmark.log, 'WARNING') as logs:
                self.assertEqual('failed', benchmark.fetch_benchmark(self.at))
            self.assertNotIn('Never log this body', ''.join(logs.output))
            self.assertEqual('already_attempted', benchmark.fetch_benchmark(self.at + timedelta(hours=4)))
        request.assert_called_once()
        self.assertEqual((benchmark.URL,), request.call_args.args)
        self.assertEqual({'hours': 48}, request.call_args.kwargs['params'])
        self.assertFalse(request.call_args.kwargs['allow_redirects'])

    def test_claim_is_visible_before_the_request_finishes(self):
        def reenter(*args, **kwargs):
            self.assertEqual('already_attempted', benchmark.fetch_benchmark(self.at))
            return reply(payload(self.at, hour(self.delivery)))

        with patch('requests.get', side_effect=reenter) as request:
            self.assertEqual('ok', benchmark.fetch_benchmark(self.at))
        request.assert_called_once()

    def test_only_future_estimates_request_the_local_callback(self):
        predicted = hour(self.delivery)
        published = hour(self.delivery + timedelta(hours=1), forecast=False)
        local = Mock(return_value={common.stamp(self.delivery): .28,
                                   common.stamp(self.delivery + timedelta(hours=1)): .20})
        with patch('requests.get', return_value=reply(payload(self.at, predicted, published))):
            self.assertEqual('ok', benchmark.fetch_benchmark(self.at, own_prices=local))
        local.assert_called_once_with(self.at)
        with common.db() as c:
            rows = c.execute('SELECT market,provider_all_in,is_forecast,own_all_in '
                             'FROM external_benchmark_prices ORDER BY ts')
            self.assertEqual([(0.15, 0.31, 1, .28), (0.15, 0.31, 0, None)], [tuple(row) for row in rows])

    def test_all_published_has_coverage_but_no_accuracy(self):
        local = Mock()
        with patch('requests.get', return_value=reply(payload(self.at, hour(self.delivery, forecast=False)))):
            self.assertEqual('ok', benchmark.fetch_benchmark(self.at, own_prices=local))
        local.assert_not_called()
        with common.db() as c:
            got = benchmark.benchmark_quality(c, at=self.at + timedelta(days=2))
        self.assertEqual(dict(attempts=1, successful_runs=1, published_hours=1, forecast_hours=0, leads={}), got)

    def test_pairing_uses_complete_hour_and_actual_not_already_collectable(self):
        base = common.stamp(self.delivery)
        local = Mock(return_value={base + offset: .28 for offset in (0, 3600, 7200, 10800)})
        response = payload(self.at, *(hour(self.delivery + timedelta(hours=i), forecast=i != 3)
                                      for i in range(4)))
        with patch('requests.get', return_value=reply(response)):
            self.assertEqual('ok', benchmark.fetch_benchmark(self.at, own_prices=local))
        with common.db() as c:
            # Only the first hour has all prices and was unpublished at capture.
            rows = [(base + i * 900, p, common.stamp(self.at) + 3600)
                    for i, p in enumerate((.20, .30, .20, .30))]
            rows.extend((base + i * 900, .24, common.stamp(self.at) - 1) for i in range(4, 8))
            rows.extend((base + i * 900, .24, common.stamp(self.at) + 3600) for i in range(9, 16))
            c.executemany('INSERT INTO prices VALUES(?,?,?)', rows)
            warmup = benchmark.benchmark_quality(c, at=self.delivery)
            complete = benchmark.benchmark_quality(c, at=self.at + timedelta(days=2))
        self.assertEqual(0, warmup['leads'][1]['paired_hours'])
        self.assertEqual(3, complete['forecast_hours'])
        self.assertEqual(1, complete['published_hours'])
        lead = complete['leads'][1]
        self.assertEqual(1, lead['paired_hours'])
        self.assertEqual(1, lead['paired_days'])
        self.assertAlmostEqual(.06, lead['provider_mae'])
        self.assertAlmostEqual(.03, lead['own_mae'])
        self.assertAlmostEqual(.06, lead['provider_bias'])

    def test_both_ambiguous_fall_hours_are_distinct(self):
        issue = datetime(2026, 10, 24, 11, 30, tzinfo=common.TZ)
        early = datetime(2026, 10, 25, 2, tzinfo=common.TZ, fold=0)
        late = early.replace(fold=1)
        _, rows = benchmark.parse_response(payload(issue, hour(early, -.02), hour(late, .33)), issue)
        self.assertEqual(3600, common.stamp(late) - common.stamp(early))
        self.assertEqual([-.02, .33], [row[1] for row in rows.values()])

    def test_spring_excess_elapsed_hour_can_land_on_day_two(self):
        issue = datetime(2026, 3, 29, 11, 30, tzinfo=common.TZ)
        day_two = datetime(2026, 3, 31, 0, tzinfo=common.TZ)
        _, rows = benchmark.parse_response(payload(issue, hour(day_two)), issue)
        self.assertIn(common.stamp(day_two), rows)
        with self.assertRaises(benchmark.BenchmarkError):
            benchmark.parse_response(payload(issue, hour(day_two + timedelta(hours=1))), issue)

    def test_rejects_stale_unzoned_incorrect_units_and_invalid_rows(self):
        good = hour(self.delivery)
        for doc in (
                dict(payload(self.at, good), eenheid='EUR/MWh'),
                payload(self.at - timedelta(days=1), good),
                payload(self.at + timedelta(hours=1), good),
                payload(self.at.replace(tzinfo=None), good),
                payload(self.at, good, good),
                payload(self.at, dict(good, allin='0.31')),
                payload(self.at, dict(good, voorspelling='false')),
                payload(self.at, hour(self.delivery + timedelta(minutes=15))),
                payload(self.at, hour(self.at.replace(hour=1, minute=0))),
        ):
            with self.subTest(document=doc):
                with self.assertRaises(benchmark.BenchmarkError):
                    benchmark.parse_response(doc, self.at)
        callback = Mock()
        with patch('requests.get', return_value=reply(payload(self.at, good, good))) as request:
            self.assertEqual('invalid', benchmark.fetch_benchmark(self.at, own_prices=callback))
            self.assertEqual('already_attempted', benchmark.fetch_benchmark(self.at, own_prices=callback))
        callback.assert_not_called()
        request.assert_called_once()
