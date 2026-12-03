"""Score complete real days against forecasts issued on the preceding local day."""
from datetime import timedelta

from common import TZ, db, local, midnight, now, quarters, stamp


def score(at=None):
    at = at or now()
    today = at.astimezone(TZ).date()
    with db() as c:
        # Score missed days after an outage, too. Never score published-price rows.
        days = {local(r[0]).date() for r in c.execute('SELECT ts FROM prices')
                if local(r[0]).date() < today}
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
            c.execute('INSERT OR REPLACE INTO scores VALUES(?,?,?,?,?)',
                      (day.isoformat(), issued, mae, len(predicted), coverage))


def accuracy(days=7, at=None):
    at = at or now()
    end = at.astimezone(TZ).date()
    with db() as c:
        rows = c.execute('SELECT mae,samples FROM scores WHERE day>=? AND day<?',
                         ((end-timedelta(days=days)).isoformat(), end.isoformat())).fetchall()
    count = sum(r['samples'] for r in rows)
    return sum(r['mae'] * r['samples'] for r in rows) / count if count else None
