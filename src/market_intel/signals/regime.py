"""Market regime.

The thesis rule (Chau, Deesomsak & Koutmos, 2016) is one line: the benchmark (SPY) above
its 200-day moving average is a bull market, below it a bear market. On its own it
flips on small moves: SPY 0.4% under the average reads as BEAR. So the report uses a
vote of several free indicators, each +1 (bullish), 0 (neutral) or -1 (bearish):

* **trend**: SPY vs its 200-day average, neutral inside a band (default ±2%)
* **cross**: 50-day average vs 200-day average
* **slope**: is the 200-day average rising or falling over the last 20 trading days
* **volatility**: VIX level (calm below 20, stressed above 25); SPY's own 20-day
  realised volatility when VIX isn't collected
* **credit**: high-yield bonds (HYG) vs Treasuries (IEF) against its 100-day average;
  high yield lagging means credit spreads are widening
* **breadth**: share of S&P 500 members above their own 200-day average (needs the
  weekly screener's prices, else skipped)

Net score = sum of votes / indicators available. BULL at +0.33 or more, BEAR at -0.33 or
less, otherwise MIXED. The thesis rule's answer is kept alongside (``thesis_rule``), and
the call is also MIXED when the two contradict each other (the vote says BULL with SPY
under its 200-day average, or BEAR with SPY above it); ``vote_regime`` keeps the vote's.
``regime.method: thesis`` in settings goes back to the single rule.
"""

from __future__ import annotations

import datetime as dt
import math
from typing import Any

import duckdb

DEFAULTS: dict[str, Any] = {
    "method": "multi",  # multi | thesis
    "trend_band_pct": 2.0,
    "slope_days": 20,
    "slope_tolerance_pct": 0.25,
    "vix_symbol": "^VIX",
    "vix_calm": 20.0,
    "vix_stressed": 25.0,
    "realized_vol_calm": 15.0,
    "realized_vol_stressed": 25.0,
    "credit_pair": ["HYG", "IEF"],
    "credit_ma_days": 100,
    "credit_band_pct": 1.0,
    "breadth_min_members": 250,
    "breadth_bull_pct": 60.0,
    "breadth_bear_pct": 40.0,
    "max_stale_days": 7,  # an indicator's data this much older than SPY's is skipped
    "min_net_score": 0.33,
}


def regime_settings(settings: dict[str, Any]) -> dict[str, Any]:
    return {**DEFAULTS, **(settings.get("regime") or {})}


def regime_symbols(settings: dict[str, Any]) -> list[str]:
    """Extra price series the multi-indicator regime needs (VIX, HYG, IEF)."""
    cfg = regime_settings(settings)
    if cfg["method"] != "multi":
        return []
    return [str(cfg["vix_symbol"]), *[str(s) for s in cfg["credit_pair"]]]


def _series(con, symbol: str, as_of: dt.date | None, n: int) -> list[tuple[dt.date, float]]:
    rows = con.execute(
        """
        SELECT trade_date, coalesce(adj_close, close) FROM prices_daily
        WHERE symbol = ? AND trade_date <= coalesce(?, DATE '9999-12-31')
          AND coalesce(adj_close, close) IS NOT NULL
        ORDER BY trade_date DESC LIMIT ?
        """,
        [symbol, as_of, n],
    ).fetchall()
    return list(reversed(rows))


def current_regime(
    con: duckdb.DuckDBPyConnection,
    benchmark: str = "SPY",
    ma_days: int = 200,
    as_of: dt.date | None = None,
) -> str | None:
    """The thesis rule alone: 'bull', 'bear', or None without ``ma_days`` of history."""
    rows = _series(con, benchmark, as_of, ma_days)
    if len(rows) < ma_days:
        return None
    close = rows[-1][1]
    ma = sum(r[1] for r in rows) / ma_days
    return "bull" if close > ma else "bear"


def _vote(value: float, bull_above: float, bear_below: float) -> int:
    return 1 if value > bull_above else -1 if value < bear_below else 0


def _fresh(day: dt.date, ref: dt.date, cfg: dict[str, Any]) -> bool:
    return (ref - day).days <= int(cfg["max_stale_days"])


