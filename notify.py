"""Format the advisor's notifications and queue them for the selected channel."""
import logging
import os
from datetime import datetime, timedelta

import numpy as np
import requests

from common import TZ, charge_quarters, db, local, midnight, notification_channel, now, quarters, stamp
from feedback import enabled as feedback_enabled, remember as remember_feedback
from score import accuracy, forecast_quality

log = logging.getLogger(__name__)


def enqueue(key, message, expires, at=None):
    with db() as c:
        c.execute('INSERT OR IGNORE INTO outbox VALUES(?,?,?,?,NULL)',
                  (key, message[:1950], stamp(at or now()), stamp(expires)))


def flush(at=None):
    if notification_channel() != 'discord':
        return
    at = at or now()
    url = os.getenv('DISCORD_WEBHOOK_URL', '').strip()
    if not url:
        log.warning('Discord webhook is not configured; messages remain queued until expiry')
        return
    # Keep a bad webhook from sending credentials to an unexpected destination.
    from urllib.parse import urlparse
    parsed = urlparse(url)
    if parsed.scheme != 'https' or parsed.hostname not in ['discord.com', 'discordapp.com'] or not parsed.path.startswith('/api/webhooks/'):
        log.error('Invalid Discord webhook URL; expected https://discord.com/api/webhooks/...')
        return
    with db() as c:
        pending = c.execute('SELECT * FROM outbox WHERE sent IS NULL AND expires>? ORDER BY created LIMIT 5',
                            (stamp(at),)).fetchall()
    for row in pending:
        try:
            # wait=true confirms acceptance. No automatic POST retries: a lost
            # response can duplicate a delivery. A later tick retries failures.
            response = requests.post(url, params={'wait': 'true'}, json={
                'content': row['message'], 'allowed_mentions': {'parse': []}}, timeout=(10, 20))
            response.raise_for_status()
        except requests.RequestException:
            log.warning('Discord delivery failed; will retry (URL and token hidden)')
            break
        with db() as c:
            c.execute('UPDATE outbox SET sent=? WHERE key=?', (stamp(at), row['key']))
            remember_feedback(c, row['key'], response, at)


def window(rows, count, cheapest=True):
    rows = sorted(rows, key=lambda r: r['ts'])
    candidates = []
    for i in range(len(rows)-count+1):
        part = rows[i:i+count]
        if part[-1]['ts'] - part[0]['ts'] == (count-1)*900:
            candidates.append(dict(start=part[0]['ts'], end=part[-1]['ts']+900,
                p50=sum(r['p50'] for r in part)/count,
                p10=sum(r['p10'] for r in part)/count,
                p90=sum(r['p90'] for r in part)/count,
                published=all(r['source']=='published' for r in part)))
    return (min if cheapest else max)(candidates, key=lambda w: w['p50']) if candidates else None


def window_time(w):
    start, end = local(w['start']), local(w['end'])
    # Show timezone abbreviations when the clock changes or a local hour repeats.
    ambiguous = any(dt.replace(fold=0).utcoffset() != dt.replace(fold=1).utcoffset()
                    for dt in (start, end))
    clock = '%H:%M %Z' if ambiguous or start.utcoffset() != end.utcoffset() else '%H:%M'
    end_day = f'{end:%a} ' if start.date() != end.date() else ''
    return f'{start:{clock}}–{end_day}{end:{clock}}'


def label(w):
    start = local(w['start'])
    return f'{start:%a} {start.day} {start:%b}, {window_time(w)}'


