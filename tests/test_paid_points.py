import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from paid_gemini import reserve_paid_call, text_points, settle_text


class Points(unittest.TestCase):
    def test_month_rollover(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / 'db'
            for day in range(1,23):
                self.assertTrue(reserve_paid_call(path,100,cost=100,day=f'2026-12-{day:02d}'))
            self.assertFalse(reserve_paid_call(path,100,cost=50.01,day='2026-12-23'))
            self.assertTrue(reserve_paid_call(path,100,cost=50,day='2026-12-23'))
            self.assertFalse(reserve_paid_call(path,100,day='2026-12-31'))
            self.assertTrue(reserve_paid_call(path,100,day='2027-01-01'))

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
