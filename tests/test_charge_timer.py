import asyncio
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

import charge_timer
import common
from common import TZ, get_state, init_db, stamp
from polestar_timer_transport import Timer, TimerConnectionError


class ChargeTimerTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        patcher = patch.object(common, 'DATA', Path(scratch.name))
        patcher.start()
        self.addCleanup(patcher.stop)
        init_db()
        self.at = datetime(2026, 12, 5, 21, 30, tzinfo=TZ)
        self.start = datetime(2026, 12, 6, 1, 45, tzinfo=TZ)
        self.end = datetime(2026, 12, 6, 8, 15, tzinfo=TZ)
        self.desired = Timer(start='01:45', end='08:15', offset_minutes=60, enabled=True)
        self.prior = Timer(start='02:00', end='05:00', offset_minutes=60, enabled=False)
        self.vehicle = object()

    def call_with_vehicle(self, action):
        return asyncio.run(action(self.vehicle))

    def test_only_next_occurrence_outside_an_active_interval_can_be_encoded(self):
        self.assertEqual(charge_timer.encode_window(self.start, self.end, self.at), self.desired)
        day = timedelta(days=1)
        with self.assertRaisesRegex(ValueError, 'earlier day'):
            charge_timer.encode_window(self.start + day, self.end + day, self.at)
        current = self.start - day + timedelta(hours=1)
        with self.assertRaisesRegex(ValueError, 'immediately'):
            charge_timer.encode_window(self.start, self.end, current)

    def test_window_crossing_midnight_is_representable_but_clock_change_is_not(self):
        start = self.at.replace(hour=23, minute=0)
        self.assertEqual(charge_timer.encode_window(start, self.end, self.at),
                         Timer(start='23:00', end='08:15', offset_minutes=60, enabled=True))
        start = datetime(2027, 3, 27, 23, tzinfo=TZ)
        with self.assertRaisesRegex(ValueError, 'clock change'):
            charge_timer.encode_window(start, start + timedelta(hours=6), start - timedelta(hours=1))

    def test_apply_requires_readback_and_restores_prior_timer(self):
        read = AsyncMock(side_effect=[self.prior, self.desired, self.desired, self.prior])
        write = AsyncMock()
        with (
            patch.object(charge_timer, 'configured', return_value=True),
            patch.object(charge_timer, 'run_with_vehicle', side_effect=self.call_with_vehicle),
            patch.object(charge_timer, 'READBACK_DELAYS', (0,)),
            patch.object(charge_timer, 'read_timer', read),
            patch.object(charge_timer, 'write_timer', write),
        ):
            result = charge_timer.apply_window(self.start, self.end, self.at)
            self.assertEqual(result['status'], 'verified')
            self.assertTrue(get_state(charge_timer.STATE_KEY)['verified'])
            self.assertEqual(get_state(charge_timer.STATE_KEY)['end'], stamp(self.end))
            charge_timer.restore_due(self.end - timedelta(seconds=1))
            self.assertEqual(write.await_count, 1)
            charge_timer.restore_due(self.end)
        self.assertEqual([call.args for call in write.await_args_list],
                         [(self.vehicle, self.desired), (self.vehicle, self.prior)])
        self.assertIsNone(get_state(charge_timer.STATE_KEY))

    def test_existing_enabled_timer_is_not_overwritten(self):
        other = Timer(start='22:00', end='05:00', offset_minutes=60, enabled=True)
        with (
            patch.object(charge_timer, 'configured', return_value=True),
            patch.object(charge_timer, 'run_with_vehicle', side_effect=self.call_with_vehicle),
            patch.object(charge_timer, 'read_timer', AsyncMock(return_value=other)),
            patch.object(charge_timer, 'write_timer', AsyncMock()) as write,
        ):
            result = charge_timer.apply_window(self.start, self.end, self.at)
        self.assertEqual(result['status'], 'conflict')
        write.assert_not_awaited()

    def test_unconfirmed_write_is_retained_and_not_sent_twice(self):
        write = AsyncMock(side_effect=TimerConnectionError('Could not confirm write.'))
        with (
            patch.object(charge_timer, 'configured', return_value=True),
            patch.object(charge_timer, 'run_with_vehicle', side_effect=self.call_with_vehicle),
            patch.object(charge_timer, 'READBACK_DELAYS', (0,)),
            patch.object(charge_timer, 'read_timer', AsyncMock(return_value=self.prior)),
            patch.object(charge_timer, 'write_timer', write),
        ):
            result = charge_timer.apply_window(self.start, self.end, self.at)
            duplicate = charge_timer.apply_window(self.start, self.end, self.at)
        self.assertEqual(result['status'], 'unverified')
        self.assertEqual(duplicate['status'], 'unverified')
        self.assertFalse(get_state(charge_timer.STATE_KEY)['verified'])
        write.assert_awaited_once()

    def test_timer_changed_in_official_app_is_not_restored_over(self):
        changed = Timer(start='10:00', end='13:00', offset_minutes=60, enabled=True)
        with (
            patch.object(charge_timer, 'configured', return_value=True),
            patch.object(charge_timer, 'run_with_vehicle', side_effect=self.call_with_vehicle),
            patch.object(charge_timer, 'READBACK_DELAYS', (0,)),
            patch.object(charge_timer, 'read_timer', AsyncMock(side_effect=[self.prior, self.desired, changed, changed])),
            patch.object(charge_timer, 'write_timer', AsyncMock()) as write,
        ):
            charge_timer.apply_window(self.start, self.end, self.at)
            charge_timer.restore_due(self.end)
        write.assert_awaited_once_with(self.vehicle, self.desired)
        self.assertIsNone(get_state(charge_timer.STATE_KEY))
