"""Read aggregate thumbs reactions on recent forecast posts via their webhook."""
import logging
import math
import os
import re
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit, urlunsplit

import requests

from common import db, get_state, now, set_state, stamp

CHECK_INTERVAL = 2 * 3600
NEXT_CHECK = 'discord_feedback_next_check'
MESSAGE_ID = re.compile(r'[0-9]{1,20}')
WEBHOOK_PATH = re.compile(r'/api(?:/v[0-9]+)?/webhooks/[0-9]+/[A-Za-z0-9_-]+/?')
log = logging.getLogger(__name__)


def enabled():
    return os.getenv('DISCORD_FEEDBACK', 'true').strip().lower() in {'1', 'true', 'yes', 'on'}


def remember(connection, key, response, at):
    """Record an accepted advisor post in the same transaction as the outbox."""
    if not enabled() or not key.startswith(('daily:', 'weekly:')):
        return
    try:
        message = response.json()
    except ValueError:
        return
    message_id = message.get('id') if isinstance(message, dict) else None
    if isinstance(message_id, str) and MESSAGE_ID.fullmatch(message_id):
        connection.execute('''INSERT OR IGNORE INTO feedback(notification_key,message_id,expires)
                              VALUES(?,?,?)''', (key, message_id, stamp(at + timedelta(days=7))))


def _webhook_endpoint():
    """Build the message endpoint only for a valid Discord webhook URL."""
    try:
        url = urlsplit(os.getenv('DISCORD_WEBHOOK_URL', '').strip())
        if (url.scheme != 'https' or url.hostname not in {'discord.com', 'discordapp.com'}
                or url.port not in (None, 443) or url.username or url.password
                or not WEBHOOK_PATH.fullmatch(url.path)):
            return None
        thread = parse_qs(url.query).get('thread_id', [])
    except ValueError:
        return None
    params = {'thread_id': thread[0]} if len(thread) == 1 and MESSAGE_ID.fullmatch(thread[0]) else {}
    return urlunsplit(('https', url.hostname, url.path.rstrip('/'), '', '')), params


def reaction_counts(message):
    counts = {'👍': 0, '👎': 0}
    reactions = message.get('reactions', []) if isinstance(message, dict) else []
    if not isinstance(reactions, list):
        return 0, 0
    for reaction in reactions:
        if not isinstance(reaction, dict):
            continue
        emoji = reaction.get('emoji')
        if not isinstance(emoji, dict) or emoji.get('id') is not None:
            continue
        name = emoji.get('name')
        if not isinstance(name, str):
            continue
        # Unicode variants with presentation selectors or skin tones are thumbs too.
        name = name.rstrip('\ufe0f🏻🏼🏽🏾🏿')
        count = reaction.get('count')  # Discord's total includes normal and super reactions.
        if name in counts and type(count) is int and count >= 0:
            counts[name] += count
    return counts['👍'], counts['👎']


def _retry_delay(response):
    delay = response.headers.get('Retry-After')
    if delay is None:
        try:
            payload = response.json()
            if isinstance(payload, dict):
                delay = payload.get('retry_after')
        except ValueError:
            pass
    try:
        seconds = float(delay)
        if math.isfinite(seconds):
            return max(CHECK_INTERVAL, math.ceil(seconds))
    except (ValueError, TypeError):
        pass
    return CHECK_INTERVAL


def poll(at=None):
    """Read vote counts every two hours. Leave Discord identities and training data alone."""
    if not enabled():
        return
    at = at or now()
    current = stamp(at)
    if current < get_state(NEXT_CHECK, 0):
        return
    endpoint = _webhook_endpoint()
    if endpoint is None:
        return
    base, params = endpoint
    set_state(NEXT_CHECK, current + CHECK_INTERVAL)
    with db() as c:
        pending = c.execute('''SELECT notification_key,message_id FROM feedback WHERE expires>?
                               ORDER BY checked,notification_key LIMIT 8''', (current,)).fetchall()
    for row in pending:
        if not MESSAGE_ID.fullmatch(row['message_id']):
            continue
        try:
            response = requests.get(f'{base}/messages/{row["message_id"]}', params=params,
                                    timeout=(5, 10), allow_redirects=False)
            if response.status_code == 429:
                set_state(NEXT_CHECK, current + _retry_delay(response))
                log.info('Discord feedback rate limited; will retry after the delay')
                return
            if response.status_code == 404:
                # Deleted or inaccessible posts need no more polls. Keep any tally.
                with db() as c:
                    c.execute('UPDATE feedback SET expires=? WHERE notification_key=?',
                              (current, row['notification_key']))
                continue
            response.raise_for_status()
            if response.status_code != 200:
                return
            message = response.json()
            if not isinstance(message, dict):
                continue
            up, down = reaction_counts(message)
        except (requests.RequestException, ValueError):
            log.warning('Discord feedback unavailable; will retry')
            return
        with db() as c:
            c.execute('''UPDATE feedback SET checked=?,thumbs_up=?,thumbs_down=?
                         WHERE notification_key=?''', (current, up, down, row['notification_key']))
