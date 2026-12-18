"""Show the local paid points ledger without reading messages or API keys."""
import argparse
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import sqlite3


def report(path, day):
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        total = db.execute("SELECT calls FROM daily_calls WHERE day=?", (day,)).fetchone()
        total = total[0] if total else 0
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        try:
            from paid_gemini import MONTH_POINTS, BUDGET_POINTS_PER_USD
        finally:
            sys.path.pop(0)
        spent = db.execute("SELECT COALESCE(SUM(calls),0) FROM daily_calls WHERE day LIKE ?", (day[:7]+"-%",)).fetchone()[0]
        print(f"{day[:7]} local estimate: {spent:.2f}/{MONTH_POINTS} points, "
              f"USD {spent/BUDGET_POINTS_PER_USD:.2f} used, {max(0,MONTH_POINTS-spent)/BUDGET_POINTS_PER_USD:.2f} remaining")
        rows = []
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='hourly_usage'").fetchone():
            rows = db.execute("""SELECT hour,purpose,model,attempts,points,settled,input_tokens,output_tokens
                FROM hourly_usage WHERE hour LIKE ? ORDER BY hour,purpose,model""", (day + " %",)).fetchall()
        print("Beijing hour | purpose | model | attempts | points | token settlements | input | output incl. thinking")
        for row in rows:
            print(*row, sep=" | ")
        print(f"{day} total: {total:.2f} points. Unattributed: {total - sum(r[4] for r in rows):.2f} points.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("day", nargs="?", type=date.fromisoformat,
                        default=datetime.now(timezone(timedelta(hours=8))).date())
    report(Path(__file__).resolve().parents[1] / "paid_gemini_usage.sqlite3", parser.parse_args().day.isoformat())
