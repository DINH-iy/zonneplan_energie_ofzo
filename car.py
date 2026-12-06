"""Read-only vehicle telemetry and a seven-day commute/charging cost planner."""
import json
import logging
import math
import os
from datetime import datetime, time, timedelta

import numpy as np
import requests
from scipy.optimize import Bounds, LinearConstraint, milp
from scipy.sparse import bmat, csc_matrix, diags, eye

from common import TZ, db, get_state, local, now, set_state, stamp
from model import weather_map
from polestar import PolestarError, read_battery

log = logging.getLogger(__name__)
MIN_CHARGE_QUARTERS = 4
PLANNING_SECONDS = 6.0
ENERGY_TOLERANCE = 1e-6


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


def commute_slots(day, departure, returned):
    return tuple(stamp(datetime.combine(day, time(*divmod(minute, 60)), TZ))
                 for minute in (departure, returned))


def trip_energy(weather, ts, distance):
    # Conservative unknown-weather fallback: 0°C and 5 m/s.
    wind, _, temperature, _ = weather.get(ts // 3600 * 3600, (5, 0, 0, 100))
    return commute_kwh(temperature, wind, distance)


def charging_schedule(costs, available, grid_per_quarter, efficiency, trips, initial, minimum, maximum):
    """Schedule full-rate quarters in continuous hours, with at most one partial tail per run."""
    n = len(costs)
    identity = eye(n, format='csc')
    empty = csc_matrix((n, n))
    previous = diags([1.0], [-1], shape=(n, n), format='csc') if n > 1 else empty
    offsets = range(1, min(MIN_CHARGE_QUARTERS, n))
    next_quarters = diags([[1.0]] * len(offsets), list(offsets), shape=(n, n), format='csc') if offsets else empty
    # A full quarter following an inactive one forces the next three to be fully active, too.
    minimum_run = (MIN_CHARGE_QUARTERS - 1) * (identity - previous) - next_quarters
    # Variables are full-quarter indicators, optional trailing kWh and battery kWh after each quarter.
    constraints = bmat([
        [minimum_run, empty, empty],
        [-grid_per_quarter * previous, identity, empty],  # A partial charge must follow a full quarter.
        [grid_per_quarter * identity, identity, empty],   # Full or partial, never both in a quarter.
        [grid_per_quarter * previous.T, identity, empty], # A partial tail ends the continuous session.
        [efficiency * grid_per_quarter * identity, efficiency * identity, previous - identity],
    ], format='csc')
    balance = np.array(trips, dtype=float)
    balance[0] -= initial
    prices = np.asarray(costs)
    zeros = np.zeros(n)
    high = np.concatenate([available, grid_per_quarter * available, maximum])
    low = np.concatenate([zeros, zeros, minimum])
    solution = milp(np.concatenate([grid_per_quarter * prices, prices, zeros]),
                    integrality=np.concatenate([np.ones(n), zeros, zeros]), bounds=Bounds(low, high),
                    constraints=LinearConstraint(constraints, np.r_[np.full(4*n, -np.inf), balance],
                                                 np.r_[zeros, zeros, np.full(2*n, grid_per_quarter), balance]),
                    options={'time_limit': PLANNING_SECONDS, 'mip_rel_gap': .005})
    if solution.x is None:
        return None, solution.status
    full = np.rint(solution.x[:n])
    energy = full * grid_per_quarter + np.clip(solution.x[n:2*n], 0, grid_per_quarter)
    energy[energy <= ENERGY_TOLERANCE] = 0
    changes = np.diff(np.r_[0, full, 0])
    # A time-limited solve can still return a usable incumbent. Check the rounded result before giving advice.
    soc = initial + efficiency * np.cumsum(energy) - np.cumsum(trips)
    if (np.any(np.flatnonzero(changes == -1) - np.flatnonzero(changes == 1) < MIN_CHARGE_QUARTERS)
            or np.any(energy > grid_per_quarter + ENERGY_TOLERANCE)
            or np.any(energy[available == 0] > ENERGY_TOLERANCE)
            or np.any(soc < minimum - 1e-5) or np.any(soc > maximum + 1e-5)):
        return None, solution.status
    return energy, solution.status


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
    distance = number('COMMUTE_ONE_WAY_KM', 65)
    outbound_km = number('COMMUTE_OUTBOUND_KM', distance)
    return_km = number('COMMUTE_RETURN_KM', distance)
    if not (0 < outbound_km <= 2000 and 0 < return_km <= 2000):
        raise ValueError('Commute distances must be positive')
    current = stamp(at)
    observed = car.get('updated')
    if type(observed) is int and 0 < observed < current:
        day = local(observed).date()
        last_day = at.astimezone(TZ).date()
        while day <= last_day:
            if day.weekday() in commute_days and any(
                    observed < leg < current for leg in commute_slots(day, departure, returned)):
                return dict(status='The battery reading is from before a scheduled trip. Refresh it for a charging plan.',
                            car=car)
            day += timedelta(days=1)

    start = (current + 899) // 900 * 900
    rows = sorted([r for r in rows if r['ts'] >= start], key=lambda r: r['ts'])
    if not rows or rows[0]['ts'] != start or any(b['ts']-a['ts'] != 900 for a,b in zip(rows, rows[1:])):
        return dict(status='Charge plan unavailable: current/future quarter data has gaps.')
    with db() as c:
        weather = weather_map([dict(r) for r in c.execute('SELECT * FROM weather ORDER BY issued')], stamp(at))
    consumption, available, minimum, costs = [], [], [], []
    schedule = {}
    for row in rows:
        ts = row['ts']
        day = local(ts).date()
        trip = required = 0
        home = True
        if day.weekday() in commute_days:
            if day not in schedule:
                leave, arrive = commute_slots(day, departure, returned)
                if leave >= arrive:
                    return dict(status='The configured commute times overlap when the clocks change.', car=car)
                schedule[day] = (leave, arrive, trip_energy(weather, leave, outbound_km),
                                 trip_energy(weather, arrive, return_km))
            leave, arrive, outbound, inbound = schedule[day]
            home = ts < leave or ts > arrive
            if not home:
                if ts == leave:
                    trip = outbound
                elif ts == arrive:
                    trip = inbound
                # Reserve the return leg at departure, even if the price horizon ends first.
                required = reserve + (inbound if ts < arrive else 0)
        consumption.append(trip)
        available.append(int(home))
        minimum.append(required)
        # Penalize uncertainty on unpublished days; this is a planning preference.
        published = row.get('source') == 'published'
        premium = 0 if published else .25 * (row['p90'] - row['p10']) + 1e-6
        costs.append(row['p50'] + premium + 1e-7)
    initial = car['soc']/100 * cap
    available = np.asarray(available)
    minimum = np.asarray(minimum)
    grid_per_quarter = power / 4
    demand = np.cumsum(consumption)
    commute = None
    for leave, _, outbound, inbound in schedule.values():
        if start <= leave <= rows[-1]['ts']:
            round_trip = outbound + inbound
            earlier_driving = float(demand[(leave - start) // 900]) - outbound
            commute = dict(departure=leave, consumption_soc=round(100 * round_trip / cap, 1),
                           arrival_soc_without_charge=round(100 * (initial - earlier_driving - round_trip) / cap, 1),
                           arrival_reserve_soc=round(100 * reserve / cap, 1))
            break
    # The commute floor applies away from home. At home the car can wait below reserve.
    # Permit initial SoC above the cap, while preventing additional overfilling.
    upper = np.maximum(limit, initial-demand)
    energy, outcome = charging_schedule(costs, available, grid_per_quarter, efficiency, consumption,
                                        initial, minimum, upper)
    if energy is None:
        first_trip = next((i for i, trip in enumerate(consumption) if trip), None)
        if outcome == 2 and not available[0] and initial - demand[0] < minimum[0]:
            status = 'The battery may not cover the remaining commute plus reserve. Check charging options before driving.'
        elif (outcome == 2 and first_trip is not None and initial - demand[first_trip] < minimum[first_trip]
              and not any(all(available[i:i + MIN_CHARGE_QUARTERS])
                          for i in range(first_trip - MIN_CHARGE_QUARTERS + 1))):
            status = ('A full charging hour is unavailable before the next trip and the battery would fall below '
                      'reserve. Charge where possible and check the battery before leaving.')
        elif outcome == 2:
            status = ('No safe one-hour charging plan fits the battery limit and planned trips. '
                      'If a trip is due soon, check the battery and charging options before leaving.')
        else:
            status = 'Could not confirm a safe one-hour charging plan. Refresh to try again.'
        return dict(status=status, car=car, commute=commute)
    soc = initial + efficiency * np.cumsum(energy) - demand
    sessions = []
    for i, grid in enumerate(energy):
        if grid <= ENERGY_TOLERANCE:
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
    saving_vs_now = None
    if sessions:
        first = sessions[0]
        first_index = (first['start'] - start) // 900
        length = (first['end'] - first['start']) // 900
        if (first_index and all(available[:length]) and all(
                row.get('source') == 'published' for row in rows[:length] + rows[first_index:first_index + length])):
            # Compare the same kWh profile at the current slot, only if shifting it preserves the rest of the plan.
            profile = energy[first_index:first_index + length]
            shifted = energy.copy()
            shifted[first_index:first_index + length] = 0
            shifted[:length] = profile
            shifted_soc = initial + efficiency * np.cumsum(shifted) - demand
            if np.all(shifted_soc >= minimum - 1e-5) and np.all(shifted_soc <= upper + 1e-5):
                saving = sum(grid * row['p50'] for grid, row in zip(profile, rows)) - first['cost']
                saving_vs_now = round(saving, 2) if saving >= .01 else None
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
    return dict(status='ok', car=car, sessions=sessions, commute=commute,
                first_reason='commute_reserve' if sessions and initial < reserve and np.any(minimum > 0) else None,
                total_cost=sum(s['cost'] for s in sessions),
                saving_vs_now=saving_vs_now,
                reason=reason,
                tomorrow_roundtrip_kwh=sum(v for r,v in zip(rows,consumption)
                    if local(r['ts']).date() == at.astimezone(TZ).date()+timedelta(days=1)),
                assumptions=f'{cap:g} kWh usable / {power:g} kW / {outbound_km:g} km out / {return_km:g} km back',
                max_soc=limit/cap*100)
