import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
import sqlite3

import daily_report as report


class ReportRecoveryTests(unittest.TestCase):
    def test_midnight_catchup_and_restart(self):
        with tempfile.TemporaryDirectory() as d:
            marker = Path(d) / "state.json"
            def due(hour, minute=0):
                return report.report_due(marker, datetime(2026, 12, 30, hour, minute, tzinfo=report.BEIJING))
            self.assertIsNone(due(10))
            report.mark_sent(marker, "2026-12-28", "22:30")
            self.assertIsNone(due(7, 59))
            self.assertEqual(due(8), "2026-12-29")
            self.assertTrue(report.reserve_report(marker, "2026-12-29"))
            self.assertFalse(report.reserve_report(marker, "2026-12-29"))
            self.assertIsNone(due(9))
            report.mark_sent(marker, "2026-12-29", "09:00")
            self.assertIsNone(due(22, 29))
            self.assertEqual(due(22, 30), "2026-12-30")
            marker.write_text("broken")
            self.assertIsNone(due(10))

    def test_journal_without_desktop_logs(self):
        with tempfile.TemporaryDirectory() as d, patch.object(
            report, "_journal", return_value="[Model route] sample chat ok None 23 ms\n[Earthquake reports]: official 10"
        ):
            stats = report._collect_log_stats(Path(d), "2026-12-29")
            self.assertEqual(stats["eq_official_ok"], 1)
            self.assertEqual(stats["routes"]["sample"]["ok"], 1)

    def test_beijing_counts_and_distinct_topics(self):
        with tempfile.TemporaryDirectory() as d:
            db = sqlite3.connect(Path(d) / "autonomy.local.sqlite3")
            start = datetime(2026, 12, 29, tzinfo=report.BEIJING).timestamp()
            db.execute("CREATE TABLE autonomy_desires(source,topic,at)")
            db.executemany("INSERT INTO autonomy_desires VALUES(?,?,?)",
                           [("social", "x", start), ("friction", "x", start+86400), ("outcome","y",start)])
            db.commit()
            db.close()
            counts = report._activity(Path(d), "2026-12-29")
            self.assertEqual((counts["votes"], counts["topics"], counts["core"]), (1, 1, "?"))
