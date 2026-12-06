"""Private loopback API for the Android charge advisor."""
from __future__ import annotations

import hmac
import json
import logging
import math
import os
import re
import socket
import threading
import time
from collections import defaultdict
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qsl

import charge_timer
from common import TZ, UTC, charge_quarters, db, get_state, init_db, local, midnight, now, quarters, set_state, stamp
from car import number, plan as calculate_plan, vehicle
from notify import advice_rows, format_weekly, label
from predict import latest

DEFAULT_PORT = 8788
REFRESH_SECONDS = 60
FORECAST_MAX_AGE = timedelta(hours=36)
BODY_LIMIT = 4096
TIMER_BODY_LIMIT = 256
ONE_DAY = timedelta(days=1)
PRICE_DATE = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}')
TIMER_TIME = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z')
DEVICE_TOKEN_KEY = 'phone_device_token'
API_TOKEN = re.compile(r'[A-Za-z0-9_-]{43,128}')
DEVICE_TOKEN = re.compile(r'[!-~]{16,3072}')
log = logging.getLogger(__name__)


def iso_utc(value):
    return value.astimezone(UTC).isoformat(timespec='seconds').replace('+00:00', 'Z')


def timer_time(value):
    if not isinstance(value, str) or not TIMER_TIME.fullmatch(value):
        raise ValueError('Expected a UTC timestamp')
    return datetime.fromisoformat(value[:-1] + '+00:00')


def timer_window(body):
    def unique_fields(pairs):
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError('Duplicate timer field')
        return fields

    payload = json.loads(body.decode('utf-8'), object_pairs_hook=unique_fields)
    if not isinstance(payload, dict) or set(payload) != {'start_at', 'end_at'}:
        raise ValueError('Expected the start and end of the recommended window')
    start, end = timer_time(payload['start_at']), timer_time(payload['end_at'])
    if start >= end:
        raise ValueError('Charging must end after it starts')
    return start, end


def cached_reading(at):
    reading = get_state('car_soc')
    if not isinstance(reading, dict):
        return None
    soc, observed = reading.get('soc'), reading.get('updated')
    if (type(soc) not in (float, int) or not 0 <= soc <= 100
            or type(observed) is not int or not 0 < observed <= stamp(at)):
        return None
    expires = observed + int(number('SOC_MAX_AGE_HOURS', 12) * 3600)
    return dict(reading, stale=expires <= stamp(at), expires=expires)


def forecast_issue(at):
    document = latest()
    if not isinstance(document, dict):
        return None
    try:
        issue = datetime.fromisoformat(document['issued'].replace('Z', '+00:00'))
        if stamp(issue) > stamp(at):
            return None
        return issue
    except (AttributeError, KeyError, TypeError, ValueError):
        return None


def optional_nonnegative(value):
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if math.isfinite(value) and value >= 0 else None


def charging_forecast(rows, at, reading, forecast_expires):
    result = {'window': None, 'target_soc': None, 'summary': None, 'valid_until': None,
              'start_at': None, 'end_at': None, 'duration_minutes': None, 'price_status': None,
              'average_price': None, 'session_cost': None, 'grid_kwh': None, 'saving_vs_now': None,
              'first_reason': None, 'commute': None}
    if reading is None:
        result['summary'] = 'Battery reading unavailable. Refresh to try the car again.'
        return result
    if reading['stale']:
        result['summary'] = 'The last battery reading is too old for a charging plan.'
        return result
    if not rows:
        result['summary'] = 'Charging plan unavailable. There is no current price forecast.'
        return result
    try:
        plan = calculate_plan(rows, at, reading=reading)
    except Exception:
        log.exception('Could not calculate the phone charging plan')
        result['summary'] = 'Charging plan unavailable. Check the Pi logs.'
        return result
    commute = plan.get('commute')
    if commute is not None:
        result['commute'] = dict(commute, departure_at=iso_utc(datetime.fromtimestamp(commute['departure'], UTC)))
        del result['commute']['departure']
    if plan['status'] != 'ok':
        result['summary'] = plan['status']
        return result
    if not plan['sessions']:
        result['summary'] = 'No charging is needed for the planned trips in this outlook.'
        return result

    first, *later = plan['sessions']
    lines = [f"First session: {first['grid_kwh']:.1f} kWh, about €{first['cost']:.2f}."]
    reason = plan.get('first_reason')
    if reason == 'commute_reserve':
        lines.append('This plan covers the commute and reserve before departure.')
    savings = plan.get('saving_vs_now')
    if savings is not None:
        lines.append(f'Waiting saves about €{savings:.2f} compared with charging now at published prices.')
    for session in later[:2]:
        lines.append(f"Then {label(session)}: {session['grid_kwh']:.1f} kWh, "
                     f"target {session['target_soc']:.0f}%.")
    if len(later) > 2:
        lines.append('More charging may be needed later in the week.')
    if plan['reason'].startswith('Charge ahead:'):
        lines.append(plan['reason'])
    # A phone may still have the snapshot while offline. Give it a safe cutoff to hide old advice.
    start, end = first['start'], first['end']
    expires = min(end, reading['expires'], stamp(forecast_expires))
    # advice_rows has already replaced individual estimates with current published quotes.
    published = {row['ts'] for row in rows if row.get('source') == 'published'}
    return {'window': label(first), 'target_soc': round(first['target_soc'], 1),
            'summary': '\n'.join(lines), 'valid_until': iso_utc(datetime.fromtimestamp(expires, UTC)),
            'start_at': iso_utc(datetime.fromtimestamp(start, UTC)),
            'end_at': iso_utc(datetime.fromtimestamp(end, UTC)), 'duration_minutes': (end - start) // 60,
            'average_price': first['cost'] / first['grid_kwh'],
            'session_cost': round(first['cost'], 2), 'grid_kwh': round(first['grid_kwh'], 2),
            'saving_vs_now': savings, 'first_reason': reason, 'commute': result['commute'],
            'price_status': 'published' if all(ts in published for ts in range(start, end, 900)) else 'estimate'}


