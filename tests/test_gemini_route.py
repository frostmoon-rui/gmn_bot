import asyncio
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch
from tempfile import TemporaryDirectory
from pathlib import Path
from gemini_route import GeminiRoute, HELIUM, HYDROGEN, NEON
from paid_gemini import PaidBudgetExhausted, reserve_paid_call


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
        self.assertEqual(reply.provider, 'paid-helium')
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
            self.assertEqual([c.args[1] for c in paid.await_args_list], [HELIUM, HYDROGEN])
            bot.call_mimo_direct_question.assert_awaited_once()

    async def test_chat_priority_free_helium_free_hydrogen_paid_helium_paid_hydrogen(self):
        primary = AsyncMock(side_effect=[Busy(), Busy()])
        bot = NS(call_mimo_direct_question=AsyncMock(return_value='mimo'))
        route = GeminiRoute(NS(aio=NS(models=NS(generate_content=primary))), bot)
        with patch('paid_gemini.generate_paid', AsyncMock(side_effect=[TimeoutError(), NS(text='paid-h')])) as paid:
            reply = await route.generate_content(model=HELIUM, contents='hi')
        self.assertEqual([c.kwargs['model'] for c in primary.await_args_list], [HELIUM, HYDROGEN])
        self.assertEqual([c.args[1] for c in paid.await_args_list], [HELIUM, HYDROGEN])
        self.assertEqual(reply.provider, 'paid-hydrogen')
        self.assertEqual(reply.text, 'paid-h')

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


class Busy(RuntimeError):
    code = 503