def _volatility(con, closes, as_of, ref: dt.date, cfg) -> dict[str, Any] | None:
    vix = _series(con, str(cfg["vix_symbol"]), as_of, 1)
    if vix and _fresh(vix[-1][0], ref, cfg):
        v = vix[-1][1]
        return {
            "name": "volatility",
            "label": "VIX",
            "value": round(v, 1),
            "vote": _vote(-v, -float(cfg["vix_calm"]), -float(cfg["vix_stressed"])),
            "detail": f"VIX {v:.1f} (calm < {cfg['vix_calm']:g}, stressed > "
            f"{cfg['vix_stressed']:g})",
        }
    if len(closes) < 22:
        return None
    rets = [math.log(closes[i][1] / closes[i - 1][1]) for i in range(len(closes) - 20, len(closes))]
    mean = sum(rets) / len(rets)
    vol = 100 * math.sqrt(sum((r - mean) ** 2 for r in rets) / (len(rets) - 1) * 252)
    calm, stressed = float(cfg["realized_vol_calm"]), float(cfg["realized_vol_stressed"])
    return {
        "name": "volatility",
        "label": "SPY 20-day volatility",
        "value": round(vol, 1),
        "vote": _vote(-vol, -calm, -stressed),
        "detail": f"realised volatility {vol:.1f}% a year (VIX not collected)",
    }


def _credit(con, as_of, ref: dt.date, cfg) -> dict[str, Any] | None:
    hy_sym, tsy_sym = (str(s) for s in cfg["credit_pair"])
    n = int(cfg["credit_ma_days"])
    hy = dict(_series(con, hy_sym, as_of, n + 10))
    tsy = dict(_series(con, tsy_sym, as_of, n + 10))
    days = sorted(set(hy) & set(tsy))[-n:]
    if len(days) < n or not _fresh(days[-1], ref, cfg):
        return None
    ratio = [hy[d] / tsy[d] for d in days]
    gap = 100 * (ratio[-1] / (sum(ratio) / n) - 1)
    band = float(cfg["credit_band_pct"])
    return {
        "name": "credit",
        "label": f"{hy_sym}/{tsy_sym}",
        "value": round(gap, 1),
        "vote": _vote(gap, band, -band),
        "detail": f"high yield vs Treasuries {gap:+.1f}% vs its {n}-day average "
        "(below = spreads widening)",
    }


def _breadth(con, as_of, ref: dt.date, ma_days: int, cfg) -> dict[str, Any] | None:
    try:
        row = con.execute(
            f"""
            WITH members AS (SELECT DISTINCT ticker FROM screen_universe),
            p AS (
                SELECT symbol, trade_date, close,
                       avg(close) OVER (PARTITION BY symbol ORDER BY trade_date
                           ROWS BETWEEN {ma_days - 1} PRECEDING AND CURRENT ROW) AS ma,
                       count(close) OVER (PARTITION BY symbol ORDER BY trade_date
                           ROWS BETWEEN {ma_days - 1} PRECEDING AND CURRENT ROW) AS n,
                       row_number() OVER (PARTITION BY symbol ORDER BY trade_date DESC) AS rn
                FROM prices_daily
                WHERE symbol IN (SELECT ticker FROM members) AND close IS NOT NULL
                  AND trade_date <= coalesce(?, DATE '9999-12-31')
            )
            SELECT count(*), count(*) FILTER (WHERE close > ma), max(trade_date)
            FROM p WHERE rn = 1 AND n = {ma_days} AND trade_date >= ?
            """,
            [as_of, ref - dt.timedelta(days=int(cfg["max_stale_days"]))],
        ).fetchone()
    except duckdb.CatalogException:
        return None  # the screener hasn't been run on this database
    total, above, last = row
    if not total or total < int(cfg["breadth_min_members"]):
        return None
    pct = 100 * above / total
    return {
        "name": "breadth",
        "label": "S&P 500 breadth",
        "value": round(pct, 1),
        "vote": _vote(pct, float(cfg["breadth_bull_pct"]), float(cfg["breadth_bear_pct"])),
        "detail": f"{pct:.0f}% of {total} S&P 500 members above their {ma_days}-day "
        f"average (prices to {last})",
    }


