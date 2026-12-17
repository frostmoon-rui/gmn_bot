import base64
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import gemini_special as gs


class SpecialTests(unittest.IsolatedAsyncioTestCase):
    async def test_free_decision_and_metered_fallback(self):
        keys = {"GEMINI_API_KEY": "primary", "GEMINI_RESEARCH_PAID_API_KEY": "backup"}
        with patch.object(gs, "setting", side_effect=keys.get), patch.object(gs, "request_json", return_value={}) as free, patch.object(gs, "invoke") as paid:
            await gs.decision_request({})
            paid.assert_not_awaited()
            free.side_effect = gs.urllib.error.HTTPError("", 429, "quota", {}, None)
            await gs.decision_request({})
            paid.assert_awaited_once_with({}, .15, 2)
            keys["GEMINI_API_KEY"] = "backup"
            await gs.decision_request({})
            self.assertEqual(free.call_count, 2)
            self.assertEqual(paid.await_count, 2)

    @patch.object(gs, "setting", return_value="")
    async def test_decisions_are_advisory(self, settings):
        with patch.object(gs, 'invoke', AsyncMock(return_value={'answers': {
                'quiet':{'noul':.8}, 'welcome':{'noul':.9}}})) as api:
            self.assertFalse(await gs.allow_chime('a conversation'))
            self.assertEqual(api.call_args.args[1], .15)
            api.side_effect = TimeoutError()
            self.assertFalse(await gs.allow_chime('a conversation'))
            await gs.review_hint(json.dumps(dict(kind='private', turns=[1,2])))
            self.assertEqual(api.await_count, 2)

    @patch.object(gs, "setting", return_value="")
    async def test_review(self, settings):
        with patch.object(gs, 'invoke', AsyncMock(return_value={'answers': {
                'miss':{'noul':.8}, 'deep':{'noul':.95}}})):
            hint, deeper = await gs.review_hint(json.dumps(dict(kind='group', turns=[['hi','hello']]*2)))
            self.assertTrue(deeper)
            self.assertIn('duplicate', hint)

    async def test_audio_only_model_output(self):
        with patch.object(gs, 'invoke', AsyncMock(return_value={'steps':[
                dict(type='user_input',content=[dict(type='text',text='ignored')]),
                dict(type='model_output',content=[dict(type='text',text='hello')])]})) as api:
            self.assertEqual(await gs.transcribe(b'audio',61),'hello')
            self.assertEqual(api.call_args.args[1], 2.55)
            with self.assertRaises(ValueError):
                await gs.transcribe(b'audio',601)
            api.assert_awaited_once()

    async def test_short_audio_and_local_speech(self):
        self.assertEqual(gs.parse('read aloud: hello'), (gs.SPEAK, 'hello', 0))
        self.assertIsNone(gs.parse('tts ' + 'a'*121))
        with patch.object(gs, 'invoke', AsyncMock(return_value={'steps':[
                dict(type='model_output',content=[dict(type='text',text='test')])]})) as api:
            self.assertEqual(await gs.transcribe(b'audio', 6), 'test')
            self.assertEqual(api.call_args.args[1], .25)

    async def test_video(self):
        raw = b'0000ftypmp42'
        part = dict(type='video',mime_type='video/mp4',data=base64.b64encode(raw).decode())
        with patch.object(gs,'invoke',AsyncMock(return_value={'steps':[dict(type='model_output',content=[part])]})) as api:
            self.assertIsNone(gs.parse('draw a video game poster'))
            self.assertEqual(gs.parse('generate video flying'), (gs.VIDEO,'flying',3))
            self.assertEqual(gs.parse('generate video 4s flying'), (gs.VIDEO,'flying',4))
            self.assertEqual(await gs.make_video('flying',4,(b'image','image/png')),raw)
            body,cost,_ = api.call_args.args
            self.assertEqual(cost,64)
            self.assertEqual(body['response_format']['resolution'],'360p')
            self.assertEqual(body['response_format']['duration'],'4s')
            with self.assertRaises(ValueError):
                await gs.make_video('x',11)
            api.assert_awaited_once()

    def test_fractional(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp)/'ledger'
            for _ in range(100):
                self.assertTrue(gs.reserve_paid_call(db,1,cost=.01))
            self.assertFalse(gs.reserve_paid_call(db,1,cost=.01))
