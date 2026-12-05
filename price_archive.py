"""Import dated NL wholesale prices as reconstructed 2026 Zonneplan training data."""
from __future__ import annotations

import argparse
import math
from datetime import date, datetime, timedelta

import requests

from common import TZ, db, init_db, now, quarters, stamp
from fetch import PRICE_URL, parse_prices, session as price_session

FIRST_DAY = date(2026, 8, 1)
LAST_DAY = date(2026, 12, 31)
ARCHIVE_API = 'https://enfy.nl/api/v1/dynamisch/'
ATTRIBUTION = 'https://enfy.nl/dynamische-energieprijzen/'
VAT_FACTOR = 1.21
FIXED_2026 = .13085  # €0.11085 2026 energy tax incl. VAT plus the €0.02 Zonneplan fee.
MAX_VALIDATION_MISS = .001  # At most 0.1 cent/kWh on any matched quarter.
ONE_DAY = timedelta(days=1)


class ArchiveError(ValueError):
    """The archive or comparison could not be verified."""


def archive_prices(payload, day, *, coefficient=VAT_FACTOR, fixed=FIXED_2026):
    """Verify a complete delivery day and transform the wholesale micro-euro prices."""
    if not isinstance(payload, dict) or not isinstance(payload.get('data'), dict):
        raise ArchiveError('Expected a dated price response.')
    data = payload['data']
    if (data.get('date') != day.isoformat() or data.get('timezone') != 'Europe/Amsterdam'
            or data.get('unit') != 'kWh' or data.get('resolution') != 'PT15M'
            or data.get('validated') is not True):
        raise ArchiveError('Expected confirmed Amsterdam day-ahead prices in €/kWh for this date.')
    expected = set(quarters(day))
    rows = data.get('slots')
    if not isinstance(rows, list) or len(rows) != len(expected):
        raise ArchiveError(f'Expected {len(expected)} quarter-hour prices.')
    prices = {}
    for row in rows:
        try:
            begins = datetime.fromisoformat(row['start'])
            ends = datetime.fromisoformat(row['end'])
            start, end = stamp(begins), stamp(ends)
            micro = row['spot_micro']
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            raise ArchiveError('Invalid quarter-hour record.') from exc
        if (begins.microsecond or ends.microsecond or start not in expected or start in prices or end - start != 900
                or type(micro) is not int or abs(micro) > 20_000_000):
            raise ArchiveError('Invalid quarter-hour timestamp or wholesale price.')
        # Ignore Enfy's retail price and use the documented Zonneplan tariff components.
        prices[start] = round(micro / 1_000_000 * coefficient + fixed, 6)
    return prices


def get_archive(client, day, *, coefficient=VAT_FACTOR, fixed=FIXED_2026):
    try:
        response = client.get(ARCHIVE_API + day.isoformat(), timeout=(8, 20), allow_redirects=False)
    except requests.RequestException as exc:
        raise ArchiveError('Could not read the Enfy archive.') from exc
    if response.status_code != 200:
        raise ArchiveError(f'Enfy returned HTTP {response.status_code}.')
    try:
        payload = response.json()
    except ValueError as exc:
        raise ArchiveError('Invalid Enfy JSON response.') from exc
    return archive_prices(payload, day, coefficient=coefficient, fixed=fixed)


def compare_to_live(client, at):
    try:
        with price_session() as live_client:
            response = live_client.get(PRICE_URL, timeout=(8, 20))
            response.raise_for_status()
            payload = response.json()
        observed = parse_prices(payload, at)
    except (requests.RequestException, ValueError, TypeError, KeyError) as exc:
        raise ArchiveError('Could not read the current EpexPrijzen Zonneplan prices.') from exc

    today = at.astimezone(TZ).date()
    for day in (today, today + ONE_DAY):
        expected = set(quarters(day))
        if not expected.issubset(observed):
            continue
        coefficient, fixed = VAT_FACTOR, FIXED_2026
        if day.year != FIRST_DAY.year:
            # A later import can compare the current spot stream using current tariff components.
            metadata = tuple(payload.get(key) for key in ('spot_coefficient', 'energy_tax', 'provider_charge'))
            if not all(type(value) in (float, int) and math.isfinite(value) for value in metadata):
                raise ArchiveError('Live tariff components are unavailable for the comparison year.')
            coefficient, tax, fee = metadata
            if not 0 < coefficient <= 2 or not 0 <= tax + fee <= 1:
                raise ArchiveError('Live tariff components are out of range.')
            fixed = tax + fee
        try:
            estimate = get_archive(client, day, coefficient=coefficient, fixed=fixed)
        except ArchiveError:
            continue
        worst = max(abs(observed[ts] - estimate[ts]) for ts in expected)
        if worst > MAX_VALIDATION_MISS:
            raise ArchiveError(f'Reconstruction differs from live Zonneplan prices by up to '
                               f'€{worst:.6f}/kWh on {day}.')
        return day, len(expected), worst
    raise ArchiveError('No complete current day is available in both EpexPrijzen and Enfy for verification.')


def apply_archive(rows, at):
    init_db()
    imported = stamp(at)
    with db() as c:
        before = c.total_changes
        c.executemany('''INSERT OR IGNORE INTO training_price_archive(ts,price,imported,source)
                         SELECT ?,?,?,? WHERE NOT EXISTS (SELECT 1 FROM prices WHERE ts=?)''',
                      [(ts, price, imported, source, ts) for ts, price, source in rows])
        return c.total_changes - before


def main(argv=None):
    parser = argparse.ArgumentParser(description='Import reconstructed Dutch quarter-hour prices for model training.')
    parser.add_argument('--start', required=True, type=date.fromisoformat, metavar='YYYY-MM-DD', help='First local date.')
    parser.add_argument('--end', required=True, type=date.fromisoformat, metavar='YYYY-MM-DD', help='Last local date, inclusive.')
    parser.add_argument('--apply', action='store_true', help='Save the validated prices. Omit to preview only.')
    args = parser.parse_args(argv)
    at = now()
    today = at.astimezone(TZ).date()
    if not FIRST_DAY <= args.start <= args.end <= LAST_DAY or args.end >= today:
        parser.error(f'Request past Amsterdam dates within {FIRST_DAY} through {LAST_DAY}.')

    rows = []
    imported_days = 0
    with requests.Session() as client:
        client.headers['User-Agent'] = 'Zonneplan-Electricity-Forecast/price-archive'
        try:
            comparison_day, count, worst = compare_to_live(client, at)
        except ArchiveError as exc:
            parser.exit(1, f'Import stopped. {exc}\n')
        print(f'Checked {count} live Zonneplan quarters for {comparison_day}. Largest difference €{worst:.6f}/kWh.')
        for offset in range((args.end - args.start).days + 1):
            day = args.start + timedelta(days=offset)
            try:
                prices = get_archive(client, day)
            except ArchiveError as exc:
                print(f'Skipped {day}. {exc}')
                continue
            rows.extend((ts, price, ATTRIBUTION + day.isoformat()) for ts, price in prices.items())
            imported_days += 1

    if not rows:
        parser.exit(1, 'No complete historical dates passed validation.\n')
    print(f'Validated {len(rows)} reconstructed training quarters across {imported_days} complete days.')
    print('Source: enfy.nl day-ahead wholesale archive, https://enfy.nl/api. Zonneplan all-in tariff reconstructed.')
    if args.apply:
        inserted = apply_archive(rows, now())
        print(f'Added {inserted} training quarters to SQLite. Existing archive and live prices were preserved.')
    else:
        print('Preview only. Add --apply to save the training history.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
