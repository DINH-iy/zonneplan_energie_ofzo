"""Score next-day guesses and audit the multi-day estimates used for advice."""
import argparse
import sqlite3
from collections import defaultdict
from contextlib import closing
from datetime import timedelta
from itertools import pairwise
from statistics import mean

from common import DATA, TZ, db, local, midnight, now, quarters, stamp


def score(at=None):
    at = at or now()
    today = at.astimezone(TZ).date()
    with db() as c:
        # Score missed days after an outage, too. Never score published-price rows.
        days = {local(r[0]).date() for r in c.execute('SELECT ts FROM prices')
                if local(r[0]).date() <= today}
        for day in sorted(days):
            expected = quarters(day)
            actual = {r['ts']: r['price'] for r in c.execute(
                'SELECT ts,price FROM prices WHERE ts>=? AND ts<?',
                (expected[0], expected[-1] + 900))}
            if not set(expected).issubset(actual):
                continue
            lo, hi = stamp(midnight(day-timedelta(days=1))), stamp(midnight(day))
            row = c.execute('''SELECT MAX(issued) FROM forecasts WHERE issued>=? AND issued<?
                               AND ts=? AND source IN ('model','baseline')''',
                            (lo, hi, expected[0])).fetchone()
            issued = row[0]
            if issued is None:
                continue
            predicted = c.execute('''SELECT * FROM forecasts WHERE issued=? AND ts>=? AND ts<?
                                     AND source IN ('model','baseline')''',
                                  (issued, expected[0], expected[-1]+900)).fetchall()
            if {r['ts'] for r in predicted} != set(expected):
                continue
            mae = sum(abs(r['p50']-actual[r['ts']]) for r in predicted) / len(predicted)
            coverage = sum(r['p10'] <= actual[r['ts']] <= r['p90'] for r in predicted) / len(predicted)
            c.execute('''INSERT INTO scores VALUES(?,?,?,?,?) ON CONFLICT(day,issued) DO UPDATE SET
                         mae=excluded.mae,samples=excluded.samples,coverage=excluded.coverage
                         WHERE scores.mae<>excluded.mae OR scores.samples<>excluded.samples
                            OR scores.coverage<>excluded.coverage''',
                      (day.isoformat(), issued, mae, len(predicted), coverage))


def accuracy(days=7, at=None, *, include_today=False):
    at = at or now()
    end = at.astimezone(TZ).date() + timedelta(days=int(include_today))
    with db() as c:
        rows = c.execute('''SELECT mae,samples FROM scores WHERE day>=? AND day<?
                            AND issued=(SELECT MAX(issued) FROM scores AS other WHERE other.day=scores.day)''',
                         ((end-timedelta(days=days)).isoformat(), end.isoformat())).fetchall()
    count = sum(r['samples'] for r in rows)
    return sum(r['mae'] * r['samples'] for r in rows) / count if count else None


def one_hour_window_premium(predicted, actual):
    """Actual price premium of the cheapest one-hour window picked by the forecast."""
    starts = sorted(actual)
    if len(starts) < 4 or predicted.keys() != actual.keys():
        return None
    if any(right - left != 900 for left, right in pairwise(starts)):
        return None
    costs = []
    for i in range(len(starts) - 3):
        window = starts[i:i+4]
        costs.append((mean(predicted[ts] for ts in window), mean(actual[ts] for ts in window)))
    # Keep the first window on price ties, just like the live price chart.
    selected = min(costs, key=lambda window: window[0])[1]
    return max(0., selected - min(window[1] for window in costs))