def price_series(start, days, at):
    today = at.astimezone(TZ).date()
    end = start + timedelta(days=days)
    lower, upper = stamp(midnight(start)), stamp(midnight(end))
    rows = {}
    with db() as c:
        for ts, price in c.execute('SELECT ts,price FROM prices WHERE ts>=? AND ts<?', (lower, upper)):
            rows[ts] = dict(ts=ts, p10=price, p50=price, p90=price, source='published')
        if end > today:
            earliest = max(lower, stamp(midnight(today)))
            fresh = stamp(at - FORECAST_MAX_AGE)
            # Use recent estimates for gaps in today's or future prices. Published Zonneplan quotes take precedence.
            estimates = c.execute('''SELECT ts,p10,p50,p90 FROM forecasts
                                     WHERE ts>=? AND ts<? AND issued>? AND issued<=? AND source='estimate'
                                     ORDER BY ts, issued DESC''', (earliest, upper, fresh, stamp(at)))
            for ts, p10, p50, p90 in estimates:
                if ts not in rows and all(math.isfinite(value) for value in (p10, p50, p90)):
                    rows[ts] = dict(ts=ts, p10=p10, p50=p50, p90=p90, source='estimated')
    return {'date': start.isoformat(), 'charge_quarters': charge_quarters(),
            'quarters': [rows[ts] for ts in sorted(rows)]}


def price_history(days, at):
    today = at.astimezone(TZ).date()
    begin = today - timedelta(days=days)
    observed, mae = defaultdict(list), {}
    expected = {begin + timedelta(days=offset): len(quarters(begin + timedelta(days=offset)))
                for offset in range(days)}
    with db() as c:
        for ts, price in c.execute('SELECT ts,price FROM prices WHERE ts>=? AND ts<?',
                                   (stamp(midnight(begin)), stamp(midnight(today)))):
            observed[local(ts).date()].append(price)
        scores = c.execute('''SELECT day,issued,mae,samples FROM scores WHERE day>=? AND day<?
                              ORDER BY day, issued DESC''', (begin.isoformat(), today.isoformat()))
        for score_day, issued, error, samples in scores:
            day = date.fromisoformat(score_day)
            # Scores are produced by the blind previous-day forecast. Skip incomplete or unrelated runs.
            if (day not in mae and local(issued).date() == day - ONE_DAY
                    and samples == expected[day] == len(observed[day])):
                mae[day] = error
    result = []
    for day, count in expected.items():
        values = observed[day]
        result.append(dict(date=day.isoformat(), mean=sum(values) / len(values) if values else None,
                           min=min(values, default=None), max=max(values, default=None),
                           observed=len(values), expected=count, mae=mae.get(day)))
    return {'days': result}


