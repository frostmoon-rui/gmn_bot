"""Tests for the daily 22:30 Beijing-time runtime status report."""
from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

import daily_report


class DailyReportTests(unittest.TestCase):
    def test_transport_and_circuit_totals(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            startup = root / "logs" / "startup"
            startup.mkdir(parents=True)
            lines = [
                "[Model circuit] scope=private-scope/chat state=open seconds=45",
                "[Model circuit] scope=free state=open",
                "[Model circuit] scope=free state=half-open",
                "[Model circuit] scope=free state=recovered",
                "[Model circuit] scope=free state=open extra-data",
                "[Model route] extra-data chat extra-data extra-data 25 ms",
                "[Chat fallback] extra-data",
            ]
            lines.extend(f"[Model route] mimo chat {error} None 25 ms" for error in (
                "ServerDisconnectedError", "URLError", "ConnectionResetError", "TimeoutError"))
            day = "2026-12-19"
            (startup / f"bot-{day.replace('-', '')}-test.out.log").write_text("\n".join(lines), encoding="utf8")
            report = daily_report.build_daily_report(root, day=day)
            self.assertIn("Circuit opens: 2 | Transport errors: 3", report)
            self.assertNotIn("private-scope", report)
            self.assertNotIn("extra-data", report)

    def test_seconds_until_next_report(self):
        before = datetime(2026, 12, 19, 22, 0, 0, tzinfo=daily_report.BEIJING)
        self.assertEqual(round(daily_report.seconds_until_next_report(before)), 1800)
        after = datetime(2026, 12, 19, 22, 31, 0, tzinfo=daily_report.BEIJING)
        self.assertEqual(round(daily_report.seconds_until_next_report(after)), 86340)

    def test_build_report_aggregates_logs_and_dbs_without_secrets(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            startup = root / "logs" / "startup"
            startup.mkdir(parents=True)
            (root / "local_settings.json").write_text(
                json.dumps({
                    "GEMINI_API_KEY": "super-secret-value-12345",
                    "GEMINI_PAID_DAILY_POINTS": 100,
                }),
                encoding="utf-8",
            )
            (startup / "bot-20261219-073058-042.out.log").write_text(
                "\n".join([
                    "[Model route] gemini-helium chat ok None 1200 ms",
                    "[Model route] gemini-helium chat TimeoutError None 8000 ms",
                    "[Model route] gemini-4-hydrogen chat ok None 2400 ms",
                    "[Chat fallback] paid-helium",
                    "[Vision succeeded]: gemini-helium",
                    "[Vision file hit]: hit",
                    "[QQ Music session]: signed_out",
                    "[Earthquake reports]: official 1196 rows; refresh interval 1800s",
                ]),
                encoding="utf-8",
            )
            (startup / "desktop-bot-supervisor.log").write_text(
                "2026-12-19T08:00:00+08:00 Python exited with code . Retrying in 15 seconds.\n",
                encoding="utf-8",
            )
            paid_db = root / "paid_gemini_usage.sqlite3"
            with closing(sqlite3.connect(paid_db)) as conn:
                conn.execute("CREATE TABLE daily_calls (day TEXT PRIMARY KEY, calls REAL)")
                conn.execute("INSERT INTO daily_calls VALUES ('2026-12-19', 12.5)")
                conn.execute(
                    "CREATE TABLE hourly_usage (hour TEXT, purpose TEXT, model TEXT, attempts INT, points REAL)"
                )
                conn.execute("INSERT INTO hourly_usage VALUES ('2026-12-19 10', 'chat', 'gemini-helium', 2, 12.5)")
                conn.commit()

            report = daily_report.build_daily_report(
                root,
                day="2026-12-19",
                now=datetime(2026, 12, 19, 22, 30, 0, tzinfo=daily_report.BEIJING),
            )
            self.assertNotIn("super-secret-value-12345", report)
            self.assertIn("2026-12-19", report)
            self.assertIn("gemini-helium", report)
            self.assertIn("gemini-4-hydrogen", report)
            self.assertIn("12.50 / 100", report)
            self.assertIn("signed_out", report)
            self.assertIn("Exits: 1", report)
            self.assertIn("ok 1 | cache 1", report)

    def test_paid_stats_follow_13th_billing_cycle(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            paid_db = root / "paid_gemini_usage.sqlite3"
            with closing(sqlite3.connect(paid_db)) as conn:
                conn.execute("CREATE TABLE daily_calls (day TEXT PRIMARY KEY, calls REAL)")
                conn.execute("INSERT INTO daily_calls VALUES ('2026-12-12', 99.0)")
                conn.execute("INSERT INTO daily_calls VALUES ('2026-12-13', 10.5)")
                conn.execute("INSERT INTO daily_calls VALUES ('2026-12-31', 20.25)")
                conn.execute("INSERT INTO daily_calls VALUES ('2027-01-02', 5.25)")
                conn.execute("INSERT INTO daily_calls VALUES ('2027-01-02/vision', 3.0)")
                conn.commit()
            stats = daily_report._collect_paid_stats(root, "2027-01-02")
            self.assertEqual(stats["billing_day"], 13)
            self.assertEqual(stats["cycle_start"], "2026-12-13")
            self.assertEqual(stats["cycle_end"], "2027-01-13")
            self.assertAlmostEqual(stats["today"], 5.25)
            self.assertAlmostEqual(stats["month"], 36.0)

    def test_daily_send_marker_prevents_duplicates(self):
        with TemporaryDirectory() as tmp:
            marker = Path(tmp) / "state.json"
            self.assertTrue(daily_report.should_send_today(marker, "2026-12-19"))
            daily_report.mark_sent(marker, "2026-12-19", "2026-12-19T22:30:05+08:00")
            self.assertFalse(daily_report.should_send_today(marker, "2026-12-19"))
            self.assertTrue(daily_report.should_send_today(marker, "2026-12-20"))


if __name__ == "__main__":
    unittest.main()
