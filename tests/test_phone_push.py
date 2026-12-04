import os
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import common
import main
import notify
import phone_push


class AndroidPushTests(unittest.TestCase):
    def setUp(self):
        scratch = TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        data = patch.object(common, 'DATA', Path(scratch.name))
        data.start()
        self.addCleanup(data.stop)
        channel = patch.dict(os.environ, {'NOTIFICATION_CHANNEL': 'android', 'CHARGE_HOURS': '3',
                                          'CHEAP_PERCENTILE': '15'})
        channel.start()
        self.addCleanup(channel.stop)
        common.init_db()
        self.at = datetime(2026, 12, 6, 18, tzinfo=common.TZ)

    def test_scheduled_paths_only_queue_android_notification(self):
        past = (self.at.date() - timedelta(days=offset) for offset in range(1, 31))
        with common.db() as c:
            c.executemany('INSERT INTO prices VALUES(?,?,?)',
                          [(ts, .30, ts) for day in past for ts in common.quarters(day)])
        upcoming = [dict(ts=ts, source='published', p10=.20, p50=.20, p90=.20)
                    for ts in range(common.stamp(self.at), common.stamp(self.at)+3*3600, 900)]
        tomorrow = [dict(ts=ts, source='published', p10=.20, p50=.20, p90=.20)
                    for ts in common.quarters(self.at.date()+timedelta(days=1))]
        with patch.object(notify, 'car_message', side_effect=AssertionError('private battery in push')):
            notify.daily(tomorrow, self.at)
            notify.daily(tomorrow, self.at)
            notify.weekly(tomorrow, self.at)
            notify.cheap_alert(upcoming, self.at)
        for offset in (2, 1, 0):
            main.failure_tracking({'prices': False}, self.at-timedelta(days=offset))

        with common.db() as c:
            rows = c.execute('SELECT key,kind,body FROM phone_outbox ORDER BY kind').fetchall()
            self.assertEqual([r['kind'] for r in rows], ['alert', 'cheap', 'daily', 'weekly'])
            self.assertTrue(all(r['key'].startswith('android:') and '**' not in r['body'] for r in rows))
            self.assertEqual(c.execute('SELECT COUNT(*) FROM outbox').fetchone()[0], 0)
            self.assertEqual(c.execute('SELECT COUNT(*) FROM whatsapp_outbox').fetchone()[0], 0)

    def test_delivery_waits_for_pairing_and_does_not_repeat(self):
        phone_push.queue('daily:sample', 'daily', 'Your price update', self.at+timedelta(hours=1), self.at)
        client = Mock()
        self.assertEqual(phone_push.flush(client, self.at), 0)
        client.send.assert_not_called()
        with common.db() as c:
            self.assertIsNone(c.execute('SELECT sent FROM phone_outbox').fetchone()[0])
        common.set_state(phone_push.DEVICE_KEY, 'paired-token')
        self.assertEqual(phone_push.flush(client, self.at), 1)
        self.assertEqual(phone_push.flush(client, self.at), 0)
        client.send.assert_called_once()
        self.assertEqual(client.send.call_args.args[1], 'android:daily:sample')

    def test_rate_limit_applies_to_the_queue_until_retry_window(self):
        for key in ('first', 'second'):
            phone_push.queue(key, 'daily', 'Price update', self.at+timedelta(hours=1), self.at)
        common.set_state(phone_push.DEVICE_KEY, 'paired-token')
        client = Mock()
        client.send.side_effect = [phone_push.PushError(status=429, retry_after=120), None, None]
        self.assertEqual(phone_push.flush(client, self.at), 0)
        self.assertEqual(phone_push.flush(client, self.at+timedelta(seconds=119)), 0)
        self.assertEqual(client.send.call_count, 1)
        self.assertEqual(phone_push.flush(client, self.at+timedelta(seconds=120)), 2)

    def test_unregistered_response_keeps_a_concurrent_replacement(self):
        phone_push.queue('daily:sample', 'daily', 'Price update', self.at+timedelta(hours=1), self.at)
        common.set_state(phone_push.DEVICE_KEY, 'old-token')
        client = Mock()

        def re_pair(*args):
            common.set_state(phone_push.DEVICE_KEY, 'replacement-token')
            raise phone_push.PushError(status=404, unregistered=True)

        client.send.side_effect = re_pair
        self.assertEqual(phone_push.flush(client, self.at), 0)
        self.assertEqual(common.get_state(phone_push.DEVICE_KEY), 'replacement-token')

    def test_fcm_send_uses_a_data_only_message_with_the_right_ttl(self):
        session = Mock()
        session.post.return_value.status_code = 200
        session.post.return_value.json.return_value = {'name': 'projects/sample/messages/23'}
        client = phone_push.FirebaseClient('sample', session)
        client.send('paired-token', 'android:cheap:1', 'cheap', 'Cheap charging window',
                    'Available for 40 minutes', self.at+timedelta(minutes=40), self.at)
        self.assertEqual(session.post.call_args.args[0], 'https://fcm.googleapis.com/v1/projects/sample/messages:send')
        options = session.post.call_args.kwargs
        self.assertFalse(options['allow_redirects'])
        message = options['json']['message']
        self.assertNotIn('notification', message)
        self.assertEqual(message['data'], {'title': 'Cheap charging window', 'body': 'Available for 40 minutes',
                                           'kind': 'cheap', 'message_key': 'android:cheap:1'})
        self.assertEqual(message['android']['ttl'], '2400s')
