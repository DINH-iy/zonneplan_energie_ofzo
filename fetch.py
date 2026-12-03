"""The only price source is the public no-auth epexprijzen Zonneplan endpoint."""
import logging
import math
from datetime import datetime, timedelta

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from common import TZ, db, local, now, quarters, stamp

PRICE_URL = 'https://epexprijzen.nl/api/v1/prices/zonneplan/quarterly'
WEATHER_URL = 'https://api.open-meteo.com/v1/forecast'
log = logging.getLogger(__name__)


def session():
    client = requests.Session()
    retries = Retry(total=3, backoff_factor=2, status_forcelist=[429, 500, 502, 503, 504],
                    allowed_methods=['GET'], respect_retry_after_header=False)
    client.mount('https://', HTTPAdapter(max_retries=retries))
    client.headers['User-Agent'] = 'NL-Electricity-Forecast/1.0'
    return client


def parse_prices(payload, at=None):
    """Reject schema/unit surprises rather than guessing units or applying tax twice."""
    at = at or now()
    today = at.astimezone(TZ).date()
    if not isinstance(payload, dict) or not isinstance(payload.get('today'), list):
        raise ValueError('Expected JSON object with today/tomorrow arrays')
    result = {}
    for key, day in [('today', today), ('tomorrow', today + timedelta(days=1))]:
        items = payload.get(key) or []
        if not isinstance(items, list):
            raise ValueError(f'{key} must be an array')
        for item in items:
            dt = datetime.fromisoformat(item['t'].replace('Z', '+00:00'))
            ts = stamp(dt)
            price = float(item['price'])
            if ts % 900 or local(ts).date() != day or not math.isfinite(price):
                raise ValueError('Invalid/stale quarter timestamp or non-finite price')
            if ts in result:
                raise ValueError('Duplicate quarter timestamp')
            # price already includes tax, VAT and supplier margin, including negatives.
            result[ts] = price
    if not result:
        raise ValueError('Price API returned no usable prices')
    return result


def fetch_prices(at=None):
    at = at or now()
    with session() as client:
        r = client.get(PRICE_URL, timeout=(10, 30))
        r.raise_for_status()
        values = parse_prices(r.json(), at)
    with db() as c:
        c.executemany('''INSERT INTO prices VALUES(?,?,?) ON CONFLICT(ts)
                       DO UPDATE SET price=excluded.price''',
                      [(ts, value, stamp(at)) for ts, value in values.items()])
    day = at.astimezone(TZ).date()
    # Missing tomorrow at 15:30 is a failed fetch even if today's partial data saved.
    complete = all(set(quarters(d)).issubset(values) for d in [day, day + timedelta(days=1)])
    if not complete:
        log.warning('Price data incomplete: saved %s quarters; will retry', len(values))
    return complete


def fetch_weather(at=None):
    at = at or now()
    params = dict(latitude=52.37, longitude=5.21, timezone='UTC', timeformat='unixtime',
                  forecast_days=9, past_days=2, wind_speed_unit='ms',
                  hourly='temperature_2m,wind_speed_10m,shortwave_radiation,cloud_cover')
    with session() as client:
        r = client.get(WEATHER_URL, params=params, timeout=(10, 30))
        r.raise_for_status()
        hourly = r.json()['hourly']
    keys = ['temperature_2m', 'wind_speed_10m', 'shortwave_radiation', 'cloud_cover']
    times = hourly['time']
    if not times or any(len(hourly[k]) != len(times) for k in keys):
        raise ValueError('Weather API returned incomplete arrays')
    rows = []
    for i, ts in enumerate(times):
        values = [hourly[k][i] for k in keys]
        if ts % 3600 or any(v is None or not math.isfinite(float(v)) for v in values):
            continue
        rows.append((stamp(at), ts, *map(float, values)))
    # Nine UTC days cover seven complete Amsterdam days beginning tomorrow.
    required = {ts // 3600 * 3600 for offset in range(1, 8)
                for ts in quarters(at.astimezone(TZ).date() + timedelta(days=offset))}
    with db() as c:
        c.executemany('INSERT OR REPLACE INTO weather VALUES(?,?,?,?,?,?)', rows)
    return required.issubset({row[1] for row in rows})


def fetch_all(at=None):
    status = {}
    for name, function in [('prices', fetch_prices), ('weather', fetch_weather)]:
        try:
            status[name] = function(at)
        except Exception as exc:
            # Do not log request URLs: webhook URLs elsewhere contain credentials.
            log.warning('%s fetch failed (%s)', name, type(exc).__name__)
            status[name] = False
    return status
