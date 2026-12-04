"""Read-only vehicle telemetry and a seven-day commute/charging cost planner."""
import json
import logging
import math
import os
from datetime import datetime, timedelta

import numpy as np
import requests
from scipy.optimize import linprog
from scipy.sparse import tril, vstack

from common import TZ, db, get_state, local, now, set_state, stamp
from model import weather_map
from polestar import PolestarError, read_battery

log = logging.getLogger(__name__)


def number(key, default):
    value = float(os.getenv(key, str(default)))
    if not math.isfinite(value):
        raise ValueError(f'{key} must be finite')
    return value


def record_soc(soc, at=None):
    if not math.isfinite(soc) or not 0 <= soc <= 100:
        raise ValueError('Battery level must be 0–100 percent')
    reading = dict(soc=soc, updated=stamp(at or now()), source='manual')
    with db() as c:
        # A queued phone message may be older than a more recent measurement.
        c.execute('BEGIN IMMEDIATE')
        stored = c.execute("SELECT value FROM state WHERE key='car_soc'").fetchone()
        if not stored or json.loads(stored[0])['updated'] <= reading['updated']:
            c.execute("INSERT OR REPLACE INTO state VALUES('car_soc',?)", (json.dumps(reading),))
    return reading


def home_assistant_reading():
    url, token, entity = [os.getenv(k, '') for k in
                          ['HA_URL', 'HA_TOKEN', 'HA_SOC_ENTITY']]
    if url and token and entity:
        try:
            response = requests.get(f'{url.rstrip("/")}/api/states/{entity}',
                                    headers={'Authorization': f'Bearer {token}'}, timeout=15)
            response.raise_for_status()
            payload = response.json()
            soc = float(payload['state'])
            updated = stamp(datetime.fromisoformat(payload['last_updated'].replace('Z', '+00:00')))
            if not math.isfinite(soc) or not 0 <= soc <= 100:
                raise ValueError('Invalid car battery reading')
            result = dict(soc=soc, updated=updated, source='Home Assistant')
            # Optional displayed sensors use the same read-only API.
            for label, key in [('charging', 'HA_CHARGING_ENTITY'), ('range_km', 'HA_RANGE_ENTITY')]:
                if os.getenv(key):
                    extra = requests.get(f'{url.rstrip("/")}/api/states/{os.getenv(key)}',
                                         headers={'Authorization': f'Bearer {token}'}, timeout=10)
                    if extra.ok:
                        result[label] = extra.json().get('state')
            return result
        except (requests.RequestException, ValueError, KeyError, TypeError):
            log.warning('Home Assistant battery reading unavailable')
    return None


def vehicle(at=None):
    """Use the newest Polestar, Home Assistant, or manual measurement."""
    at = at or now()
    try:
        direct = read_battery(at)
    except PolestarError as exc:
        log.warning('%s', exc)
        direct = None
    received = [reading for reading in (direct, home_assistant_reading())
                if reading and 0 < reading['updated'] <= stamp(at)]
    if received:
        # A manual entry may arrive while the network requests are in progress.
        # Compare and update under one short transaction after all network reads.
        with db() as c:
            c.execute('BEGIN IMMEDIATE')
            stored = c.execute("SELECT value FROM state WHERE key='car_soc'").fetchone()
            cached = json.loads(stored[0]) if stored else None
            if cached and cached['updated'] <= stamp(at):
                received.append(cached)
            result = max(received, key=lambda reading: reading['updated'])
            if result != cached:
                c.execute("INSERT OR REPLACE INTO state VALUES('car_soc',?)", (json.dumps(result),))
    else:
        result = get_state('car_soc')
    if result:
        result['stale'] = not 0 <= stamp(at)-result['updated'] <= number('SOC_MAX_AGE_HOURS', 12)*3600
    return result


def commute_kwh(temperature, wind, distance=None):
    """Configurable engineering estimate, not a measured Polestar energy model."""
    distance = distance if distance is not None else number('COMMUTE_ONE_WAY_KM', 65)
    base = get_state('car_consumption', number('CAR_KWH_PER_100KM', 22))
    # Cold cabin/battery and bidirectional wind add a conservative margin.
    cold = min(0.45, max(0, 15-temperature) * 0.015)
    hot = min(0.10, max(0, temperature-25) * 0.01)
    gust = min(0.15, max(0, wind-3) * 0.012)
    return distance * base / 100 * (1+cold+hot+gust) * 1.10


def record_trip(distance, kwh):
    if not 0 < distance < 2000 or not 0 < kwh < 200:
        raise ValueError('Provide positive measured trip km and battery kWh')
    observed = kwh / distance * 100
    if not 5 <= observed <= 80:
        raise ValueError('Trip consumption outside expected range')
    previous = get_state('car_consumption', number('CAR_KWH_PER_100KM', 22))
    # Slow adaptation avoids one unusual trip dominating all future advice.
    set_state('car_consumption', previous * .8 + observed * .2)


def clock(value):
    h, m = map(int, value.split(':'))
    if not 0 <= h <= 23 or not 0 <= m <= 59 or m % 15:
        raise ValueError('Commute times must be HH:MM on quarter hours')
    return h*60+m


