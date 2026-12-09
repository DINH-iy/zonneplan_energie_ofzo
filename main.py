"""Headless daemon: one daily job, minute checks, bounded network timeouts."""
import argparse
import logging
import signal
import threading
from datetime import datetime, timedelta

from common import (DAILY_FORECAST_TIME, TZ, db, get_state, init_db, local, notification_channel, now,
                    set_state, setup_logging, stamp)

log = logging.getLogger(__name__)
STOP = threading.Event()


def failure_tracking(status, at):
    from notify import enqueue
    day = at.astimezone(TZ).date()
    channel = notification_channel()
    for source, success in status.items():
        state = get_state(f'fetch_health:{source}', dict(last=None, count=0))
        if success:
            state = dict(last=day.isoformat(), count=0)
        elif state['last'] != day.isoformat():
            yesterday = (day-timedelta(days=1)).isoformat()
            state = dict(last=day.isoformat(), count=state['count']+1 if state['last']==yesterday else 1)
        set_state(f'fetch_health:{source}', state)
        if state['count'] >= 3:
            key = f'fetch-alert:{source}:{day}'
            expires = at+timedelta(days=1)
            if channel == 'whatsapp':
                from wa_templates import alert_variables
                from whatsapp_service import queue

                queue(key, at, expires, template='alert', variables=alert_variables(source, state['count']))
            elif channel in {'android', 'discord'}:
                message = (f'**Data fetch issue**\n{source} fetch failed on {state["count"]} consecutive days. '
                           'Forecast/charging advice may be stale. Check Pi logs and internet.')
                if channel == 'android':
                    from phone_push import queue

                    queue(key, 'alert', message, expires, at)
                else:
                    enqueue(key, message, expires, at)


def daily_job(at=None, *, summarize=True):
    at = at or now()
    from fetch import fetch_all
    from score import score
    from train import train
    from predict import predict
    from notify import advice_rows, daily, flush
    log.info('Starting daily fetch → score → train → predict job')
    status = fetch_all(at)
    failure_tracking(status, at)
    score(at)
    bundle = train(at)
    predict(bundle, at)
    if summarize:
        if notification_channel() == 'android':
            # Refresh the private measurement before the phone receives the public price summary.
            # The daily report should still go out when the optional Polestar service is down.
            try:
                from car import vehicle

                vehicle()
            except Exception as exc:
                log.warning('Could not update the phone battery reading (%s)', type(exc).__name__)
        daily(advice_rows(at), at)
    flush()
    # Optional weather feeds fall back without rerunning the daily job hourly.
    complete = all(success for source, success in status.items()
                   if source not in {'market_weather', 'commute_weather'})
    set_state('daily_attempt', dict(day=at.astimezone(TZ).date().isoformat(),
                                    at=stamp(at), complete=complete))
    log.info('Daily job finished; source health: %s', status)


def tick(at=None):
    at = at or now()
    dt = at.astimezone(TZ)
    day = dt.date().isoformat()
    from commute_learning import can_poll, poll as poll_commute

    if can_poll():
        try:
            from car import commute_configuration, commute_estimates, number, vehicle

            poll_commute(at, commute_configuration(), battery_kwh=number('CAR_USABLE_KWH', 75),
                         commute_estimates=lambda day, config, cutoff: commute_estimates(
                             day, config, cutoff, require_route=True),
                         read_vehicle=lambda: vehicle(at, polestar_only=True))
        except Exception:
            log.exception('Could not update Polestar commute learning')
    # Run immediately on a new install; thereafter catch up after 15:30 on boot.
    previous = get_state('daily_attempt')
    due = (dt.hour, dt.minute) >= DAILY_FORECAST_TIME
    early_boot = previous and (datetime.fromtimestamp(previous['at'], TZ).hour,
                              datetime.fromtimestamp(previous['at'], TZ).minute) < DAILY_FORECAST_TIME
    if previous is None or (due and (previous['day'] != day or early_boot)) or (
            previous and due and not previous['complete'] and stamp(at)-previous['at']>=3600):
        # Record the attempt first, so repeated internal errors do not hammer APIs.
        set_state('daily_attempt', dict(day=day, at=stamp(at), complete=False))
        daily_job(at, summarize=due)
    # Compare before day-ahead publication when possible. Basis usually covers tomorrow,
    # and a late catch-up would only compare its published rates with our estimates.
    if (11, 30) <= (dt.hour, dt.minute) < (12, 0):
        from external_benchmark import fetch_benchmark
        from predict import benchmark_prices

        fetch_benchmark(at, own_prices=benchmark_prices)
    from notify import advice_rows, cheap_alert, flush, weekly
    rows = advice_rows(at)
    cheap_alert(rows, at)
    if dt.weekday()==6 and (dt.hour,dt.minute)>=(18,0):
        weekly(rows, at)
    if notification_channel() != 'discord':
        return
    # Persist a retry deadline; no writes on idle minute ticks.
    pending = get_state('last_delivery_attempt', 0)
    with db() as c:
        has_pending = c.execute('SELECT 1 FROM outbox WHERE sent IS NULL AND expires>? LIMIT 1',
                                (stamp(at),)).fetchone()
    if has_pending and stamp(at)-pending >= 300:
        set_state('last_delivery_attempt', stamp(at))
        flush(at)
    # Feedback collection is optional and cannot prevent forecast delivery.
    from feedback import poll
    try:
        poll(at)
    except Exception:
        log.exception('Could not update Discord reaction totals')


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


