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
# In database column order. These are representative weather sampling points.
MARKET_WEATHER_GROUPS = (
    ('shortwave_radiation', ((51.50, 3.88), (52.52, 5.72), (53.10, 6.87))),  # Zeeland, Flevoland, Groningen
    ('wind_speed_120m', ((51.70, 3.00), (52.70, 4.20))),  # Borssele, Hollandse Kust Noord offshore areas
    ('wind_speed_120m', ((54.00, 7.30), (53.00, 8.35), (54.26, 9.52))),  # German Bight, Lower Saxony, Schleswig-Holstein
)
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


def _site_hours(location, field):
    """Keep valid observations from a site, treating invalid values as missing."""
    hourly = location.get('hourly') if isinstance(location, dict) else None
    if not isinstance(hourly, dict):
        return {}
    times, values = hourly.get('time'), hourly.get(field)
    if not isinstance(times, list) or not isinstance(values, list) or len(times) != len(values):
        return {}
    if (any(type(ts) is not int or ts % 3600 for ts in times)
            or any(a >= b for a, b in zip(times, times[1:]))):
        return {}
    # Open-Meteo can return small negative irradiance values near zero. Clip
    # these to zero, while keeping missing values and invalid wind distinct.
    solar = field == 'shortwave_radiation'
    return {ts: max(0.0, float(value)) for ts, value in zip(times, values)
            if type(value) in (float, int) and math.isfinite(value) and (solar or value >= 0)}


def parse_market_weather(payload, at):
    """Return regional weather rows and whether all seven local days are complete."""
    location_count = sum(len(sites) for _, sites in MARKET_WEATHER_GROUPS)
    if not isinstance(payload, list) or len(payload) != location_count:
        raise ValueError('Expected one weather response per regional location')
    if any(isinstance(location, dict) and location.get('location_id', index) != index
           for index, location in enumerate(payload)):
        raise ValueError('Regional weather locations returned out of order')

    locations = iter(payload)
    groups = [(field, [_site_hours(next(locations), field) for _ in sites])
              for field, sites in MARKET_WEATHER_GROUPS]
    today = at.astimezone(TZ).date()
    hours = sorted({ts // 3600 * 3600 for offset in range(1, 8)
                    for ts in quarters(today + timedelta(days=offset))})
    issued = stamp(at)
    rows = []
    complete = True
    for ts in hours:
        values = []
        for field, sites in groups:
            # Solar stamped at 10:00 is the mean for 09:00–10:00. Wind is instantaneous.
            sample_time = ts + 3600 if field == 'shortwave_radiation' else ts
            samples = [site.get(sample_time) for site in sites]
            if any(sample is None for sample in samples):
                # Keep the set of sites consistent. The model accepts missing inputs.
                values.append(None)
                complete = False
            else:
                values.append(sum(samples) / len(samples))
        if any(value is not None for value in values):
            rows.append((issued, ts, *values))
    return rows, complete


def fetch_market_weather(at=None):
    at = at or now()
    points = [point for _, sites in MARKET_WEATHER_GROUPS for point in sites]
    params = dict(latitude=','.join(str(lat) for lat, _ in points),
                  longitude=','.join(str(lon) for _, lon in points),
                  timezone='UTC', timeformat='unixtime', forecast_days=9,
                  wind_speed_unit='ms', cell_selection='nearest',
                  hourly='shortwave_radiation,wind_speed_120m')
    with session() as client:
        response = client.get(WEATHER_URL, params=params, timeout=(10, 30))
        response.raise_for_status()
        rows, complete = parse_market_weather(response.json(), at)
    with db() as c:
        c.executemany('INSERT OR REPLACE INTO market_weather VALUES(?,?,?,?,?)', rows)
    if not complete:
        log.warning('Regional weather incomplete: saved %s hours, including partial rows', len(rows))
    return complete


def fetch_all(at=None):
    status = {}
    for name, function in [('prices', fetch_prices), ('weather', fetch_weather),
                           ('market_weather', fetch_market_weather)]:
        try:
            status[name] = function(at)
        except Exception as exc:
            # Do not log request URLs: webhook URLs elsewhere contain credentials.
            log.warning('%s fetch failed (%s)', name, type(exc).__name__)
            status[name] = False
    return status
