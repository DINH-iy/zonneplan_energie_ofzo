"""Optional connection to the Polestar app's global AC charging timer."""
from __future__ import annotations

import asyncio
import os
import re
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version
from typing import Any, TypeVar

from polestar import VIN_PATTERN

_PACKAGE = 'unofficial-polestar-api'
_VERSION = '0.3.3'
_CLOCK = re.compile(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]')
_WORKFLOW_TIMEOUT = 52
_WRITE_TIMEOUT = 16
_CLOSE_TIMEOUT = 1
_T = TypeVar('_T')


class TimerConnectionError(RuntimeError):
    """A safe error message that can be shown without account or vehicle details."""


@dataclass(frozen=True)
class Timer:
    start: str
    end: str
    offset_minutes: int
    enabled: bool

    def __post_init__(self):
        if any(not isinstance(clock, str) or not _CLOCK.fullmatch(clock) for clock in (self.start, self.end)):
            raise TimerConnectionError('Timer start and end must be wall-clock times in HH:MM format.')
        if type(self.offset_minutes) is not int or not -720 <= self.offset_minutes <= 840:
            raise TimerConnectionError('The timer has an invalid time-zone offset.')
        if type(self.enabled) is not bool:
            raise TimerConnectionError('The timer must explicitly be enabled or disabled.')


def _client_types():
    if sys.version_info < (3, 12):
        raise TimerConnectionError('The optional Polestar timer connection requires Python 3.12 or newer.')
    try:
        if version(_PACKAGE) != _VERSION:
            raise TimerConnectionError(f'The Polestar timer connection requires {_PACKAGE} {_VERSION}.')
        from polestar_api import PolestarApi
        from polestar_api.exceptions import AuthError, MfaRequiredError
    except (ImportError, PackageNotFoundError):
        raise TimerConnectionError(f'Install the optional {_PACKAGE} {_VERSION} timer dependency on the Pi.') from None
    return PolestarApi, AuthError, MfaRequiredError


def _timer_types():
    try:
        from polestar_api.models.charging import BatteryChargeTimer, DailyTime, TimeZoneOffset
        from polestar_api.models.common import ChronosStatus, ResponseStatusCode
    except ImportError:
        raise TimerConnectionError(f'Install the optional {_PACKAGE} {_VERSION} timer dependency on the Pi.') from None
    return BatteryChargeTimer, DailyTime, TimeZoneOffset, ChronosStatus, ResponseStatusCode


def _select_vehicle(vehicles, vin):
    matches = []
    for vehicle in vehicles:
        found = getattr(vehicle, 'vin', None)
        if isinstance(found, str) and re.fullmatch(VIN_PATTERN, found.upper()) and (not vin or found.upper() == vin):
            matches.append(vehicle)
    if not matches:
        if vin:
            raise TimerConnectionError('The configured Polestar is not listed on this account.')
        raise TimerConnectionError('This Polestar account lists no vehicles for the timer connection.')
    if len(matches) != 1:
        raise TimerConnectionError('Set POLESTAR_TIMER_VIN to select one Polestar for the timer connection.')
    return matches[0]


async def _connect_and_run(action, email, password, vin):
    client_type, auth_error, mfa_error = _client_types()
    client = None
    try:
        try:
            client = client_type(email=email, password=password)
            await client.async_init()
            vehicles = await client.get_vehicles()
        except mfa_error:
            raise TimerConnectionError('Polestar requested a one-time code. Sign in through the official Polestar '
                                       'site before retrying the timer connection.') from None
        except auth_error:
            raise TimerConnectionError('Polestar could not sign in with the configured timer account.') from None
        except Exception:
            raise TimerConnectionError('Could not connect to Polestar or list its vehicles.') from None
        return await action(_select_vehicle(vehicles, vin))
    finally:
        if client is not None:
            try:
                await asyncio.wait_for(client.close(), timeout=_CLOSE_TIMEOUT)
            except Exception:
                # The result of a completed readback matters more than connection cleanup.
                pass