def assess(
    con: duckdb.DuckDBPyConnection,
    settings: dict[str, Any],
    as_of: dt.date | None = None,
) -> dict[str, Any]:
    """The regime with every indicator behind it. Without ``ma_days`` of benchmark
    history: ``{"benchmark", "history", "needed"}`` and no ``regime`` key."""
    bench = settings.get("benchmark") or {}
    benchmark = str(bench.get("symbol", "SPY"))
    ma_days = int(bench.get("regime_ma_days", 200))
    cfg = regime_settings(settings)
    slope_days = int(cfg["slope_days"])
    closes = _series(con, benchmark, as_of, ma_days + slope_days)
    if len(closes) < ma_days:
        return {"benchmark": benchmark, "history": len(closes), "needed": ma_days}
    ref, close = closes[-1]
    ma = sum(c[1] for c in closes[-ma_days:]) / ma_days
    thesis = "bull" if close > ma else "bear"
    out: dict[str, Any] = {
        "benchmark": benchmark,
        "as_of": ref,
        "close": close,
        "ma": ma,
        "ma_days": ma_days,
        "thesis_rule": thesis,
    }
    if cfg["method"] != "multi":
        out.update(regime=thesis, method="thesis", rule=f"{benchmark} vs its {ma_days}-day average")
        return out

    gap = 100 * (close / ma - 1)
    band = float(cfg["trend_band_pct"])
    ind: list[dict[str, Any]] = [
        {
            "name": "trend",
            "label": f"{benchmark} vs {ma_days}-day average",
            "value": round(gap, 1),
            "vote": _vote(gap, band, -band),
            "detail": f"{benchmark} {gap:+.1f}% vs its {ma_days}-day average "
            f"(neutral within ±{band:g}%)",
        }
    ]
    if len(closes) >= 50:
        ma50 = sum(c[1] for c in closes[-50:]) / 50
        cross = 100 * (ma50 / ma - 1)
        ind.append(
            {
                "name": "cross",
                "label": f"50-day vs {ma_days}-day average",
                "value": round(cross, 1),
                "vote": 1 if cross > 0 else -1,
                "detail": f"50-day average {cross:+.1f}% vs the {ma_days}-day",
            }
        )
    if len(closes) >= ma_days + slope_days:
        ma_then = sum(c[1] for c in closes[:ma_days]) / ma_days
        slope = 100 * (ma / ma_then - 1)
        tol = float(cfg["slope_tolerance_pct"])
        ind.append(
            {
                "name": "slope",
                "label": f"{ma_days}-day average slope",
                "value": round(slope, 2),
                "vote": _vote(slope, tol, -tol),
                "detail": f"{ma_days}-day average {slope:+.2f}% over {slope_days} trading days",
            }
        )
    for extra in (
        _volatility(con, closes, as_of, ref, cfg),
        _credit(con, as_of, ref, cfg),
        _breadth(con, as_of, ref, ma_days, cfg),
    ):
        if extra:
            ind.append(extra)
    score = sum(i["vote"] for i in ind)
    net = score / len(ind)
    need = float(cfg["min_net_score"])
    regime = "bull" if net >= need else "bear" if net <= -need else "mixed"
    vote_regime = regime
    if regime != "mixed" and regime != thesis:
        regime = "mixed"  # the signals disagree: don't let the vote hide it
    out.update(
        regime=regime,
        vote_regime=vote_regime,
        method="multi",
        score=score,
        indicators_used=len(ind),
        net_score=round(net, 2),
        indicators=ind,
        rule=f"{len(ind)}-indicator vote, score {score:+d}",
    )
    return out


def describe(r: dict[str, Any] | None) -> str:
    """One line for messages: 'MIXED (2 bullish, 1 bearish, 2 neutral of 5; SPY -0.4% vs
    its 200-day average, thesis rule BEAR)'."""
    if not r or "regime" not in r:
        if r and "history" in r:
            return f"unknown ({r['benchmark']} has {r['history']} of {r['needed']} days)"
        return "unknown"
    gap = 100 * (r["close"] / r["ma"] - 1)
    where = f"{r['benchmark']} {gap:+.1f}% vs its {r['ma_days']}-day average"
    if r.get("method") != "multi":
        return f"{r['regime'].upper()} ({where})"
    votes = [i["vote"] for i in r.get("indicators") or []]
    counts = (
        f"{votes.count(1)} bullish, {votes.count(-1)} bearish, {votes.count(0)} neutral "
        f"of {len(votes)}"
    )
    vote = r.get("vote_regime", r["regime"])
    if vote != r["regime"]:
        counts = f"signals disagree: vote {vote.upper()}, {counts}"
    return f"{r['regime'].upper()} ({counts}; {where}, thesis rule {r['thesis_rule'].upper()})"
