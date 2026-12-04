"""Poll a private WhatsApp conversation and drain its durable outbound queue."""
import argparse
import json
import logging
import signal
import threading
from datetime import timedelta

from common import db, get_state, init_db, notification_channel, now, setup_logging, stamp
from whatsapp import TwilioWhatsApp, WhatsAppError

log = logging.getLogger(__name__)
POLL_SECONDS = 30


def queue(key, at, expires, *, template=None, variables=None, body=None, connection=None):
    """Store either an approved template or a reply to an incoming message."""
    if (template is None) == (body is None):
        raise ValueError('A WhatsApp notification needs exactly one template or reply body')
    if template is not None:
        from wa_templates import render

        render(template, variables)
    if body is not None and len(body) > 1600:
        body = body[:1599].rstrip() + '…'
    args = (key, template, json.dumps(variables) if variables is not None else None,
            body, stamp(at), stamp(expires), stamp(at))
    statement = '''INSERT OR IGNORE INTO whatsapp_outbox
                   (key,template,variables,body,created,expires,retry_at) VALUES(?,?,?,?,?,?,?)'''
    if connection is not None:
        connection.execute(statement, args)
    else:
        with db() as c:
            c.execute(statement, args)


def queue_reply(client, message, at):
    from wa_commands import respond

    key = f"reply:{message['sid']}"
    with db() as c:
        if c.execute('SELECT 1 FROM whatsapp_outbox WHERE key=?', (key,)).fetchone():
            return False
    body = message['body']
    command = ' '.join(body.casefold().split())
    expires = at+timedelta(minutes=30)
    if command in {'start', 'stop'}:
        subscribed = command == 'start'
        with db() as c:
            c.execute('INSERT OR REPLACE INTO state VALUES(?,?)', (client.subscription_key, json.dumps(subscribed)))
            if not subscribed:
                # Do not replay scheduled messages queued before the user opted out.
                c.execute('UPDATE whatsapp_outbox SET failed=? WHERE sent IS NULL AND template IS NOT NULL',
                          (stamp(at),))
            reply = ('Weekly and daily updates and price alerts are enabled. Send charge for a charging plan.'
                     if subscribed else 'Scheduled updates and price alerts are paused. Send start to resume.')
            queue(key, at, expires, body=reply, connection=c)
        return True
    vote = {'helpful': 1, 'not helpful': -1, 'unhelpful': -1, '👍': 1, '👎': -1}.get(command)
    if vote is None:
        try:
            reply = respond(body, at, received=message['received'])
        except Exception:
            log.exception('Could not build WhatsApp reply')
            reply = 'The charging advisor could not read its data right now. Try again shortly.'
        queue(key, at, expires, body=reply)
        return True

    with db() as c:
        # A vote refers to the latest daily/weekly update accepted before the user replied.
        forecast = c.execute('''SELECT key FROM whatsapp_outbox WHERE template IN ('daily','weekly')
                                AND sent<=? AND sent>=? ORDER BY sent DESC LIMIT 1''',
                             (message['received'], message['received']-7*86400)).fetchone()
        if forecast:
            c.execute('UPDATE whatsapp_outbox SET rating=? WHERE key=?', (vote, forecast['key']))
        reply = ('Saved your rating for the most recent forecast.' if forecast else
                 'There is no recent scheduled forecast to rate yet.')
        queue(key, at, expires, body=reply, connection=c)
    return True


def deliver(client, at):
    current = stamp(at)
    subscribed = get_state(client.subscription_key, False)
    with db() as c:
        pending = c.execute('''SELECT * FROM whatsapp_outbox
                             WHERE sent IS NULL AND failed IS NULL AND retry_at<=? AND expires>?
                               AND (template IS NULL OR ?)
                             ORDER BY (template IS NULL) DESC, created LIMIT 5''',
                            (current, current, subscribed)).fetchall()
    for row in pending:
        try:
            sid = client.send(body=row['body'], template=row['template'],
                              variables=json.loads(row['variables']) if row['variables'] else None)
        except WhatsAppError as exc:
            # Invalid message/template requests do not block later valid messages.
            permanent = exc.status is not None and 400 <= exc.status < 500 and exc.status not in (401, 403, 429)
            with db() as c:
                if permanent:
                    c.execute('UPDATE whatsapp_outbox SET failed=? WHERE key=?', (current, row['key']))
                else:
                    c.execute('UPDATE whatsapp_outbox SET retry_at=? WHERE key=?', (current+300, row['key']))
            log.warning('WhatsApp %s %s: %s', row['template'] or 'reply',
                        'rejected' if permanent else 'will retry', exc)
            if not permanent:
                break
        else:
            with db() as c:
                c.execute('UPDATE whatsapp_outbox SET sent=?,provider_sid=? WHERE key=?',
                          (current, sid, row['key']))
            log.info('WhatsApp accepted %s', row['template'] or 'reply')


def cycle(client, at):
    try:
        incoming = client.incoming(at)
    except WhatsAppError as exc:
        log.warning('Could not check WhatsApp messages: %s', exc)
        incoming = []
    handled = 0
    for message in incoming:
        handled += queue_reply(client, message, at)
        if handled == 5:
            break
    deliver(client, at)


def main():
    parser = argparse.ArgumentParser(description='Send and receive the advisor’s WhatsApp messages')
    parser.add_argument('--check-config', action='store_true', help='Check settings and read access without sending')
    parser.add_argument('--templates', action='store_true', help='Show the four template bodies and sample values')
    args = parser.parse_args()
    if args.templates:
        from wa_templates import TEMPLATES

        for kind, template in TEMPLATES.items():
            print(f"{template['name']} → WHATSAPP_{kind.upper()}_CONTENT_SID")
            print(template['body'])
            for number, sample in template['samples'].items():
                print(f'  Sample {number}: {sample}')
            print()
        return
    setup_logging('whatsapp.log')
    if notification_channel() != 'whatsapp':
        raise SystemExit('Set NOTIFICATION_CHANNEL=whatsapp in .env to enable this service.')
    try:
        client = TwilioWhatsApp.from_env()
        client.require_templates()
        if args.check_config:
            client.incoming()
    except WhatsAppError as exc:
        raise SystemExit(str(exc)) from None
    if args.check_config:
        print('WhatsApp config and Twilio read access verified. Check the template approvals in Twilio.')
        return
    init_db()
    stop = threading.Event()
    for name in ('SIGTERM', 'SIGINT'):
        signal.signal(getattr(signal, name), lambda *_: stop.set())
    log.info('WhatsApp advisor ready. Checking for requests every %s seconds.', POLL_SECONDS)
    while not stop.is_set():
        try:
            cycle(client, now())
        except Exception:
            log.exception('WhatsApp message processing failed; will retry')
        stop.wait(POLL_SECONDS)


if __name__ == '__main__':
    main()
