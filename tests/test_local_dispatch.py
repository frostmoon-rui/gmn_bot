import unittest
from unittest.mock import AsyncMock, patch
from pathlib import Path

import auto_evolution
import group_expression
import tts_voice


class Dispatch(unittest.IsolatedAsyncioTestCase):
    def test_upgrade(self):
        exe = str(Path(__file__).resolve())
        with patch("shutil.which", return_value=exe):
            self.assertEqual(auto_evolution.resolve_agy("removed.exe"), exe)
        with patch("shutil.which", return_value=None), patch.dict("os.environ", {"LOCALAPPDATA": ""}, clear=False):
            self.assertIsNone(auto_evolution.resolve_agy("removed.exe"))

    async def test_voice_intent(self):
        ask = "Please reply by voice"
        self.assertTrue(tts_voice.requested_voice(ask))
        self.assertFalse(tts_voice.requested_voice("Do not reply by voice"))
        self.assertFalse(tts_voice.requested_voice(ask + ", no audio"))
        event = dict(group_id=42, user_id=3)
        with patch("gemini_special.assess", AsyncMock(return_value=None)), patch.object(
                group_expression, "shareable", return_value=True):
            self.assertEqual(await group_expression.tone(event, None, None, "Sure", ask, False), "requested")
            self.assertIsNone(await group_expression.tone(event, None, None, "Sure", ask, True))
            self.assertIsNone(await group_expression.tone(event, None, None, "[CQ:image]", ask, False))

    def test_evidence_bands(self):
        for before, after, expected in [(0, .3, False), (.3, 2, True), (2, 2, False),
                                        (2, 2.5, False), (3, 4, True), (5, 4, False)]:
            self.assertEqual(auto_evolution.development_due(before, after), expected)
