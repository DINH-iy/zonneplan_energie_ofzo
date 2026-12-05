"""Time-ordered model selection. No random splits or testing on fitted targets."""
import logging
import math
import os
import pickle
from collections import defaultdict
from datetime import timedelta
from statistics import mean

from common import DATA, TZ, day_ahead_cutoff, db, get_state, local, midnight, now, quarters, set_state, stamp
from model import (fit, forecast, load_history, load_market_weather, load_price_archive,
                   market_weather_map, training_prices, weather_by_day)

log = logging.getLogger(__name__)
MODEL_PATH = DATA / 'model.pkl'


def backtest(params, prices, weather, seen, days, *, market_rows=(), archive=None):
    errors = defaultdict(list)
    archive = archive or {}
    end = stamp(midnight(days[-1] + timedelta(days=1)))
    for day in days:
        origin = day_ahead_cutoff(day)
        delivery_start = stamp(midnight(day))
        # Training targets stop before delivery, and must have been collected by issue time.
        prefix = {ts: p for ts, p in prices.items() if ts < delivery_start and seen[ts] <= origin}
        prefix = training_prices(prefix, archive, origin, delivery_start)
        if len(prefix) < 14 * 96:
            continue
        bundle = fit(prefix, weather, delivery_start, params, quantiles=(0.5,), market_rows=market_rows)
        published = {ts: p for ts, p in prices.items() if delivery_start <= ts < end and seen[ts] <= origin}
        # Replay the planner's use of published prices as lags, then score only estimates.
        predicted = forecast(bundle, prefix, weather, origin, day, known=published, market_rows=market_rows)
        for row in predicted:
            ts = row['ts']
            if ts < end and ts in prices and ts not in published:
                lead = (local(ts).date() - day).days
                errors[lead].append(abs(row['p50'] - prices[ts]))
    # Later leads have fewer complete validation slices. Give each available lead equal weight.
    return mean(mean(lead_errors) for lead_errors in errors.values()) if errors else None


def market_weather_ready(market_rows, prices, seen, validation_days):
    """Require regional history on both sides of the first validation origin."""
    first = validation_days[0]
    earlier = [first - timedelta(days=offset) for offset in range(1, 15)]
    grouped = weather_by_day(market_rows)
    complete = set()
    for day in earlier + validation_days:
        hours = market_weather_map(grouped.get(day, ()), day_ahead_cutoff(day))
        expected = {ts // 3600 * 3600 for ts in quarters(day)}
        if expected.issubset(hours) and all(math.isfinite(value) for hour in expected
                                          for value in hours[hour]):
            complete.add(day)
    first_cutoff = day_ahead_cutoff(first)
    # Each first-fold training day needs actual prices already collected by then.
    training_days = sum(day in complete and all(ts in prices and seen[ts] <= first_cutoff
                                                for ts in quarters(day)) for day in earlier)
    return training_days >= 7 and all(day in complete for day in validation_days)


def train(at=None):
    at = at or now()
    issued = stamp(at)
    prices, weather = load_history(issued)
    archive = load_price_archive(issued)
    market_rows = load_market_weather(issued)
    with db() as c:
        seen = {r['ts']: r['first_seen'] for r in c.execute('SELECT ts,first_seen FROM prices')}
    today = at.astimezone(TZ).date()
    days = [today - timedelta(days=d) for d in range(14, 0, -1)]
    champion = get_state('champion_params')
    # Alternate two modest tree shapes; keep the incumbent on ties.
    candidate = {'max_leaf_nodes': 15 if not champion or champion.get('max_leaf_nodes') == 31 else 31,
                 'l2_regularization': 1.0}
    first_cutoff = day_ahead_cutoff(days[0])
    first_delivery = stamp(midnight(days[0]))
    available = {ts: price for ts, price in prices.items()
                 if ts < first_delivery and seen[ts] <= first_cutoff}
    enough = len(training_prices(available, archive, first_cutoff, first_delivery)) >= 14 * 96
    complete = all(set(quarters(d)).issubset(prices) for d in days)
    market_ready = enough and complete and market_weather_ready(market_rows, prices, seen, days)
    incumbent_uses_market = bool(champion and champion.get('market_weather'))
    if market_ready:
        # Compare the same tree shape first, so the trial isolates the new inputs.
        if champion and not incumbent_uses_market:
            candidate = champion.copy()
        candidate['market_weather'] = True
    old_error = new_error = None
    selected = 'warming up: history baseline'
    compare = enough and complete and (market_ready or not incumbent_uses_market)
    if compare:
        old_error = backtest(champion, prices, weather, seen, days, market_rows=market_rows, archive=archive)
        new_error = backtest(candidate, prices, weather, seen, days, market_rows=market_rows, archive=archive)
        if new_error is not None and old_error is not None and new_error < old_error:
            champion = candidate
            set_state('champion_params', champion)
            selected = 'candidate promoted'
        else:
            selected = 'incumbent retained'
    elif champion:
        selected = 'incumbent refit: incomplete validation history'
    with db() as c:
        c.execute('INSERT OR REPLACE INTO comparisons VALUES(?,?,?,?,?)',
                  (issued, old_error, new_error, len(days) if compare else 0, selected))
    # Keep tomorrow OUT of training so tomorrow's stored blind forecast is honest.
    # All published prices are saved; tomorrow becomes training data next day.
    cutoff = stamp(midnight(today + timedelta(days=1)))
    history = training_prices(prices, archive, issued, cutoff)
    bundle = fit(history, weather, cutoff, champion, market_rows=market_rows)
    bundle.update(issued=issued, selection=selected)
    temp = MODEL_PATH.with_suffix('.tmp')
    with temp.open('wb') as f:
        pickle.dump(bundle, f, protocol=pickle.HIGHEST_PROTOCOL)
    os.replace(temp, MODEL_PATH)
    log.info('Training: %s (%s published, %s reconstructed quarters); regional weather: %s',
             selected, len(prices), len(history) - len(prices),
             'in use' if bundle['market_weather'] else 'candidate available' if market_ready
             else 'collecting validation history')
    return bundle


def load_model():
    # This file is created locally. Never load a model downloaded from strangers.
    with MODEL_PATH.open('rb') as f:
        return pickle.load(f)
