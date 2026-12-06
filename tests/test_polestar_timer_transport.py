"""Exercise the Polestar timer connection with fakes and no account access."""
import asyncio
import os
import unittest
from enum import IntEnum
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import polestar_timer_transport as transport


class Chronos(IntEnum):
    SENT = 1
    DELIVERED = 2
    SUCCESS = 3
    SYNCED = 4
    CAR_OFFLINE = 5
    REPLACED = 8


class AuthError(RuntimeError):
    pass


class MfaError(AuthError):
    pass


def clock(hour, minute, offset=60):
    return SimpleNamespace(hour=hour, minute=minute, time_zone=SimpleNamespace(offset_minutes=offset))


class TimerAsyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_read_preserves_a_disabled_overnight_timer(self):
        stored = SimpleNamespace(start=clock(23, 45), stop=clock(1, 15), activated=False)
        vehicle = SimpleNamespace(get_charge_timer=AsyncMock(return_value=SimpleNamespace(timer=stored)))
        self.assertEqual(await transport.read_timer(vehicle), transport.Timer('23:45', '01:15', 60, False))

    async def test_read_missing_or_mixed_offsets_raises(self):
        insufficient = (
            None,
            SimpleNamespace(start=clock(23, 45), stop=None, activated=False),
            SimpleNamespace(start=clock(23, 45), stop=clock(1, 15, offset=120), activated=True),
            SimpleNamespace(start=clock(23, 45), stop=clock(1, 15), activated=None),
        )
        for stored in insufficient:
            with self.subTest(stored=stored), self.assertRaises(transport.TimerConnectionError):
                vehicle = SimpleNamespace(get_charge_timer=AsyncMock(return_value=SimpleNamespace(timer=stored)))
                await transport.read_timer(vehicle)

    async def test_write_sets_both_offsets_and_distinguishes_a_replaced_write(self):
        state = SimpleNamespace(status=1, status_code=Chronos.SENT)
        vehicle = SimpleNamespace(set_charge_timer=AsyncMock(return_value=SimpleNamespace(response_status=state)))
        classes = (SimpleNamespace, SimpleNamespace, SimpleNamespace, Chronos, SimpleNamespace(SUCCESS=1))
        requested = transport.Timer('23:45', '01:15', 120, True)
        with patch.object(transport, '_timer_types', return_value=classes):
            self.assertIsNone(await transport.write_timer(vehicle, requested))
            written = vehicle.set_charge_timer.await_args.args[0]
            self.assertEqual((written.start.hour, written.start.minute, written.start.time_zone.offset_minutes),
                             (23, 45, 120))
            self.assertEqual((written.stop.hour, written.stop.minute, written.stop.time_zone.offset_minutes),
                             (1, 15, 120))
            self.assertTrue(written.activated)
            state.status_code = Chronos.REPLACED
            with self.assertRaisesRegex(transport.TimerConnectionError, 'replaced'):
                await transport.write_timer(vehicle, requested)

    async def test_write_hides_sensitive_provider_exception(self):
        vehicle = SimpleNamespace(set_charge_timer=AsyncMock(side_effect=RuntimeError('sensitive provider text')))
        classes = (SimpleNamespace, SimpleNamespace, SimpleNamespace, Chronos, SimpleNamespace(SUCCESS=1))
        with patch.object(transport, '_timer_types', return_value=classes), \
                self.assertRaisesRegex(transport.TimerConnectionError, 'did not confirm') as failure:
            await transport.write_timer(vehicle, transport.Timer('23:45', '01:15', 120, True))
        self.assertNotIn('sensitive provider text', str(failure.exception))


class TimerWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.first = SimpleNamespace(vin='A'*17)
        self.second = SimpleNamespace(vin='B'*17)
        self.client = SimpleNamespace(async_init=AsyncMock(), close=AsyncMock(),
                                      get_vehicles=AsyncMock(return_value=[self.first, self.second]))
        self.factory = Mock(return_value=self.client)
        classes = patch.object(transport, '_client_types', return_value=(self.factory, AuthError, MfaError))
        env = patch.dict(os.environ, {'POLESTAR_TIMER_EMAIL': 'fixture@example.com',
                                      'POLESTAR_TIMER_PASSWORD': 'fixture', 'POLESTAR_VIN': self.second.vin}, clear=True)
        for replacement in (classes, env):
            replacement.start()
            self.addCleanup(replacement.stop)

    def test_synchronous_flow_authenticates_once_and_selects_the_configured_vin(self):
        action = AsyncMock(return_value='confirmed')
        self.assertEqual(transport.run_with_vehicle(action), 'confirmed')
        self.client.async_init.assert_awaited_once()
        self.client.get_vehicles.assert_awaited_once()
        action.assert_awaited_once_with(self.second)
        self.client.close.assert_awaited_once()

    def test_ambiguous_account_and_unlisted_vin_do_not_call_action(self):
        action = AsyncMock()
        with patch.dict(os.environ, {'POLESTAR_VIN': ''}):
            with self.assertRaisesRegex(transport.TimerConnectionError, 'select one'):
                transport.run_with_vehicle(action)
        with patch.dict(os.environ, {'POLESTAR_TIMER_VIN': 'C'*17}):
            with self.assertRaisesRegex(transport.TimerConnectionError, 'not listed'):
                transport.run_with_vehicle(action)
        action.assert_not_awaited()

    def test_one_time_code_error_and_timeout_have_safe_messages(self):
        self.client.async_init.side_effect = MfaError('private authentication details')
        with self.assertRaisesRegex(transport.TimerConnectionError, 'one-time code') as failure:
            transport.run_with_vehicle(AsyncMock())
        self.assertNotIn('private authentication details', str(failure.exception))
        self.client.close.assert_awaited_once()
        self.client.async_init.side_effect = None

        async def never_returns(vehicle):
            await asyncio.Event().wait()

        with patch.object(transport, '_WORKFLOW_TIMEOUT', .01), \
                self.assertRaisesRegex(transport.TimerConnectionError, 'timed out'):
            transport.run_with_vehicle(never_returns)
        self.assertEqual(self.client.close.await_count, 2)
