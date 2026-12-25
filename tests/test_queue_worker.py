import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tools import queue_worker as worker


class ReceiptTests(unittest.TestCase):
    def test_replay_requires_local_outcome_and_matching_claim(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            state = dict(wishes=[dict(key="group_timing", score=4)], receipts={}, paused=False)
            claim = worker.queue.reserve(state)
            dest = root / claim["nonce"]
            dest.mkdir()
            (dest / "claim.json").write_text(json.dumps(claim))
            self.assertFalse(worker.recover_receipt(root, state))
            (dest / "outcome.json").write_text(json.dumps(dict(result="reviewed")))
            with patch.object(worker.queue, "exchange", side_effect=lambda f: f(state)):
                self.assertTrue(worker.recover_receipt(root, state))
                self.assertFalse(worker.recover_receipt(root, state))
            self.assertEqual(state["receipts"][claim["batch"]], "reviewed")

    def test_reject_remote_path(self):
        with self.assertRaises(ValueError):
            worker.recover_receipt(Path.cwd(), {"claim": {"nonce": "../other"}})
