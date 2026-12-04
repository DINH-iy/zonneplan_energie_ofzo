"""Exercise the local WhatsApp workflow without sending or reading real messages."""
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from unittest.mock import patch

import common
from common import TZ, db, init_db, local, quarters, stamp
from whatsapp import TwilioWhatsApp, WhatsAppError
from whatsapp_service import cycle, queue


class WhatsAppTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        data = patch.object(common, 'DATA', Path(scratch.name))
        data.start()
        self.addCleanup(data.stop)
        env = patch.dict(os.environ, {'NOTIFICATION_CHANNEL': 'whatsapp', 'CHARGE_HOURS': '3'})
        env.start()
        self.addCleanup(env.stop)
        init_db()
        self.at = datetime(2026, 12, 6, 18, 0, tzinfo=TZ)
        self.client = TwilioWhatsApp('AC'+'a'*32, 'SK'+'b'*32, 'fake-secret', '+31600000000', '+31611111111',
                                     {kind: 'HX'+str(i)*32 for i, kind in enumerate(('daily','weekly','cheap','alert'))})

    def test_selected_channel_queues_templates_and_never_uses_discord(self):
        from main import failure_tracking
        from notify import cheap_alert, daily, flush, weekly
        from wa_templates import render

        rows = [dict(ts=ts, p10=.08, p50=.1, p90=.12, source='estimate')
                for d in range(1,8) for ts in quarters(self.at.date()+timedelta(days=d))]
        rows.extend(dict(ts=ts, p10=.08, p50=.1, p90=.12, source='estimate')
                    for ts in range(stamp(self.at), stamp(self.at)+12*900, 900))
        with db() as c:
            c.executemany('INSERT INTO prices VALUES(?,?,?)', [(ts, .3, ts) for d in range(1,31)
                              for ts in quarters(self.at.date()-timedelta(days=d))])
        with patch('notify.car_message', return_value='Polestar\nBattery 42%.'), patch('notify.requests.post') as discord:
            daily(rows, self.at)
            weekly(rows, self.at)
            cheap_alert(rows, self.at)
            for days_ago in (2,1,0):
                failure_tracking({'prices': False}, self.at-timedelta(days=days_ago))
            flush(self.at)
            discord.assert_not_called()
        with db() as c:
            self.assertEqual(c.execute('SELECT COUNT(*) FROM outbox').fetchone()[0], 0)
            scheduled = {r['template']: render(r['template'], json.loads(r['variables']))
                         for r in c.execute('SELECT * FROM whatsapp_outbox')}
        self.assertEqual(set(scheduled), {'daily', 'weekly', 'cheap', 'alert'})
        self.assertIn('Battery 42%', scheduled['daily'])
        self.assertIn('Sun 13', scheduled['weekly'])
        self.assertIn('7d 0/14 days', scheduled['weekly'])

    def test_owner_opt_in_and_deduplication_across_polls(self):
        from wa_templates import TEMPLATES

        queue('daily:sample', self.at, self.at+timedelta(hours=1), template='daily',
              variables=TEMPLATES['daily']['samples'])
        charge = dict(sid='SM'+'1'*32, body='charge', received=stamp(self.at))
        start = dict(sid='SM'+'2'*32, body='start', received=stamp(self.at)+30)
        stop = dict(sid='SM'+'3'*32, body='stop', received=stamp(self.at)+60)
        with patch.object(self.client, 'incoming', side_effect=[[charge], [charge,start], [charge,start,stop]]), \
             patch.object(self.client, 'send', return_value='SM'+'4'*32) as send, \
             patch('wa_commands.respond', return_value='Battery 42%') as advice:
            cycle(self.client, self.at)
            self.assertEqual([call.kwargs['template'] for call in send.call_args_list], [None])
            cycle(self.client, self.at+timedelta(seconds=30))
            self.assertEqual([call.kwargs['template'] for call in send.call_args_list], [None,None,'daily'])
            queue('daily:after-stop', self.at, self.at+timedelta(hours=1), template='daily',
                  variables=TEMPLATES['daily']['samples'])
            cycle(self.client, self.at+timedelta(seconds=60))
            self.assertEqual([call.kwargs['template'] for call in send.call_args_list], [None,None,'daily',None])
            advice.assert_called_once()

    def test_twilio_filters_out_other_senders_and_stale_messages(self):
        base = dict(sid='SM'+'1'*32, body='charge', direction='inbound', status='received',
                    date_created=format_datetime(self.at), **{'from':'whatsapp:+31611111111','to':'whatsapp:+31600000000'})
        with patch('whatsapp.requests.get') as get:
            get.return_value.status_code = 200
            get.return_value.json.return_value = {'messages': [base,
                dict(base, sid='SM'+'2'*32, **{'from': 'whatsapp:+31622222222'}),
                dict(base, sid='SM'+'3'*32, date_created=format_datetime(self.at-timedelta(hours=1)))]}
            self.assertEqual(self.client.incoming(self.at), [dict(sid=base['sid'], body='charge', received=stamp(self.at))])
            self.assertFalse(get.call_args.kwargs['allow_redirects'])

    def test_send_shape_and_safe_provider_errors(self):
        with patch('whatsapp.requests.post') as post:
            post.return_value.status_code = 201
            post.return_value.json.return_value = {'sid': 'SM'+'1'*32, 'status': 'queued'}
            self.client.send(template='alert', variables={'1':'weather','2':'3'})
            self.assertNotIn('Body', post.call_args.kwargs['data'])
            self.assertIn('ContentSid', post.call_args.kwargs['data'])
            self.client.send(body='Battery 42%')
            self.assertNotIn('ContentSid', post.call_args.kwargs['data'])
            post.return_value.status_code = 400
            post.return_value.json.return_value = {'message': 'fake-secret', 'code': 63016}
            with self.assertRaises(WhatsAppError) as error:
                self.client.send(body='Battery 42%')
            self.assertEqual(error.exception.code, 63016)
            self.assertNotIn('fake-secret', str(error.exception))

    def test_stale_battery_is_visible_without_an_unsafe_target(self):
        from wa_commands import respond

        car = {'soc': 42.0, 'updated': stamp(self.at-timedelta(hours=15)), 'source': 'Polestar', 'stale': True}
        with patch('wa_commands.vehicle', return_value=car) as telemetry, patch('wa_commands.plan') as plan:
            reply = respond('charge', self.at)
            self.assertIn('42%', reply)
            self.assertIn('out of date', reply)
            self.assertIn('send charge 42', reply.lower())
            telemetry.assert_called_once()
            plan.assert_not_called()
        with patch('wa_commands.vehicle') as telemetry, patch('wa_commands.plan', return_value={'status':'no prices'}):
            self.assertIn('Manually entered battery: 44%', respond('charge 44', self.at, stamp(self.at)))
            telemetry.assert_not_called()
