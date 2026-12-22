"""Portfolio-level view: what the holdings add up to, computed here so the agents copy
numbers instead of making them up.

* sector and style split (growth / defensive / cyclical) by current value
* themes (e.g. big tech and AI) that cut across sectors
* how closely the holdings move together (daily-return correlation) and with the market
* each holding's contribution to the total return, in percentage points
* for watchlist stocks Luka doesn't own: whether owning it would add a new kind of risk or
  more of the same (same sector, same theme, or prices that move together)

Facts only. What to do about concentration is Luka's call.
"""

from __future__ import annotations

import datetime as dt
import math
from typing import Any

import duckdb

ETF_SECTOR = {
    "XLK": "Information Technology",
    "XLC": "Communication Services",
    "XLY": "Consumer Discretionary",
    "XLP": "Consumer Staples",
    "XLV": "Health Care",
    "XLF": "Financials",
    "XLI": "Industrials",
    "XLE": "Energy",
    "XLB": "Materials",
    "XLU": "Utilities",
    "XLRE": "Real Estate",
}
DEFAULT_STYLE = {
    "growth": ["Information Technology", "Communication Services", "Consumer Discretionary"],
    "defensive": ["Consumer Staples", "Health Care", "Utilities"],
    # anything else is cyclical (financials, industrials, energy, materials, real estate)
}
DEFAULT_THEMES = {
    "Big tech & AI": [
        "AAPL",
        "MSFT",
        "NVDA",
        "GOOGL",
        "GOOG",
        "AMZN",
        "META",
        "AVGO",
        "AMD",
        "TSM",
        "ORCL",
        "TSLA",
        "PLTR",
        "SMCI",
        "MU",
        "SNDK",
    ],
}


def exposure_settings(settings: dict[str, Any]) -> dict[str, Any]:
    user = settings.get("portfolio_view") or {}
    return {
        "correlation_days": int(user.get("correlation_days", 120)),
        "high_correlation": float(user.get("high_correlation", 0.6)),
        "style": user.get("style") or DEFAULT_STYLE,
        "themes": user.get("themes") or DEFAULT_THEMES,
    }


def _sector(con, symbol: str, sector_etf: str | None) -> str:
    try:
        row = con.execute(
            "SELECT sector FROM screen_universe WHERE ticker = ? AND sector IS NOT NULL LIMIT 1",
            [symbol],
        ).fetchone()
    except duckdb.CatalogException:
        row = None
    if row:
        return str(row[0])
    return ETF_SECTOR.get(sector_etf or "", "Unknown")


def _style(sector: str, styles: dict[str, list[str]]) -> str:
    for name, sectors in styles.items():
        if sector in sectors:
            return name
    return "cyclical" if sector != "Unknown" else "unknown"


def _returns(con, symbol: str, as_of: dt.date, n: int) -> dict[dt.date, float]:
    rows = con.execute(
        """
        SELECT trade_date, coalesce(adj_close, close) FROM prices_daily
        WHERE symbol = ? AND trade_date <= ? AND coalesce(adj_close, close) IS NOT NULL
        ORDER BY trade_date DESC LIMIT ?
        """,
        [symbol, as_of, n + 1],
    ).fetchall()
    rows = list(reversed(rows))
    return {rows[i][0]: rows[i][1] / rows[i - 1][1] - 1 for i in range(1, len(rows))}


def correlation(a: dict[dt.date, float], b: dict[dt.date, float], min_days: int = 40):
    days = sorted(set(a) & set(b))
    if len(days) < min_days:
        return None
    x, y = [a[d] for d in days], [b[d] for d in days]
    mx, my = sum(x) / len(x), sum(y) / len(y)
    sx = math.sqrt(sum((v - mx) ** 2 for v in x))
    sy = math.sqrt(sum((v - my) ** 2 for v in y))
    if not sx or not sy:
        return None
    return round(sum((p - mx) * (q - my) for p, q in zip(x, y, strict=True)) / (sx * sy), 2)


def _ranked(shares: dict[str, float]) -> dict[str, float]:
    return {k: round(v, 1) for k, v in sorted(shares.items(), key=lambda kv: -kv[1])}


