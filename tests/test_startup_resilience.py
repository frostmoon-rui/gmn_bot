import asyncio
import os
import sys
import unittest
from datetime import datetime
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch

import music_capture as music
from gemini_route import GeminiRoute, HELIUM, passive_turn
from time_interactions import model_greeting


def greet(models):
    return model_greeting(NS(aio=NS(models=models)), dict, [HELIUM],
                          datetime(2025, 1, 1, 9), 1, "en", "fallback")


class Greetings(unittest.IsolatedAsyncioTestCase):
    async def test_passive_failover(self):
        async def stall(**kwargs):
            self.assertTrue(passive_turn.get())
            await asyncio.sleep(20)

        primary = AsyncMock(side_effect=stall)
        mimo = AsyncMock(return_value="Good morning!")
        route = GeminiRoute(NS(aio=NS(models=NS(generate_content=primary))),
                            NS(call_mimo_direct_question=mimo))
        loop = asyncio.get_running_loop()
        start = loop.time()
        with patch("paid_gemini.generate_paid", new_callable=AsyncMock) as paid:
            self.assertEqual(await greet(route), "Good morning!")
        elapsed = loop.time() - start
        self.assertGreaterEqual(elapsed, 2.4)
        self.assertLess(elapsed, 8.5)
        paid.assert_not_called()
        mimo.assert_awaited_once()
        self.assertFalse(passive_turn.get())

    async def test_outer_timeout_restores_context(self):
        async def expire(task, timeout):
            task.close()
            self.assertEqual(timeout, 8.5)
            self.assertTrue(passive_turn.get())
            raise TimeoutError

        with patch("time_interactions.asyncio.wait_for", side_effect=expire) as wait:
            self.assertEqual(await greet(NS(generate_content=AsyncMock())), "fallback")
            wait.assert_awaited_once()
            self.assertEqual(wait.call_args.kwargs["timeout"], 8.5)
        self.assertFalse(passive_turn.get())


class Startup(unittest.TestCase):
    def test_bounds(self):
        for platform, raw, expected in [
            ("linux", "", 25000), ("win32", "invalid", 15000),
            ("linux", "-1", 10000), ("linux", "99999", 45000),
            ("linux", "29000", 29000),
        ]:
            with patch.object(sys, "platform", platform), patch.dict(
                    os.environ, GMN_QQMUSIC_CHECK_TIMEOUT_MS=raw):
                self.assertEqual(music._login_launch_timeout_ms(), expected)

    def test_navigation_limits(self):
        for platform, raw, expected in [
            ("linux", None, 18000), ("win32", None, 10000),
            ("darwin", "invalid", 10000), ("linux", "0", 8000),
            ("linux", "99999", 30000),
        ]:
            with patch.object(sys, "platform", platform), patch.dict(os.environ):
                key = "GMN_QQMUSIC_NAV_TIMEOUT_MS"
                if raw is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = raw
                self.assertEqual(music._login_nav_timeout_ms(), expected)

    def test_renewal_and_player_share_navigation_limit(self):
        page, context = MagicMock(), MagicMock()
        context.cookies.return_value = [{"name": "qm_keyst", "expires": 1}]
        page.goto.return_value = None
        with patch.dict(os.environ, GMN_QQMUSIC_NAV_TIMEOUT_MS="35000"), \
                patch.dict(sys.modules, {"playwright.sync_api": MagicMock()}):
            self.assertEqual(music._player_login_status(page, context), "unknown")
            with patch.object(music, "_player_login_status", return_value="signed_in"):
                self.assertEqual(music._recover_login(page, context, None), "unknown")
        self.assertEqual([c.kwargs["timeout"] for c in page.goto.call_args_list], [30000, 30000])

    def test_timeout_cleanup(self):
        api = MagicMock()
        launch = api.sync_playwright.return_value.__enter__.return_value.chromium.launch_persistent_context
        with patch.dict(sys.modules, {"playwright.sync_api": api}), \
                patch.dict(os.environ, GMN_QQMUSIC_CHECK_TIMEOUT_MS="31000"), \
                patch.object(music, "qqmusic_profile", return_value="fixture"), \
                patch.object(music, "qqmusic_profile_ready", return_value=True), \
                patch.object(music, "qqmusic_browser_executable", return_value=None), \
                patch.object(music, "BROWSER_SLOT") as slot, \
                patch.object(music, "_profile_file_lock") as lock, \
                patch.object(music, "_recover_login", side_effect=TimeoutError):
            self.assertEqual(music.check_qqmusic_login(), "unknown")
            self.assertEqual(launch.call_args.kwargs["timeout"], 31000)
            launch.return_value.close.assert_called_once()
            launch.side_effect = TimeoutError
            self.assertEqual(music.check_qqmusic_login(), "unknown")
            self.assertEqual(slot.release.call_count, 2)
            self.assertEqual(lock.return_value.__exit__.call_count, 2)
