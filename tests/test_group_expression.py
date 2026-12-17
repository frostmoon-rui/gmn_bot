import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import group_expression as group
import tts_voice


class GroupExpressionTests(unittest.IsolatedAsyncioTestCase):
    def test_early_check_backoff(self):
        from bot_features import Features
        f = Features.__new__(Features)
        f.prefs = {"groups": {}}
        event = dict(group_id=1)
        self.assertFalse(f.early_chime(event, 4, None))
        self.assertTrue(f.early_chime(event, 5, None))
        self.assertFalse(f.early_chime(event, 6, None))

    @patch.object(group, "shareable", return_value=True)
    async def test_refresh(self, shareable):
        event = dict(group_id=1, user_id=2, _room_generation=1)
        features = SimpleNamespace(room_generation={"1": 2}, repeat_arrivals={
            "1": ("Still on?", 2, False, time.monotonic())})
        features.can_interject = lambda e, _: e["_room_generation"] == features.room_generation["1"]
        with patch("gemini_special.assess", new_callable=AsyncMock) as score:
            score.return_value = dict(same=.95, stop=.9)
            await group.refresh(features, event, None, "Games?", "Yes")
            self.assertEqual(event["_room_generation"], 1)
            score.return_value = dict(same=.95, stop=.05)
            await group.refresh(features, event, None, "Games?", "Yes")
            self.assertEqual(event["_room_generation"], 2)
            features.repeat_arrivals["1"] = ("other", 3, False, time.monotonic())
            features.room_generation["1"] = 3
            await group.refresh(features, event, None, "Games?", "Yes")
            self.assertEqual(score.await_count, 2)

    async def test_cancel_after_synthesis(self):
        with patch.object(tts_voice, "_DELIVERIES", {}), patch.object(
                tts_voice, "synthesize_voice", AsyncMock(return_value=(Mock(), "edge"))), patch.object(
                tts_voice, "send_record", AsyncMock()) as send:
            self.assertEqual(await tts_voice.emotional_reply(
                None, "group", 1, "Hooray!", "", mood="heated", valid=lambda: False), [])
            send.assert_not_awaited()

    async def test_no_paid_fallback(self):
        import gemini_special as api
        with patch.object(api, "setting", return_value=""), patch.object(api, "invoke", AsyncMock()) as paid:
            self.assertIsNone(await api.assess("A reply", criteria=group._TONE))
            paid.assert_not_awaited()
