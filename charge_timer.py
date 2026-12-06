"""Apply the next advised AC window and restore the previous timer after it."""
from __future__ import annotations

import asyncio
import logging
import os
import sys
import threading
from dataclasses import asdict
from datetime import datetime, timedelta
from importlib.metadata import PackageNotFoundError, version
from time import monotonic

from common import TZ, get_state, now, set_state, stamp
from polestar_timer_transport import Timer, TimerConnectionError, read_timer, run_with_vehicle, write_timer

STATE_KEY = 'managed_polestar_timer'
LOCK = threading.Lock()
DAY = timedelta(days=1)
RESTORE_RETRY_SECONDS = 600
READBACK_DELAYS = (1, 2, 4)
log = logging.getLogger(__name__)


def configured():
    if (sys.version_info < (3, 12) or os.getenv('POLESTAR_TIMER_ENABLED', '').strip() != '1'
            or not all(os.getenv(key, '').strip() for key in ('POLESTAR_TIMER_EMAIL', 'POLESTAR_TIMER_PASSWORD'))):
        return False
    try:
        return version('unofficial-polestar-api') == '0.3.3'
    except PackageNotFoundError:
        return False


def response(status, message):
    return {'status': status, 'message': message}


def encode_window(start, end, at):
    """A repeating local timer is usable only for its next, future occurrence."""
    starts, ends, current = (value.astimezone(TZ) for value in (start, end, at))
    if start < at + timedelta(minutes=1):
        raise ValueError('This window starts too soon to set the timer. Refresh the plan.')
    duration = stamp(end) - stamp(start)
    if not 3600 <= duration < 86400 or stamp(start) % 900 or stamp(end) % 900:
        raise ValueError('This charge window cannot be represented by the car timer.')
    offset = current.utcoffset()
    if any(value.utcoffset() != offset or value.replace(fold=1).utcoffset() != offset
           or value.replace(fold=0).utcoffset() != offset for value in (starts, ends)):
        raise ValueError('This charge window crosses a clock change. Set it in the Polestar app.')

    next_start = datetime.combine(current.date(), starts.time(), TZ)
    if stamp(next_start) <= stamp(current):
        next_start = datetime.combine(current.date() + DAY, starts.time(), TZ)
    if stamp(next_start) != stamp(starts):
        raise ValueError('The car timer would start on an earlier day. Apply the window closer to its date.')
    previous_start = datetime.combine(starts.date() - DAY, starts.time(), TZ)
    previous_end = datetime.combine(ends.date() - DAY, ends.time(), TZ)
    if stamp(previous_start) <= stamp(current) < stamp(previous_end):
        raise ValueError('Applying this timer now could start charging immediately. Apply it after the current window ends.')
    return Timer(start=starts.strftime('%H:%M'), end=ends.strftime('%H:%M'),
                 offset_minutes=int(offset.total_seconds() // 60), enabled=True)


async def verify_timer(vehicle, expected):
    for delay in READBACK_DELAYS:
        await asyncio.sleep(delay)
        try:
            if await read_timer(vehicle) == expected:
                return True
        except TimerConnectionError:
            continue
    return False


async def set_window(vehicle, desired, start, end, deadline):
    current = await read_timer(vehicle)
    existing = get_state(STATE_KEY)
    if existing:
        if current == Timer(**existing['desired']):
            if current != desired or existing['start'] != stamp(start):
                return response('conflict', 'A charging window from this app is already active. Check it in the Polestar app.')
            if not existing['verified']:
                set_state(STATE_KEY, dict(existing, verified=True))
            return response('verified', 'The car confirms this window. The Pi will restore the previous timer afterward.')
        if not existing['verified'] and current == Timer(**existing['previous']):
            return response('unverified', 'An earlier timer write is still unconfirmed. Check the Polestar app.')
        # A manual edit supersedes a confirmed timer. Release ownership before a new write.
        set_state(STATE_KEY, None)
    if current.enabled:
        if current == desired:
            return response('already_saved', 'The car already has these times saved as a daily timer.')
        return response('conflict', 'The car already has a different active timer. Check it in the Polestar app.')
    if monotonic() >= deadline:
        return response('conflict', 'This window is about to start. Refresh the plan before applying it.')

    record = dict(start=stamp(start), end=stamp(end), desired=asdict(desired),
                  previous=asdict(current), verified=False, retry_at=stamp(end))
    # Keep enough state to restore the previous timer after a reboot or an uncertain write.
    set_state(STATE_KEY, record)
    try:
        await write_timer(vehicle, desired)
    except TimerConnectionError:
        # A timed-out acknowledgement may still have reached the car. Read back before reporting.
        pass
    if await verify_timer(vehicle, desired):
        set_state(STATE_KEY, dict(record, verified=True))
        return response('verified', 'Saved and confirmed on the car. The Pi will restore the previous timer afterward.')
    return response('unverified', 'The car has not confirmed the timer. Check the times in the Polestar app before relying on it.')


def apply_window(start, end, at=None):
    at = at or now()
    if not configured():
        return response('unavailable', 'Polestar timer access is unavailable on the Pi.')
    try:
        desired = encode_window(start, end, at)
    except ValueError as exc:
        return response('conflict', str(exc))
    if not LOCK.acquire(blocking=False):
        return response('conflict', 'A Polestar timer check is already running. Try again shortly.')
    try:
        initial = get_state(STATE_KEY)
        deadline = monotonic() + (stamp(start) - stamp(at)) - 10
        return run_with_vehicle(lambda vehicle: set_window(vehicle, desired, start, end, deadline))
    except TimerConnectionError as exc:
        pending = get_state(STATE_KEY)
        if pending and pending != initial and pending.get('start') == stamp(start):
            return response('unverified', 'The car has not confirmed the timer. Check the times in the Polestar app.')
        return response('unavailable', str(exc))
    finally:
        LOCK.release()


async def restore_timer(vehicle, record):
    desired = Timer(**record['desired'])
    current = await read_timer(vehicle)
    if current != desired:
        # A stale first response can briefly show the old schedule after a write.
        await asyncio.sleep(1)
        again = await read_timer(vehicle)
        if again != desired:
            return again == current
    previous = Timer(**record['previous'])
    try:
        await write_timer(vehicle, previous)
    except TimerConnectionError:
        pass
    return await verify_timer(vehicle, previous)


def restore_due(at=None):
    current = stamp(at or now())
    if not configured() or not LOCK.acquire(blocking=False):
        return
    try:
        record = get_state(STATE_KEY)
        if not record or record['retry_at'] > current:
            return
        set_state(STATE_KEY, dict(record, retry_at=current + RESTORE_RETRY_SECONDS))
        if run_with_vehicle(lambda vehicle: restore_timer(vehicle, record)):
            set_state(STATE_KEY, None)
            log.info('Completed Polestar timer cleanup')
        else:
            log.warning('The car has not confirmed timer cleanup. Retrying later.')
    except TimerConnectionError as exc:
        log.warning('Polestar timer cleanup will retry: %s', exc)
    finally:
        LOCK.release()


def cleanup_loop(stop):
    while not stop.is_set():
        try:
            restore_due()
        except Exception as exc:
            log.warning('Polestar timer cleanup will retry after %s', type(exc).__name__)
        stop.wait(30)
