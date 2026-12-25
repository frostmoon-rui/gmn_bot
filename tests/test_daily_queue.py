import asyncio
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import daily_report as report
from evolution_queue import batch


class ReportTests(unittest.TestCase):
    def test_status_and_delta(self):
        rows = [dict(key="memory_precision", score=2)]
        q = dict(wishes=rows, paused=False, receipts={})
        self.assertIn(report.MSG["waiting"], report.queue_summary(q))
        q["receipts"][batch(rows)] = "reviewed"
        self.assertIn(report.MSG["reviewed"], report.queue_summary(q))
        q.update(paused=True, claim={"nonce": "private"})
        line = report.queue_summary(q, [])
        self.assertIn(report.MSG["paused"], line)
        self.assertIn(report.MSG["claimed"], line)
        self.assertIn(report.MSG["changes"].format(1, 0, 0), line)
        self.assertNotIn("private", line)
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIn(line, report.build_daily_report(Path(tmp), queue_line=line))

    def test_offline_retains_last_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "marker"
            rows = [dict(key="source_checking", score=2)]
            report.mark_sent(marker, "2026-12-24", "22:30", rows)
            with patch.dict(os.environ, GMN_QUEUE_SSH="test"), patch("evolution_queue.exchange", side_effect=TimeoutError):
                self.assertEqual(asyncio.run(report.queue_for_report(marker)), (report.MSG["offline"], rows))
