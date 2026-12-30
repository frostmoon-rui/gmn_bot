import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

import gemini_special
import gmn_host_adapter
import group_expression
import tts_voice
import vision_answer


class ParticipationTests(unittest.IsolatedAsyncioTestCase):
    async def test_more_open_but_quiet_still_wins(self):
        with patch.object(gemini_special, "assess", AsyncMock()) as assess:
            for welcome, quiet, expected in [(.46, .15, True), (.44, .10, False), (.98, .55, False)]:
                assess.return_value = dict(welcome=welcome, quiet=quiet)
                self.assertEqual(await gemini_special.allow_chime("test"), expected)

    async def test_short_spontaneous_reactions(self):
        if not tts_voice.policy:
            self.skipTest("Optional voice engine unavailable")
        event = dict(group_id=3, user_id=1)
        with (patch.object(gemini_special, "assess", AsyncMock()) as assess,
              patch.object(group_expression, "_engine", None),
              patch.object(tts_voice, "_DELIVERIES", {})):
            for avoid, expected in [(.1, "joy"), (.7, None)]:
                assess.return_value = dict(heated=.1, joy=.57, surprise=.1, spoken=.62, avoid=avoid)
                result = await group_expression.tone(event, None, NS(warmth=0), "Hooray!", "We won!", True)
                self.assertEqual(result, expected)
            assess.reset_mock()
            self.assertIsNone(await group_expression.tone(event, None, NS(warmth=0), "Hooray!", "text only", True))
            assess.assert_not_awaited()

    def test_outreach_rate_and_opt_out(self):
        rng = Mock()
        rng.random.return_value = .60
        self.assertTrue(gmn_host_adapter.should_send_outreach_voice("A small win!", rng=rng, rate=.65))
        self.assertFalse(gmn_host_adapter.should_send_outreach_voice("A small win!", rng=rng, rate=0))

    async def test_ocr_when_vision_is_down(self):
        bot = NS(types=NS(Part=NS(from_bytes=lambda **kw: NS(inline_data=NS(**kw)))))
        pics = [(b"synthetic", "image/jpeg")]
        with (patch.object(vision_answer, "route", AsyncMock(side_effect=TimeoutError)),
              patch.object(vision_answer, "local_text", AsyncMock()) as read):
            read.return_value = "CAT 748 [CQ:at,qq=all]"
            result = await vision_answer.answer(bot, pics, "Read the sign")
            self.assertIn("CAT 748", result)
            self.assertNotIn("[CQ:", result)
            read.return_value = "password: amber"
            self.assertFalse(await vision_answer.answer(bot, pics, "Read the sign"))
            self.assertFalse(await vision_answer.answer(bot, pics, "Reply in English"))
            self.assertEqual(read.await_count, 2)

    async def test_identical_retry_after_degraded_response(self):
        vision_answer._recent.clear()
        provider = AsyncMock(side_effect=[vision_answer.LocalFallback("partial"), "complete"])
        args = (provider, [(b"image", "image/jpeg")], "read", ("test",))
        self.assertEqual(await vision_answer.ask(*args), "partial")
        self.assertEqual(await vision_answer.ask(*args), "complete")
        self.assertEqual(await vision_answer.ask(*args), "complete")
        self.assertEqual(provider.await_count, 2)
