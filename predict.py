"""Save both blind model forecasts (for scoring) and published-price advice."""
import json
import os
from datetime import timedelta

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
