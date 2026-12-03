"""Small tabular models and features shared by training and recursive forecasting."""
import math
from datetime import timedelta

import numpy as np
from sklearn.ensemble import HistGradientBoostingRegressor
from threadpoolctl import threadpool_limits

from common import TZ, db, local, midnight, quarters, stamp

FEATURES = ['hour', 'quarter', 'weekday', 'is_weekend', 'month',
            'price_yesterday_same_quarter', 'price_last_week_same_quarter',
            'rolling_7_day_same_quarter', 'wind_speed', 'solar_radiation',
            'temperature', 'cloud_cover']


def load_history(cutoff):
    with db() as c:
        rows = c.execute('SELECT ts,price FROM prices WHERE first_seen<=?', (cutoff,)).fetchall()
        weather = c.execute('SELECT * FROM weather WHERE issued<=? ORDER BY issued',
                            (cutoff,)).fetchall()
    # Keep versions: backtests must use forecasts that existed at their origin.
    return {r['ts']: r['price'] for r in rows}, [dict(r) for r in weather]


def weather_map(rows, cutoff):
    result = {}
    for r in rows:
        if r['issued'] <= cutoff:
            result[r['ts']] = [r['wind'], r['solar'], r['temperature'], r['cloud']]
    return result


def price_index(prices):
    # Average the duplicated local quarter on the autumn DST day for lag features.
    sums = {}
    for ts, value in prices.items():
        dt = local(ts)
        key = (dt.date(), dt.hour, dt.minute)
        sums.setdefault(key, []).append(value)
    return {key: sum(v) / len(v) for key, v in sums.items()}


def features(ts, index, weather):
    dt = local(ts)
    lag = [index.get((dt.date() - timedelta(days=d), dt.hour, dt.minute), math.nan)
           for d in range(1, 8)]
    available = [v for v in lag if math.isfinite(v)]
    rolling = sum(available) / len(available) if available else math.nan
    return [dt.hour, dt.minute // 15, dt.weekday(), int(dt.weekday() >= 5), dt.month,
            lag[0], lag[6], rolling, *weather.get(ts // 3600 * 3600, [math.nan] * 4)]


def baseline(x, center):
    # History-backed cold start; no fabricated weather coefficients for prices.
    values = [x[i] for i in [5, 6, 7] if math.isfinite(x[i])]
    return sum(values) / len(values) if values else center


def fit(prices, weather_rows, cutoff, params, quantiles=(0.1, 0.5, 0.9)):
    eligible = {ts: p for ts, p in prices.items() if ts < cutoff}
    index = price_index(eligible)
    # A row's weather must have been available before that target day began.
    maps = {}
    x, y = [], []
    for ts, p in sorted(eligible.items()):
        day = local(ts).date()
        if day not in maps:
            maps[day] = weather_map(weather_rows, stamp(midnight(day)))
        x.append(features(ts, index, maps[day]))
        y.append(p)
    center = float(np.median(y)) if y else None
    spread = max(0.08, float(np.std(y))) if y else 0.15
    bundle = dict(models={}, center=center, spread=spread, params=params)
    if params is not None and len(y) >= 96 * 14:
        with threadpool_limits(limits=1):
            for q in quantiles:
                reg = HistGradientBoostingRegressor(
                    loss='quantile', quantile=q, max_iter=65, learning_rate=0.08,
                    min_samples_leaf=24, early_stopping=False, random_state=42, **params)
                reg.fit(np.asarray(x), np.asarray(y))
                bundle['models'][q] = reg
    return bundle


def forecast(bundle, history, weather_rows, origin, start_day, days=7, known=None):
    """Predict a day at a time; future lag features use earlier model predictions."""
    if bundle['center'] is None:
        return []
    # Never allow actual future prices into model-only forecasts or backtests.
    index = price_index({ts: p for ts, p in history.items() if ts < stamp(midnight(start_day))})
    weather = weather_map(weather_rows, origin)
    result = []
    known = known or {}
    with threadpool_limits(limits=1):
        for offset in range(days):
            day = start_day + timedelta(days=offset)
            times = quarters(day)
            x = [features(ts, index, weather) for ts in times]
            med = [baseline(row, bundle['center']) for row in x]
            predictions = {q: reg.predict(np.asarray(x)) for q, reg in bundle['models'].items()}
            for i, ts in enumerate(times):
                p50 = float(predictions[0.5][i]) if 0.5 in predictions else med[i]
                # Fallback bands are heuristic, not calibrated quantiles.
                width = bundle['spread'] * (1 + 0.18 * offset)
                values = sorted([float(predictions[0.1][i]) if 0.1 in predictions else p50-width,
                                 p50,
                                 float(predictions[0.9][i]) if 0.9 in predictions else p50+width])
                result.append(dict(ts=ts, p10=values[0], p50=values[1], p90=values[2],
                                   source='model' if bundle['models'] else 'baseline'))
            # Update lags after the entire day; average DST duplicates consistently.
            updates = {r['ts']: known.get(r['ts'], r['p50']) for r in result if local(r['ts']).date() == day}
            index.update(price_index(updates))
    return result
