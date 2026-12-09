"""Shared storage, time handling and configuration. Store UTC; display Amsterdam."""
from __future__ import annotations

import json
import logging
import os
import sqlite3
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / '.env')
# Set these before numpy / sklearn import, including under systemd.
os.environ.setdefault('OMP_NUM_THREADS', '1')
os.environ.setdefault('OPENBLAS_NUM_THREADS', '1')
TZ = ZoneInfo('Europe/Amsterdam')
UTC = timezone.utc
STEP = timedelta(minutes=15)
DAILY_FORECAST_TIME = (15, 30)
DATA = (ROOT / os.getenv('DATA_DIR', 'data')).resolve()
LOGS = (ROOT / os.getenv('LOG_DIR', 'logs')).resolve()


def now():
    return datetime.now(UTC)


def stamp(dt):
    if dt.tzinfo is None:
        raise ValueError('A timestamp must include a timezone')
    return int(dt.timestamp())


def local(ts):
    return datetime.fromtimestamp(ts, TZ)


def midnight(day):
    return datetime.combine(day, time.min, TZ).astimezone(UTC)


def day_ahead_cutoff(delivery_day):
    # The scheduled fetch and prediction share their start timestamp, including seconds.
    run_time = time(*DAILY_FORECAST_TIME, second=59)
    return stamp(datetime.combine(delivery_day - timedelta(days=1), run_time, TZ))


def quarters(day):
    # Iterate in UTC: the repeated autumn hour remains two distinct hours.
    start, end = stamp(midnight(day)), stamp(midnight(day + timedelta(days=1)))
    return list(range(start, end, 900))


def setup_logging(filename='app.log'):
    LOGS.mkdir(parents=True, exist_ok=True)
    handlers = [logging.StreamHandler(), RotatingFileHandler(
        LOGS / filename, maxBytes=2_000_000, backupCount=3, encoding='utf-8')]
    logging.basicConfig(level=logging.INFO, handlers=handlers,
                        format='%(asctime)s %(levelname)s %(name)s: %(message)s', force=True)


@contextmanager
def db(path=None):
    DATA.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path or DATA / 'forecast.sqlite3', timeout=30)
    con.row_factory = sqlite3.Row
    con.execute('PRAGMA journal_mode=WAL')
    con.execute('PRAGMA synchronous=NORMAL')
    con.execute('PRAGMA busy_timeout=30000')
    try:
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def init_db():
    from commute_learning import SCHEMA

    with db() as c:
        c.executescript('''
        CREATE TABLE IF NOT EXISTS prices(
          ts INTEGER PRIMARY KEY, price REAL NOT NULL, first_seen INTEGER NOT NULL);
        CREATE TABLE IF NOT EXISTS training_price_archive(
          ts INTEGER PRIMARY KEY, price REAL NOT NULL, imported INTEGER NOT NULL,
          source TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS external_benchmark_runs(
          day TEXT PRIMARY KEY, attempted INTEGER NOT NULL, issued INTEGER, status TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS external_benchmark_prices(
          day TEXT NOT NULL, ts INTEGER NOT NULL, market REAL NOT NULL, provider_all_in REAL NOT NULL,
          is_forecast INTEGER NOT NULL CHECK(is_forecast IN (0,1)), own_all_in REAL,
          PRIMARY KEY(day,ts));
        CREATE TABLE IF NOT EXISTS weather(
          issued INTEGER NOT NULL, ts INTEGER NOT NULL, temperature REAL, wind REAL,
          solar REAL, cloud REAL, PRIMARY KEY(issued,ts));
        CREATE INDEX IF NOT EXISTS weather_time ON weather(ts,issued);
        CREATE TABLE IF NOT EXISTS commute_weather(
          issued INTEGER NOT NULL, ts INTEGER NOT NULL, temperature REAL NOT NULL,
          outbound_headwind REAL NOT NULL, return_headwind REAL NOT NULL,
          precipitation REAL NOT NULL, PRIMARY KEY(issued,ts));
        CREATE INDEX IF NOT EXISTS commute_weather_time ON commute_weather(ts,issued);
        CREATE TABLE IF NOT EXISTS market_weather(
          issued INTEGER NOT NULL, ts INTEGER NOT NULL, dutch_solar REAL,
          north_sea_wind REAL, northern_german_wind REAL, PRIMARY KEY(issued,ts));
        CREATE TABLE IF NOT EXISTS forecasts(
          issued INTEGER NOT NULL, ts INTEGER NOT NULL, p10 REAL NOT NULL,
          p50 REAL NOT NULL, p90 REAL NOT NULL, source TEXT NOT NULL,
          PRIMARY KEY(issued,ts,source));
        CREATE INDEX IF NOT EXISTS forecast_time ON forecasts(ts,issued);
        CREATE TABLE IF NOT EXISTS scores(
          day TEXT NOT NULL, issued INTEGER NOT NULL, mae REAL NOT NULL,
          samples INTEGER NOT NULL, coverage REAL NOT NULL,
          PRIMARY KEY(day,issued));
        CREATE TABLE IF NOT EXISTS comparisons(
          issued INTEGER PRIMARY KEY, old_mae REAL, new_mae REAL,
          days INTEGER, selected TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS state(key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS outbox(
          key TEXT PRIMARY KEY, message TEXT NOT NULL, created INTEGER NOT NULL,
          expires INTEGER NOT NULL, sent INTEGER);
        CREATE TABLE IF NOT EXISTS feedback(
          notification_key TEXT PRIMARY KEY, message_id TEXT NOT NULL, expires INTEGER NOT NULL,
          checked INTEGER, thumbs_up INTEGER NOT NULL DEFAULT 0, thumbs_down INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS whatsapp_outbox(
          key TEXT PRIMARY KEY, template TEXT, variables TEXT, body TEXT,
          created INTEGER NOT NULL, expires INTEGER NOT NULL, retry_at INTEGER NOT NULL,
          sent INTEGER, provider_sid TEXT, failed INTEGER, rating INTEGER);
        CREATE TABLE IF NOT EXISTS phone_outbox(
          key TEXT PRIMARY KEY, kind TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL,
          created INTEGER NOT NULL, expires INTEGER NOT NULL, retry_at INTEGER NOT NULL,
          attempts INTEGER NOT NULL DEFAULT 0, sent INTEGER, failed INTEGER);
        ''')
        c.executescript(SCHEMA)


def get_state(key, default=None):
    with db() as c:
        row = c.execute('SELECT value FROM state WHERE key=?', (key,)).fetchone()
    return json.loads(row[0]) if row else default


def set_state(key, value):
    with db() as c:
        c.execute('INSERT OR REPLACE INTO state VALUES(?,?)', (key, json.dumps(value)))


def charge_quarters():
    value = float(os.getenv('CHARGE_HOURS', '3')) * 4
    if not value.is_integer() or not 1 <= value <= 96:
        raise ValueError('CHARGE_HOURS must be 0.25 to 24, in steps of 0.25')
    return int(value)


def notification_channel():
    value = os.getenv('NOTIFICATION_CHANNEL', 'discord').strip().lower()
    if value not in {'android', 'whatsapp', 'discord', 'off'}:
        raise ValueError('NOTIFICATION_CHANNEL must be android, whatsapp, discord, or off')
    return value