def plan(rows, at=None, *, reading=None):
    at = at or now()
    car = reading if reading is not None else vehicle(at)
    if not car:
        return dict(status='Battery reading unavailable. Connect the car for a charging plan.')
    if car['stale']:
        return dict(status='Battery reading is out of date. Refresh it for a charging plan.', car=car)
    cap = number('CAR_USABLE_KWH', 75)
    power = number('CHARGER_KW', 10.6)
    efficiency = number('CHARGE_EFFICIENCY', .90)
    reserve = number('RESERVE_SOC', 20) / 100 * cap
    limit = number('MAX_SOC', 90) / 100 * cap
    if not (10 <= cap <= 150 and 0 < power <= 22 and 0.5 <= efficiency <= 1
            and 0 <= reserve < limit <= cap):
        raise ValueError('Invalid vehicle capacity, charger, reserve or charge limit')
    departure = clock(os.getenv('DEPARTURE_TIME', '07:30'))
    returned = clock(os.getenv('RETURN_TIME', '18:00'))
    if departure >= returned:
        raise ValueError('Departure must be before return on the same day')
    commute_days = {int(v) for v in os.getenv('COMMUTE_DAYS', '0,1,2,3,4').split(',')}
    start = (stamp(at) + 899) // 900 * 900
    rows = sorted([r for r in rows if r['ts'] >= start], key=lambda r: r['ts'])
    if not rows or rows[0]['ts'] != start or any(b['ts']-a['ts'] != 900 for a,b in zip(rows, rows[1:])):
        return dict(status='Charge plan unavailable: current/future quarter data has gaps.')
    with db() as c:
        weather = weather_map([dict(r) for r in c.execute('SELECT * FROM weather ORDER BY issued')], stamp(at))
    consumption, bounds, costs = [], [], []
    for row in rows:
        dt = local(row['ts'])
        minute = dt.hour * 60 + dt.minute
        working = dt.weekday() in commute_days
        # Conservative unknown-weather fallback: 0°C and 5 m/s.
        w = weather.get(row['ts']//3600*3600, [5, 0, 0, 100])
        trip = commute_kwh(w[2], w[0]) if working and minute in [departure, returned] else 0
        consumption.append(trip)
        home = not working or minute < departure or minute > returned
        bounds.append((0, power * .25 if home else 0))
        # Penalize uncertainty on unpublished days; this is a planning preference.
        costs.append(row['p50'] + .25*(row['p90']-row['p10']))
    initial = car['soc']/100 * cap
    demand = np.cumsum(consumption)
    n = len(rows)
    lower = tril(np.ones((n,n)), format='csr') * efficiency
    # SoC after every quarter must stay above reserve and below configured limit.
    # Permit initial SoC above the cap, while preventing additional overfilling.
    upper = np.maximum(limit, initial-demand)
    minimum = np.full(n, reserve)
    if initial < reserve:
        # If already below reserve, require the earliest physically possible recovery.
        # The reserve still applies after the first trip, when energy has been used.
        before_trip = demand == 0
        reachable = initial + efficiency * np.cumsum([available for _, available in bounds])
        minimum[before_trip] = np.minimum(reserve, reachable[before_trip])
    solution = linprog(costs, A_ub=vstack([lower, -lower], format='csr'),
                       b_ub=np.concatenate([upper-initial+demand, initial-demand-minimum]),
                       bounds=bounds, method='highs')
    if not solution.success:
        return dict(status='Charge as soon as possible. The planned trips and reserve exceed available energy. '
                           'Check the route, battery reading and public charging options.', car=car)
    soc = initial + efficiency * np.cumsum(solution.x) - demand
    sessions = []
    for i, grid in enumerate(solution.x):
        if grid < .01:
            continue
        r = rows[i]
        if sessions and sessions[-1]['end'] == r['ts']:
            session = sessions[-1]
        else:
            session = dict(start=r['ts'], end=r['ts'], grid_kwh=0., cost=0., target_soc=0.)
            sessions.append(session)
        session['end'] = r['ts'] + 900
        session['grid_kwh'] += float(grid)
        session['cost'] += float(grid)*r['p50']
        session['target_soc'] = float(soc[i]/cap*100)
    reason = 'Charging is selected across seven days while preserving commute energy and reserve.'
    if sessions:
        first = sessions[0]
        first_price = first['cost']/first['grid_kwh']
        future = []
        tomorrow = at.astimezone(TZ).date()+timedelta(days=1)
        for offset in range(1,5):
            day_rows = [r for r in rows if local(r['ts']).date()==tomorrow+timedelta(days=offset)]
            if day_rows:
                # Count a day as clearly pricier only if its average lower band
                # exceeds the selected session's price by a material margin.
                future.append(sum(r['p10'] for r in day_rows)/len(day_rows) > first_price+.03)
        higher = sum(future)
        if higher >= 2:
            reason = (f'Charge ahead: {higher} of the following {len(future)} days have average lower '
                      'price estimates above this first session. Extra energy now may avoid expensive charging later.')
    return dict(status='ok', car=car, sessions=sessions,
                total_cost=sum(s['cost'] for s in sessions),
                reason=reason,
                tomorrow_roundtrip_kwh=sum(v for r,v in zip(rows,consumption)
                    if local(r['ts']).date() == at.astimezone(TZ).date()+timedelta(days=1)),
                assumptions='75 kWh usable / 10.6 kW / 65 km each way; verify route distance and capacity',
                max_soc=limit/cap*100)
