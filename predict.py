"""Save both blind model forecasts (for scoring) and published-price advice."""
import json
import os
from collections import defaultdict
from datetime import timedelta
from statistics import mean

from common import DATA, TZ, db, midnight, now, stamp
from model import forecast, load_history, load_market_weather, load_price_archive, training_prices
from train import load_model


def predict(bundle=None, at=None):
    at = at or now()
    issued = stamp(at)
    bundle = bundle or load_model()
    prices, weather = load_history(issued)
    day = at.astimezone(TZ).date() + timedelta(days=1)
    history = training_prices(prices, load_price_archive(issued), issued, stamp(midnight(day)))
    market_rows = (load_market_weather(issued, earliest=stamp(midnight(day)))
                   if bundle.get('market_weather') else ())
    # Model-only output excludes tomorrow's published prices and is honest to score.
    blind = forecast(bundle, history, weather, issued, day, market_rows=market_rows)
    # Advice may use published prices as lags, improving subsequent-day estimates.
    advised = forecast(bundle, history, weather, issued, day, known=prices, market_rows=market_rows)
    for row in advised:
        if row['ts'] in prices:
            row.update(p10=prices[row['ts']], p50=prices[row['ts']],
                       p90=prices[row['ts']], source='published')
        else:
            row['source'] = 'estimate'
    with db() as c:
        c.executemany('INSERT OR REPLACE INTO forecasts VALUES(?,?,?,?,?,?)',
                      [(issued, r['ts'], r['p10'], r['p50'], r['p90'], r['source'])
                       for r in blind + advised])
    document = dict(issued=at.isoformat(), timezone='Europe/Amsterdam',
                    unit='EUR/kWh all-in', mode='trained quantiles' if bundle['models']
                    else 'cold start: heuristic bands',
                    regional_weather_in_model=bool(bundle['models'] and bundle.get('market_weather')),
                    quarters=advised)
    temp = DATA / 'forecast.tmp'
    temp.write_text(json.dumps(document, indent=2), encoding='utf-8')
    os.replace(temp, DATA / 'forecast.json')
    return advised


def latest():
    try:
        return json.loads((DATA / 'forecast.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None


def benchmark_prices(at):
    """Freeze a same-time retail forecast at hourly resolution for the external check."""
    try:
        bundle = load_model()
    except FileNotFoundError:
        return {}
    issued = stamp(at)
    if bundle.get('issued', issued) > issued:
        return {}
    day = at.astimezone(TZ).date() + timedelta(days=1)
    official, weather = load_history(issued)
    first = stamp(midnight(day))
    history = training_prices(official, load_price_archive(issued), issued, first)
    market = load_market_weather(issued, earliest=first) if bundle.get('market_weather') else ()
    rows = forecast(bundle, history, weather, issued, day, days=2, known=official, market_rows=market)
    hours = defaultdict(list)
    for row in rows:
        ts = row['ts']
        if ts not in official:
            hours[ts // 3600 * 3600].append(row['p50'])
    # Any already published quarter makes that hour unsuitable for a forecast comparison.
    return {hour: mean(values) for hour, values in hours.items() if len(values) == 4}
