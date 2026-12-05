"""Small tabular models and features shared by training and recursive forecasting."""
import math
from collections import defaultdict
from datetime import timedelta

import numpy as np
from sklearn.ensemble import HistGradientBoostingRegressor
from threadpoolctl import threadpool_limits

from common import day_ahead_cutoff, db, local, midnight, quarters, stamp

FEATURES = ['hour', 'quarter', 'weekday', 'is_weekend', 'month',
            'price_yesterday_same_quarter', 'price_last_week_same_quarter',
            'rolling_7_day_same_quarter', 'wind_speed', 'solar_radiation',
            'temperature', 'cloud_cover']
MARKET_WEATHER_FEATURES = ('dutch_solar', 'north_sea_wind', 'northern_german_wind')


def load_history(cutoff):
    with db() as c:
        rows = c.execute('SELECT ts,price FROM prices WHERE first_seen<=?', (cutoff,)).fetchall()
        weather = c.execute('SELECT * FROM weather WHERE issued<=? ORDER BY issued',
                            (cutoff,)).fetchall()
    # Keep versions: backtests must use forecasts that existed at their origin.
    return {r['ts']: r['price'] for r in rows}, [dict(r) for r in weather]


def load_price_archive(cutoff):
    """Reconstructed tariffs are private model inputs with a real import time."""
    with db() as c:
        rows = c.execute('SELECT ts,price,imported FROM training_price_archive WHERE imported<=?',
                         (cutoff,)).fetchall()
    return {row['ts']: (row['price'], row['imported']) for row in rows}


def training_prices(published, archive, cutoff, delivery_start):
    # Live quotes win a duplicate. Compare the import time, not the delivery date,
    # when deciding whether a historical replay could have used the archive.
    history = {ts: price for ts, (price, imported) in archive.items()
               if ts < delivery_start and imported <= cutoff}
    history.update(published)
    return history


def load_market_weather(cutoff, earliest=0):
    with db() as c:
        rows = c.execute('SELECT * FROM market_weather WHERE issued<=? AND ts>=? ORDER BY issued',
                         (cutoff, earliest)).fetchall()
    return [dict(row) for row in rows]


def weather_map(rows, cutoff):
    result = {}
    for r in rows:
        if r['issued'] <= cutoff:
            result[r['ts']] = [r['wind'], r['solar'], r['temperature'], r['cloud']]
    return result


def market_weather_map(rows, cutoff):
    """Use the latest archived regional forecast available at the given origin."""
    result = {}
    for row in rows:
        if row['issued'] <= cutoff:
            result[row['ts']] = tuple(row[name] if row[name] is not None else math.nan
                                      for name in MARKET_WEATHER_FEATURES)
    return result


def weather_by_day(rows):
    # Look up only the forecasts for the target day during training. This keeps
    # long-running Pi installations from rescanning the entire archive per day.
    grouped = defaultdict(list)
    for row in rows:
        grouped[local(row['ts']).date()].append(row)
    return grouped


def price_index(prices):
    # Average the duplicated local quarter on the autumn DST day for lag features.
    sums = {}
    for ts, value in prices.items():
        dt = local(ts)
        key = (dt.date(), dt.hour, dt.minute)
        sums.setdefault(key, []).append(value)
    return {key: sum(v) / len(v) for key, v in sums.items()}


def features(ts, index, weather, market_weather=None):
    dt = local(ts)
    lag = [index.get((dt.date() - timedelta(days=d), dt.hour, dt.minute), math.nan)
           for d in range(1, 8)]
    available = [v for v in lag if math.isfinite(v)]
    rolling = sum(available) / len(available) if available else math.nan
    hour = ts // 3600 * 3600
    values = [dt.hour, dt.minute // 15, dt.weekday(), int(dt.weekday() >= 5), dt.month,
              lag[0], lag[6], rolling, *weather.get(hour, (math.nan,) * 4)]
    if market_weather is not None:
        values.extend(market_weather.get(hour, (math.nan,) * len(MARKET_WEATHER_FEATURES)))
    return values


