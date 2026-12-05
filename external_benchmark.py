"""Archive the optional Stroomvoorspelling.nl Basis forecast for comparison only."""
from __future__ import annotations

import json
import logging
import math
import os
from collections import defaultdict
from datetime import datetime, timedelta
from statistics import mean

import requests

from common import TZ, db, local, midnight, now, stamp

URL = 'https://stroomvoorspelling.nl/api/v1/forecast'
API_KEY = 'STROOMVOORSPELLING_API_KEY'
API_SECRET = 'STROOMVOORSPELLING_API_SECRET'
MAX_RESPONSE = 128 * 1024
ONE_DAY = timedelta(days=1)
log = logging.getLogger(__name__)


class BenchmarkError(ValueError):
    """A provider response could not safely be archived."""


def _timestamp(value):
    if not isinstance(value, str):
        raise BenchmarkError('Expected an ISO 8601 timestamp.')
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None or dt.utcoffset() not in (timedelta(0), dt.astimezone(TZ).utcoffset()):
        raise BenchmarkError('Expected an Amsterdam or UTC timestamp.')
    return dt


def _price(value):
    # Reject strings, booleans, overflow and accidental EUR/MWh amounts.
    return type(value) in (float, int) and -20 <= value <= 20 and math.isfinite(value)


def parse_response(payload, at):
    """Validate a dated hourly response without replacing any published Zonneplan quotes."""
    if (not isinstance(payload, dict) or payload.get('abonnement') != 'basis'
            or payload.get('eenheid') != 'EUR/kWh'):
        raise BenchmarkError('Expected a Basis response in EUR/kWh.')
    today = at.astimezone(TZ).date()
    start = stamp(midnight(today))
    # Protect the 48-hour request boundary if the provider uses elapsed or local clock hours.
    until = max(start + 48 * 3600, stamp(midnight(today + 2 * ONE_DAY)))
    try:
        issued = stamp(_timestamp(payload.get('gegenereerd')))
    except (ValueError, OverflowError) as exc:
        raise BenchmarkError('Invalid forecast issue time.') from exc
    if local(issued).date() != today or issued > stamp(at) + 30:
        raise BenchmarkError('Forecast issue time did not match this request date.')

    items = payload.get('data')
    if not isinstance(items, list) or not 1 <= len(items) <= (until - start) // 3600:
        raise BenchmarkError('Expected an hourly price list for the requested horizon.')
    rows = {}
    for item in items:
        if not isinstance(item, dict):
            raise BenchmarkError('Invalid hourly price record.')
        try:
            dt = _timestamp(item.get('tijd'))
            ts = stamp(dt)
        except (ValueError, OverflowError) as exc:
            raise BenchmarkError('Invalid hourly delivery time.') from exc
        market, all_in, prediction = (item.get(key) for key in ('prijs', 'allin', 'voorspelling'))
        if (dt.microsecond or ts % 3600 or not start <= ts < until or ts in rows
                or not _price(market) or not _price(all_in) or type(prediction) is not bool):
            raise BenchmarkError('Invalid, duplicate or out-of-horizon hourly price.')
        if prediction and ts + 3600 <= issued:
            raise BenchmarkError('A forecast hour had already ended at the issue time.')
        rows[ts] = (float(market), float(all_in), prediction)
    return issued, rows


def _request_body(key, secret):
    # Use one direct GET, with no redirects or automatic retry.
    headers = {'Accept': 'application/json', 'X-API-Key': key, 'X-API-Secret': secret}
    with requests.get(URL, params={'hours': 48}, headers=headers, timeout=(5, 15),
                      allow_redirects=False, stream=True) as response:
        if response.status_code != 200:
            log.warning('External price benchmark returned HTTP %d', response.status_code)
            return None
        body = bytearray()
        for chunk in response.iter_content(chunk_size=8192):
            body.extend(chunk)
            if len(body) > MAX_RESPONSE:
                raise BenchmarkError('External benchmark response was too large.')
    try:
        payload = json.loads(body)
    except ValueError as exc:
        raise BenchmarkError('External benchmark response was not valid JSON.') from exc
    if payload is None:
        raise BenchmarkError('External benchmark response was empty.')
    return payload


def _finish(day, status, issued=None, rows=()):
    with db() as c:
        c.executemany('''INSERT INTO external_benchmark_prices
                         (day,ts,market,provider_all_in,is_forecast,own_all_in) VALUES(?,?,?,?,?,?)''', rows)
        c.execute('UPDATE external_benchmark_runs SET issued=?,status=? WHERE day=?', (issued, status, day))
    return status


