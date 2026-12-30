import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import gemini_special
import tts_voice
from gmn_host_adapter import AutonomyBridge
from role_bindings import capability, decide

try:
    from gmn_autonomy.v3 import OUTREACH_GATE
except ImportError:
    OUTREACH_GATE = None


class RoleTests(unittest.IsolatedAsyncioTestCase):
    def test_host_fallback(self):
        fallback = object()
        self.assertIs(capability(None, "transcribe", fallback), fallback)

    @unittest.skipUnless(OUTREACH_GATE, "optional cognitive runtime")
    async def test_real_bridge(self):
        with tempfile.TemporaryDirectory() as directory:
            chat, review, draw = AsyncMock(), AsyncMock(), AsyncMock()
            bridge = await AutonomyBridge.open(True, Path(directory) / "test.db", chat,
                                               review_caller=review, draw=draw, vision=chat)
            runtime = bridge.adapter.runtime
            host = SimpleNamespace(autonomy_bridge=bridge)
            if "vision" in runtime.capabilities:
                self.assertIs(runtime.capabilities["vision"], chat)
            self.assertIs(runtime.outreach.gate.caller, decide)
            self.assertIs(runtime.outreach.router.caller, chat)
            self.assertIs(runtime.social.review_router.caller, review)
            self.assertIs(capability(host, "edge_tts", None), tts_voice.synthesize_voice)
            self.assertIs(capability(host, "transcribe", None), gemini_special.transcribe)
            await capability(host, "nano_banana", None)("test", 1, "test")
            draw.assert_awaited_once()

    @unittest.skipUnless(OUTREACH_GATE, "optional cognitive runtime")
    async def test_decision_only_sees_topic(self):
        payload = json.dumps(dict(surface="private", topic="exam", reason="follow_up", text="hidden"))
        with patch.object(gemini_special, "assess", new_callable=AsyncMock) as score:
            score.return_value = {"welcome": .66, "intrusive": .1}
            self.assertEqual(json.loads(await decide(OUTREACH_GATE, payload)), {"send": True})
            self.assertNotIn("hidden", score.await_args.args[0])
            score.return_value["intrusive"] = .95
            self.assertEqual(json.loads(await decide(OUTREACH_GATE, payload)), {"send": False})
            score.return_value = None
            self.assertIsNone(await decide(OUTREACH_GATE, payload))
