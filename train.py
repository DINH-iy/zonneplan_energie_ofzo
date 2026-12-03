"""Time-ordered model selection. No random splits or testing on fitted targets."""
import logging
import os
import pickle
from datetime import timedelta

import numpy as np

from common import DATA, TZ, db, get_state, local, midnight, now, quarters, set_state, stamp
from model import fit, forecast, load_history

log = logging.getLogger(__name__)
MODEL_PATH = DATA / 'model.pkl'


def backtest(params, prices, weather, seen, days):
    errors = []
    for day in days:
        cutoff = stamp(midnight(day))
        # first_seen protects against backfilled data that did not exist then.
        prefix = {ts: p for ts, p in prices.items() if ts < cutoff and seen[ts] <= cutoff}
        if len(prefix) < 14 * 96:
            continue
        bundle = fit(prefix, weather, cutoff, params, quantiles=(0.5,))
        # Evaluate the available 1–7 day horizon at each rolling origin.
        predicted = forecast(bundle, prefix, weather, cutoff, day)
        errors.extend(abs(r['p50'] - prices[r['ts']]) for r in predicted
                      if r['ts'] in prices and local(r['ts']).date() <= days[-1])
    return float(np.mean(errors)) if errors else None


def train(at=None):
    at = at or now()
    issued = stamp(at)
    prices, weather = load_history(issued)
    with db() as c:
        seen = {r['ts']: r['first_seen'] for r in c.execute('SELECT ts,first_seen FROM prices')}
    today = at.astimezone(TZ).date()
    days = [today - timedelta(days=d) for d in range(14, 0, -1)]
    champion = get_state('champion_params')
    # Alternate two modest tree shapes; keep the incumbent on ties.
    candidate = {'max_leaf_nodes': 15 if not champion or champion.get('max_leaf_nodes') == 31 else 31,
                 'l2_regularization': 1.0}
    first_cutoff = stamp(midnight(days[0]))
    enough = sum(ts < first_cutoff and seen[ts] <= first_cutoff for ts in prices) >= 14 * 96
    complete = all(set(quarters(d)).issubset(prices) for d in days)
    old_error = new_error = None
    selected = 'warming up: history baseline'
    if enough and complete:
        old_error = backtest(champion, prices, weather, seen, days)
        new_error = backtest(candidate, prices, weather, seen, days)
        if new_error is not None and old_error is not None and new_error < old_error:
            champion = candidate
            set_state('champion_params', champion)
            selected = 'candidate promoted'
        else:
            selected = 'incumbent retained'
    with db() as c:
        c.execute('INSERT OR REPLACE INTO comparisons VALUES(?,?,?,?,?)',
                  (issued, old_error, new_error, 14 if enough and complete else 0, selected))
    # Keep tomorrow OUT of training so tomorrow's stored blind forecast is honest.
    # All published prices are saved; tomorrow becomes training data next day.
    cutoff = stamp(midnight(today + timedelta(days=1)))
    bundle = fit(prices, weather, cutoff, champion)
    bundle.update(issued=issued, selection=selected)
    temp = MODEL_PATH.with_suffix('.tmp')
    with temp.open('wb') as f:
        pickle.dump(bundle, f, protocol=pickle.HIGHEST_PROTOCOL)
    os.replace(temp, MODEL_PATH)
    log.info('Training: %s (%s price quarters)', selected, len(prices))
    return bundle


def load_model():
    # This file is created locally. Never load a model downloaded from strangers.
    with MODEL_PATH.open('rb') as f:
        return pickle.load(f)