def baseline(x, center):
    # History-backed cold start; no fabricated weather coefficients for prices.
    values = [x[i] for i in [5, 6, 7] if math.isfinite(x[i])]
    return sum(values) / len(values) if values else center


def fit(prices, weather_rows, cutoff, params, quantiles=(0.1, 0.5, 0.9), *, market_rows=()):
    eligible = {ts: p for ts, p in prices.items() if ts < cutoff}
    y = list(eligible.values())
    model_params = dict(params or {})
    use_market_weather = model_params.pop('market_weather', False)
    center = float(np.median(y)) if y else None
    spread = max(0.08, float(np.std(y))) if y else 0.15
    bundle = dict(models={}, center=center, spread=spread, params=params,
                  market_weather=use_market_weather)
    if params is not None and len(y) >= 96 * 14:
        index = price_index(eligible)
        almere_by_day = weather_by_day(weather_rows)
        market_by_day = weather_by_day(market_rows) if use_market_weather else {}
        current_day = None
        x, y = [], []
        for ts, p in sorted(eligible.items()):
            day = local(ts).date()
            if day != current_day:
                # Train on weather forecasts available at the normal daily issue time.
                origin = day_ahead_cutoff(day)
                weather = weather_map(almere_by_day.get(day, ()), origin)
                regional = (market_weather_map(market_by_day.get(day, ()), origin)
                            if use_market_weather else None)
                current_day = day
            x.append(features(ts, index, weather, regional))
            y.append(p)
        matrix = np.asarray(x)
        # A feature missing from every training row cannot inform a split.
        # Omit it before binning and reuse the same columns until the next fit.
        columns = np.flatnonzero(np.any(~np.isnan(matrix), axis=0)).tolist()
        bundle['feature_columns'] = columns
        matrix = matrix[:, columns]
        targets = np.asarray(y)
        with threadpool_limits(limits=1):
            for q in quantiles:
                reg = HistGradientBoostingRegressor(
                    loss='quantile', quantile=q, max_iter=65, learning_rate=0.08,
                    min_samples_leaf=24, early_stopping=False, random_state=42, **model_params)
                reg.fit(matrix, targets)
                bundle['models'][q] = reg
    return bundle


def forecast(bundle, history, weather_rows, origin, start_day, days=7, known=None, *, market_rows=()):
    """Predict a day at a time; future lag features use earlier model predictions."""
    if bundle['center'] is None:
        return []
    # Never allow actual future prices into model-only forecasts or backtests.
    index = price_index({ts: p for ts, p in history.items() if ts < stamp(midnight(start_day))})
    weather = weather_map(weather_rows, origin)
    # Models written before regional weather used only the original 12 columns.
    regional = market_weather_map(market_rows, origin) if bundle.get('market_weather') else None
    columns = bundle.get('feature_columns', slice(None))
    result = []
    known = known or {}
    with threadpool_limits(limits=1):
        for offset in range(days):
            day = start_day + timedelta(days=offset)
            times = quarters(day)
            x = [features(ts, index, weather, regional) for ts in times]
            med = [baseline(row, bundle['center']) for row in x]
            matrix = np.asarray(x)[:, columns]
            predictions = {q: reg.predict(matrix) for q, reg in bundle['models'].items()}
            for i, ts in enumerate(times):
                p50 = float(predictions[0.5][i]) if 0.5 in predictions else med[i]
                # Fallback bands are heuristic, not calibrated quantiles.
                width = bundle['spread'] * (1 + 0.18 * offset)
                low = float(predictions[0.1][i]) if 0.1 in predictions else p50-width
                high = float(predictions[0.9][i]) if 0.9 in predictions else p50+width
                # Independently fitted quantiles can cross. Adjust the bounds
                # around the median used by the backtest and recursive lags.
                result.append(dict(ts=ts, p10=min(low, p50), p50=p50, p90=max(high, p50),
                                   source='model' if bundle['models'] else 'baseline'))
            # Update lags after the entire day; average DST duplicates consistently.
            updates = {r['ts']: known.get(r['ts'], r['p50']) for r in result if local(r['ts']).date() == day}
            index.update(price_index(updates))
    return result
