import asyncio
import unittest
from unittest.mock import AsyncMock, Mock

from bot_features import Features


class PassiveRoutes(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        f = self.f = Features.__new__(Features)
        f.last_passive, f.room_generation, f.repeat_arrivals = {}, {}, {}
        f.passive_pending = set()
        f.active = Mock(return_value=True)
        f.is_own_group_line = Mock(return_value=False)
        f.note_group_arrival(10, 1, "hello", "hello", False)
        self.event = {"group_id": 10, "_room_generation": 1}

    async def test_new_turn_and_repeat_cancel_generation(self):
        f = self.f
        self.assertTrue(f.can_interject(self.event, None))
        f.note_group_arrival(10, 2, "hello", "hello", False)
        self.assertFalse(f.can_interject({"group_id": "10"}, None))
        f.note_group_arrival(10, 2, "new", "new", True)
        send = AsyncMock()
        await f.send_passive(self.event, None, send)
        send.assert_not_awaited()
        self.assertFalse(f.last_passive)

    async def test_concurrent_delivery_and_cancellation(self):
        f = self.f
        started = asyncio.Event()

        async def hold():
            started.set()
            await asyncio.Event().wait()

        task = asyncio.create_task(f.send_passive(self.event, None, hold))
        await asyncio.wait_for(started.wait(), 1)
        try:
            self.assertFalse(f.can_interject({"group_id": "10"}, None))
            self.assertTrue(f.can_interject({"group_id": 11}, None))
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertTrue(f.can_interject(self.event, None))
        f.mark_passive(10, "random")
        self.assertFalse(f.can_interject(self.event, None))

    async def test_silenced_while_generating(self):
        learner = Mock()
        learner.social.chime_allowed.return_value = False
        send = AsyncMock()
        await self.f.send_passive(self.event, learner, send)
        send.assert_not_awaited()
