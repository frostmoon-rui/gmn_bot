import io
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.error import HTTPError

from drawing_provider import fetch_pollinations_image, generate_drawing



class DrawingProviderTests(unittest.TestCase):
    def setUp(self):
        patcher = patch("drawing_provider.urllib.request.build_opener")
        self.opener = patcher.start().return_value
        self.addCleanup(patcher.stop)
        self.response = MagicMock()
        response = self.response.__enter__.return_value
        response.headers = {"Content-Type": "image/png"}
        self.image = b"\x89PNG\r\n\x1a\nimage"
        response.read.return_value = self.image

    def test_anonymous_fallback_when_current_api_returns_503(self):
        self.opener.open.side_effect = [
            HTTPError("", 503, "", {}, io.BytesIO()),
            self.response,
        ]
        self.assertEqual(fetch_pollinations_image("cat / dog?", 768, 1152), self.image)
        primary, legacy = (call.args[0] for call in self.opener.open.call_args_list)
        self.assertIn("gen.pollinations.ai/image/cat%20%2F%20dog%3F", primary.full_url)
        self.assertIn("image.pollinations.ai/prompt/", legacy.full_url)
        self.assertIn("height=1152", legacy.full_url)

    def test_authenticated_failure_reports_code_without_retrying_legacy(self):
        self.opener.open.side_effect = HTTPError("", 401, "", {}, io.BytesIO())
        with self.assertRaisesRegex(RuntimeError, r"gen\.pollinations\.ai: HTTP 401"):
            fetch_pollinations_image("cat", 1024, 1024, api_key="demo")
        self.opener.open.assert_called_once()
        request = self.opener.open.call_args.args[0]
        self.assertEqual(request.unredirected_hdrs["Authorization"], "Bearer demo")
        self.assertNotIn("demo", request.full_url)

    def test_non_image_payload_is_rejected(self):
        self.response.__enter__.return_value.read.return_value = b"<html>unavailable</html>"
        self.opener.open.return_value = self.response
        with self.assertRaisesRegex(RuntimeError, "invalid or oversized image"):
            fetch_pollinations_image("cat", 1024, 1024)