def price_accuracy(days, lead, at):
    """Pair a single as-issued forecast per delivery day with official quotes."""
    today = at.astimezone(TZ).date()
    begin = today - timedelta(days=days)
    result = []
    # Match the saved daily score for lead one and the weekly score's issue selection for later leads.
    issue_query = 'SELECT MAX(issued) FROM forecasts WHERE issued>=? AND issued<?'
    if lead == 1:
        issue_query += " AND ts=? AND source IN ('model','baseline')"
    sources = ('model', 'baseline') if lead == 1 else ('estimate', None)
    with db() as c:
        c.execute('BEGIN')  # Select the issue and all its paired prices from one consistent snapshot.
        for offset in range(days):
            day = begin + timedelta(days=offset)
            issue_day = day - timedelta(days=lead)
            expected = quarters(day)
            issue_bounds = (stamp(midnight(issue_day)), stamp(midnight(issue_day + ONE_DAY)))
            if lead == 1:
                issue_bounds += (expected[0],)
            issued = c.execute(issue_query, issue_bounds).fetchone()[0]
            if issued is None:
                continue
            pairs = c.execute('''SELECT p.ts, p.price AS actual, f.p50, f.p10, f.p90
                                 FROM prices p LEFT JOIN forecasts f ON f.ts=p.ts AND f.issued=?
                                   AND f.source IN (?,?)
                                 WHERE p.ts>=? AND p.ts<? ORDER BY p.ts''',
                              (issued, *sources, expected[0], expected[-1] + 900)).fetchall()
            if [r['ts'] for r in pairs] != expected:
                continue
            # A missing quarter makes the day unusable, and earlier runs must not fill gaps.
            if any(not all(isinstance(value, (float, int)) and math.isfinite(value) for value in tuple(r)[1:])
                   for r in pairs):
                continue
            error = sum(abs(r['actual'] - r['p50']) for r in pairs) / len(pairs)
            result.append(dict(date=day.isoformat(), mae=error, quarters=[dict(r) for r in pairs]))
    return {'days': result, 'lead': lead, 'unit': 'EUR/kWh all-in', 'timezone': 'Europe/Amsterdam'}


def price_data(path, query, at):
    fields = parse_qsl(query, keep_blank_values=True, strict_parsing=True, max_num_fields=2)
    parameters = dict(fields)
    if len(fields) != len(parameters):
        raise ValueError('Query fields must appear once.')
    if path == '/v1/accuracy':
        days = parameters.get('days', '14')
        lead = parameters.get('lead', '2')
        if (parameters.keys() - {'days', 'lead'} or not re.fullmatch(r'[1-9]|1[0-4]', days)
                or not re.fullmatch(r'[1-7]', lead)):
            raise ValueError('Choose 1 to 14 days and a lead from 1 to 7.')
        return price_accuracy(int(days), int(lead), at)
    if path == '/v1/history':
        days = parameters.get('days', '30')
        if parameters.keys() - {'days'} or days not in {'7', '30', '90'}:
            raise ValueError('History days must be 7, 30 or 90.')
        return price_history(int(days), at)

    today = at.astimezone(TZ).date()
    start = parameters.get('date', today.isoformat())
    days = parameters.get('days', '1')
    if parameters.keys() - {'date', 'days'} or days not in {'1', '7'} or not PRICE_DATE.fullmatch(start):
        raise ValueError('Use a date in YYYY-MM-DD format and request 1 or 7 days.')
    start = date.fromisoformat(start)
    days = int(days)
    offset = (start - today).days
    if offset < -90 or offset + days - 1 > 7:
        raise ValueError('Prices are available from 90 days ago through 7 days ahead.')
    return price_series(start, days, at)


