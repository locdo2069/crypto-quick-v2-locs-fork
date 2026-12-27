"""What the crowd is buying: taker order flow from Kalshi's public trade feed.

Kalshi's API has no comments, leaderboard or trader identities, but every
public trade says which side the taker (the person crossing the spread) was
betting on. Summing that over a window is the money-weighted "what the chat
says". The bot only logs it; `kbot-report` checks afterwards whether going
with (or against) the crowd would have paid.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class Flow:
    yes_contracts: float
    no_contracts: float
    trades: int

    @property
    def total(self) -> float:
        return self.yes_contracts + self.no_contracts

    @property
    def yes_share(self) -> float | None:
        return self.yes_contracts / self.total if self.total > 0 else None

    @property
    def crowd_side(self) -> str | None:
        s = self.yes_share
        if s is None or s == 0.5:
            return None
        return "yes" if s > 0.5 else "no"


def taker_side(t: dict) -> str | None:
    side = t.get("taker_outcome_side") or t.get("taker_side")
    return side if side in ("yes", "no") else None


def flow_from_trades(trades: list[dict]) -> Flow:
    yes = no = 0.0
    n = 0
    for t in trades:
        if t.get("is_block_trade"):
            continue
        side = taker_side(t)
        try:
            c = float(t.get("count_fp", t.get("count", 0)))
        except (TypeError, ValueError):
            continue
        if side == "yes":
            yes += c
        elif side == "no":
            no += c
        else:
            continue
        n += 1
    return Flow(yes, no, n)


def crowd_summary(rows: list[tuple[str, float, str, float]], heavy: float = 0.65) -> list[str]:
    """rows: (crowd_side, yes_share, result, yes_mid_at_snapshot).

    Compares the crowd side's win rate with what its price implied: a side
    bought at 60c should win 60% of the time just to break even.
    """
    out = []
    for label, keep in (("all windows", lambda s: True),
                        (f"crowd >= {heavy:.0%} one way", lambda s: max(s, 1 - s) >= heavy)):
        sel = [r for r in rows if r[0] in ("yes", "no") and r[2] in ("yes", "no") and keep(r[1])]
        if not sel:
            continue
        wins = sum(side == res for side, _, res, _ in sel)
        implied = sum(mid if side == "yes" else 1 - mid for side, _, _, mid in sel) / len(sel)
        rate = wins / len(sel)
        out.append(f"  {label:24s} n={len(sel):4d}  crowd side won {rate:.1%}  price implied {implied:.1%}  "
                   f"edge {100 * (rate - implied):+.1f}c/contract before fees")
    return out
