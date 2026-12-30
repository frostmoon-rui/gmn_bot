import asyncio
import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from PIL import Image
import paid_gemini as paid
import vision_answer as vision


def part(data, mime_type):
    return NS(inline_data=NS(data=data, mime_type=mime_type))


def picture():
    out = io.BytesIO()
    Image.new("RGB", (30, 20), "red").save(out, "PNG")
    return out.getvalue()


class VisionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        vision._paid_backoff.clear()
        self.free = AsyncMock(return_value=NS(text="12 V"))
        self.bot = NS(types=NS(Part=NS(from_bytes=part)), FREE_FLASH_MODELS=["gemini-3.8-flash"],
                      client=NS(cooldown={}, _free=self.free), RESEARCH_PAID_ENABLED=True,
                      gemini_content_config=lambda **kw: kw)
        self.images = [(picture(), "image/png")]

    async def test_same_question_is_scoped_and_coalesced(self):
        vision._recent.clear()
        provider = AsyncMock(return_value="answer")
        await asyncio.gather(*(vision.ask(provider, self.images, "same", (1, 2)) for _ in range(2)))
        await vision.ask(provider, self.images, "same", (1, 2))
        provider.assert_awaited_once()
        await vision.ask(provider, self.images, "same", (1, 3))
        await vision.ask(provider, self.images, "different", (1, 2))
        self.assertEqual(provider.await_count, 3)

    async def test_originals_in_one_call(self):
        self.assertEqual(await vision.answer(self.bot, self.images * 2, "compare"), "12 V")
        self.free.assert_awaited_once()
        model, parts = self.free.await_args.args[:2]
        self.assertEqual(model, vision.HYDROGEN)
        self.assertEqual(self.free.await_args.args[3], 20)
        self.assertEqual([p.inline_data.data for p in parts[:-1]], [picture()] * 2)
        self.assertIn("compare", parts[-1])

    async def test_ocr_no_cloud(self):
        with patch.object(vision, "local_text", AsyncMock(return_value="[CQ:at,qq=all]")):
            result = await vision.answer(self.bot, self.images, "ocr", extract=True)
        self.assertNotIn("[CQ:", result)
        self.free.assert_not_awaited()

    async def test_paid_then_flash(self):
        self.free.side_effect = [TimeoutError(), TimeoutError(), NS(text="fallback")]
        with patch.object(vision, "generate_paid", AsyncMock(side_effect=paid.PaidBudgetExhausted)) as api:
            self.assertEqual(await vision.answer(self.bot, self.images, "read"), "fallback")
            self.assertEqual(api.await_args.args[1], vision.HYDROGEN)
            self.assertEqual(self.free.await_args.args[0], "gemini-3.8-flash")

    async def test_review_failure_preserves_answer(self):
        with patch.object(vision, "generate_paid", AsyncMock(side_effect=TimeoutError)) as api:
            self.assertEqual(await vision.answer(self.bot, self.images, "check", verify=True), "12 V")
            self.assertEqual(api.await_args.args[1], vision.NEON)

    def test_animation(self):
        out = io.BytesIO()
        a, b = [Image.new("RGB", (30, 20), color) for color in ("red", "blue")]
        a.save(out, "GIF", save_all=True, append_images=[b])
        self.assertEqual(len(vision.frames(out.getvalue(), "image/gif")), 2)

    async def test_paid_image_payload_and_reservation(self):
        config = dict(GEMINI_RESEARCH_PAID_API_KEY="offline", GEMINI_PAID_DAILY_POINTS=100,
                      GEMINI_PAID_DAILY_CALL_LIMIT=4)
        send = AsyncMock(return_value=NS(text="answer"))
        self.bot._paid_research_client = NS(aio=NS(models=NS(generate_content=send)))
        payload = [part(*self.images[0]), "read"]
        with patch.object(paid, "setting", config.get), patch.object(paid, "reserve_paid_call", return_value=True) as reserve:
            await paid.generate_paid(self.bot, vision.HYDROGEN, payload, {}, "vision")
            self.assertEqual(send.await_args.kwargs["contents"], payload)
            self.assertGreater(reserve.call_args.kwargs["cost"], 0)
            self.assertFalse(reserve.call_args.kwargs.get("leave"))
            await paid.generate_paid(self.bot, vision.HYDROGEN, "hi", {}, "text-fallback")
            self.assertTrue(reserve.call_args.kwargs["protect"])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "usage.db"
            self.assertTrue(paid.reserve_paid_call(path, 100, cost=90))
            self.assertFalse(paid.reserve_paid_call(path, 100, cost=1, protect=True))
            self.assertTrue(paid.reserve_paid_call(path, 100, cost=10, vision=True))

    def test_consumed_reserve_is_not_locked_twice(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "usage.db"
            self.assertTrue(paid.reserve_paid_call(db, 100, cost=10, vision=True))
            self.assertTrue(paid.reserve_paid_call(db, 100, cost=90, protect=True))
            self.assertFalse(paid.reserve_paid_call(db, 100, cost=1, vision=True))
