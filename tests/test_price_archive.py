"""Exercise the historical price importer with local fixtures only."""
import io
import tempfile
import unittest
from contextlib import redirect_stdout, redirect_stderr
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import common
import price_archive
from common import TZ, UTC, db, init_db, quarters, stamp


def archive_fixture(day, spot_micro=-100_000):
    slots = [dict(start=datetime.fromtimestamp(ts, TZ).isoformat(),
                  end=datetime.fromtimestamp(ts + 900, TZ).isoformat(),
                  spot_micro=spot_micro, all_in_micro=0) for ts in quarters(day)]
    return {'data': dict(date=day.isoformat(), timezone='Europe/Amsterdam', unit='kWh', resolution='PT15M',
                         validated=True, slots=slots)}


class PriceArchiveTests(unittest.TestCase):
    def test_timezone_and_tariff_include_every_autumn_quarter(self):
        day = date(2026, 10, 25)
        prices = price_archive.archive_prices(archive_fixture(day), day)

        self.assertEqual(list(prices), quarters(day))
        self.assertEqual(len(prices), 100)
        repeated = [ts for ts in prices if datetime.fromtimestamp(ts, TZ).strftime('%H:%M') == '02:15']
        self.assertEqual(repeated[1] - repeated[0], 3600)
        self.assertEqual(set(prices.values()), {.00985})

    def test_invalid_quarters_and_unconfirmed_price_day_are_rejected(self):
        day = date(2026, 8, 1)
        for field in ('validated', 'duplicate', 'interval', 'unit', 'subsecond', 'price'):
            with self.subTest(field=field):
                payload = archive_fixture(day)
                data = payload['data']
                first, second = data['slots'][:2]
                if field == 'validated':
                    data['validated'] = False
                elif field == 'duplicate':
                    second.update(first)
                elif field == 'interval':
                    first['end'] = second['end']
                elif field == 'unit':
                    data['unit'] = 'MWh'
                elif field == 'subsecond':
                    first['start'] = first['start'].replace('00:00:00', '00:00:00.500')
                else:
                    first['spot_micro'] = '100000'
                with self.assertRaises(price_archive.ArchiveError):
                    price_archive.archive_prices(payload, day)

    def test_live_match_uses_all_quarters_and_rejects_one_material_difference(self):
        day = date(2026, 12, 4)
        at = datetime(2026, 12, 4, 17, tzinfo=UTC)
        archive = archive_fixture(day, 200_000)
        live_rows = [dict(t=datetime.fromtimestamp(ts, UTC).isoformat(), price=.37285) for ts in quarters(day)]
        live = {'today': live_rows}
        client = Mock()
        client.get.return_value.status_code = 200
        client.get.return_value.json.return_value = archive
        with patch('price_archive.price_session') as live_session:
            live_session.return_value.__enter__.return_value.get.return_value.json.return_value = live
            self.assertEqual(price_archive.compare_to_live(client, at), (day, 96, 0.0))
            client.get.assert_called_once_with(price_archive.ARCHIVE_API + day.isoformat(),
                                               timeout=(8, 20), allow_redirects=False)
            live_rows[57]['price'] += .01
            with self.assertRaisesRegex(price_archive.ArchiveError, 'differs from live Zonneplan'):
                price_archive.compare_to_live(client, at)

    def test_apply_does_not_change_live_or_existing_archive_and_keeps_real_import_time(self):
        at = datetime(2026, 12, 4, 17, tzinfo=UTC)
        day = date(2026, 8, 1)
        first, second, third = quarters(day)[:3]
        source = price_archive.ATTRIBUTION + day.isoformat()
        with tempfile.TemporaryDirectory() as scratch, patch.object(common, 'DATA', Path(scratch)):
            init_db()
            with db() as c:
                c.execute('''CREATE TABLE IF NOT EXISTS training_price_archive(
                          ts INTEGER PRIMARY KEY, price REAL NOT NULL, imported INTEGER NOT NULL, source TEXT NOT NULL)''')
                c.execute('INSERT INTO prices VALUES(?,?,?)', (first, .12, first))
                c.execute('INSERT INTO training_price_archive VALUES(?,?,?,?)', (second, .26, second, 'existing'))
            rows = [(first, .50, source), (second, .60, source), (third, .70, source)]
            self.assertEqual(price_archive.apply_archive(rows, at), 1)
            self.assertEqual(price_archive.apply_archive(rows, at + timedelta(days=1)), 0)
            with db() as c:
                current = c.execute('SELECT * FROM prices').fetchall()
                history = c.execute('SELECT * FROM training_price_archive ORDER BY ts').fetchall()
            self.assertEqual([tuple(row) for row in current], [(first, .12, first)])
            self.assertEqual([tuple(row) for row in history],
                             [(second, .26, second, 'existing'), (third, .70, stamp(at), source)])

    def test_cli_previews_a_bounded_range_and_does_not_write(self):
        at = datetime(2026, 12, 4, 17, tzinfo=UTC)
        target = date(2026, 8, 1)
        output = io.StringIO()
        with patch('price_archive.now', return_value=at), patch('price_archive.compare_to_live',
                return_value=(date(2026, 12, 4), 96, .000002)), \
                patch('price_archive.get_archive', return_value={quarters(target)[0]: .43}) as archive, \
                patch('price_archive.apply_archive') as save, redirect_stdout(output):
            self.assertEqual(price_archive.main(['--start', target.isoformat(), '--end', target.isoformat()]), 0)
            archive.assert_called_once()
            save.assert_not_called()
        self.assertIn('Preview only', output.getvalue())
        with patch('price_archive.now', return_value=at), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            price_archive.main(['--start', '2025-10-01', '--end', '2025-10-31', '--apply'])
