"""Provider-ready WhatsApp templates for the four scheduled notification types."""

import re
from datetime import timedelta

from common import TZ, charge_quarters, local, quarters


def _template(name, body, examples):
    return {'name': name, 'body': body,
            'samples': {str(number): value for number, value in enumerate(examples, 1)}}


TEMPLATES = {
    'daily': _template(
        'zonneplan_daily_update',
        'Your scheduled Zonneplan update for {{1}}. Price status: {{2}}. '
        'Cheapest charging window: {{3}}. Most expensive hour: {{4}}. '
        'Polestar: {{5}}. Next-day forecast error: {{6}}. Times are local to Amsterdam. '
        'Reply CHARGE for your latest plan or FORECAST for the full outlook.',
        ('Sat 5 Dec', 'published all-in prices', '03:00–06:00 at €0.399/kWh',
         '17:15–18:15 at €0.546/kWh', 'Battery 42%. Charge 03:00–05:30, target 75%',
         '€0.034/kWh average miss'),
    ),
    'weekly': _template(
        'zonneplan_weekly_outlook',
        'Your scheduled seven-day Zonneplan outlook starts {{1}}. '
        'All rates include tax and fees (€/kWh). Times are Amsterdam local. '
        'Day 1: {{2}}. Day 2: {{3}}. Day 3: {{4}}. Day 4: {{5}}. '
        'Day 5: {{6}}. Day 6: {{7}}. Day 7: {{8}}. '
        'Average miss and range hits after 14 days per lead: {{9}}. Reply FORECAST for details.',
        ('Mon 7 Dec', 'Mon 7 avg €0.251, best 02:00–05:00 €0.180, published',
         'Tue 8 avg €0.234, best 03:00–06:00 €0.152, estimate',
         'Wed 9 avg €0.241, best 03:15–06:15 €0.174, estimate',
         'Thu 10 avg €0.260, best 01:45–04:45 €0.201, estimate',
         'Fri 11 avg €0.218, best 11:15–14:15 €0.121, estimate',
         'Sat 12 avg €0.225, best 12:00–15:00 €0.140, estimate',
         'Sun 13 avg €0.245, best 02:00–05:00 €0.189, estimate',
         '2d €0.041 and 80% (20 days), 3d €0.048 and 77% (19 days), 4–7d collecting data'),
    ),
    'cheap': _template(
        'zonneplan_cheap_charging_window',
        'A low-priced Zonneplan charging window is available {{1}}. '
        'The all-in rate is {{2}}, below the {{3}} percentile of recent prices. '
        'Times are local to Amsterdam. Reply CHARGE for your battery and charging plan.',
        ('Sat 5 Dec, 03:00–06:00', '€0.120–€0.160/kWh (estimate)', '15th'),
    ),
    'alert': _template(
        'zonneplan_data_service_alert',
        'Your charging advisor could not update {{1}} for {{2}} consecutive days. '
        'Charging advice may be out of date. Check the Pi logs and internet connection.',
        ('Zonneplan prices', '3'),
    ),
}


def _clean(value, limit):
    """Use a single line and keep room in the fully rendered template."""
    value = ' '.join(str(value).split()).strip()
    if len(value) <= limit:
        return value or 'unavailable'
    start = value[:limit-1]
    return (start.rsplit(' ', 1)[0] if ' ' in start else start) + '…'


def _variables(*values):
    return {str(number): _clean(value, limit)
            for number, (value, limit) in enumerate(values, 1)}


def _date(day):
    return f'{day:%a} {day.day} {day:%b}'


def _polestar_line(summary):
    # Keep the reading and the first charging session together. The complete
    # plan fits into a free-form reply when the recipient texts CHARGE.
    lines = [line.strip().strip('*') for line in summary.splitlines()]
    lines = [line for line in lines if line and line != 'Polestar']
    if not lines:
        return 'battery reading unavailable'
    first = lines[0]
    session = next((line[2:] for line in lines if line.startswith('- ')), None)
    if session:
        return f'{_clean(first, 90)} {_clean(session, 130)}'
    wait = next((line for line in lines if line.startswith('Enough battery')), None)
    return f'{first} {wait}' if wait else first


