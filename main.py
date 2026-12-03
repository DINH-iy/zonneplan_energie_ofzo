"""Headless daemon: one daily job, minute checks, bounded network timeouts."""
import argparse
import json
import logging
import signal
import threading
from datetime import datetime, timedelta

from common import TZ, db, get_state, init_db, now, set_state, setup_logging, stamp

log = logging.getLogger(__name__)
STOP = threading.Event()


def failure_tracking(status, at):
    from notify import enqueue
    day = at.astimezone(TZ).date()
    for source, success in status.items():
        state = get_state(f'fetch_health:{source}', dict(last=None, count=0))
        if success:
            state = dict(last=day.isoformat(), count=0)
        elif state['last'] != day.isoformat():
            yesterday = (day-timedelta(days=1)).isoformat()
            state = dict(last=day.isoformat(), count=state['count']+1 if state['last']==yesterday else 1)
        set_state(f'fetch_health:{source}', state)
        if state['count'] >= 3:
            enqueue(f'fetch-alert:{source}:{day}',
                    f'⚠️ {source} fetch failed on {state["count"]} consecutive days. '
                    'Forecast/charging advice may be stale. Check Pi logs and internet.',
                    at+timedelta(days=1), at)


def daily_job(at=None):
    at = at or now()
    from fetch import fetch_all
    from score import score
    from train import train
    from predict import predict
    from notify import advice_rows, daily, flush
    log.info('Starting daily fetch → score → train → predict → Discord job')
    status = fetch_all(at)
    failure_tracking(status, at)
    score(at)
    bundle = train(at)
    predict(bundle, at)
    daily(advice_rows(at), at)
    flush()
    # Regional weather is optional during outages. Track its failure streak but
    # avoid rerunning the whole job hourly when only that input is unavailable.
    complete = all(success for source, success in status.items() if source != 'market_weather')
    set_state('daily_attempt', dict(day=at.astimezone(TZ).date().isoformat(),
                                    at=stamp(at), complete=complete))
    log.info('Daily job finished; source health: %s', status)


def tick(at=None):
    at = at or now()
    dt = at.astimezone(TZ)
    day = dt.date().isoformat()
    # Run immediately on a new install; thereafter catch up after 15:30 on boot.
    previous = get_state('daily_attempt')
    due = (dt.hour, dt.minute) >= (15, 30)
    early_boot = previous and (datetime.fromtimestamp(previous['at'], TZ).hour,
                              datetime.fromtimestamp(previous['at'], TZ).minute) < (15,30)
    if previous is None or (due and (previous['day'] != day or early_boot)) or (
            previous and due and not previous['complete'] and stamp(at)-previous['at']>=3600):
        # Record the attempt first, so repeated internal errors do not hammer APIs.
        set_state('daily_attempt', dict(day=day, at=stamp(at), complete=False))
        daily_job(at)
    from notify import advice_rows, cheap_alert, flush, weekly
    rows = advice_rows(at)
    cheap_alert(rows, at)
    if dt.weekday()==6 and (dt.hour,dt.minute)>=(18,0):
        weekly(rows, at)
    # Persist a retry deadline; no writes on idle minute ticks.
    pending = get_state('last_delivery_attempt', 0)
    with db() as c:
        has_pending = c.execute('SELECT 1 FROM outbox WHERE sent IS NULL AND expires>? LIMIT 1',
                                (stamp(at),)).fetchone()
    if has_pending and stamp(at)-pending >= 300:
        set_state('last_delivery_attempt', stamp(at))
        flush(at)


def acquire_lock():
    """OS-held lock survives neither crashes nor reboots (unlike PID files)."""
    from common import DATA
    DATA.mkdir(parents=True, exist_ok=True)
    handle = (DATA / 'app.lock').open('a+b')
    try:
        import os
        if os.name == 'nt':
            import msvcrt
            handle.seek(0)
            if not handle.read(1):
                handle.write(b'0')
                handle.flush()
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        raise SystemExit('Another app instance is using this data directory')
    return handle


def main():
    parser = argparse.ArgumentParser(description='Headless NL electricity + Polestar charging advisor')
    parser.add_argument('--once', action='store_true', help='Run full daily job now and exit')
    parser.add_argument('--soc', type=float, help='Record current battery percent; no network needed')
    parser.add_argument('--trip', nargs=2, type=float, metavar=('KM', 'KWH'), help='Learn from measured trip consumption')
    parser.add_argument('--car-plan', action='store_true', help='Send updated car advice to Discord')
    parser.add_argument('--test-discord', action='store_true')
    args = parser.parse_args()
    setup_logging()
    init_db()
    # Short manual updates safely coexist with the daemon via SQLite WAL.
    if args.soc is not None:
        from car import record_soc
        record_soc(args.soc)
        print(f'Battery level saved: {args.soc:g}%')
    if args.trip:
        from car import record_trip
        record_trip(*args.trip)
        print('Measured trip saved; consumption estimate updated')
    if args.car_plan:
        from notify import advice_rows, car_message, enqueue, flush
        at = now()
        enqueue(f'car:{stamp(at)}', car_message(advice_rows(at), at), at+timedelta(hours=1), at)
        flush(at)
    if args.test_discord:
        from notify import enqueue, flush
        at = now()
        enqueue(f'test:{stamp(at)}', '⚡ Electricity advisor connected. Prices use all-in €/kWh; times Europe/Amsterdam.',
                at+timedelta(hours=1), at)
        flush(at)
    if any([args.soc is not None, args.trip, args.car_plan, args.test_discord]) and not args.once:
        return
    lock = acquire_lock()
    if args.once:
        daily_job()
        return
    for name in ['SIGTERM','SIGINT']:
        signal.signal(getattr(signal,name), lambda *_: STOP.set())
    log.info('Daemon running; daily 15:30 / weekly Sunday 18:00 Europe/Amsterdam')
    while not STOP.is_set():
        try:
            tick()
        except Exception:
            log.exception('Job failed; daemon will continue and retry')
        STOP.wait(60)
    lock.close()
    log.info('Daemon stopped')


if __name__ == '__main__':
    main()