def show_car_status():
    from car import vehicle

    car = vehicle()
    if car is None:
        raise SystemExit('No battery reading available. Check the car credentials or enter a reading with --soc.')
    measured = local(car['updated'])
    freshness = 'stale' if car['stale'] else 'within configured age limit'
    print(f"Battery {car['soc']:.1f}% ({car['source']}, measured {measured:%d %b %H:%M %Z}, {freshness})")
    for key, label, unit in [('charging', 'Charge status', ''), ('range_km', 'Reported range', ' km'),
                             ('minutes_to_full', 'Reported time to full', ' min')]:
        if car.get(key) is not None:
            print(f'{label}: {car[key]}{unit}')


def main():
    parser = argparse.ArgumentParser(description='Headless NL electricity + Polestar charging advisor')
    parser.add_argument('--once', action='store_true', help='Run full daily job now and exit')
    parser.add_argument('--soc', type=float, help='Record current battery percent; no network needed')
    parser.add_argument('--trip', nargs=2, type=float, metavar=('KM', 'KWH'), help='Learn from measured trip consumption')
    parser.add_argument('--car-plan', action='store_true', help='Show the current plan (send it if using Discord)')
    parser.add_argument('--car-status', action='store_true', help='Read and display the latest battery status')
    parser.add_argument('--daily-preview', action='store_true', help='Display the daily summary without posting')
    parser.add_argument('--weekly-preview', action='store_true', help='Display the weekly summary without posting')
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
    if args.car_status:
        show_car_status()
    if args.daily_preview or args.weekly_preview:
        from notify import advice_rows, format_daily, format_weekly

        at = now()
        rows = advice_rows(at)
        if args.daily_preview:
            print(format_daily(rows, at))
        if args.weekly_preview:
            print(format_weekly(rows, at))
    if args.car_plan:
        from notify import advice_rows, car_message, enqueue, flush
        at = now()
        message = car_message(advice_rows(at), at)
        if notification_channel() == 'discord':
            enqueue(f'car:{stamp(at)}', message, at+timedelta(hours=1), at)
            flush(at)
        else:
            print(message.replace('**', ''))
    if args.test_discord:
        if notification_channel() != 'discord':
            parser.exit(1, 'Discord is disabled. Check the setup instructions for your selected channel.\n')
        from notify import enqueue, flush
        at = now()
        enqueue(f'test:{stamp(at)}', 'Electricity advisor connected. Prices are all-in €/kWh. Times are Europe/Amsterdam.',
                at+timedelta(hours=1), at)
        flush(at)
    if any([args.soc is not None, args.trip, args.car_plan, args.car_status, args.daily_preview,
            args.weekly_preview, args.test_discord]) and not args.once:
        return
    lock = acquire_lock()
    if args.once:
        at = now()
        dt = at.astimezone(TZ)
        daily_job(at, summarize=(dt.hour, dt.minute) >= DAILY_FORECAST_TIME)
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