def daily_variables(rows, at, car_summary='', *, next_day_mae=None):
    """Fill a daily template using the same 15-minute window selector as Discord."""
    from notify import window, window_time

    tomorrow = at.astimezone(TZ).date() + timedelta(days=1)
    by_ts = {r['ts']: r for r in rows if local(r['ts']).date() == tomorrow}
    status = 'incomplete price data'
    cheapest = peak = 'unavailable'
    if by_ts.keys() == set(quarters(tomorrow)):
        entries = list(by_ts.values())
        published = all(r['source'] == 'published' for r in entries)
        status = 'published all-in prices' if published else 'all-in prices include estimates'
        cheap = window(entries, charge_quarters())
        expensive = window(entries, 4, False)
        if cheap:
            cheapest = f"{window_time(cheap)} at €{cheap['p50']:.3f}/kWh"
        if expensive:
            peak = f"{window_time(expensive)} at €{expensive['p50']:.3f}/kWh"
    error = 'collecting data' if next_day_mae is None else f'€{next_day_mae:.3f}/kWh average miss'
    return _variables((_date(tomorrow), 24), (status, 45), (cheapest, 70), (peak, 70),
                      (_polestar_line(car_summary).rstrip('.'), 225), (error, 45))


def weekly_variables(rows, at, quality):
    """Fill seven local delivery days and include actual error only with enough data."""
    from notify import window, window_time

    today = at.astimezone(TZ).date()
    duration = charge_quarters()
    by_day = {}
    for row in rows:
        by_day.setdefault(local(row['ts']).date(), {})[row['ts']] = row
    values = [(_date(today + timedelta(days=1)), 24)]
    for offset in range(1, 8):
        day = today + timedelta(days=offset)
        entries = by_day.get(day, {})
        # The weekly message must not present daily averages for partial days.
        info = f'{day:%a} {day.day} unavailable'
        if entries.keys() == set(quarters(day)):
            prices = list(entries.values())
            avg = sum(r['p50'] for r in prices) / len(prices)
            published = sum(r['source'] == 'published' for r in prices)
            kind = 'published' if published == len(prices) else 'mixed' if published else 'estimate'
            cheap = window(prices, duration)
            info = f'{day:%a} {day.day} avg €{avg:.3f}, {kind}'
            if cheap:
                info += f", best {window_time(cheap)} €{cheap['p50']:.3f}"
        values.append((info, 72))

    # Compact enough to leave room for all six lead times. Detailed counts and
    # average miss are also available in the full FORECAST free-form reply.
    accuracy = []
    for lead in range(2, 8):
        stats = quality.get(lead, {})
        days = stats.get('complete_days', 0)
        if days < 14:
            accuracy.append(f'{lead}d {days}/14 days')
        else:
            accuracy.append(f"{lead}d €{stats['mae']:.3f}/{stats['coverage']:.0%} ({days} days)")
    values.append((', '.join(accuracy), 181))
    return _variables(*values)


def cheap_variables(window, at, percentile):
    from notify import label

    low, high = window['p10'], window['p90']
    source = 'published' if window['published'] else 'estimate'
    price = f'€{low:.3f}–€{high:.3f}/kWh ({source})'
    wait_hours = (window['start'] - at.timestamp()) / 3600
    timing = f'{label(window)} (in {wait_hours:.1f} h)' if wait_hours > 0 else label(window)
    percent = f'{percentile:g}'
    suffix = {'1': 'st', '2': 'nd', '3': 'rd'}.get(percent[-1], 'th')
    if '.' in percent or percent.endswith(('11', '12', '13')):
        suffix = 'th'
    return _variables((timing, 75), (price, 64), (percent+suffix, 12))


def alert_variables(source, streak):
    label = {'prices': 'Zonneplan prices', 'weather': 'Almere weather',
             'market_weather': 'regional weather'}.get(source, 'forecast data')
    return _variables((label, 45), (str(streak), 8))


def render(kind, variables):
    """Render the template locally without sending or switching the provider."""
    template = TEMPLATES[kind]
    if variables.keys() != template['samples'].keys():
        raise ValueError(f'Incorrect placeholders for {kind} WhatsApp template')
    if any(not isinstance(value, str) or not value.strip() or len(value) > 250
           or ' '.join(value.split()) != value for value in variables.values()):
        raise ValueError('WhatsApp template variables must be short, single-line text')
    text = re.sub(r'\{\{([0-9]+)\}\}', lambda match: variables[match.group(1)], template['body'])
    if len(text) > 1024:
        raise ValueError(f'{kind} WhatsApp template exceeds 1024 characters after substitution')
    return text