def fetch_benchmark(at=None, *, own_prices=None):
    """Spend at most one call per Amsterdam date, even after errors or a restart.

    The optional callback receives the time of this capture. It returns UTC
    hour-start epochs mapped to our average of four unpublished forecast quotes.
    """
    key, secret = (os.getenv(name, '').strip() for name in (API_KEY, API_SECRET))
    if not key or not secret:
        return 'disabled'
    at = at or now()
    attempted = stamp(at)
    day = at.astimezone(TZ).date().isoformat()
    with db() as c:
        claim = c.execute('''INSERT OR IGNORE INTO external_benchmark_runs
                             (day,attempted,issued,status) VALUES(?,?,NULL,'claimed')''', (day, attempted))
        if claim.rowcount == 0:
            return 'already_attempted'

    try:
        payload = _request_body(key, secret)
        if payload is None:
            return _finish(day, 'failed')
        issued, forecasts = parse_response(payload, at)
    except requests.RequestException as exc:
        log.warning('External price benchmark request failed (%s)', type(exc).__name__)
        return _finish(day, 'failed')
    except BenchmarkError as exc:
        log.warning('External price benchmark: %s', exc)
        return _finish(day, 'invalid')

    own = {}
    if own_prices is not None and any(ts > max(attempted, issued) and row[2] for ts, row in forecasts.items()):
        try:
            own = dict(own_prices(at))
        except Exception as exc:
            # An optional model snapshot cannot stop the independent provider archive.
            log.warning('Could not capture local price benchmark (%s)', type(exc).__name__)

    records = []
    for ts, (market, all_in, prediction) in forecasts.items():
        local_price = own.get(ts) if prediction and ts > max(attempted, issued) else None
        records.append((day, ts, market, all_in, int(prediction), local_price if _price(local_price) else None))
    status = _finish(day, 'ok', issued, records)
    log.info('External price benchmark saved %d hours (%d marked as predictions)',
             len(records), sum(row[4] for row in records))
    return status


def benchmark_quality(connection, days=56, at=None):
    """Compare frozen forecasts on identical completed hourly Zonneplan quotes.

    The provider's indicative retail markup can differ from Zonneplan's. Both
    forecasts use the same actual target and only complete four-quarter hours.
    """
    at = at or now()
    today = at.astimezone(TZ).date()
    start = today - timedelta(days=days - 1)
    window = (start.isoformat(), today.isoformat(), stamp(at))
    counts = connection.execute('''SELECT count(*),coalesce(sum(status='ok'),0)
                                   FROM external_benchmark_runs
                                   WHERE day BETWEEN ? AND ? AND attempted<=?''', window).fetchone()
    result = dict(attempts=counts[0], successful_runs=counts[1], published_hours=0, forecast_hours=0, leads={})
    actual = {ts: (price, seen) for ts, price, seen in connection.execute(
        'SELECT ts,price,first_seen FROM prices WHERE ts>=? AND ts<?',
        (stamp(midnight(start)), stamp(midnight(today))))}
    scores = defaultdict(list)
    observed_forecasts = defaultdict(int)
    comparisons = connection.execute('''SELECT runs.day,runs.issued,runs.attempted,prices.ts,
                                          prices.provider_all_in,prices.own_all_in,prices.is_forecast
                                        FROM external_benchmark_prices AS prices
                                        JOIN external_benchmark_runs AS runs ON runs.day=prices.day
                                        WHERE runs.status='ok' AND runs.day BETWEEN ? AND ?
                                          AND runs.attempted<=?''', window)
    for day, issued, attempted, ts, provider, own, prediction in comparisons:
        if not prediction:
            result['published_hours'] += 1
            continue
        if ts <= max(issued, attempted):
            continue
        delivery = local(ts).date()
        lead = (delivery - datetime.fromisoformat(day).date()).days
        result['forecast_hours'] += 1
        observed_forecasts[lead] += 1
        if own is None:
            continue
        hour = [actual.get(ts + offset) for offset in range(0, 3600, 900)]
        if any(quarter is None or quarter[1] <= max(issued, attempted) for quarter in hour):
            continue
        truth = mean(quarter[0] for quarter in hour)
        scores[lead].append((delivery, provider - truth, own - truth))

    for lead, hours in sorted(observed_forecasts.items()):
        paired = scores[lead]
        result['leads'][lead] = dict(
            forecast_hours=hours, paired_hours=len(paired), paired_days=len({row[0] for row in paired}),
            provider_mae=mean(abs(row[1]) for row in paired) if paired else None,
            own_mae=mean(abs(row[2]) for row in paired) if paired else None,
            provider_bias=mean(row[1] for row in paired) if paired else None)
    return result
