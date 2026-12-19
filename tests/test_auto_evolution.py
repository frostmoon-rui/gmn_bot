import json
from datetime import datetime
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import auto_evolution as evolution


NOW = datetime(2026, 11, 29, 4, 0, tzinfo=evolution.BEIJING)


class AutomaticEvolutionTests(unittest.TestCase):
    def test_single_self_signal_is_enough_with_no_time_or_cooldown_gate(self):
        options = dict(configured=True, paused=False, resume=False, score=2.0, quota=True)
        cases = [
            ({}, "eligible"),
            ({"score": 1.99}, "insufficient_motivation"),
            ({"score": None, "resume": True}, "eligible"),
            ({"quota": False}, "quota_unavailable"),
            ({"paused": True}, "paused"),
            ({"configured": False}, "disabled"),
        ]
        for changes, status in cases:
            with self.subTest(changes=changes):
                self.assertEqual(evolution.decision(**(options | changes)), status)

    def test_only_owner_private_command_persists_pause_and_resume(self):
        pause = "暂停自动进化"
        aliases = ((pause, True), ("恢复自动进化", False))
        self.assertIsNone(evolution.command_action("group", 7, 7, pause, aliases))
        self.assertIsNone(evolution.command_action("private", 8, 7, pause, aliases))
        self.assertIs(evolution.command_action("private", 7, 7, pause + "。", aliases), True)
        self.assertIs(evolution.command_action("private", 7, 7, "resume automatic evolution!"), False)
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            evolution.update(root, paused=True)
            evolution.update(root, triggered_at=NOW.timestamp(), checked_day="2026-11-29")
            self.assertEqual(evolution.state(root), (1, "2026-11-29", NOW.timestamp()))
            evolution.update(root, paused=False)
            self.assertEqual(evolution.state(root), (0, "2026-11-29", NOW.timestamp()))


class LiveTriggerTests(unittest.IsolatedAsyncioTestCase):
    async def test_event_uses_live_runner_only_when_enabled_and_not_paused(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with patch.object(evolution, "_launch", new_callable=AsyncMock) as launch:
                await evolution.trigger_from_event(root, 1)
                launch.assert_not_awaited()
                with patch.object(evolution, "configured", return_value=True):
                    evolution.update(root, paused=True)
                    await evolution.trigger_from_event(root, 1)
                    launch.assert_not_awaited()
                    evolution.update(root, paused=False, triggered_at=NOW.timestamp())
                    await evolution.trigger_from_event(root, 1)
                launch.assert_awaited_once_with(root, 1, "--on-idea", None, None, None, None, None)
