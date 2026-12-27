"""Print Crypto Quick v2's results from the data folder:  python show_results.py

The totals match the shared wallet: only bets whose first fill is at or after
v2_balance.json's start, and open cost includes the fee. Older rows stay in
the databases but are not added into the printed balance.

"needed" is the win rate that breaks even at the prices paid: a 40c contract has
to win 40% of the time. "+/-" is how far the win rate can be off by luck alone
(95%), so until won minus needed is bigger than that, the result proves nothing.
"""
import glob
import json
import os
import sqlite3
import time


def edge(won, bets, paid):
    if not bets or not paid:
        return ""
    luck = 1.96 * sum(p * (1 - p) for p in paid) ** 0.5 / len(paid)
    return f"  won {won / bets:.0%}, needed {sum(paid) / len(paid):.0%} (+/- {luck:.0%})"


here = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
start_path = os.path.join(here, "v2_balance.json")
start = json.load(open(start_path)) if os.path.exists(start_path) else None
start_ts = float(start["start_ts"]) if start else None
tw = tl = skipped = 0
tp = opened = 0.0
paid_all = []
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
    paid = [c for (c,) in db.execute(
        "SELECT SUM(count*price + fee) / SUM(count) FROM fills WHERE action='buy' AND ticker IN "
        "(SELECT ticker FROM settlements WHERE contracts > 0) GROUP BY ticker HAVING MIN(ts) >= ?", (start_ts or 0,))]
    paid_all += paid
    w = sum(1 for (p,) in rows if p > 0)
    pnl = sum(p for (p,) in rows)
    coin = os.path.basename(path)[4:-8].upper()
    print(f"{coin:5} {w}-{len(rows) - w}  P&L ${pnl:+.2f}  open ${op:.2f}{edge(w, len(rows), paid)}")
    tw, tl, tp, opened, skipped = tw + w, tl + len(rows) - w, tp + pnl, opened + op, skipped + old
print(f"TOTAL {tw}-{tl}  P&L ${tp:+.2f}  open ${opened:.2f}{edge(tw, tw + tl, paid_all)}")
if start:
    extra = f"  ({skipped} older settled bets are still in the files and are not in this balance)" if skipped else ""
    print(f"balance started at ${start['start_balance']:.2f} on "
          f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(start['start_ts']))}; now about ${start['start_balance'] + tp:.2f}"
          f"{extra}")
