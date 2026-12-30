import asyncio
import json
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import bot_actions
import gemini_special
from gmn_host_adapter import AutonomyBridge, voice_rate


class VoiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_emotion_and_delivery_guard(self):
        import tts_voice as voice
        self.assertEqual(voice.emotion("Enough already!"), "heated")
        self.assertEqual(voice.emotion("Take your time, hooray"), "soft")
        self.assertEqual(voice.emotion("Oh wow"), "surprise")
        ws = NS(send=AsyncMock(return_value=7))
        with patch.object(voice, "_DELIVERIES", {}), patch.object(voice, "synthesize_voice") as synth:
            synth.return_value = (None, "failed")
            for text, request in [("OK!", ""), ("Hooray!", "text only"), ("Hooray! [CQ:image]", "")]:
                self.assertIsNone(await voice.emotional_reply(ws, "group", 1, text, request))
            synth.assert_not_called()
            self.assertIsNone(await voice.emotional_reply(ws, "private", 1, "Hooray!", ""))
            synth.return_value = (NS(resolve=lambda: Path("fake.mp3").resolve(), unlink=lambda **kw: None), "edge")
            self.assertEqual(await voice.emotional_reply(ws, "group", 1, "Hooray!", ""), [7])
            self.assertIsNone(await voice.emotional_reply(ws, "group", 1, "Hooray!", ""))
            ws.send.assert_awaited_once()

    async def test_explicit_and_model_speech_are_record_segments(self):
        ws = NS(send=AsyncMock(return_value={"message_id": 7}))
        bot = NS(extensions=NS(send=AsyncMock()))
        event = dict(message_type="private", user_id=10)
        with patch("tts_voice.synthesize_voice", return_value=(Path("test.mp3"), "edge")):
            await bot_actions.dispatch(bot, dict(tool="speak", args={"text": "hello"}), event, ws)
            await gemini_special.run(bot, ws, event, gemini_special.parse("tts hello"), "", {})
        self.assertEqual(ws.send.await_count, 2)
        for call in ws.send.await_args_list:
            data = json.loads(call.args[0])
            self.assertEqual(data["action"], "send_private_msg")
            self.assertEqual(data["params"]["message"][0]["type"], "record")
            self.assertEqual(data["params"]["user_id"], 10)
        bot.extensions.send.assert_not_called()

    async def test_outreach_rechecks_consent_and_never_double_sends(self):
        socket = NS(self_id=42)
        target = NS(kind="private", target=11)
        async def outreach(account, allowed, send):
            await send(target, "hello")
        bridge = AutonomyBridge(NS(outreach=outreach))
        for path, allowed, count in [(None, True, 1), (Path("speech.mp3"), True, 1),
                                     (Path("speech.mp3"), False, 0)]:
            deliver = AsyncMock(return_value=None)
            with patch("tts_voice._DELIVERIES", {}), patch("gmn_host_adapter.asyncio.sleep", side_effect=[None, asyncio.CancelledError()]), \
                    patch("gmn_host_adapter.should_send_outreach_voice", return_value=True), \
                    patch("tts_voice.synthesize_voice", return_value=(path, "edge")):
                from unittest.mock import Mock
                with self.assertRaises(asyncio.CancelledError):
                    await bridge.outreach_loop(lambda: socket, Mock(side_effect=[True, allowed]), deliver)
            self.assertEqual(deliver.await_count, count)
            if count:
                self.assertEqual(deliver.await_args.args[-1], path or "hello")

    async def test_async_nonzero_outreach_never_retries_text(self):
        socket = NS(self_id=42)
        target = NS(kind="private", target=11)
        receipts = []

        async def outreach(account, allowed, send):
            receipts.append(await send(target, "hello"))

        bridge = AutonomyBridge(NS(outreach=outreach))
        ack = {"status": "async", "retcode": 1}
        deliver = AsyncMock(return_value=ack)
        with (patch("tts_voice.reserve_voice", return_value=True),
              patch("gmn_host_adapter.asyncio.sleep", side_effect=[None, asyncio.CancelledError()]),
              patch("gmn_host_adapter.should_send_outreach_voice", return_value=True),
              patch("tts_voice.synthesize_voice", return_value=(Path("speech.mp3"), "edge"))):
            with self.assertRaises(asyncio.CancelledError):
                await bridge.outreach_loop(lambda: socket, lambda *_: True, deliver)
        deliver.assert_awaited_once_with(socket, target, Path("speech.mp3"))
        self.assertEqual(receipts, [ack])

    async def test_incoming_turn_cancels_only_its_own_pending_voice(self):
        socket = NS(self_id=42)
        candidate = NS(kind="private", target=11)
        async def outreach(account, allowed, send):
            bridge.note_arrival(dict(post_type="message", message_type="group", group_id=11))
            self.assertTrue(allowed(candidate))
            await send(candidate, "hello")

        async def synthesize(text):
            bridge.note_arrival(dict(post_type="message", message_type="private", user_id="11"))
            return Path("fake.mp3"), "edge"

        bridge = AutonomyBridge(NS(outreach=outreach))
        deliver = AsyncMock()
        with (patch("tts_voice._DELIVERIES", {}),
              patch("gmn_host_adapter.asyncio.sleep", side_effect=[None, asyncio.CancelledError()]),
              patch("gmn_host_adapter.should_send_outreach_voice", return_value=True),
              patch("tts_voice.synthesize_voice", side_effect=synthesize) as synth):
            with self.assertRaises(asyncio.CancelledError):
                await bridge.outreach_loop(lambda: socket, lambda *_: True, deliver)
            synth.assert_awaited_once()
            deliver.assert_not_awaited()
            self.assertIsNone(bridge.outreach_arrivals)

    def test_invalid_configuration(self):
        self.assertEqual(voice_rate("bad"), .45)
        self.assertEqual(voice_rate("nan"), 0)
