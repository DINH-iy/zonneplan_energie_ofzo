"""Send scheduled advisor updates to the paired Android device via FCM HTTP v1."""

import argparse
import json
import logging
import os
import re
import signal
import threading
import uuid
from datetime import timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path

import requests

from common import db, get_state, init_db, notification_channel, now, setup_logging, stamp

SCOPE = 'https://www.googleapis.com/auth/firebase.messaging'
GOOGLE_TOKEN_URL = 'https://oauth2.googleapis.com/token'
DEVICE_KEY = 'phone_device_token'
NEXT_SEND_KEY = 'phone_next_fcm_send'
PREFIX = 'android:'
TITLES = {
    'daily': 'Zonneplan prices for tomorrow',
    'weekly': 'Zonneplan 7-day outlook',
    'cheap': 'Cheap charging window',
    'alert': 'Electricity forecast data issue',
    'test': 'Electricity advisor',
}
log = logging.getLogger(__name__)


class PushError(Exception):
    """FCM failure details safe for the local service log."""

    def __init__(self, *, status=None, unregistered=False, retry_after=0):
        self.status = status
        self.unregistered = unregistered
        self.retry_after = retry_after
        self.transient = status is None or status in {401, 403, 408, 429} or status >= 500
        reason = 'FCM connection or response unavailable' if status is None else f'FCM returned HTTP {status}'
        super().__init__('The paired Android token is no longer registered' if unregistered else reason)


def _wait_seconds(value, at):
    if not value:
        return 0
    try:
        return max(0, int(value))
    except ValueError:
        try:
            return max(0, stamp(parsedate_to_datetime(value)) - stamp(at))
        except (ValueError, TypeError, OverflowError):
            return 0


class FirebaseClient:
    def __init__(self, project, session):
        if not isinstance(project, str) or not re.fullmatch(r'[a-z0-9][a-z0-9-]{1,62}', project):
            raise ValueError('Set a valid Firebase project ID in FCM_PROJECT_ID or the service account file.')
        self.endpoint = f'https://fcm.googleapis.com/v1/projects/{project}/messages:send'
        self.session = session

    @classmethod
    def from_env(cls):
        # Other channels can still load notification formatters without importing Google Auth.
        from google.auth.exceptions import GoogleAuthError
        from google.auth.transport.requests import AuthorizedSession
        from google.oauth2 import service_account

        location = os.getenv('FCM_SERVICE_ACCOUNT_FILE', '').strip()
        if not location:
            raise ValueError('Set FCM_SERVICE_ACCOUNT_FILE to the Firebase service-account JSON file.')
        try:
            info = json.loads(Path(location).expanduser().read_text(encoding='utf-8'))
            if (not isinstance(info, dict) or info.get('type') != 'service_account'
                    or info.get('token_uri') != GOOGLE_TOKEN_URL):
                raise ValueError('Unsupported credential file')
            credentials = service_account.Credentials.from_service_account_info(info, scopes=(SCOPE,))
        except (OSError, ValueError, GoogleAuthError, TypeError):
            raise ValueError('The Firebase service-account file could not be loaded.') from None
        project = os.getenv('FCM_PROJECT_ID', '').strip() or credentials.project_id
        return cls(project, AuthorizedSession(credentials))

    def send(self, token, key, kind, title, body, expires, at):
        from google.auth.exceptions import GoogleAuthError

        ttl = stamp(expires) - stamp(at)
        if ttl <= 0:
            raise ValueError('The Android notification has expired.')
        payload = {'message': {'token': token,
                               'data': {'title': title, 'body': body, 'kind': kind, 'message_key': key},
                               'android': {'priority': 'high', 'ttl': f'{min(ttl, 2419200)}s'}}}
        try:
            # Do not follow redirects with credentials or include a recipient token in the URL.
            response = self.session.post(self.endpoint, json=payload, timeout=(5, 15), allow_redirects=False)
        except (requests.RequestException, GoogleAuthError):
            raise PushError() from None

        try:
            result = response.json()
        except ValueError:
            result = None
        if response.status_code == 200 and isinstance(result, dict) and isinstance(result.get('name'), str) and result['name']:
            return
        if response.status_code == 200:
            raise PushError()
        error = result.get('error', {}) if isinstance(result, dict) else {}
        details = error.get('details', []) if isinstance(error, dict) else []
        unregistered = response.status_code == 404 and (
            isinstance(details, list) and any(isinstance(item, dict) and item.get('errorCode') == 'UNREGISTERED'
                                              for item in details))
        delay = _wait_seconds(response.headers.get('Retry-After'), at)
        raise PushError(status=response.status_code, unregistered=unregistered, retry_after=delay)

    def close(self):
        self.session.close()


def message_key(key):
    return PREFIX + key


def _plain(summary):
    # Existing forecast text uses bold markers. Keep under the provider's 4 KB payload limit.
    text = summary.replace('**', '').strip()
    return text.encode('utf-8')[:3000].decode('utf-8', errors='ignore')