async def with_vehicle(action: Callable[[Any], Awaitable[_T]]) -> _T:
    """Run an asynchronous action against one account vehicle and close the connection."""
    email = os.getenv('POLESTAR_TIMER_EMAIL', '').strip()
    password = os.getenv('POLESTAR_TIMER_PASSWORD', '')
    vin = (os.getenv('POLESTAR_TIMER_VIN', '').strip() or os.getenv('POLESTAR_VIN', '').strip()).upper()
    if not email or not password:
        raise TimerConnectionError('Configure the separate Polestar timer account on the Pi first.')
    if vin and not re.fullmatch(VIN_PATTERN, vin):
        raise TimerConnectionError('The configured Polestar timer VIN is invalid.')
    try:
        return await asyncio.wait_for(_connect_and_run(action, email, password, vin), timeout=_WORKFLOW_TIMEOUT)
    except asyncio.TimeoutError:
        raise TimerConnectionError('The Polestar timer operation timed out. Check the current schedule in the '
                                   'official Polestar app before trying again.') from None


def run_with_vehicle(action: Callable[[Any], Awaitable[_T]]) -> _T:
    """Synchronous entry point for the Pi's request and scheduled job threads."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(with_vehicle(action))
    raise TimerConnectionError('Use the asynchronous Polestar timer connection inside an event loop.')


def _read_clock(clock):
    hour, minute = getattr(clock, 'hour', None), getattr(clock, 'minute', None)
    offset = getattr(getattr(clock, 'time_zone', None), 'offset_minutes', None)
    if (type(hour) is not int or not 0 <= hour < 24 or type(minute) is not int or not 0 <= minute < 60
            or type(offset) is not int):
        raise TimerConnectionError('Polestar did not return a complete timer and time zone.')
    return f'{hour:02d}:{minute:02d}', offset


async def read_timer(vehicle) -> Timer:
    """Read the timer separately. A missing or ambiguous read cannot authorize a write."""
    try:
        response = await vehicle.get_charge_timer()
    except Exception:
        raise TimerConnectionError('Could not read the current Polestar timer.') from None
    timer = getattr(response, 'timer', None)
    if timer is None:
        raise TimerConnectionError('Polestar did not return the current timer. Check it in the official app.')
    start, start_offset = _read_clock(getattr(timer, 'start', None))
    end, end_offset = _read_clock(getattr(timer, 'stop', None))
    if start_offset != end_offset:
        raise TimerConnectionError('Polestar returned different time zones for the timer start and end.')
    return Timer(start, end, start_offset, getattr(timer, 'activated', None))


async def write_timer(vehicle, timer: Timer) -> None:
    """Submit a timer update. A successful response still requires separate readback."""
    timer_type, clock_type, zone_type, chronos, response_status = _timer_types()
    start_hour, start_minute = map(int, timer.start.split(':'))
    end_hour, end_minute = map(int, timer.end.split(':'))
    zone = zone_type(offset_minutes=timer.offset_minutes)
    update = timer_type(start=clock_type(hour=start_hour, minute=start_minute, time_zone=zone),
                        stop=clock_type(hour=end_hour, minute=end_minute, time_zone=zone), activated=timer.enabled)
    try:
        response = await asyncio.wait_for(vehicle.set_charge_timer(update), timeout=_WRITE_TIMEOUT)
    except Exception:
        raise TimerConnectionError('Polestar did not confirm the timer update. Check it in the official app.') from None
    status = getattr(response, 'response_status', None)
    code = getattr(status, 'status_code', None)
    if code == chronos.CAR_OFFLINE:
        raise TimerConnectionError('Polestar reports the car is offline. Check the timer in the official app.')
    if code == chronos.REPLACED:
        raise TimerConnectionError('Polestar reports that another command replaced the timer update.')
    if (getattr(status, 'status', None) != response_status.SUCCESS or type(code) is bool
            or code not in (chronos.SENT, chronos.DELIVERED, chronos.SUCCESS, chronos.SYNCED)):
        raise TimerConnectionError('Polestar did not accept the timer update. Check it in the official app.')
