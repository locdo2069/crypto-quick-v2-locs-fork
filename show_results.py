"""Print Crypto Quick v2's results from the data folder:  python show_results.py

The totals match the shared wallet: only bets whose first fill is at or after
v2_balance.json's start, and open cost includes the fee. Older rows stay in
the databases but are not added into the printed balance.
"""
import glob
import json
import os
import sqlite3
import time

here = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
start_path = os.path.join(here, "v2_balance.json")
start = json.load(open(start_path)) if os.path.exists(start_path) else None
start_ts = float(start["start_ts"]) if start else None
tw = tl = skipped = 0
tp = opened = 0.0
since = "SELECT ticker FROM fills WHERE action='buy' GROUP BY ticker HAVING MIN(ts) >= ?"
for path in sorted(glob.glob(os.path.join(here, "cq2_*.sqlite3"))):
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    if start_ts is None:
        rows = db.execute("SELECT pnl FROM settlements WHERE contracts > 0").fetchall()
        op = db.execute("SELECT COALESCE(SUM(count*price),0) FROM fills WHERE action='buy' "
                        "AND ticker NOT IN (SELECT ticker FROM settlements)").fetchone()[0]
        old = 0
    else:
        rows = db.execute(
            f"SELECT pnl FROM settlements WHERE contracts > 0 AND ticker IN ({since})", (start_ts,)
        ).fetchall()
        op = db.execute(
            f"SELECT COALESCE(SUM(count*price + fee),0) FROM fills WHERE action='buy' AND ticker IN ({since}) "
            "AND ticker NOT IN (SELECT ticker FROM settlements)",
            (start_ts,),
        ).fetchone()[0]
        old = db.execute(
            "SELECT COUNT(*) FROM settlements WHERE contracts > 0 AND ticker NOT IN "
            "(SELECT ticker FROM fills WHERE action='buy' GROUP BY ticker HAVING MIN(ts) >= ?)",
            (start_ts,),
        ).fetchone()[0]
    w = sum(1 for (p,) in rows if p > 0)
    pnl = sum(p for (p,) in rows)
    coin = os.path.basename(path)[4:-8].upper()
    print(f"{coin:5} {w}-{len(rows) - w}  P&L ${pnl:+.2f}  open ${op:.2f}")
    tw, tl, tp, opened, skipped = tw + w, tl + len(rows) - w, tp + pnl, opened + op, skipped + old
print(f"TOTAL {tw}-{tl}  P&L ${tp:+.2f}  open ${opened:.2f}")
if start:
    extra = f"  ({skipped} older settled bets are still in the files and are not in this balance)" if skipped else ""
    print(f"balance started at ${start['start_balance']:.2f} on "
          f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(start['start_ts']))}; now about ${start['start_balance'] + tp:.2f}"
          f"{extra}")