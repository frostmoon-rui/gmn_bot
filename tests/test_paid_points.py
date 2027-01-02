import unittest
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from paid_gemini import billing_cycle_bounds, reserve_paid_call, text_points, settle_text


class Points(unittest.TestCase):
    def test_billing_cycle_bounds_default_13th(self):
        self.assertEqual(billing_cycle_bounds('2026-12-12'), ('2026-11-13', '2026-12-13'))
        self.assertEqual(billing_cycle_bounds('2026-12-13'), ('2026-12-13', '2027-01-13'))
        self.assertEqual(billing_cycle_bounds('2026-12-31'), ('2026-12-13', '2027-01-13'))
        self.assertEqual(billing_cycle_bounds('2027-01-01'), ('2026-12-13', '2027-01-13'))
        self.assertEqual(billing_cycle_bounds('2027-01-12'), ('2026-12-13', '2027-01-13'))
        self.assertEqual(billing_cycle_bounds('2027-01-13'), ('2027-01-13', '2027-02-13'))
        self.assertEqual(billing_cycle_bounds('2027-01-02', reset_day=1), ('2027-01-01', '2027-02-01'))

    def test_month_rollover(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'db'
            # Spend 2200 pts across Dec 13..Jan 3 (22 days inside the Dec 13 - Jan 12 cycle)
            start = date(2026, 12, 13)
            for offset in range(22):
                day = (start + timedelta(days=offset)).isoformat()
                self.assertTrue(reserve_paid_call(path, 100, cost=100, day=day))
            self.assertFalse(reserve_paid_call(path, 100, cost=50.01, day='2027-01-04'))
            self.assertTrue(reserve_paid_call(path, 100, cost=50, day='2027-01-04'))
            # Jan 12 is still inside the Dec 13 cycle; Jan 13 starts the next cycle
            self.assertFalse(reserve_paid_call(path, 100, day='2027-01-12'))
            self.assertTrue(reserve_paid_call(path, 100, day='2027-01-13'))

    def test_custom_billing_day_override(self):
        with TemporaryDirectory() as folder, patch('paid_gemini.setting', return_value=1):
            path = Path(folder) / 'db'
            for day in range(1, 23):
                self.assertTrue(reserve_paid_call(path, 100, cost=100, day=f'2026-12-{day:02d}'))
            self.assertTrue(reserve_paid_call(path, 100, cost=50, day='2026-12-23'))
            self.assertFalse(reserve_paid_call(path, 100, day='2026-12-31'))
            self.assertTrue(reserve_paid_call(path, 100, day='2027-01-01'))

    def test_text_settlement(self):
        self.assertEqual(text_points('gemini-4-neon',1000,200),3.96)
        with TemporaryDirectory() as folder:
            db = Path(folder) / 'db'
            day = '2026-12-01'
            self.assertTrue(reserve_paid_call(db,100,cost=20,day=day))
            settle_text(db,day,20,'gemini-4-hydrogen',SimpleNamespace(
                prompt_token_count=1000,total_token_count=1200))
            self.assertTrue(reserve_paid_call(db,100,cost=98.02,day=day))
            self.assertFalse(reserve_paid_call(db,100,cost=.01,day=day))
