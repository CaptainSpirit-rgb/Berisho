"""Each stock against simply owning the index: the numbers behind the decision desk.

Return and largest fall over the past year, for the stock and the S&P 500 fund on the
same trading days. Price only (no dividends), like the holdings' performance. Past
returns describe the alternative; they don't say which will do better next.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

import duckdb

YEAR_DAYS = 252
MIN_DAYS = 60
# Prices are stored incrementally, so a split leaves older rows on the old scale. A jump
# this big is far more likely a split than a real move: no comparison beats a wrong one.
MAX_DAILY_MOVE = 0.4


def _max_drawdown(closes: list[float]) -> float:
    peak, worst = closes[0], 0.0
    for c in closes:
        peak = max(peak, c)
        worst = min(worst, c / peak - 1)
    return 100 * worst


def compare_with_index(
    con: duckdb.DuckDBPyConnection, symbol: str, index: str, as_of: dt.date
) -> dict[str, Any] | None:
    """Past-year return and largest fall vs the index, or None without enough history."""
    rows = con.execute(
        """
        SELECT s.trade_date, s.close, i.close
        FROM prices_daily s JOIN prices_daily i USING (trade_date)
        WHERE s.symbol = ? AND i.symbol = ? AND s.trade_date <= ?
          AND s.close > 0 AND i.close > 0
        ORDER BY s.trade_date DESC LIMIT ?
        """,
        [symbol, index, as_of, YEAR_DAYS + 1],
    ).fetchall()
    if len(rows) <= MIN_DAYS:
        return None
    rows.reverse()
    stock, bench = [r[1] for r in rows], [r[2] for r in rows]
    if any(abs(b / a - 1) > MAX_DAILY_MOVE for a, b in zip(stock, stock[1:], strict=False)):
        return None
    ret, bret = 100 * (stock[-1] / stock[0] - 1), 100 * (bench[-1] / bench[0] - 1)
    return {
        "index": index,
        "from": str(rows[0][0]),
        "trading_days": len(rows) - 1,
        "months": round((len(rows) - 1) / 21),
        "return_pct": round(ret, 1),
        "index_return_pct": round(bret, 1),
        "vs_index_pts": round(ret - bret, 1),
        "largest_fall_pct": round(_max_drawdown(stock), 1),
        "index_largest_fall_pct": round(_max_drawdown(bench), 1),
        "note": "Price only. largest_fall = biggest drop from a high within the period.",
    }
