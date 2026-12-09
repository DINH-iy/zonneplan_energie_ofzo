"""Calibrate the recurring commute from fresh, read-only Polestar battery snapshots."""

import hashlib
import json
import logging
import math
import os
from datetime import datetime, time, timedelta
from statistics import median

from common import TZ, db, local, stamp

log = logging.getLogger(__name__)
SCHEMA = '''
CREATE TABLE IF NOT EXISTS commute_battery_readings(
  ts INTEGER PRIMARY KEY, soc REAL NOT NULL, charge_state INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS commute_battery_samples(
  day TEXT NOT NULL, configuration TEXT NOT NULL, outbound_soc REAL NOT NULL,
  return_soc REAL NOT NULL, factor REAL NOT NULL, PRIMARY KEY(day,configuration));
'''

BEFORE_DEPARTURE = 25 * 60
AFTER_DEPARTURE = 5 * 60
BEFORE_ARRIVAL = 5 * 60
AFTER_ARRIVAL = 25 * 60
READING_MAX_AGE = 20 * 60
NEAR_TRIP_POLL = 10 * 60
AT_SCHOOL_POLL = 2 * 60 * 60
MIN_TRIP_TIME = 20 * 60
MAX_PARKED_SOC_LOSS = 3.0
SOC_UPWARD_TOLERANCE = 1.0
MIN_SAMPLE_DAYS = 5
NEUTRAL_SAMPLE_WEIGHT = 12
SAMPLE_MAX_AGE_DAYS = 90
RAW_MAX_AGE_DAYS = 7
MAX_TRAINING_SAMPLES = 40
UNKNOWN, IDLE, CHARGING = range(3)


def enabled():
    return os.getenv('COMMUTE_LEARNING', '1').strip().lower() not in {'0', 'false', 'no', 'off'}


def can_poll():
    return enabled() and all(os.getenv(key, '').strip() for key in (
        'POLESTAR_CLIENT_ID', 'POLESTAR_CLIENT_SECRET', 'POLESTAR_ACCOUNT_ID'))


def _boundaries(day, config):
    minutes = (config.departure, config.school_arrival, config.school_departure, config.returned)
    return tuple(stamp(datetime.combine(day, time(*divmod(value, 60)), TZ)) for value in minutes)


def _configuration(config, battery_kwh):
    values = (config.departure, config.school_arrival, config.school_departure, config.returned,
              config.outbound_km, config.return_km, config.base_kwh_per_100km, battery_kwh,
              os.getenv('POLESTAR_VIN', '').strip().upper())
    return hashlib.sha256(json.dumps(values).encode()).hexdigest()


def _charge_state(reading):
    connection = reading.get('charger_connected')
    status = str(reading.get('charging', '')).strip().lower()
    if connection is True or status in {'charging', 'smart charging', 'discharging', 'charging in progress'}:
        return CHARGING
    if connection is False or status in {'idle', 'not charging', 'disconnected', 'unplugged'}:
        return IDLE
    if status in {'done', 'completed', 'charging complete', 'charging completed', 'scheduled'}:
        return CHARGING
    return UNKNOWN


def observe_battery(reading, at, config):
    """Store fresh readings only on configured commute days, without coordinates or account data."""
    if not enabled() or not reading or reading.get('source') != 'Polestar Data Portal':
        return
    current = stamp(at)
    updated = reading.get('updated')
    soc = reading.get('soc')
    if (type(updated) is not int or not 0 <= current - updated <= READING_MAX_AGE
            or type(soc) not in (int, float) or not 0 <= soc <= 100):
        return
    day = local(updated).date()
    if day.weekday() not in config.days:
        return
    depart, _, _, returned = _boundaries(day, config)
    if not depart - BEFORE_DEPARTURE <= updated <= returned + AFTER_ARRIVAL:
        return
    with db() as c:
        # Polling can return the same measurement repeatedly. Preserve stronger charging evidence
        # if a later response with the same provider timestamp supplies it.
        c.execute('''INSERT INTO commute_battery_readings VALUES (?, ?, ?)
                     ON CONFLICT(ts) DO UPDATE SET charge_state=CASE
                       WHEN excluded.soc != commute_battery_readings.soc THEN ?
                       ELSE excluded.charge_state END
                     WHERE excluded.soc != commute_battery_readings.soc
                        OR excluded.charge_state > commute_battery_readings.charge_state''',
                  (updated, soc, _charge_state(reading), CHARGING))


def _claim(key, value):
    """Try a poll/finalization slot once across both process restarts and concurrent ticks."""
    with db() as c:
        previous = c.execute('SELECT value FROM state WHERE key=?', (key,)).fetchone()
        if previous is not None and int(previous[0]) >= value:
            return False
        return c.execute('''INSERT INTO state VALUES (?, ?)
                            ON CONFLICT(key) DO UPDATE SET value=excluded.value
                            WHERE CAST(state.value AS INTEGER)<CAST(excluded.value AS INTEGER)''',
                         (key, str(value))).rowcount == 1


def _endpoint(readings, target, *, departing):
    if departing:
        start, end = target - BEFORE_DEPARTURE, target + AFTER_DEPARTURE
    else:
        start, end = target - BEFORE_ARRIVAL, target + AFTER_ARRIVAL
    nearby = [row for row in readings if start <= row['ts'] <= end]
    # Prefer the nearest observation on the parked side of each scheduled event.
    return min(nearby, key=lambda row: ((row['ts'] > target if departing else row['ts'] < target),
                                       abs(row['ts'] - target)), default=None)


