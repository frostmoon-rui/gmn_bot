import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch
from tempfile import TemporaryDirectory
from pathlib import Path
from gemini_route import GeminiRoute, HYDROGEN, NEON
from paid_gemini import reserve_paid_call


class Routing(unittest.IsolatedAsyncioTestCase):
    async def test_budget(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'usage.db'
            self.assertTrue(reserve_paid_call(path, 16, cost=15, review=True))
            self.assertFalse(reserve_paid_call(path, 16, cost=15))
            self.assertTrue(reserve_paid_call(path, 16))
            self.assertFalse(reserve_paid_call(path, 16))

    async def test_paid_fallback_keeps_authorship_and_reports_actual_provider(self):
        primary = AsyncMock(side_effect=RuntimeError())
        route = GeminiRoute(NS(aio=NS(models=NS(generate_content=primary))), NS())
        current = 'CURRENT {"speaker":"b","quote":{"author":"a","text":"first"}}'
        result = NS(text='answer', candidates=[])
        with patch('paid_gemini.generate_paid', AsyncMock(return_value=result)) as paid:
            reply = await route.generate_content(model=NEON, contents=['x' * 25000, current])
        self.assertEqual(paid.call_args.args[2], current)
        self.assertEqual(reply.provider, 'paid-hydrogen')
        self.assertEqual(reply.text, result.text)
        self.assertIs(reply.candidates, result.candidates)

    async def test_models_and_order(self):
        primary = AsyncMock(side_effect=RuntimeError())
        bot = NS(call_mimo_direct_question=AsyncMock(return_value='ok'))
        route = GeminiRoute(NS(aio=NS(models=NS(generate_content=primary))), bot)
        with patch('paid_gemini.generate_paid', AsyncMock(side_effect=RuntimeError())) as paid:
            for name in ['gemini-4-carbon','gemini-4-argon','gemini-3.8-flash']:
                with self.assertRaises(ValueError):
                    await route.generate_content(model=name, contents='question')
            primary.assert_not_called()
            paid.assert_not_called()
            reply = await route.generate_content(model=NEON, contents='question')
            self.assertEqual(reply.text, 'ok')
            self.assertEqual(reply.provider, 'mimo')
            self.assertEqual(paid.call_args.args[1], HYDROGEN)
            bot.call_mimo_direct_question.assert_awaited_once()

    def test_weather_claim_is_cross_group_and_retryable(self):
        from time_interactions import claim_weather, release_weather
        self.assertTrue(claim_weather(7, {}, 'today'))
        self.assertFalse(claim_weather('7', {}, 'today'))
        release_weather(7, 'today')
        self.assertTrue(claim_weather(7, {}, 'today'))
        release_weather(7, 'today')
        self.assertFalse(claim_weather(7, {'last_greet_by_group': {'20':'today'}}, 'today'))
        self.assertFalse(claim_weather(7, {'last_greet_date':'today'}, 'today'))
        self.assertTrue(claim_weather(7, {'last_greet_date':'today'}, 'tomorrow'))
        release_weather(7, 'tomorrow')

    def test_sent_and_prevented_are_distinct(self):
        from time_interactions import note_forecast, claim_weather, _weather_sent
        with patch.dict(_weather_sent, clear=True):
            self.assertEqual(note_forecast(8, 'today', False), 'render failed')
            self.assertEqual(note_forecast(8, 'today', True), 'dispatched')
            self.assertFalse(claim_weather(8, {}, 'today'))
            self.assertEqual(note_forecast(8, 'today', True), 'duplicate dispatch')

    def test_failure_notice_clears_after_success(self):
        from gemini_route import announce_failure
        self.assertTrue(announce_failure('abc', True, 10))
        self.assertFalse(announce_failure('abc', True, 120))
        self.assertTrue(announce_failure('abc', True, 191))
        self.assertFalse(announce_failure('abc', False, 192))
        self.assertTrue(announce_failure('abc', True, 193))

    async def test_long_history_keeps_latest_for_fallback(self):
        primary = AsyncMock(side_effect=TimeoutError())
        route = GeminiRoute(NS(aio=NS(models=NS(generate_content=primary))), NS())
        with patch('paid_gemini.generate_paid', AsyncMock(return_value=NS(text='ok'))) as paid:
            await route.generate_content(model=HYDROGEN, contents=['a'*24001, 'latest'])
            self.assertEqual(paid.call_args.args[2], 'latest')
