"""Discord-only output, with persistent deduplication and a retryable outbox."""
import logging
import os
from datetime import datetime, timedelta

import numpy as np
import requests

from common import TZ, charge_quarters, db, local, midnight, now, quarters, stamp
from score import accuracy

log = logging.getLogger(__name__)


def enqueue(key, message, expires, at=None):
    with db() as c:
        c.execute('INSERT OR IGNORE INTO outbox VALUES(?,?,?,?,NULL)',
                  (key, message[:1950], stamp(at or now()), stamp(expires)))


def flush(at=None):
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


def label(w):
    # Include date and offset: two 02:00s on autumn DST day are unambiguous.
    return f"{local(w['start']):%a %d %b %H:%M %z}–{local(w['end']):%H:%M %z}"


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
        return '\n🚗 Car plan unavailable; check logs/configuration.'
    if result['status'] != 'ok':
        return '\n🚗 ' + result['status']
    car = result['car']
    text = f"\n🚗 Polestar: {car['soc']:.0f}% ({car['source']}, {local(car['updated']):%H:%M})."
    if car.get('charging'):
        text += f" Charging: {car['charging']}."
    if car.get('range_km'):
        text += f" Reported range: {car['range_km']} km."
    text += f" Tomorrow's estimated commute: {result['tomorrow_roundtrip_kwh']:.1f} kWh incl. weather + margin."
    sessions = result['sessions']
    departure_day = at.astimezone(TZ).date()+timedelta(days=1)
    tonight = [s for s in sessions if local(s['start']).date() <= departure_day
               and s['start'] < stamp(midnight(departure_day))+12*3600]
    if tonight:
        text += '\nRecommended charging (partial slots possible):'
        for s in tonight[:4]:
            from car import number
            duration=s['grid_kwh']/number('CHARGER_KW',10.6)
            text += f"\n• {label(s)}: {s['grid_kwh']:.1f} kWh (~{duration:.1f}h), ~€{s['cost']:.2f}, target ~{s['target_soc']:.0f}%."
        if len(tonight)>4:
            text += f"\n• Plus {len(tonight)-4} short sessions; full plan saved locally."
    else:
        text += '\nEnough battery for the next departure; cheaper charging can wait.'
    text += '\n'+result['reason']+' Estimates may change. Advice only.'
    from common import set_state
    set_state('car_plan', result)
    return text


def daily(rows, at=None):
    at = at or now()
    tomorrow = at.astimezone(TZ).date()+timedelta(days=1)
    target = [r for r in rows if local(r['ts']).date()==tomorrow]
    cheap, expensive = window(target, charge_quarters()), window(target, 4, False)
    if not cheap or not expensive or {r['ts'] for r in target} != set(quarters(tomorrow)):
        message = '⚠️ Tomorrow forecast unavailable/incomplete; no charging price advice. All prices are all-in €/kWh.'
    else:
        kind = 'published' if all(r['source']=='published' for r in target) else 'ESTIMATE'
        error = accuracy(1, at)
        error_text = f'€{error:.3f}/kWh' if error is not None else 'not available yet'
        message = (f"⚡ Tomorrow (Zonneplan all-in, {kind}): Cheapest {label(cheap)} "
                   f"(€{cheap['p50']:.3f}/kWh), most expensive {label(expensive)} "
                   f"(€{expensive['p50']:.3f}/kWh). Best {charge_quarters()/4:g}h charge window: {label(cheap)}. "
                   f"Yesterday's next-day model MAE: {error_text}.")
        if kind == 'ESTIMATE':
            message += f" Window estimated range €{cheap['p10']:.3f}–€{cheap['p90']:.3f}/kWh."
        message += car_message(rows, at)
    enqueue(f'daily:{at.astimezone(TZ).date()}', message, at+timedelta(hours=20), at)


def cheap_alert(rows, at=None):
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
    wait = max(0, (w['start']-stamp(at))/3600)
    kind = 'published' if w['published'] else 'estimated'
    text = (f"🔋 CHEAP WINDOW in {wait:.1f}h: {label(w)}, {kind} "
            f"€{w['p10']:.3f}–€{w['p90']:.3f}/kWh all-in. Below historical {percentile:g}th percentile. "
            'Good time to charge if needed.')
    enqueue(f'cheap:{at.astimezone(TZ).date()}', text,
            datetime.fromtimestamp(w['start']+900, TZ), at)


def weekly(rows, at=None):
    at = at or now()
    if not rows:
        return
    # Report the NEXT seven local days, not the remaining sliver of today.
    day = at.astimezone(TZ).date()
    rows = [r for r in rows if day < local(r['ts']).date() <= day+timedelta(days=7)]
    cheap, expensive = window(rows, charge_quarters()), window(rows, 4, False)
    if not cheap or not expensive:
        return
    error = accuracy(7, at)
    error_text = f'€{error:.3f}/kWh MAE' if error is not None else 'not available yet'
    with db() as c:
        counts = {}
        for r in c.execute('SELECT ts FROM prices'):
            d = local(r['ts']).date()
            counts[d] = counts.get(d,0)+1
    count = sum(n==len(quarters(d)) for d,n in counts.items() if d<=day)
    message = (f"📊 Next 7 days: average published/estimated €{sum(r['p50'] for r in rows)/len(rows):.3f}/kWh all-in. "
               f"Cheapest window: {label(cheap)}. Most expensive: {label(expensive)}. "
               f"Next-day model accuracy over the last 7 days: {error_text}. Total complete days collected: {count}. "
               'Future prices and ranges are estimates, not guarantees.')
    enqueue(f'weekly:{day.isocalendar().year}-{day.isocalendar().week}', message,
            at+timedelta(hours=12), at)
