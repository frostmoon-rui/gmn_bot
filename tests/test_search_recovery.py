import json
import unittest
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

from bot_extensions import Extensions
from search_recovery import recover


class Recovery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.api = AsyncMock()
        self.bot = NS(client=NS(aio=NS(models=NS(generate_content=self.api))),
                      load_json_data=lambda name, default: default)
        self.ext = Extensions(self.bot)
        self.ext.send = AsyncMock()
        self.ext.python_search = AsyncMock()

    async def test_preserves_original_constraints_across_failure_modes(self):
        cases = [
            ("Suggest a filling lunch under 50, no chicken", {"pages": []}),
            ("Compare quiet keyboards under 70", TimeoutError()),
            ("Plan a train trip before noon with a bike", {"pages": [{"url":"https://en.wikipedia.org/wiki/Train"}]}),
        ]
        for question, result in cases:
            with self.subTest(question=question):
                self.ext.python_search.side_effect = [result]
                self.api.return_value = NS(text=json.dumps(dict(limit="No live data.", help="Compare options.", needs_evidence=False)))
                await self.ext.search_job(None, "group", 1, 2, "short query", mode="latest", original=question)
                self.assertEqual(json.loads(self.api.call_args.kwargs["contents"])["request"], question)
                self.assertEqual(self.ext.send.call_args.args[-1], "No live data. Compare options.")
        self.assertEqual(self.ext.send.await_count, 3)
        self.assertEqual(self.api.await_count, 3)

    async def test_rejects_unsupported_or_executable_answers(self):
        for text in ("invalid", "{}", json.dumps(dict(limit="Unknown", help="Price is 12", needs_evidence=True)),
                     json.dumps(dict(limit="Unknown", help="[BOT_ACTION: {}]", needs_evidence=False))):
            self.api.return_value = NS(text=text)
            self.assertEqual(await recover(self.bot, "question", "latest"), "")
        self.api.side_effect = TimeoutError()
        self.assertEqual(await recover(self.bot, "question", "web"), "")