class FailoverTests(unittest.IsolatedAsyncioTestCase):
    def route(self, *results):
        self.raw = AsyncMock(side_effect=results)
        self.bot = NS(FREE_FLASH_MODELS=('gemini-4-carbon', 'gemini-3.7-flash',
                                        'gemini-3.6-flash', 'gemini-3.5-flash-lite'),
                      call_mimo_direct_question=AsyncMock(return_value='last'))
        return GeminiRoute(NS(aio=NS(models=NS(generate_content=self.raw))), self.bot)

    async def test_503_paid_exhausted_flash_then_hydrogen_recovers(self):
        route = self.route(ValueError(), Busy(), NS(text='reserve'), NS(text='back'))
        config = {'http_options': {'timeout': 15000}}
        with patch('paid_gemini.generate_paid', side_effect=PaidBudgetExhausted('budget')) as paid:
            fallback = await route.generate_content(model=HELIUM, contents='question', config=config)
            self.assertEqual(fallback.provider, 'gemini-3.6-flash')
            result = await route.generate_content(model=HELIUM, contents='next')
            self.assertEqual(result.text, 'back')
            paid.assert_awaited_once()
        self.assertEqual([c.kwargs['model'] for c in self.raw.await_args_list],
                         [HELIUM, HYDROGEN, 'gemini-3.6-flash', HELIUM])
        self.assertEqual(config, {'http_options': {'timeout': 15000}})
        self.assertEqual(self.raw.await_args_list[0].kwargs['config']['http_options']['retry_options']['attempts'], 1)
        self.bot.call_mimo_direct_question.assert_not_called()

    async def test_paid_timeout_flash_validation_and_mimo(self):
        route = self.route(TimeoutError(), TimeoutError(), NS(text='bad json'))
        self.bot.call_mimo_direct_question.return_value = '{"ok":true}'
        with patch('paid_gemini.generate_paid', side_effect=TimeoutError()):
            result = await route.generate_content(model=HELIUM, contents='test',
                                                  config={'response_mime_type':'application/json'})
        self.assertEqual(result.provider, 'mimo')

    async def test_media_keeps_bytes_without_paid_text_request(self):
        payload = [NS(inline_data=b'photo'), 'caption']
        route = self.route(Busy(), Busy(), NS(text='caption'))
        with patch('paid_gemini.generate_paid') as paid:
            result = await route.generate_content(model=HELIUM, contents=payload)
        self.assertEqual(result.text, 'caption')
        self.assertIs(self.raw.await_args.kwargs['contents'], payload)
        paid.assert_not_called()

    async def test_short_backoff_and_recovery_no_replay(self):
        route = self.route(Busy(), Busy(), NS(text='back'))
        with patch('paid_gemini.generate_paid', return_value=NS(text='ok')), patch('gemini_route.time', NS(monotonic=lambda: 1)):
            for _ in range(3):
                await route.generate_content(model=HELIUM, contents='test')
        self.assertEqual(self.raw.await_count, 2)
        with patch('gemini_route.time', NS(monotonic=lambda: 47)):
            self.assertEqual((await route.generate_content(model=HELIUM, contents='next')).text, 'back')

    async def test_block_and_cancellation_do_not_retry(self):
        blocked = NS(text='', candidates=[NS(finish_reason='SAFETY')])
        import asyncio
        route = self.route(blocked, asyncio.CancelledError())
        with patch('paid_gemini.generate_paid') as paid:
            self.assertIs(await route.generate_content(model=HELIUM, contents='test'), blocked)
            with self.assertRaises(asyncio.CancelledError):
                await route.generate_content(model=HELIUM, contents='test')
            paid.assert_not_called()

    async def test_research_reserve_uses_primary_key(self):
        from gemini_research import generate_research
        route = self.route(Busy(), NS(text='plan'))
        self.bot.client = route
        self.bot.RESEARCH_PAID_ENABLED = True
        self.bot.gemini_content_config = lambda **kwargs: kwargs
        with patch('paid_gemini.generate_paid', side_effect=PaidBudgetExhausted('budget')) as paid:
            self.assertEqual(await generate_research(self.bot, 'test', purpose='research-plan'), 'plan')
            paid.assert_awaited_once()
        self.assertEqual(self.raw.await_args.kwargs['model'], 'gemini-3.6-flash')

    async def test_second_flash_candidate_remembered_only_as_reserve(self):
        route = self.route(ValueError(), ValueError(), Busy(), NS(text='ok'), ValueError(), ValueError(), NS(text='again'))
        with patch('paid_gemini.generate_paid', side_effect=PaidBudgetExhausted('budget')):
            for _ in range(2):
                result = await route.generate_content(model=HELIUM, contents='test')
                self.assertEqual(result.provider, 'gemini-3.5-flash-lite')
        self.assertEqual([c.kwargs['model'] for c in self.raw.await_args_list],
                         [HELIUM, HYDROGEN, 'gemini-3.6-flash', 'gemini-3.5-flash-lite',
                          HELIUM, HYDROGEN, 'gemini-3.5-flash-lite'])

    async def test_sustained_timeouts_escalate_cooldown_and_reset_on_recovery(self):
        route = self.route(TimeoutError(), TimeoutError(), TimeoutError(), TimeoutError(), NS(text='ok'))
        now = 100.0
        with patch('gemini_route.time', NS(monotonic=lambda: now)):
            route._record((HELIUM, 'chat'), now, TimeoutError())
            self.assertEqual(route.cooldown[(HELIUM, 'chat')], now + 45)
            for delay in (90, 180, 360):
                route._record((HELIUM, 'chat'), now, TimeoutError())
                self.assertEqual(route.cooldown[(HELIUM, 'chat')], now + delay)
            for _ in range(10):
                route._record((HELIUM, 'chat'), now, TimeoutError())
            self.assertAlmostEqual(route.cooldown[(HELIUM, 'chat')], now + 600.0)  # capped
            route._record((HELIUM, 'chat'), now, None)  # recovered
            self.assertNotIn((HELIUM, 'chat'), route.cooldown)
            self.assertEqual(route.failures[(HELIUM, 'chat')], 0)

    async def test_passive_turn_uses_tight_budgets_and_single_flash_without_paid(self):
        from gemini_route import passive_turn
        route = self.route(TimeoutError(), TimeoutError(), TimeoutError())
        recorded_timeouts = []

        async def fake_wait_for(coro, timeout):
            recorded_timeouts.append(timeout)
            return await coro

        guard = passive_turn.set(True)
        try:
            with patch('paid_gemini.generate_paid') as paid, \
                    patch('gemini_route.asyncio.wait_for', side_effect=fake_wait_for):
                result = await route.generate_content(model=HELIUM, contents='casual chat')
        finally:
            passive_turn.reset(guard)
        self.assertEqual(result.provider, 'mimo')
        paid.assert_not_called()
        self.assertEqual(recorded_timeouts[:2], [2.5, 2.5])
        self.assertLessEqual(recorded_timeouts[2], 8)
        self.assertEqual([c.kwargs['model'] for c in self.raw.await_args_list],
                         [HELIUM, HYDROGEN])

    async def test_shared_congestion_single_probe_and_budget(self):
        route = self.route(Busy(), TimeoutError(), NS(text='ok'))
        now = 100
        async def ask():
            return await route.generate_content(model=HELIUM, contents='test')
        with patch('gemini_route.time', NS(monotonic=lambda: now)), patch(
                'paid_gemini.generate_paid', side_effect=PaidBudgetExhausted()) as paid:
            self.assertEqual((await ask()).provider, 'mimo')
            self.bot.call_mimo_direct_question.return_value = '{}'
            await route.generate_content(model=HELIUM, contents='test',
                                         config={'response_mime_type': 'application/json'})
            self.assertEqual(self.raw.await_count, 2)
            paid.assert_awaited_once()
            now += 46
            async def probe(**kwargs):
                await asyncio.sleep(0)
                return NS(text='ok')
            self.raw.side_effect = probe
            replies = await asyncio.gather(ask(), ask())
            self.assertEqual(self.raw.await_count, 3)
            self.assertIn('ok', [r.text for r in replies])
            self.assertNotIn('free', route.cooldown)
            now += 15
            self.raw.side_effect = TimeoutError()
            await ask()
            self.assertEqual(paid.await_count, 2)

    def test_quota_curve(self):
        route = self.route()
        error = Busy()
        error.code = 429
        with patch('gemini_route.time', NS(monotonic=lambda: 0)):
            for delay in (120, 240, 480, 600):
                route._record((HELIUM, 'chat'), 0, error)
                self.assertEqual(route.cooldown[HELIUM, 'chat'], delay)

    async def test_passive_deadline_includes_time_spent_on_free_calls(self):
        from gemini_route import passive_turn
        route = self.route(TimeoutError(), TimeoutError())
        now = 0
        limits = []

        async def spend(coro, timeout):
            nonlocal now
            limits.append(timeout)
            now += timeout
            return await coro

        guard = passive_turn.set(True)
        try:
            with patch('gemini_route.time', NS(monotonic=lambda: now)), patch(
                    'gemini_route.asyncio.wait_for', side_effect=spend):
                result = await route.generate_content(model=HELIUM, contents='chat')
        finally:
            passive_turn.reset(guard)
        self.assertEqual(result.provider, 'mimo')
        self.assertEqual(limits, [2.5, 2.5, 3])

    async def test_cancelled_half_open_does_not_leak_probe(self):
        route = self.route(asyncio.CancelledError(), NS(text='ready'))
        route.cooldown['free'] = 0
        with self.assertRaises(asyncio.CancelledError):
            await route.generate_content(model=HELIUM, contents='chat')
        self.assertFalse(route._probing)
        reply = await route.generate_content(model=HELIUM, contents='chat')
        self.assertEqual(reply.text, 'ready')
        self.assertNotIn('free', route.cooldown)


    def test_transport_circuit_and_log_contract(self):
        route = self.route()
        fault = type("ServerDisconnectedError", (Exception,), {})()
        with patch("gemini_route.time", NS(monotonic=lambda: 10)), patch("builtins.print") as log:
            route._record((HELIUM, "chat"), 9, fault)
            self.assertEqual(route.cooldown[HELIUM, "chat"], 55)
            route._record((HYDROGEN, "json"), 9, fault)
            self.assertEqual(route.cooldown["free"], 55)
            log.assert_any_call("[Model route]", HELIUM, "chat", "ServerDisconnectedError", None, 1000, "ms")
            log.assert_any_call("[Model circuit] scope=free state=open seconds=45")
            for _ in range(3):
                route._record(("mimo", "chat"), 9, fault)
            self.assertNotIn(("mimo", "chat"), route.cooldown)

    def test_transport_exclusions(self):
        import json
        from urllib.error import URLError
        from gemini_route import _is_transport_error
        route = self.route()
        http = ConnectionError()
        http.status_code = 400
        for error in (http, ValueError(), asyncio.CancelledError(), PermissionError(),
                      FileNotFoundError(), json.JSONDecodeError("invalid", "", 0)):
            self.assertFalse(_is_transport_error(error))
            route._record((HELIUM, "chat"), 0, error)
        self.assertFalse(route.cooldown)
        self.assertTrue(_is_transport_error(URLError(ConnectionResetError())))
        for name in ("ClientConnectorError", "ClientOSError", "RemoteProtocolError", "ReadError",
                     "ConnectError", "ConnectTimeout", "ReadTimeout", "PoolTimeout", "ProtocolError"):
            self.assertTrue(_is_transport_error(type(name, (Exception,), {})()))

    async def test_mimo_retry_and_stop(self):
        from gemini_route import mimo_deadline
        for failure in (TimeoutError(), ConnectionResetError()):
            route = self.route(Busy(), Busy())
            self.bot.call_mimo_direct_question.side_effect = [failure, "ok"]
            with patch("paid_gemini.generate_paid", side_effect=PaidBudgetExhausted()), patch(
                    "gemini_route.asyncio.sleep", new_callable=AsyncMock) as sleep:
                result = await route.generate_content(model=HELIUM, contents="hello")
            self.assertEqual(result.text, "ok")
            sleep.assert_awaited_once_with(.25)
            self.assertEqual(route.stats["mimo", "chat", type(failure).__name__], 1)
            self.assertEqual(route.stats["mimo", "chat", "ok"], 1)
            self.assertIsNone(mimo_deadline.get())

    async def test_no_replay_on_invalid_output_or_cancellation(self):
        for value, expected in (("", ValueError), ("{", ValueError), (ValueError(), ValueError),
                                (asyncio.CancelledError(), asyncio.CancelledError)):
            route = self.route(Busy(), Busy())
            self.bot.call_mimo_direct_question.side_effect = [value]
            with patch("paid_gemini.generate_paid", side_effect=PaidBudgetExhausted()), self.assertRaises(expected):
                await route.generate_content(model=HELIUM, contents="hello",
                                             config={"response_mime_type": "application/json"})
            self.bot.call_mimo_direct_question.assert_awaited_once()

    async def test_mimo_remaining_budget_and_retry_cap(self):
        for elapsed, attempts in ((17.76, 1), (0, 2)):
            route = self.route(Busy(), Busy())
            now = 0
            async def disconnect(*args):
                nonlocal now
                now += elapsed
                raise ConnectionError()
            self.bot.call_mimo_direct_question.side_effect = disconnect
            with patch("paid_gemini.generate_paid", side_effect=PaidBudgetExhausted()), patch(
                    "gemini_route.time", NS(monotonic=lambda: now)), self.assertRaises(ConnectionError):
                await route.generate_content(model=HELIUM, contents="hello")
            self.assertEqual(self.bot.call_mimo_direct_question.await_count, attempts)
            self.assertNotIn(("mimo", "chat"), route.cooldown)
