"""No real keys or network: scoped paid fallback, attempt accounting and routing."""
import concurrent.futures
import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from gemini_research import generate_research
from paid_gemini import generate_paid, reserve_paid_call
from deep_research import gemini_plan
from mimo_explanations import synthesize
from bot_extensions import Extensions


def fake_bot(free=None):
    generate = AsyncMock(return_value=SimpleNamespace(text='Answer'), side_effect=free)
    return SimpleNamespace(RESEARCH_PAID_ENABLED=True,
        client=SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=generate))),
        gemini_content_config=lambda **kwargs: kwargs, call_mimo_direct_question=AsyncMock())


class BudgetTests(unittest.TestCase):
    def test_attempt_limit_survives_reopening_database(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'usage.sqlite3'
            self.assertTrue(reserve_paid_call(path, 2))
            self.assertTrue(reserve_paid_call(path, 2))
            self.assertFalse(reserve_paid_call(path, 2))
            self.assertFalse(reserve_paid_call(path, 0))

    def test_invalid_reservations_do_not_change_budget(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'usage.sqlite3'
            self.assertFalse(reserve_paid_call(path, 1, cost=float('nan')))
            self.assertFalse(reserve_paid_call(path, 1, leave=-5, cost=4))
            self.assertFalse(reserve_paid_call(path, float('inf')))
            self.assertTrue(reserve_paid_call(path, 1))

    def test_concurrent_attempts_do_not_exceed_limit(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'usage.sqlite3'
            with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                values = list(pool.map(lambda _: reserve_paid_call(path, 4), range(12)))
            self.assertEqual(sum(values), 4)


class PaidPolicyTests(unittest.IsolatedAsyncioTestCase):
    async def test_primary_neon_then_single_paid_hydrogen(self):
        for failure in (None, RuntimeError('limited')):
            bot = fake_bot(failure)
            with patch('paid_gemini.generate_paid', AsyncMock(return_value=SimpleNamespace(text='OK'))) as paid:
                await generate_research(bot, 'Question', purpose='research-plan')
            self.assertEqual(bot.client.aio.models.generate_content.call_args.kwargs['model'], 'gemini-4-neon')
            self.assertEqual(paid.await_count, int(bool(failure)))
            if failure:
                self.assertEqual(paid.call_args.args[1], 'gemini-helium')

    async def test_all_gemini_failures_use_mimo_flash_for_validated_plan(self):
        bot = fake_bot(RuntimeError('free failed'))
        bot.call_mimo_direct_question.return_value = json.dumps({'queries': [
            {'query': 'nonverbal cognition evidence', 'mode': 'wiki', 'topic': 'Thought'}]})
        with patch('paid_gemini.generate_paid', AsyncMock(side_effect=RuntimeError('paid failed'))) as paid:
            plan = await gemini_plan(bot, 'Question')
        self.assertEqual(paid.await_count, 2)
        self.assertEqual([c.args[1] for c in paid.await_args_list], ['gemini-helium', 'gemini-4-hydrogen'])
        self.assertEqual(plan[0]['topic'], 'Thought')
        self.assertEqual(bot.call_mimo_direct_question.call_args.args[1], 'mimo-v2.6-flash')

    async def test_invalid_json_does_not_count_as_successful_planning(self):
        bot = fake_bot()
        bot.client.aio.models.generate_content.return_value = SimpleNamespace(text='not JSON')
        with patch('paid_gemini.generate_paid', AsyncMock(return_value=SimpleNamespace(text='{"queries":[]}'))) as paid:
            self.assertEqual(await gemini_plan(bot, 'Question', []), [])
        paid.assert_awaited_once()

    async def test_neon_offline_and_paid_exhausted_use_mimo(self):
        bot = fake_bot(RuntimeError('limited'))
        bot.call_mimo_direct_question.return_value = 'OK'
        with patch('paid_gemini.generate_paid', AsyncMock(side_effect=RuntimeError('budget'))) as paid:
            self.assertEqual(await generate_research(bot, 'Question', purpose='neon-answer'), 'OK')
        self.assertEqual(paid.call_args.args[1], 'gemini-4-hydrogen')
        bot.call_mimo_direct_question.assert_awaited_once()

    async def test_unknown_purpose_cannot_use_either_key(self):
        bot = fake_bot()
        with self.assertRaises(ValueError):
            await generate_research(bot, 'Question', purpose='ordinary-chat')
        bot.client.aio.models.generate_content.assert_not_called()

    async def test_paid_wrapper_rejects_disallowed_models_before_reserving(self):
        with patch('paid_gemini.reserve_paid_call') as reserve:
            for purpose, model in [('ordinary-chat', 'gemini-4-argon'), ('research-plan', 'gemini-3.1-pro-preview'),
                                   ('neon-answer', 'gemini-3.8-flash'), ('research-plan', 'gemini-4-carbon')]:
                with self.assertRaises(ValueError):
                    await generate_paid(fake_bot(), model, 'Question', {}, purpose)
        reserve.assert_not_called()

    async def test_paid_wrapper_caps_tokens_input_and_disables_retries(self):
        bot = fake_bot()
        bot._paid_research_client = bot.client
        with patch('paid_gemini.setting', side_effect=lambda name, default='':
                   'unit-test-key' if name == 'GEMINI_RESEARCH_PAID_API_KEY' else 4), \
                patch('paid_gemini.reserve_paid_call', return_value=True) as reserve:
            await generate_paid(bot, 'gemini-4-hydrogen', 'x' * 50000,
                                {'max_output_tokens': 16000, 'tools': ['forbidden']}, 'neon-answer')
        reserve.assert_called_once()
        options = bot.client.aio.models.generate_content.call_args.kwargs
        self.assertEqual(len(options['contents']), 24000)
        self.assertEqual(options['config']['max_output_tokens'], 4096)
        self.assertEqual(options['config']['tools'], [])
        self.assertEqual(options['config']['http_options']['retry_options']['attempts'], 1)

    async def test_invalid_local_config_never_reserves_budget(self):
        bot = fake_bot()
        def reject(**kwargs):
            raise ValueError('unsupported option')
        bot.gemini_content_config = reject
        settings = {'GEMINI_RESEARCH_PAID_API_KEY': 'mock'}
        with patch('paid_gemini.setting', settings.get), patch('paid_gemini.reserve_paid_call') as reserve:
            with self.assertRaisesRegex(ValueError, 'unsupported option'):
                await generate_paid(bot, 'gemini-4-hydrogen', 'test', {}, 'text-fallback')
        reserve.assert_not_called()

    async def test_paid_budget_exhaustion_sends_no_request(self):
        bot = fake_bot()
        with patch('paid_gemini.setting', side_effect=lambda name, default='':
                   'unit-test-key' if name == 'GEMINI_RESEARCH_PAID_API_KEY' else 4), \
                patch('paid_gemini.reserve_paid_call', return_value=False):
            with self.assertRaisesRegex(RuntimeError, 'daily attempt limit'):
                await generate_paid(bot, 'gemini-4-hydrogen', 'Question', {}, 'neon-answer')
        bot.client.aio.models.generate_content.assert_not_called()

    async def test_final_research_answer_is_mimo_pro_not_a_paid_gemini_call(self):
        bot = fake_bot()
        bot.call_mimo_direct_question.return_value = 'Report'
        self.assertEqual(await synthesize(bot, 'Question'), 'Report')
        bot.call_mimo_direct_question.assert_awaited_once_with('Question', 'mimo-v2.6-pro')
        bot.client.aio.models.generate_content.assert_not_called()


class DirectCommandTests(unittest.IsolatedAsyncioTestCase):
    def extension(self):
        ext = Extensions.__new__(Extensions)
        ext.search_users = set()
        ext.argon_job = AsyncMock()
        def spawn(coro):
            task = asyncio.create_task(coro)
            self.addAsyncCleanup(asyncio.wait_for, task, timeout=2)
            return task
        ext.spawn = spawn
        return ext

    async def test_direct_command_requires_allowlist_and_group_mention(self):
        ext = self.extension()
        await ext.command('gemini4neon answer:Question', None, 'private', 0, 10, False, False)
        ext.argon_job.assert_not_called()
        self.assertIsNone(await ext.command('gemini4neon answer:Question', None, 'group', 20, 10, False, True))
        ext.argon_job.assert_not_called()
        await ext.command('gemini4neon answer:Question', None, 'group', 20, 10, False, True, mentioned=True)
        ext.argon_job.assert_called_once_with(None, 'group', 20, 10, 'Question')

    async def test_duplicate_direct_request_is_not_started(self):
        ext = self.extension()
        ext.search_users.add(10)
        await ext.command('gemini4neon answer:Question', None, 'private', 0, 10, False, True)
        ext.argon_job.assert_not_called()

    async def test_direct_job_uses_argon_scope_and_replies_only_to_requesting_chat(self):
        ext = Extensions.__new__(Extensions)
        ext.b = SimpleNamespace()
        ext.search_users = {10}
        ext.source_records = {}
        ext.send = AsyncMock()
        with patch('bot_extensions.generate_research', AsyncMock(return_value='Detailed Argon answer')) as generate:
            await ext.argon_job(None, 'group', 20, 10, 'Question')
        self.assertEqual(generate.call_args.kwargs['purpose'], 'neon-answer')
        ext.send.assert_awaited_once_with(None, 'group', 20, 10, 'Detailed Argon answer')
        self.assertNotIn(10, ext.search_users)

    async def test_cancelled_direct_job_releases_user_without_retrying(self):
        ext = Extensions.__new__(Extensions)
        ext.b = SimpleNamespace()
        ext.search_users = {10}
        ext.send = AsyncMock()
        with patch('bot_extensions.generate_research', AsyncMock(side_effect=asyncio.CancelledError())) as generate:
            with self.assertRaises(asyncio.CancelledError):
                await ext.argon_job(None, 'group', 20, 10, 'Question')
        self.assertNotIn(10, ext.search_users)
        generate.assert_awaited_once()
        ext.send.assert_not_called()


    async def test_neon_command_and_context_are_isolated(self):
        ext = self.extension()
        await ext.command('use gemini4neon:Question', None, 'group', 20, 10, False, True, mentioned=True)
        ext.argon_job.assert_called_once_with(None, 'group', 20, 10, 'Question', model='Neon')
        ext.remember_model_turn('Neon', 'group', 20, 10, 'Original question', 'Original answer')
        self.assertIn('Original answer', ext.contextual_question('Neon', 'group', 20, 10, 'Follow-up'))
        self.assertEqual(ext.contextual_question('Argon', 'group', 20, 10, 'Follow-up'), 'Follow-up')
        self.assertEqual(ext.contextual_question('Neon', 'group', 20, 11, 'Follow-up'), 'Follow-up')
        self.assertEqual(ext.contextual_question('Neon', 'private', 0, 10, 'Follow-up'), 'Follow-up')

class DeepReviewTests(unittest.IsolatedAsyncioTestCase):
    def test_correction_only_in_long_conversations(self):
        from paid_gemini import needs_deep_review
        pairs = [["hello", "you forgot"]] * 4
        self.assertFalse(needs_deep_review(json.dumps(dict(turns=pairs))))
        pairs[-1] = ["You misunderstood", "ok"]
        self.assertTrue(needs_deep_review(json.dumps(dict(turns=pairs))))
        self.assertFalse(needs_deep_review(json.dumps(dict(turns=pairs[1:]))))
        self.assertFalse(needs_deep_review("{}"))

    def test_review_shares_budget_and_cannot_repeat(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "calls.db"
            self.assertTrue(reserve_paid_call(path, 2, review=True))
            self.assertFalse(reserve_paid_call(path, 2, review=True))
            self.assertTrue(reserve_paid_call(path, 2))
            self.assertFalse(reserve_paid_call(path, 2))

    async def test_neon_deadline(self):
        bot = fake_bot()
        bot._paid_research_client = bot.client
        settings = {'GEMINI_RESEARCH_PAID_API_KEY': 'mock'}
        with patch('paid_gemini.setting', settings.get), patch('paid_gemini.reserve_paid_call', return_value=True):
            await generate_paid(bot, 'gemini-4-neon', 'test', {}, 'self-review')
        options = bot.client.aio.models.generate_content.call_args.kwargs['config']
        self.assertGreaterEqual(options['http_options']['timeout'], 10000)
