import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

from gemini_route import GeminiRoute, HELIUM, HYDROGEN, compact_history, passive_turn
from paid_gemini import reserve_paid_call, settle_text


class Quota(Exception):
    code = 429


class Usage(unittest.IsolatedAsyncioTestCase):
    def test_reservation_and_settlement_share_hour(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "db"
            day = "2026-01-01"
            key = day + " 23", "chat", HYDROGEN
            self.assertTrue(reserve_paid_call(path, 100, day=day, cost=20, meter=key))
            self.assertTrue(reserve_paid_call(path, 100, day=day, cost=5, meter=key))
            self.assertFalse(reserve_paid_call(path, 100, day=day, cost=90, meter=key))
            settle_text(path, day, 20, HYDROGEN, NS(prompt_token_count=1000, total_token_count=1200), meter=key)
            db = sqlite3.connect(path)
            try:
                self.assertEqual(db.execute("SELECT * FROM hourly_usage").fetchone(),
                                 (*key, 2, 6.98, 1, 1000, 200))
                self.assertEqual(db.execute("SELECT calls FROM daily_calls").fetchone()[0], 6.98)
            finally:
                db.close()

    def test_keep_whole_turns(self):
        turns = [NS(role=role, parts=[NS(text=value)]) for role, value in
                 [("user", "x"*4000), ("model", "old"), ("user", "ask"),
                  ("model", "reply"), ("user", "continue")]]
        self.assertEqual(compact_history(turns, "x"*4100), "user: ask\nmodel: reply\nuser: continue")

    async def test_quota_uses_free_lite_first(self):
        call = AsyncMock(side_effect=[Quota(), Quota(), NS(text="free"), NS(text="again")])
        route = GeminiRoute(NS(aio=NS(models=NS(generate_content=call))),
                            NS(FREE_FLASH_MODELS=("gemini-3.5-flash-lite",)))
        with patch("paid_gemini.generate_paid") as paid:
            for _ in range(2):
                result = await route.generate_content(model=HELIUM, contents="hello")
                self.assertEqual(result.provider, "gemini-3.5-flash-lite")
            paid.assert_not_awaited()

    async def test_passive_reply_never_uses_paid_text(self):
        route = GeminiRoute(NS(aio=NS(models=NS(generate_content=AsyncMock(side_effect=TimeoutError)))),
                            NS(call_mimo_direct_question=AsyncMock(return_value="ok")))
        guard = passive_turn.set(True)
        try:
            with patch("paid_gemini.generate_paid") as paid:
                await route.generate_content(model=HYDROGEN, contents="hello")
                paid.assert_not_awaited()
        finally:
            passive_turn.reset(guard)