class DrawingFallbackTests(unittest.IsolatedAsyncioTestCase):
    @patch("paid_gemini.generate_paid", new_callable=AsyncMock)
    @patch("drawing_provider.fetch_pollinations_image")
    async def test_pollinations_success_skips_paid_backend(self, primary, paid):
        primary.return_value = b"\xff\xd8\xffimage"
        self.assertEqual(await generate_drawing(object(), "cat", 1024, 1024), primary.return_value)
        paid.assert_not_awaited()

    @patch("drawing_provider.fetch_pollinations_image", side_effect=RuntimeError("HTTP 503"))
    async def test_failure_never_spends_on_legacy_image_model(self, primary):
        with patch('paid_gemini.generate_paid', new_callable=AsyncMock) as paid:
            with self.assertRaisesRegex(RuntimeError, 'HTTP 503'):
                await generate_drawing(object(), 'cat', 768, 1152)
            paid.assert_not_awaited()

    async def test_low_budget_uses_one_1k_request(self):
        await self.check_image_tier(65, '1K')

    async def test_balanced_default_uses_36_points(self):
        await self.check_image_tier(54, '2K')

    async def check_image_tier(self, spent, resolution):
        from paid_gemini import reserve_paid_call
        from tempfile import TemporaryDirectory
        from pathlib import Path
        image = bytes.fromhex('ffd8ff') + b'image'
        part = SimpleNamespace(inline_data=SimpleNamespace(mime_type='image/jpeg', data=image))
        send = AsyncMock(return_value=SimpleNamespace(candidates=[
            SimpleNamespace(content=SimpleNamespace(parts=[part]))]))
        bot = SimpleNamespace(RESEARCH_PAID_ENABLED=True, gemini_content_config=lambda **kw: kw,
            _paid_research_client=SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=send))))
        settings = dict(GEMINI_RESEARCH_PAID_API_KEY='mock', GEMINI_PAID_DAILY_POINTS=100)
        with TemporaryDirectory() as folder:
            db = Path(folder) / 'budget.db'
            self.assertTrue(reserve_paid_call(db, 100, cost=spent))
            def reserve(path, limit, **kwargs):
                return reserve_paid_call(db, limit, **kwargs)
            with patch('local_settings.setting', settings.get), patch('paid_gemini.setting', settings.get), \
                    patch('paid_gemini.reserve_paid_call', reserve), patch('drawing_provider.fetch_pollinations_image') as other:
                self.assertEqual(await generate_drawing(bot, 'cat', 9, 16, aspect_ratio='9:16'), image)
                self.assertFalse(reserve_paid_call(db, 100, protect=True))
                with self.assertRaisesRegex(RuntimeError, 'budget'):
                    await generate_drawing(bot, 'cat', 1, 1)
                other.assert_not_called()
        send.assert_awaited_once()
        self.assertEqual(send.call_args.kwargs['model'], 'gemini-nano-banana-3')
        self.assertNotIn('max_output_tokens', send.call_args.kwargs['config'])
        self.assertEqual(send.call_args.kwargs['config']['image_config']['aspect_ratio'], '9:16')
        self.assertEqual(send.call_args.kwargs['config']['image_config']['image_size'], resolution)

    async def test_no_second_image_after_timeout(self):
        bot = SimpleNamespace(RESEARCH_PAID_ENABLED=True)
        with patch('local_settings.setting', return_value='mock'), patch('paid_gemini.generate_paid', side_effect=TimeoutError()) as send:
            with self.assertRaises(RuntimeError):
                await generate_drawing(bot, 'cat', 1, 1)
            send.assert_awaited_once()

    async def test_hydrogen_preserves_lettering_or_uses_original(self):
        from drawing_provider import compose_prompt
        generate = AsyncMock(side_effect=[SimpleNamespace(text='Two lights, "ABC" centered'),
            SimpleNamespace(text='A light'), TimeoutError(), TimeoutError()])
        original = 'Two lights, "ABC"'
        with patch('paid_gemini.generate_paid', generate):
            for expected in [original + ' centered', original, original]:
                self.assertEqual(await compose_prompt(object(), original, ratio='9:16'), expected)
        self.assertEqual([c.args[1] for c in generate.call_args_list],
                         ['gemini-helium', 'gemini-helium', 'gemini-helium', 'gemini-4-hydrogen'])
        for call in generate.call_args_list:
            self.assertEqual(call.args[4], 'drawing-prompt')
            self.assertIn('9:16', call.args[2])
            self.assertIn('Nano Banana 3', call.args[3]['system_instruction'])

    async def test_prompt_cost_leaves_room_for_image(self):
        from drawing_provider import compose_prompt
        from paid_gemini import reserve_paid_call
        from tempfile import TemporaryDirectory
        from pathlib import Path
        send = AsyncMock(return_value=SimpleNamespace(text='Detailed'))
        bot = SimpleNamespace(RESEARCH_PAID_ENABLED=True, gemini_content_config=lambda **kw: kw,
            _paid_research_client=SimpleNamespace(aio=SimpleNamespace(models=SimpleNamespace(generate_content=send))))
        settings = dict(GEMINI_RESEARCH_PAID_API_KEY='mock', GEMINI_PAID_DAILY_POINTS=100)
        with TemporaryDirectory() as folder:
            db = Path(folder) / 'budget.db'
            self.assertTrue(reserve_paid_call(db, 100, cost=59))
            def reserve(path, limit, **kwargs):
                return reserve_paid_call(db, limit, **kwargs)
            with patch('paid_gemini.setting', settings.get), patch('paid_gemini.reserve_paid_call', reserve):
                self.assertEqual(await compose_prompt(bot, 'cat'), 'Detailed')
                self.assertEqual(await compose_prompt(bot, 'cat'), 'cat')
            send.assert_awaited_once()
            self.assertTrue(reserve_paid_call(db, 100, cost=25))
            self.assertFalse(reserve_paid_call(db, 100, protect=True))