def advice_rows(at=None):
    at = at or now()
    from predict import latest
    document = latest()
    if not document or stamp(at)-stamp(datetime.fromisoformat(document['issued'])) > 36*3600:
        return []
    rows = {r['ts']: r for r in document['quarters'] if r['ts'] >= stamp(at)//900*900}
    # Include remaining published quarters today for tonight/next-24-hour advice.
    with db() as c:
        published = c.execute('SELECT ts,price FROM prices WHERE ts>=? AND ts<?',
                              (stamp(at)//900*900, stamp(at)+8*86400)).fetchall()
    for r in published:
        rows[r['ts']] = dict(ts=r['ts'], p10=r['price'], p50=r['price'], p90=r['price'], source='published')
    return sorted(rows.values(), key=lambda r:r['ts'])


def car_message(rows, at):
    from car import plan
    try:
        result = plan(rows, at)
    except Exception:
        log.exception('Car planner failed')
        return '**Polestar**\nCharging plan unavailable. Check the Pi logs.'
    if result['status'] != 'ok':
        reading = result.get('car')
        if reading and reading.get('stale'):
            measured = local(reading['updated'])
            hint = ' Send charge with the battery percentage shown in the car.' if notification_channel() == 'whatsapp' else ''
            return f"**Polestar**\nLast battery reading: {reading['soc']:g}% at {measured:%d %b %H:%M}. It is out of date.{hint}"
        return '**Polestar**\n' + result['status']
    car = result['car']
    battery = f"Battery {car['soc']:.0f}% (read at {local(car['updated']):%d %b %H:%M})."
    if car.get('charging'):
        battery += f" {car['charging']}."
    if car.get('range_km'):
        battery += f" Reported range: {car['range_km']} km."
    if car.get('minutes_to_full'):
        battery += f" Reported time to full: {car['minutes_to_full']:g} min."
    lines = ['**Polestar**', battery]
    if result['tomorrow_roundtrip_kwh'] > 0:
        lines.append(f"Estimated commute energy tomorrow: {result['tomorrow_roundtrip_kwh']:.1f} kWh.")
    sessions = result['sessions']
    departure_day = at.astimezone(TZ).date()+timedelta(days=1)
    tonight = [s for s in sessions if local(s['start']).date() <= departure_day
               and s['start'] < stamp(midnight(departure_day))+12*3600]
    if tonight:
        from car import number

        lines.append('Recommended charging:')
        for s in tonight[:4]:
            duration=s['grid_kwh']/number('CHARGER_KW',10.6)
            lines.append(f"- {label(s)} · {s['grid_kwh']:.1f} kWh (~{duration:.1f} h), "
                         f"about €{s['cost']:.2f}, target {s['target_soc']:.0f}%.")
        if len(tonight)>4:
            lines.append(f"- {len(tonight)-4} additional sessions are saved on the Pi.")
    else:
        lines.append('Enough battery for the next departure. Charging can wait.')
    if result['reason'].startswith('Charge ahead:'):
        lines.append(result['reason'])
    from common import set_state
    set_state('car_plan', result)
    return '\n'.join(lines)


def format_daily(rows, at, *, include_car=True):
    tomorrow = at.astimezone(TZ).date() + timedelta(days=1)
    target = [r for r in rows if local(r['ts']).date() == tomorrow]
    duration = charge_quarters()
    cheap, expensive = window(target, duration), window(target, 4, False)
    lines = [f'**{tomorrow:%A}, {tomorrow.day} {tomorrow:%B}**']
    if not cheap or not expensive or {r['ts'] for r in target} != set(quarters(tomorrow)):
        return '\n'.join(lines + ['Zonneplan prices are incomplete. A charging window is unavailable.'])
    source = 'Published prices' if all(r['source'] == 'published' for r in target) else 'Includes forecast estimates'
    lines.extend([f'Zonneplan · {source} · all-in €/kWh · Amsterdam time', '',
                  f"**Cheapest {duration/4:g} h** {window_time(cheap)} at €{cheap['p50']:.3f}/kWh",
                  f"**Most expensive hour** {window_time(expensive)} at €{expensive['p50']:.3f}/kWh"])
    if not cheap['published']:
        lines.append(f"Estimated cheapest window range: €{cheap['p10']:.3f}–€{cheap['p90']:.3f}/kWh.")
    error = accuracy(1, at, include_today=True)
    if error is not None:
        lines.append(f'Yesterday’s forecast for today missed by €{error:.3f}/kWh on average.')
    if include_car:
        lines.extend(['', car_message(rows, at)])
    if notification_channel() == 'discord' and feedback_enabled():
        lines.extend(['', 'React with thumbs up or thumbs down to rate this advice.'])
    return '\n'.join(lines)


def daily(rows, at=None):
    at = at or now()
    key = f'daily:{at.astimezone(TZ).date()}'
    expires = at+timedelta(hours=20)
    channel = notification_channel()
    if channel == 'whatsapp':
        from wa_templates import daily_variables
        from whatsapp_service import queue

        with db() as c:
            if c.execute('SELECT 1 FROM whatsapp_outbox WHERE key=?', (key,)).fetchone():
                return
        variables = daily_variables(rows, at, car_message(rows, at),
                                    next_day_mae=accuracy(1, at, include_today=True))
        queue(key, at, expires, template='daily', variables=variables)
    elif channel == 'discord':
        enqueue(key, format_daily(rows, at), expires, at)
    elif channel == 'android':
        from phone_push import queue

        # The Android app retrieves private battery and plan details over its paired API.
        queue(key, 'daily', format_daily(rows, at, include_car=False), expires, at)


def cheap_alert(rows, at=None):
    channel = notification_channel()
    if channel == 'off':
        return
    at = at or now()
    upcoming = [r for r in rows if stamp(at) <= r['ts'] < stamp(at)+24*3600]
    w = window(upcoming, charge_quarters())
    if not w or w['start'] > stamp(at)+2*3600:
        return
    with db() as c:
        today = at.astimezone(TZ).date()
        history = c.execute('SELECT ts,price FROM prices WHERE ts>=? AND ts<?',
                            (stamp(midnight(today-timedelta(days=30))), stamp(midnight(today)))).fetchall()
    # Require 30 complete local days, preventing cold-start false bargains.
    observed = {r['ts'] for r in history}
    expected = {ts for d in range(1,31) for ts in quarters(today-timedelta(days=d))}
    if not expected.issubset(observed):
        return
    values = [r['price'] for r in history]
    percentile = float(os.getenv('CHEAP_PERCENTILE', '15'))
    if not 0 < percentile <= 15:
        raise ValueError('CHEAP_PERCENTILE must be above 0 and at most 15')
    threshold = float(np.percentile(values, percentile))
    if w['p90'] >= threshold:
        return
    key = f'cheap:{at.astimezone(TZ).date()}'
    expires = datetime.fromtimestamp(w['start']+900, TZ)
    if channel == 'whatsapp':
        from wa_templates import cheap_variables
        from whatsapp_service import queue

        queue(key, at, expires, template='cheap', variables=cheap_variables(w, at, percentile))
        return
    wait = max(0, (w['start']-stamp(at))/3600)
    kind = 'published' if w['published'] else 'estimated'
    text = (f"**Cheap charging window in {wait:.1f} h**\n{label(w)} · {kind} "
            f"€{w['p10']:.3f}–€{w['p90']:.3f}/kWh all-in. Below historical {percentile:g}th percentile. "
            'Good time to charge if needed.')
    if channel == 'android':
        from phone_push import queue

        queue(key, 'cheap', text, expires, at)
    else:
        enqueue(key, text, expires, at)


def format_weekly(rows, at):
    """Build a full-text weekly update for a reply or local preview."""
    day = at.astimezone(TZ).date()
    with db() as c:
        quality = forecast_quality(c, days=56, at=at, complete_estimates_only=True)
        reference = None
        if os.getenv('STROOMVOORSPELLING_API_KEY', '').strip() and os.getenv('STROOMVOORSPELLING_API_SECRET', '').strip():
            from external_benchmark import benchmark_quality

            reference = benchmark_quality(c, days=56, at=at)
        counts = {}
        for r in c.execute('SELECT ts FROM prices WHERE ts<?', (stamp(midnight(day+timedelta(days=1))),)):
            date = local(r['ts']).date()
            counts[date] = counts.get(date, 0) + 1
        feedback = None
        if notification_channel() == 'discord' and feedback_enabled():
            feedback = c.execute('''SELECT COALESCE(SUM(feedback.thumbs_up), 0),
                                           COALESCE(SUM(feedback.thumbs_down), 0)
                                    FROM feedback JOIN outbox ON outbox.key=feedback.notification_key
                                    WHERE outbox.sent>=?''', (stamp(at)-7*86400,)).fetchone()
    count = sum(n == len(quarters(date)) for date, n in counts.items())
    duration = charge_quarters()
    lines = ['**Zonneplan outlook for the next 7 days**',
             f'Daily average and cheapest {duration/4:g} h window · all-in €/kWh · Amsterdam time', '']
    outlook = {}
    for r in rows:
        outlook.setdefault(local(r['ts']).date(), {})[r['ts']] = r
    full_rows = []
    complete_outlook_days = 0
    for offset in range(1, 8):
        date = day + timedelta(days=offset)
        expected = set(quarters(date))
        entries = outlook.get(date, {})
        date_text = f'{date:%a %d %b}'
        if entries.keys() != expected:
            lines.append(f'{date_text}: forecast unavailable or incomplete.')
            continue
        prices = list(entries.values())
        full_rows.extend(prices)
        complete_outlook_days += 1
        average = sum(r['p50'] for r in prices) / len(prices)
        published = sum(r['source'] == 'published' for r in prices)
        kind = 'published' if published == len(prices) else 'mixed' if published else 'estimate'
        summary = f'{date_text}: €{average:.3f} avg ({kind})'
        cheap = window(prices, duration)
        if cheap:
            summary += f" · {window_time(cheap)} at €{cheap['p50']:.3f}"
        lines.append(summary)
    if full_rows:
        average = sum(r['p50'] for r in full_rows) / len(full_rows)
        lines.append(f'Outlook average across {complete_outlook_days} complete days: €{average:.3f}/kWh.')
        cheapest, peak = window(full_rows, duration), window(full_rows, 4, False)
        if cheapest and peak:
            lines.append(f'Best: {label(cheapest)}. Peak: {label(peak)}.')

    min_days = 14
    lines.extend(['', '**Accuracy of estimates · last 56 delivery days**',
                  f'Average miss and range hits, after {min_days} complete days per lead.'])
    for lead in range(2, 8):
        result = quality.get(lead, {})
        days = result.get('complete_days', 0)
        if days < min_days:
            lines.append(f'{lead} days ahead: collecting data ({days}/{min_days} days).')
        else:
            premium = result['one_hour_premium']
            charge_error = f' · chosen 1 h cost €{premium:.3f}/kWh extra' if premium is not None else ''
            lines.append(f"{lead} days ahead: €{result['mae']:.3f}/kWh miss · "
                         f"{result['coverage']:.0%} inside p10–p90 · {days} days{charge_error}.")
    error = accuracy(7, at)
    error_text = f'€{error:.3f}/kWh miss' if error is not None else 'not available yet'
    lines.append(f'Blind next-day check (last 7 days): {error_text}. Price days collected: {count}.')
    if reference is not None:
        paired = [(lead, result) for lead, result in reference['leads'].items() if result['paired_hours']]
        if not paired:
            lines.append('Stroomvoorspelling reference: collecting matching forecast hours.')
        for lead, result in paired:
            lines.append(f"Stroomvoorspelling reference D+{lead} · {result['paired_hours']} matched hours. "
                         f"Our miss €{result['own_mae']:.3f}/kWh · their indicative tariff "
                         f"€{result['provider_mae']:.3f}/kWh miss vs published Zonneplan.")
    if feedback is not None:
        if sum(feedback):
            lines.append(f'Recent ratings: {feedback[0]} thumbs up and {feedback[1]} thumbs down.')
        lines.append('React with thumbs up or thumbs down to rate this outlook.')
    return '\n'.join(lines)


def weekly(rows, at=None):
    channel = notification_channel()
    if channel == 'off':
        return
    at = at or now()
    year, week, _ = at.astimezone(TZ).date().isocalendar()
    key = f'weekly:{year}-{week}'
    table = {'whatsapp': 'whatsapp_outbox', 'android': 'phone_outbox', 'discord': 'outbox'}[channel]
    stored_key = f'android:{key}' if channel == 'android' else key
    with db() as c:
        # The Sunday scheduler can run again before midnight, even if delivery
        # is pending. Skip the history scan once this week's message is queued.
        if c.execute(f'SELECT 1 FROM {table} WHERE key=?', (stored_key,)).fetchone():
            return
        if channel == 'whatsapp':
            quality = forecast_quality(c, days=56, at=at, complete_estimates_only=True)
    if channel == 'whatsapp':
        from wa_templates import weekly_variables
        from whatsapp_service import queue

        queue(key, at, at+timedelta(hours=12), template='weekly', variables=weekly_variables(rows, at, quality))
        return
    message = format_weekly(rows, at)
    expires = at+timedelta(hours=12)
    if channel == 'android':
        from phone_push import queue

        queue(key, 'weekly', message, expires, at)
    else:
        enqueue(key, message, expires, at)
