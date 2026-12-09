"""Read battery telemetry from the official Polestar Data Portal."""
import math
import os
import re

import requests

from common import now, stamp

BASE_URL = 'https://pc-api.polestar.com/eu-north-1/data-portal/m2m'
BATTERY_SCOPE = 'pdp-telemetry/battery'
TIMEOUT = (5, 10)
VIN_PATTERN = r'[A-HJ-NPR-Z0-9]{17}'


class PolestarError(RuntimeError):
    """A safe message about Polestar setup, transport, or response data."""


def _json(request, path, **kwargs):
    try:
        # A redirect must never forward the credential or bearer token elsewhere.
        response = request(BASE_URL + path, timeout=TIMEOUT, allow_redirects=False, **kwargs)
    except requests.RequestException:
        raise PolestarError('Could not reach the Polestar Data Portal') from None
    if response.status_code in (401, 403):
        raise PolestarError('Polestar denied access. Check credential expiry, Account ID, and battery scope.')
    if response.status_code != 200:
        raise PolestarError(f'Polestar Data Portal returned HTTP {response.status_code}')
    try:
        payload = response.json()
    except ValueError:
        raise PolestarError('Polestar returned an invalid response') from None
    if not isinstance(payload, dict):
        raise PolestarError('Polestar returned an invalid response')
    return payload


def _number(value):
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            if math.isfinite(value):
                return float(value)
        except OverflowError:
            pass
    return None


def _battery_result(battery, at):
    if not isinstance(battery, dict):
        raise PolestarError('Polestar battery telemetry is unavailable')
    soc = _number(battery.get('batteryChargeLevelPercentage'))
    timestamp = battery.get('timestamp')
    seconds = timestamp.get('seconds') if isinstance(timestamp, dict) else None
    try:
        updated = int(seconds) if type(seconds) in (str, int) else 0
    except ValueError:
        updated = 0
    if soc is None or not 0 <= soc <= 100:
        raise PolestarError('Polestar did not return a valid battery percentage')
    if not 0 < updated <= stamp(at):
        raise PolestarError('Polestar did not return a valid battery measurement timestamp')

    result = dict(soc=soc, updated=updated, source='Polestar Data Portal')
    connection = battery.get('chargerConnectionStatus')
    if connection in ('CHARGER_CONNECTION_STATUS_CONNECTED', 'CHARGER_CONNECTION_STATUS_DISCONNECTED'):
        result['charger_connected'] = connection == 'CHARGER_CONNECTION_STATUS_CONNECTED'
    for field, key in [('estimatedDistanceToEmptyKm', 'range_km'),
                       ('estimatedChargingTimeToFullMinutes', 'minutes_to_full')]:
        value = _number(battery.get(field))
        if value is not None and value >= 0:
            result[key] = value
    for key, prefix in [('chargingStatusV2', 'CHARGING_STATUS_V2_'),
                        ('chargingStatus', 'CHARGING_STATUS_')]:
        status = battery.get(key)
        if isinstance(status, str) and status.startswith(prefix):
            name = status[len(prefix):]
            if name != 'UNSPECIFIED' and re.fullmatch(r'[A-Z_]{1,60}', name):
                result['charging'] = name.replace('_', ' ').capitalize()
                break
    return result


def read_battery(at=None):
    """Fetch the car's last reported battery reading without sending car commands."""
    at = at or now()
    client_id, secret, account_id = (os.getenv(key, '').strip() for key in
                                    ('POLESTAR_CLIENT_ID', 'POLESTAR_CLIENT_SECRET', 'POLESTAR_ACCOUNT_ID'))
    vin = os.getenv('POLESTAR_VIN', '').strip().upper()
    if not any((client_id, secret, account_id, vin)):
        return None
    if not all((client_id, secret, account_id)):
        raise PolestarError('Set the Client ID, Client secret, and Account ID for Polestar.')
    if vin and not re.fullmatch(VIN_PATTERN, vin):
        raise PolestarError('POLESTAR_VIN must be a valid 17-character VIN.')

    auth = _json(requests.post, '/token', json={
        'clientId': client_id, 'clientSecret': secret, 'scope': BATTERY_SCOPE,
    })
    access_token = auth.get('accessToken')
    if not isinstance(access_token, str) or not re.fullmatch(r'[A-Za-z0-9._~+/-]+=*', access_token):
        raise PolestarError('Polestar did not return a valid access token')
    headers = {'Authorization': f'Bearer {access_token}', 'x-client-id': account_id}
    if not vin:
        vehicles = _json(requests.get, '/v1/vehicles', headers=headers).get('data')
        if not isinstance(vehicles, list) or not vehicles:
            raise PolestarError('No Polestar is available for this credential.')
        if len(vehicles) != 1:
            raise PolestarError('Multiple Polestars are available. Set POLESTAR_VIN to choose yours.')
        if not isinstance(vehicles[0], str) or not re.fullmatch(VIN_PATTERN, vehicles[0].upper()):
            raise PolestarError('Polestar did not return a valid VIN')
        vin = vehicles[0].upper()
    data = _json(requests.get, f'/v1/vehicles/{vin}/telemetry/battery', headers=headers).get('data')
    return _battery_result(data, at)