def _round_trip(readings, bounds):
    endpoints = [_endpoint(readings, target, departing=index % 2 == 0)
                 for index, target in enumerate(bounds)]
    if any(row is None or row['charge_state'] != IDLE for row in endpoints):
        return None
    depart, arrive, leave, home = endpoints
    if (min(arrive['ts'] - depart['ts'], home['ts'] - leave['ts']) < MIN_TRIP_TIME
            or arrive['ts'] >= leave['ts']):
        return None
    enclosed = [row for row in readings if depart['ts'] <= row['ts'] <= home['ts']]
    if any(row['charge_state'] == CHARGING for row in enclosed):
        return None
    # Upward changes can indicate an unobserved charging session between polls. Allow a
    # one-point change for battery estimation/rounding, and exclude school parking loss.
    lowest = depart['soc']
    for row in enclosed:
        if row['soc'] > lowest + SOC_UPWARD_TOLERANCE:
            return None
        lowest = min(lowest, row['soc'])
    parked_loss = arrive['soc'] - leave['soc']
    if not -SOC_UPWARD_TOLERANCE <= parked_loss <= MAX_PARKED_SOC_LOSS:
        return None
    return depart['soc'] - arrive['soc'], leave['soc'] - home['soc']


def _finish(day, config, battery_kwh, commute_estimates):
    bounds = _boundaries(day, config)
    cutoff = bounds[0] - BEFORE_DEPARTURE
    with db() as c:
        c.execute('DELETE FROM commute_battery_readings WHERE ts<?',
                  (cutoff - RAW_MAX_AGE_DAYS * 86400,))
        c.execute('DELETE FROM commute_battery_samples WHERE day<?',
                  ((day - timedelta(days=SAMPLE_MAX_AGE_DAYS)).isoformat(),))
        readings = c.execute('''SELECT * FROM commute_battery_readings WHERE ts BETWEEN ? AND ?
                                ORDER BY ts''', (cutoff, bounds[-1] + AFTER_ARRIVAL)).fetchall()
    used = _round_trip(readings, bounds)
    if used is None:
        return
    # Normalize each leg against the unlearned weather estimate as known before departure.
    expected = commute_estimates(day, config, local(bounds[0]))
    if expected is None or len(expected) != 2 or not all(math.isfinite(value) and value > 0 for value in expected):
        return
    observed_kwh = tuple(value * battery_kwh / 100 for value in used)
    if not all(.55 <= observed / baseline <= 1.65 for observed, baseline in zip(observed_kwh, expected)):
        return
    ratio = sum(observed_kwh) / sum(expected)
    with db() as c:
        c.execute('INSERT OR IGNORE INTO commute_battery_samples VALUES (?, ?, ?, ?, ?)',
                  (day.isoformat(), _configuration(config, battery_kwh), *used, ratio))
    log.info('Saved one inferred Polestar commute for arrival battery calibration')


def poll(at, config, *, battery_kwh, commute_estimates, read_vehicle):
    """Run from the minute scheduler. Only the existing Polestar read callback touches the network."""
    if not can_poll():
        return
    current = stamp(at)
    day = local(current).date()
    leave_home, at_school, leave_school, at_home = _boundaries(day, config)
    if day.weekday() in config.days:
        if (leave_home - BEFORE_DEPARTURE <= current <= at_school + AFTER_ARRIVAL
                or leave_school - BEFORE_DEPARTURE <= current <= at_home + AFTER_ARRIVAL):
            interval = NEAR_TRIP_POLL
        elif at_school + AFTER_ARRIVAL < current < leave_school - BEFORE_DEPARTURE:
            interval = AT_SCHOOL_POLL
        else:
            interval = 0
        if interval and _claim('commute_poll_attempt', current // interval * interval):
            observe_battery(read_vehicle(), at, config)
    # A reboot after collecting evening readings can still finish the prior day's sample.
    if current <= at_home + AFTER_ARRIVAL:
        day -= timedelta(days=1)
    if day.weekday() in config.days and _claim('commute_sample_attempt', day.toordinal()):
        _finish(day, config, battery_kwh, commute_estimates)


def adjustment(at, config, battery_kwh):
    """Return a bounded median correction, shrunk toward the engineering baseline."""
    if not enabled():
        return 1.0
    day = at.astimezone(TZ).date()
    # A completed same-day sample may be used for tomorrow's plan that evening only.
    latest = day if stamp(at) > _boundaries(day, config)[-1] + AFTER_ARRIVAL else day - timedelta(days=1)
    earliest = day - timedelta(days=SAMPLE_MAX_AGE_DAYS)
    with db() as c:
        samples = [row[0] for row in c.execute('''SELECT factor FROM commute_battery_samples
                   WHERE configuration=? AND day BETWEEN ? AND ? ORDER BY day DESC LIMIT ?''',
                   (_configuration(config, battery_kwh), earliest.isoformat(), latest.isoformat(),
                    MAX_TRAINING_SAMPLES))]
    if len(samples) < MIN_SAMPLE_DAYS:
        return 1.0
    weight = len(samples) / (len(samples) + NEUTRAL_SAMPLE_WEIGHT)
    return max(.90, min(1.20, 1 + weight * (median(samples) - 1)))