def queue(key, kind, summary, expires, at=None):
    """Persist an Android-only notification before starting any network work."""
    if notification_channel() != 'android':
        return
    created = stamp(at or now())
    body = _plain(summary)
    with db() as c:
        c.execute('''INSERT OR IGNORE INTO phone_outbox(key,kind,title,body,created,expires,retry_at)
                     VALUES(?,?,?,?,?,?,?)''',
                  (message_key(key), kind, TITLES[kind], body, created, stamp(expires), created))


def _remove_token(token):
    # If the app paired again while a delivery was in flight, leave its replacement intact.
    with db() as c:
        c.execute('DELETE FROM state WHERE key=? AND value=?', (DEVICE_KEY, json.dumps(token)))


def _claim(current):
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        row = c.execute('''SELECT * FROM phone_outbox WHERE key LIKE 'android:%'
                           AND sent IS NULL AND failed IS NULL AND expires>? AND retry_at<=?
                           ORDER BY created,key LIMIT 1''', (current, current)).fetchone()
        if row:
            # A stopped worker can be restarted without leaving a permanent claim.
            c.execute('UPDATE phone_outbox SET retry_at=?,attempts=attempts+1 WHERE key=?',
                      (current + 300, row['key']))
        return row


def flush(client, at=None):
    """Retry pending sends without ever forwarding them through another channel."""
    if notification_channel() != 'android':
        return 0
    current_time = at or now()
    current = stamp(current_time)
    if current < get_state(NEXT_SEND_KEY, 0):
        return 0
    token = get_state(DEVICE_KEY)
    if not isinstance(token, str) or not token.strip():
        # No successful delivery is recorded until a device is paired and FCM accepts it.
        return 0
    sent = 0
    for _ in range(5):
        row = _claim(current)
        if not row:
            break
        try:
            remaining = row['expires'] - current
            client.send(token, row['key'], row['kind'], row['title'], row['body'],
                        current_time + timedelta(seconds=remaining), current_time)
        except PushError as exc:
            if exc.unregistered:
                _remove_token(token)
                with db() as c:
                    c.execute('UPDATE phone_outbox SET retry_at=? WHERE key=?', (current, row['key']))
                log.warning('The Android device is no longer registered. Open the app to pair again.')
                break
            if exc.transient:
                delay = max(min(3600, 60 * 2 ** min(row['attempts'], 6)), exc.retry_after)
                with db() as c:
                    c.execute('UPDATE phone_outbox SET retry_at=? WHERE key=?', (current + delay, row['key']))
                    c.execute('INSERT OR REPLACE INTO state(key,value) VALUES(?,?)',
                              (NEXT_SEND_KEY, json.dumps(current + delay)))
                log.warning('%s. Android notification scheduled to retry.', exc)
                # Avoid attempting another message in the same rate-limit or outage window.
                break
            with db() as c:
                c.execute('UPDATE phone_outbox SET failed=? WHERE key=?', (current, row['key']))
            log.error('%s. Android notification was rejected.', exc)
            continue
        with db() as c:
            c.execute('UPDATE phone_outbox SET sent=? WHERE key=?', (current, row['key']))
        sent += 1
        log.info('Firebase accepted an Android %s notification', row['kind'])
    return sent


def main():
    parser = argparse.ArgumentParser(description='Send the advisor’s scheduled Android notifications')
    parser.add_argument('--send-test', action='store_true', help='Send one test to the paired Android app')
    args = parser.parse_args()
    if notification_channel() != 'android':
        parser.exit(1, 'Android notifications are disabled. Set NOTIFICATION_CHANNEL=android.\n')
    setup_logging('phone_push.log')
    init_db()
    try:
        client = FirebaseClient.from_env()
    except (ImportError, ValueError) as exc:
        message = 'Install the Python dependencies before running Android notifications.' if isinstance(exc, ImportError) else str(exc)
        parser.exit(1, message + '\n')
    try:
        if args.send_test:
            token = get_state(DEVICE_KEY)
            if not isinstance(token, str) or not token.strip():
                parser.exit(1, 'No Android device is paired. Open the advisor app and pair it first.\n')
            at = now()
            try:
                client.send(token, message_key(f'test:{uuid.uuid4().hex}'), 'test', TITLES['test'],
                            'Android notifications are connected.', at + timedelta(minutes=10), at)
            except PushError as exc:
                parser.exit(1, f'{exc}. Test notification was not accepted.\n')
            print('Firebase accepted the test notification. Check your Android phone.')
            return

        stop = threading.Event()
        for sig in (signal.SIGTERM, signal.SIGINT):
            signal.signal(sig, lambda *_: stop.set())
        log.info('Android notification worker running')
        while not stop.is_set():
            try:
                flush(client)
            except Exception as exc:
                log.error('Android notification worker will retry after %s', type(exc).__name__)
            stop.wait(30)
    finally:
        client.close()


if __name__ == '__main__':
    main()
