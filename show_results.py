"""Print Crypto Quick v2's results from the data folder:  python show_results.py"""
import glob
import json
import os
import sqlite3
import time

here = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
start = json.load(open(os.path.join(here, "v2_balance.json"))) if os.path.exists(os.path.join(here, "v2_balance.json")) else None
tw = tl = 0
tp = opened = 0.0
for path in sorted(glob.glob(os.path.join(here, "cq2_*.sqlite3"))):
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    rows = db.execute("SELECT pnl FROM settlements WHERE contracts > 0").fetchall()
    w = sum(1 for (p,) in rows if p > 0)
    pnl = sum(p for (p,) in rows)
    op = db.execute("SELECT COALESCE(SUM(count*price),0) FROM fills WHERE action='buy' "
                    "AND ticker NOT IN (SELECT ticker FROM settlements)").fetchone()[0]
    coin = os.path.basename(path)[4:-8].upper()
    print(f"{coin:5} {w}-{len(rows) - w}  P&L ${pnl:+.2f}  open ${op:.2f}")
    tw, tl, tp, opened = tw + w, tl + len(rows) - w, tp + pnl, opened + op
print(f"TOTAL {tw}-{tl}  P&L ${tp:+.2f}  open ${opened:.2f}")
if start:
    print(f"balance started at ${start['start_balance']:.2f} on "
          f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(start['start_ts']))}; now about ${start['start_balance'] + tp:.2f}"
          " (P&L above counts every bet in these records)")