def forecast_quality(connection, days=56, at=None, *, complete_estimates_only=False):
    """Score as-issued estimates, with one run per local issue day and lead."""
    today = (at or now()).astimezone(TZ).date()
    start = today - timedelta(days=days)
    lower, upper = stamp(midnight(start)), stamp(midnight(today))
    earliest = stamp(midnight(start - timedelta(days=7)))
    # Keep the latest issue each day, so same-day retries are not counted twice.
    daily_issues = {}
    for (issued,) in connection.execute('''SELECT DISTINCT issued FROM forecasts
                                           WHERE issued>=? AND issued<? ORDER BY issued''', (earliest, upper)):
        daily_issues[local(issued).date()] = issued

    actual = defaultdict(dict)
    seasonal = defaultdict(list)
    for ts, price, first_seen in connection.execute(
        'SELECT ts,price,first_seen FROM prices WHERE ts>=? AND ts<?', (earliest, upper)
    ):
        dt = local(ts)
        actual[dt.date()][ts] = price
        seasonal[dt.date(), dt.hour, dt.minute].append((price, first_seen))
    complete_days = {day for day, by_ts in actual.items()
                     if day >= start and set(by_ts) == set(quarters(day))}

    samples = defaultdict(lambda: defaultdict(list))
    forecasts = defaultdict(lambda: defaultdict(dict))
    rows = connection.execute('''SELECT issued,ts,p10,p50,p90 FROM forecasts
                                WHERE ts>=? AND ts<? AND source='estimate' ''', (lower, upper))
    for issued, ts, p10, p50, p90 in rows:
        issue_day = local(issued).date()
        delivery = local(ts)
        lead = (delivery.date() - issue_day).days
        if (daily_issues.get(issue_day) != issued or not 1 <= lead <= 7
                or delivery.date() not in complete_days):
            continue
        price = actual[delivery.date()].get(ts)
        if price is None:
            continue
        last_week = delivery.date() - timedelta(days=7)
        # A baseline may use only quotes that had already been collected. The
        # repeated autumn quarter uses the mean of the available matching quotes.
        reference = [p for p, seen in seasonal[last_week, delivery.hour, delivery.minute] if seen <= issued]
        baseline_error = abs(mean(reference) - price) if reference else None
        forecasts[lead][delivery.date()][ts] = p50
        samples[lead][delivery.date()].append((p50-price, p10 <= price <= p90, p90-p10, baseline_error))

    result = {}
    for lead, delivery_days in sorted(samples.items()):
        complete = {day for day, entries in delivery_days.items() if len(entries) == len(actual[day])}
        values = [entry for day, entries in delivery_days.items()
                  if day in complete or not complete_estimates_only for entry in entries]
        if not values:
            continue
        paired = [(abs(error), baseline) for error, _, _, baseline in values if baseline is not None]
        premiums = [premium for day in complete
                    if (premium := one_hour_window_premium(forecasts[lead][day], actual[day])) is not None]
        result[lead] = dict(quarters=len(values), mae=mean(abs(v[0]) for v in values),
                            bias=mean(v[0] for v in values),
                            coverage=mean(v[1] for v in values), width=mean(v[2] for v in values),
                            complete_days=len(complete),
                            one_hour_premium=mean(premiums) if premiums else None,
                            paired_quarters=len(paired),
                            paired_mae=mean(v[0] for v in paired) if paired else None,
                            weekly_baseline_mae=mean(v[1] for v in paired) if paired else None)
    return result


def main():
    parser = argparse.ArgumentParser(description='Check saved Zonneplan forecast accuracy by day ahead')
    parser.add_argument('--days', type=int, default=56, help='Number of past local delivery days to check')
    args = parser.parse_args()
    if args.days < 1:
        parser.error('--days must be at least 1')
    path = DATA / 'forecast.sqlite3'
    if not path.is_file():
        parser.exit(0, 'No price database yet. Start the forecaster to collect prices.\n')
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as connection:
        report = forecast_quality(connection, days=args.days)
    if not report:
        print('No completed days with saved estimates to score yet. Published prices are excluded.')
        return
    print('All price errors and interval widths are in all-in EUR/kWh.')
    print('Lead  Quarters      MAE      Bias  Range hit  Avg width  Paired  Model MAE  Last-week MAE  1h premium')
    for lead, row in report.items():
        model = f"{row['paired_mae']:.3f}" if row['paired_quarters'] else '-'
        baseline = f"{row['weekly_baseline_mae']:.3f}" if row['paired_quarters'] else '-'
        premium = f"{row['one_hour_premium']:.3f}" if row['one_hour_premium'] is not None else '-'
        print(f"D+{lead:<2}  {row['quarters']:>7}  {row['mae']:>7.3f}  {row['bias']:>+8.3f}  {row['coverage']:>9.1%}"
              f"  {row['width']:>9.3f}  {row['paired_quarters']:>6}  {model:>9}  {baseline:>13}  {premium:>10}")
    print('Model and last-week MAE use the same paired quarters. A calibrated p10–p90 range targets 80% hits.')


if __name__ == '__main__':
    main()
