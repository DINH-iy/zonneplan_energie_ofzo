"""Replies to WhatsApp requests using the current car reading and saved forecasts."""
import logging
import re

from car import number, plan, record_soc, vehicle
from common import local, now, set_state, stamp
from notify import advice_rows, format_weekly, label

log = logging.getLogger(__name__)
HELP = ("Send charge for the latest battery and charging plan.\n"
        "If the car's reading is old, send charge 42 with the percentage you see in the car.\n"
        "Send forecast for the next seven days of prices.\n"
        "Send start or stop to control scheduled updates. Send helpful or not helpful to rate the latest forecast.")
MANUAL = "Send charge 42 with the battery percentage shown in the car."


def charge_reply(at, reading):
    """Format the last reading even when it cannot be used to calculate targets."""
    if reading is None:
        return f'Polestar battery reading unavailable.\n{MANUAL}'
    measured = local(reading['updated'])
    state = 'Manually entered' if reading['source'] == 'manual' else 'Reported'
    battery = f"{state} battery: {reading['soc']:g}% at {measured:%a %d %b %H:%M %Z}."
    if reading['stale']:
        return f'Polestar\n{battery}\nThat reading is out of date. {MANUAL}'

    lines = ['Polestar', battery]
    if reading.get('charging'):
        lines.append(f"Charging status: {reading['charging']}.")
    if reading.get('range_km'):
        lines.append(f"Reported range: {reading['range_km']} km.")
    if reading.get('minutes_to_full'):
        lines.append(f"Reported time to full: {reading['minutes_to_full']:g} min.")
    try:
        result = plan(advice_rows(at), at, reading=reading)
    except Exception:
        log.exception('Could not calculate the requested charging plan')
        result = {'status': 'Charging plan unavailable. Check the Pi logs.'}
    if result['status'] != 'ok':
        lines.append(result['status'])
        return '\n'.join(lines)

    set_state('car_plan', result)
    sessions = result['sessions']
    if sessions:
        lines.extend(['', 'Next recommended charging windows (Amsterdam time)'])
        for session in sessions[:3]:
            lines.append(f"{label(session)}: {session['grid_kwh']:.1f} kWh, "
                         f"about €{session['cost']:.2f}, target {session['target_soc']:.0f}%.")
        if len(sessions) > 3:
            lines.append('More charging may be needed later in the week.')
        if result['reason'].startswith('Charge ahead:'):
            lines.append(result['reason'])
    else:
        lines.append('No charging is needed for the planned trips in this outlook.')
    return '\n'.join(lines)


def forecast_reply(at):
    """Reuse the outlook without Discord formatting or reaction prompts."""
    text = format_weekly(advice_rows(at), at).replace('**', '')
    return '\n'.join(line for line in text.splitlines()
                     if not line.startswith(('React ', 'Recent ratings:')))


def respond(body, at=None, received=None):
    """Handle a request from the authorized phone; received is an epoch or datetime."""
    at = at or now()
    command = ' '.join((body or '').casefold().split()).removeprefix('/')
    if command in {'charge', 'status'}:
        return charge_reply(at, vehicle(at))
    if command.startswith('charge '):
        amount = command.removeprefix('charge ').removesuffix('%').strip()
        if not re.fullmatch(r'\d{1,3}(?:[.,]\d{1,2})?', amount):
            return f'Use a battery percentage between 0 and 100. {MANUAL}'
        soc = float(amount.replace(',', '.'))
        if soc > 100:
            return f'Use a battery percentage between 0 and 100. {MANUAL}'
        measured = local(received) if type(received) is int else received or at
        age = stamp(at) - stamp(measured)
        if not 0 <= age <= number('SOC_MAX_AGE_HOURS', 12) * 3600:
            return f'That battery entry is out of date. {MANUAL}'
        reading = record_soc(soc, measured)
        return charge_reply(at, dict(reading, stale=False))
    if command == 'forecast':
        return forecast_reply(at)
    return HELP