def _overlaps(sym, sector, holdings, corr, cfg) -> list[dict[str, Any]]:
    """Per holding, why ``sym`` would add more of the same risk. Low correlation over a few
    months isn't enough to call two stocks in one sector or theme different."""
    out = []
    for h in holdings:
        why = []
        if sector != "Unknown" and sector == h["sector"]:
            why.append(f"same sector: {sector}")
        for name, members in cfg["themes"].items():
            if {sym, h["symbol"]} <= {m.upper() for m in members}:
                why.append(f"same theme: {name}")
        c = corr.get(h["symbol"])
        if c is not None and c >= cfg["high_correlation"]:
            why.append(f"moves together: {c:.2f}")
        if why:
            out.append({"holding": h["symbol"], "why": why})
    return out


def portfolio_exposure(
    con: duckdb.DuckDBPyConnection,
    portfolio: dict[str, Any] | None,
    sector_etfs: dict[str, str | None],
    watchlist: list[str],
    as_of: dt.date,
    settings: dict[str, Any],
) -> dict[str, Any] | None:
    """The exposure block for the manifest (``portfolio.exposure``), or None."""
    positions = [p for p in (portfolio or {}).get("positions") or [] if "value_usd" in p]
    total = sum(p["value_usd"] for p in positions)
    if not positions or not total:
        return None
    cfg = exposure_settings(settings)
    bench = settings.get("benchmark", {}).get("symbol", "SPY")
    n = cfg["correlation_days"]

    holdings, by_sector, by_style = [], {}, {}
    invested = sum(p["invested_usd"] for p in positions)
    for p in positions:
        sym = p["symbol"]
        sector = _sector(con, sym, sector_etfs.get(sym))
        style = _style(sector, cfg["style"])
        share = 100 * p["value_usd"] / total
        by_sector[sector] = by_sector.get(sector, 0.0) + share
        by_style[style] = by_style.get(style, 0.0) + share
        holdings.append(
            {
                "symbol": sym,
                "sector": sector,
                "style": style,
                "share_pct": round(share, 1),
                "contribution_pts": round(100 * p["gain_usd"] / invested, 1)
                if invested and p.get("gain_usd") is not None
                else None,
            }
        )
    themes = []
    for name, members in cfg["themes"].items():
        held = [h for h in holdings if h["symbol"] in {m.upper() for m in members}]
        if held:
            themes.append(
                {
                    "theme": name,
                    "holdings": [h["symbol"] for h in held],
                    "share_pct": round(sum(h["share_pct"] for h in held), 1),
                }
            )

    rets = {s: _returns(con, s, as_of, n) for s in [h["symbol"] for h in holdings] + [bench]}
    pairs = []
    syms = [h["symbol"] for h in holdings]
    for i, a in enumerate(syms):
        for b in syms[i + 1 :]:
            c = correlation(rets[a], rets[b])
            if c is not None:
                pairs.append({"pair": f"{a}-{b}", "correlation": c})
    for h in holdings:
        h["correlation_with_market"] = correlation(rets[h["symbol"]], rets[bench])

    others = []
    for sym in watchlist:
        if sym in syms:
            continue
        r = _returns(con, sym, as_of, n)
        cs = {h: correlation(r, rets[h]) for h in syms}
        cs = {h: c for h, c in cs.items() if c is not None}
        sector = _sector(con, sym, sector_etfs.get(sym))
        overlaps = _overlaps(sym, sector, holdings, cs, cfg)
        if not cs and not overlaps:
            continue  # nothing to judge it by
        top = max(cs, key=lambda h: cs[h]) if cs else None
        others.append(
            {
                "symbol": sym,
                "sector": sector,
                "style": _style(sector, cfg["style"]),
                "most_correlated_holding": top,
                "correlation": cs[top] if top else None,
                "same_kind_of_risk": bool(overlaps),
                "overlaps": overlaps,
            }
        )
    largest = max(holdings, key=lambda h: h["share_pct"])
    return {
        "holdings": holdings,
        "by_sector_pct": _ranked(by_sector),
        "by_style_pct": _ranked(by_style),
        "largest_position": {"symbol": largest["symbol"], "share_pct": largest["share_pct"]},
        "themes": themes,
        "correlations": pairs,
        "watchlist_vs_holdings": others,
        "correlation_window_days": n,
        "note": "Shares are of current value. contribution_pts add up to the total return "
        "(price only). Correlation of daily returns: 1 = move together, 0 = unrelated. "
        "same_kind_of_risk = same sector or theme as a holding, or correlation "
        f"{cfg['high_correlation']:g} or more (see overlaps). Low correlation doesn't offset "
        "having most of the money in one company.",
    }
