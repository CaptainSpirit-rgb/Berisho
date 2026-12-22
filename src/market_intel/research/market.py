"""Market context for the analytical report: how the S&P 500 and Nasdaq moved, so a
stock's move can be read as stock-specific or market-wide. All numbers are computed
here (the agents copy them, never compute them).

Also holds the ``report:`` settings (daily report and Sunday deep dive).
"""

from __future__ import annotations

import datetime as dt
from typing import Any

import duckdb

DEFAULT_INDEXES = [
    {"symbol": "SPY", "name": "S&P 500"},
    {"symbol": "QQQ", "name": "Nasdaq 100"},
]


def report_settings(settings: dict[str, Any]) -> dict[str, Any]:
    cfg: dict[str, Any] = {
        "enabled": True,
        "telegram": "short",  # short | full
        "raw_data": "bottom",  # bottom | full | off
        "market_indexes": DEFAULT_INDEXES,
        "fallback_to_digest": True,
        "weekly": {"scorecard_days": 120, "upcoming_days": 21, "candidates": 5},
    }
    user = settings.get("report") or {}
    cfg.update({k: v for k, v in user.items() if k != "weekly"})
    cfg["weekly"] = {**cfg["weekly"], **(user.get("weekly") or {})}
    return cfg


def index_symbols(settings: dict[str, Any]) -> list[str]:
    return [str(i["symbol"]) for i in report_settings(settings)["market_indexes"]]


def _r(v: float | None, n: int = 1) -> float | None:
    return round(v, n) if v is not None else None


def market_context(
    con: duckdb.DuckDBPyConnection,
    settings: dict[str, Any],
    as_of: dt.date,
    regime: dict[str, Any] | None,
    sources: Any,
) -> dict[str, Any]:
    """Index moves (1 day, 5 days, 1 month, vs the 200-day average) and the regime, each
    with a ``source_id`` registered in ``sources`` (a packet ``Sources``)."""
    from market_intel.research.packet import price_stats

    indexes = []
    for idx in report_settings(settings)["market_indexes"]:
        sym, name = str(idx["symbol"]), str(idx.get("name") or idx["symbol"])
        sid = sources.add(
            f"prices:{sym}",
            "prices",
            f"{sym} ({name}) daily prices (Yahoo)",
            date=as_of,
            group=f"prices:{sym}",
        )
        s = price_stats(con, sym, as_of)
        if not s:
            indexes.append(
                {"symbol": sym, "name": name, "source_id": sid, "note": "no prices collected yet"}
            )
            continue
        indexes.append(
            {
                "symbol": sym,
                "name": name,
                "source_id": sid,
                "last_close": s["last_close"],
                "last_close_date": s["last_close_date"],
                "change_1d_pct": s["change_1d_pct"],
                "change_5d_pct": s["change_5d_pct"],
                "change_1m_pct": s["change_1m_pct"],
                "change_ytd_pct": s["change_ytd_pct"],
                "pct_vs_sma_200": s["pct_vs_sma_200"],
            }
        )
    r = regime or {}
    out: dict[str, Any] = {"indexes": indexes}
    if "regime" in r:
        out["regime"] = regime_block(r, f"prices:{r['benchmark']}")
        sources.add(
            f"prices:{r['benchmark']}",
            "prices",
            f"{r['benchmark']} daily prices (Yahoo)",
            date=as_of,
            group=f"prices:{r['benchmark']}",
        )
    else:
        out["regime"] = {"regime": "unknown"}
    return out


def regime_block(r: dict[str, Any], source_id: str) -> dict[str, Any]:
    """The regime as the agents see it: the call, each indicator's vote, the thesis rule."""
    from market_intel.signals.regime import describe

    out: dict[str, Any] = {
        "regime": r["regime"],
        "rule": r.get("rule") or f"{r['benchmark']} vs its {r['ma_days']}-day average",
        "summary": describe(r),
        "benchmark_close": round(r["close"], 2),
        "benchmark_moving_average": round(r["ma"], 2),
        "benchmark_pct_vs_moving_average": round(100 * (r["close"] / r["ma"] - 1), 1),
        "source_id": source_id,
    }
    if r.get("method") == "multi":
        out["thesis_rule"] = r["thesis_rule"]
        out["vote_regime"] = r["vote_regime"]
        out["score"] = r["score"]
        out["indicators"] = [
            {"name": i["name"], "vote": i["vote"], "value": i["value"], "detail": i["detail"]}
            for i in r["indicators"]
        ]
        out["note"] = (
            "Each indicator votes +1 bullish, 0 neutral, -1 bearish. MIXED = no clear "
            "majority, or the vote (vote_regime) contradicts the thesis rule: "
            "treat the market as a neutral backdrop."
        )
    return out


def move_vs_market(stock: dict[str, Any] | None, market: dict[str, Any]) -> dict[str, Any]:
    """Stock move minus the first index's move (points), for "stock-specific or not"."""
    first = next((i for i in market.get("indexes", []) if "change_1d_pct" in i), None)
    if not stock or not first:
        return {}
    out: dict[str, Any] = {"index": first["symbol"]}
    for k in ("1d", "5d", "1m"):
        a, b = stock.get(f"change_{k}_pct"), first.get(f"change_{k}_pct")
        if a is not None and b is not None:
            out[f"vs_index_{k}_pts"] = _r(a - b)
    return out
