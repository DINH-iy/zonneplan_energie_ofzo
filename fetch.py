"""The only price source is the public no-auth epexprijzen Zonneplan endpoint."""
import logging
import math
from datetime import datetime, timedelta

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from common import TZ, db, local, midnight, now, quarters, stamp

PRICE_URL = 'https://epexprijzen.nl/api/v1/prices/zonneplan/quarterly'
WEATHER_URL = 'https://api.open-meteo.com/v1/forecast'
# In database column order. These are representative weather sampling points.
MARKET_WEATHER_GROUPS = (
    ('shortwave_radiation', ((51.50, 3.88), (52.52, 5.72), (53.10, 6.87))),  # Zeeland, Flevoland, Groningen
    ('wind_speed_120m', ((51.70, 3.00), (52.70, 4.20))),  # Borssele, Hollandse Kust Noord offshore areas
    ('wind_speed_120m', ((54.00, 7.30), (53.00, 8.35), (54.26, 9.52))),  # German Bight, Lower Saxony, Schleswig-Holstein
)
# Three equal-distance sections of the mapped A27 commute. Each entry holds a
# weather sampling point and the mean east/north travel vector in each direction.
# Vectors are derived from the route geometry, so bends reduce the projection.
COMMUTE_WEATHER_SECTIONS = (
    ((52.316, 5.327), (0.025, -0.664), (-0.016, 0.654)),  # Almere, near the Stichtse Brug
    ((52.210, 5.207), (-0.429, -0.869), (0.423, 0.874)),  # Hilversum corridor
    ((52.084, 5.160), (-0.301, -0.673), (0.266, 0.578)),  # Utrecht corridor
)
COMMUTE_WEATHER_FIELDS = ('temperature_2m', 'wind_speed_10m', 'wind_direction_10m', 'precipitation')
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
    minimum = -math.inf if solar or field == 'temperature_2m' else 0
    maximum = 360 if field == 'wind_direction_10m' else math.inf
    return {ts: max(0.0, float(value)) if solar else float(value) for ts, value in zip(times, values)
            if type(value) in (float, int) and minimum <= value <= maximum and math.isfinite(value)}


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


def parse_commute_weather(payload, at):
    """Produce signed headwind and precipitation for each UTC hour starting at ts."""
    if not isinstance(payload, list) or len(payload) != len(COMMUTE_WEATHER_SECTIONS):
        raise ValueError('Expected one weather response per commute section')
    if any(isinstance(location, dict) and location.get('location_id', index) != index
           for index, location in enumerate(payload)):
        raise ValueError('Commute weather locations returned out of order')

    sites = [[_site_hours(location, field) for field in COMMUTE_WEATHER_FIELDS] for location in payload]
    issued = stamp(at)
    today = local(issued).date()
    start = stamp(midnight(today - timedelta(days=2)))
    required_start = stamp(midnight(today))
    end = stamp(midnight(today + timedelta(days=8)))
    count = len(COMMUTE_WEATHER_SECTIONS)
    rows = []
    complete = True
    for ts in range(start, end, 3600):
        # Open-Meteo labels the accumulated precipitation with the end of the hour.
        values = [(temperature.get(ts), speed.get(ts), direction.get(ts), rain.get(ts + 3600))
                  for temperature, speed, direction, rain in sites]
        if any(value is None for section in values for value in section):
            if ts >= required_start:
                complete = False
            continue

        total_temperature = total_precipitation = outbound_headwind = return_headwind = 0.0
        for (_, outbound, returning), (temperature, speed, direction, precipitation) in zip(
                COMMUTE_WEATHER_SECTIONS, values):
            # Direction is where wind comes from. A positive dot product means headwind.
            radians = math.radians(direction)
            from_east, from_north = speed * math.sin(radians), speed * math.cos(radians)
            outbound_headwind += outbound[0] * from_east + outbound[1] * from_north
            return_headwind += returning[0] * from_east + returning[1] * from_north
            total_temperature += temperature
            total_precipitation += precipitation
        rows.append((issued, ts, total_temperature / count, outbound_headwind / count,
                     return_headwind / count, total_precipitation / count))
    return rows, complete


def fetch_commute_weather(at=None):
    at = at or now()
    points = [point for point, _, _ in COMMUTE_WEATHER_SECTIONS]
    params = dict(latitude=','.join(str(lat) for lat, _ in points),
                  longitude=','.join(str(lon) for _, lon in points),
                  timezone='UTC', timeformat='unixtime', forecast_days=9, past_days=2,
                  wind_speed_unit='ms', hourly=','.join(COMMUTE_WEATHER_FIELDS))
    with session() as client:
        response = client.get(WEATHER_URL, params=params, timeout=(10, 30))
        response.raise_for_status()
        rows, complete = parse_commute_weather(response.json(), at)
    with db() as c:
        c.executemany('''INSERT OR REPLACE INTO commute_weather
                         (issued,ts,temperature,outbound_headwind,return_headwind,precipitation)
                         VALUES(?,?,?,?,?,?)''', rows)
    if not complete:
        log.warning('Commute weather incomplete: saved %s hours; missing hours use Almere weather', len(rows))
    return complete


def fetch_all(at=None):
    status = {}
    for name, function in [('prices', fetch_prices), ('weather', fetch_weather),
                           ('market_weather', fetch_market_weather),
                           ('commute_weather', fetch_commute_weather)]:
        try:
            status[name] = function(at)
        except Exception as exc:
            # Do not log request URLs: webhook URLs elsewhere contain credentials.
            log.warning('%s fetch failed (%s)', name, type(exc).__name__)
            status[name] = False
    return status