class PhoneStatus:
    def __init__(self):
        self._refresh_lock = threading.Lock()
        self._last_refresh = float('-inf')
        self._snapshot_lock = threading.Lock()
        self._snapshot_key = None
        self._forecast = self._plan = self._commute = None

    def snapshot(self, at=None):
        at = at or now()
        reading = cached_reading(at)
        battery = {'soc': None, 'observed_at': None, 'expires_at': None, 'stale': True,
                   'charging': None, 'range_km': None, 'minutes_to_full': None}
        if reading is not None:
            charging = reading.get('charging')
            battery.update(soc=reading['soc'], observed_at=iso_utc(datetime.fromtimestamp(reading['updated'], UTC)),
                           expires_at=iso_utc(datetime.fromtimestamp(reading['expires'], UTC)),
                           stale=reading['stale'], charging=charging if isinstance(charging, str) else None,
                           range_km=optional_nonnegative(reading.get('range_km')),
                           minutes_to_full=optional_nonnegative(reading.get('minutes_to_full')))

        issue = forecast_issue(at)
        forecast_expires = issue + FORECAST_MAX_AGE if issue is not None else None
        current = forecast_expires is not None and at < forecast_expires
        # A new quarter, forecast run or battery measurement can change the plan.
        key = ((stamp(at) + 899) // 900, issue, current, *battery.values())
        with self._snapshot_lock:
            if key != self._snapshot_key:
                forecast = {'summary': None, 'issued_at': iso_utc(issue) if issue is not None else None}
                rows = []
                if current:
                    try:
                        rows = advice_rows(at)
                        if rows:
                            outlook = format_weekly(rows, at).replace('**', '')
                            forecast['summary'] = '\n'.join(line for line in outlook.splitlines()
                                                            if not line.startswith(('React ', 'Recent ratings:')))
                    except (KeyError, TypeError, ValueError):
                        log.warning('The saved forecast could not be formatted for the phone')
                self._forecast, self._plan = forecast, charging_forecast(rows, at, reading, forecast_expires)
                self._commute = self._plan.pop('commute')
                self._snapshot_key = key
            return {'battery': battery, 'plan': self._plan, 'forecast': self._forecast, 'commute': self._commute,
                    'updated_at': iso_utc(at), 'refreshing': self._refresh_lock.locked(),
                    'charge_timer_available': bool(charge_timer.configured())}

    def refresh(self):
        # A parked car or slow provider must not tie up duplicate refreshes.
        if self._refresh_lock.acquire(blocking=False):
            try:
                tick = time.monotonic()
                if tick - self._last_refresh >= REFRESH_SECONDS:
                    self._last_refresh = tick
                    try:
                        vehicle()
                    except Exception:
                        log.warning('Phone battery refresh failed. Keeping the last known reading.')
            finally:
                self._refresh_lock.release()
        return self.snapshot()


class PhoneHandler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'

    def setup(self):
        self.request.settimeout(8)
        super().setup()

    def log_message(self, _format, *args):
        # Never log request headers, paths, or bodies. They may contain secrets.
        pass

    def _json(self, code, payload):
        encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode('utf-8')
        self.close_connection = True
        self.send_response(code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(encoded)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        self.send_header('Connection', 'close')
        if code == 401:
            self.send_header('WWW-Authenticate', 'Bearer')
        self.end_headers()
        self.wfile.write(encoded)

    def send_error(self, code, message=None, explain=None):
        self._json(code, {'error': self.responses.get(code, ('Request failed',))[0]})

    def _authorized(self):
        values = self.headers.get_all('Authorization') or []
        if len(values) != 1:
            return False
        scheme, _, secret = values[0].partition(' ')
        return scheme.lower() == 'bearer' and hmac.compare_digest(secret.encode('utf-8'), self.server.api_token)

    def _length(self):
        values = self.headers.get_all('Content-Length') or []
        if self.headers.get('Transfer-Encoding') or len(values) > 1:
            return None
        if not values:
            return 0
        if not re.fullmatch(r'[0-9]{1,10}', values[0]):
            return None
        return int(values[0])

    def _charge_timer(self, body):
        if self.headers.get_content_type() != 'application/json':
            return self._json(415, {'status': 'invalid', 'message': 'Use application/json.'})
        try:
            start, end = timer_window(body)
        except ValueError:
            return self._json(400, {'status': 'invalid', 'message': 'Provide the recommended start and end in UTC.'})
        if not charge_timer.configured():
            return self._json(503, {'status': 'unavailable', 'message': 'The Polestar charge timer is unavailable.'})

        if not self.server.charge_timer_lock.acquire(blocking=False):
            return self._json(409, {'status': 'conflict', 'message': 'A charge timer request is already in progress.'})
        try:
            at = now()
            plan = self.server.status.snapshot(at)['plan']
            try:
                expires = timer_time(plan.get('valid_until'))
            except ValueError:
                expires = at
            # Compare the exact user-confirmed window against the current recommendation.
            checked_at = now()
            if (plan.get('start_at') != iso_utc(start) or plan.get('end_at') != iso_utc(end)
                    or checked_at >= min(expires, start)):
                return self._json(409, {'status': 'conflict',
                                        'message': 'The recommended window has changed or expired. Refresh and review it.'})
            try:
                outcome = charge_timer.apply_window(start, end, checked_at)
            except Exception:
                # The provider might have saved the timer before an unexpected error. Do not retry on the phone.
                log.warning('The charge timer result could not be verified')
                outcome = None
            if isinstance(outcome, dict):
                status, message = outcome.get('status'), outcome.get('message')
                codes = {'verified': 200, 'already_saved': 200, 'unverified': 200, 'conflict': 409, 'unavailable': 503}
                if isinstance(status, str) and status in codes and isinstance(message, str) and message:
                    return self._json(codes[status], {'status': status, 'message': message})
            return self._json(200, {'status': 'unverified',
                                    'message': 'The timer could not be verified. Check it in the car before trying again.'})
        finally:
            self.server.charge_timer_lock.release()

    def _dispatch(self, method):
        try:
            if not self._authorized():
                return self._json(401, {'error': 'Invalid or missing bearer token.'})
            length = self._length()
            if length is None:
                return self._json(400, {'error': 'Invalid request length.'})
            limit = TIMER_BODY_LIMIT if self.path == '/v1/charge-timer' else BODY_LIMIT
            if length > limit:
                return self._json(413, {'error': 'Request body is too large.'})
            body = self.rfile.read(length) if length else b''
            if len(body) != length:
                return self._json(400, {'error': 'Incomplete request body.'})

            if method == 'GET' and self.path == '/v1/status' and length == 0:
                return self._json(200, self.server.status.snapshot())
            if method == 'POST' and self.path == '/v1/refresh' and length == 0:
                return self._json(200, self.server.status.refresh())
            if self.path == '/v1/charge-timer':
                if method != 'POST':
                    return self._json(400, {'status': 'invalid', 'message': 'This endpoint only accepts POST.'})
                return self._charge_timer(body)
            path, _, query = self.path.partition('?')
            if path in {'/v1/prices', '/v1/history', '/v1/accuracy'}:
                if method != 'GET' or length:
                    return self._json(400, {'error': 'This endpoint only accepts GET without a request body.'})
                try:
                    response = price_data(path, query, now())
                except ValueError:
                    error = ('Choose 1 to 14 days and a lead from 1 to 7.' if path == '/v1/accuracy'
                             else 'Invalid price date or history period.')
                    return self._json(400, {'error': error})
                return self._json(200, response)
            if self.path == '/v1/device' and method == 'PUT':
                if self.headers.get_content_type() != 'application/json':
                    return self._json(415, {'error': 'Use application/json.'})
                try:
                    content = json.loads(body)
                except ValueError:
                    return self._json(400, {'error': 'Invalid JSON body.'})
                if (not isinstance(content, dict) or set(content) != {'token'}
                        or not isinstance(content['token'], str) or not DEVICE_TOKEN.fullmatch(content['token'])):
                    return self._json(400, {'error': 'Provide a valid device token.'})
                if get_state(DEVICE_TOKEN_KEY) != content['token']:
                    set_state(DEVICE_TOKEN_KEY, content['token'])
                return self._json(200, {'registered': True})
            if self.path in {'/v1/status', '/v1/refresh', '/v1/device'}:
                return self._json(400, {'error': 'Unsupported method or request body.'})
            return self._json(404, {'error': 'Endpoint not found.'})
        except (BrokenPipeError, ConnectionResetError, socket.timeout):
            # A disconnected client should not create repeated service errors.
            self.close_connection = True
        except Exception:
            log.error('Phone API request failed')
            self._json(500, {'error': 'The Pi could not complete this request.'})

    def do_GET(self):
        self._dispatch('GET')

    def do_POST(self):
        self._dispatch('POST')

    def do_PUT(self):
        self._dispatch('PUT')


def make_server(token, port=DEFAULT_PORT, status=None):
    if not API_TOKEN.fullmatch(token):
        raise ValueError('Set PHONE_API_TOKEN to a dedicated random URL-safe token of at least 43 characters.')
    server = ThreadingHTTPServer(('127.0.0.1', port), PhoneHandler)
    server.api_token = token.encode('ascii')
    server.status = status if status is not None else PhoneStatus()
    server.charge_timer_lock = threading.Lock()
    return server


def main():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(name)s: %(message)s')
    try:
        port = int(os.getenv('PHONE_API_PORT', str(DEFAULT_PORT)))
        if not 1 <= port <= 65535:
            raise ValueError('PHONE_API_PORT must be between 1 and 65535.')
        with make_server(os.getenv('PHONE_API_TOKEN', '').strip(), port) as server:
            init_db()
            stop = threading.Event()
            cleanup = threading.Thread(target=charge_timer.cleanup_loop, args=(stop,),
                                       name='charge-timer-cleanup', daemon=True)
            cleanup.start()
            try:
                log.info('Phone API listening on loopback port %s', port)
                server.serve_forever()
            finally:
                stop.set()
    except ValueError:
        log.error('Invalid PHONE_API_PORT or PHONE_API_TOKEN. Generate the token with secrets.token_urlsafe(32).')
        return 2
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
