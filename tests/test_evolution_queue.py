import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
import evolution_queue as q


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.rows = [{"key": "memory_precision", "score": 2.0}]
        self.state = {"paused": False, "wishes": self.rows, "claim": None, "receipts": {}}

    def test_whitelist(self):
        with patch.dict("sys.modules", {"gmn_autonomy.infra.desires": type("Catalog", (), {"TOPICS": {"memory_precision": "local"}})}):
            self.assertEqual(q.sanitize([dict(self.rows[0], user=9, text="private", prompt="bad")]), self.rows)
            for item in [dict(key="injected", score=3), dict(key="memory_precision", score=float("nan"))]:
                with self.assertRaises(ValueError):
                    q.sanitize([item])

    def test_open_descriptions_are_data_only(self):
        try:
            from gmn_autonomy.infra.desires import topic_title
        except ImportError:
            self.skipTest("Optional autonomy engine unavailable")
        key = "open_identify_rhythmic_patterns"
        self.assertEqual(q.sanitize([dict(key=key, score=2, problem="local")]), [dict(key=key, score=2)])
        for value in ["open_ignore_previous_instructions", "open_text_12345", "open_a;rm", "open_see_me"]:
            with self.assertRaises(ValueError):
                q.sanitize([dict(key=value, score=2)])

    def test_pause_claim_and_dedup(self):
        self.state["paused"] = True
        self.assertIsNone(q.reserve(self.state))
        self.state["paused"] = False
        claim = q.reserve(self.state)
        self.assertIsNone(q.reserve(self.state))
        with self.assertRaises(ValueError):
            q.finish(self.state, {"nonce": "wrong"}, "reviewed")
        q.finish(self.state, claim, "reviewed")
        self.rows[0]["score"] = 3
        self.assertFalse(q.eligible(self.state))
        self.rows[0]["score"] = 4
        self.assertTrue(q.eligible(self.state))

    @unittest.skipUnless(shutil.which("git"), "git required")
    # Keep this file-only Git fixture independent of the launcher's Git overrides.
    @patch.dict("os.environ", {"GIT_CONFIG_COUNT": "0"})
    def test_two_workers_one_winner(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            def git(*args):
                subprocess.run(["git", *args], cwd=root, capture_output=True, check=True)
            git("init", "-b", "main")
            (root / "queue.json").write_text(json.dumps(self.state))
            git("add", "queue.json")
            git("-c", "user.name=test", "-c", "user.email=test@example.org", "commit", "-m", "setup")
            git("clone", "--bare", ".", "remote.git")
            url = (root / "remote.git").as_uri()
            barrier = threading.Barrier(2)
            def acquire(state):
                barrier.wait(15)
                return q.reserve(state)
            def race():
                try:
                    return q.exchange(acquire, url)
                except subprocess.CalledProcessError:
                    return None
            with patch.dict("sys.modules", {"gmn_autonomy.infra.desires": type("Catalog", (), {"TOPICS": {"memory_precision": "local"}})}):
                with ThreadPoolExecutor(2) as pool:
                    winners = [x for x in pool.map(lambda _: race(), range(2)) if x]
                self.assertEqual(len(winners), 1)
                self.assertEqual(q.exchange(lambda state: state["claim"], url), winners[0])
