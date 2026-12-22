"""The Sunday deep dive: one weekly packet built by Python, read by Claude Code.

The packet holds the week's numbers (market, sector funds, each stock vs the market),
the daily report's views during the week, the stance scorecard (how past calls did
against the S&P 500), the latest screener candidates and the coming earnings dates.
Every number is computed here; Claude copies them and the validator checks it did.

Run directory: ``data/research/weekly-<date>/`` with ``weekly.json`` (the packet) and
``reports/weekly.json`` (Claude's report) → ``reports/weekly.validated.json``.
"""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

import duckdb

from market_intel.config import Security
from market_intel.research.market import market_context, move_vs_market, report_settings
from market_intel.research.packet import HELD_STANCES, Sources, price_stats
from market_intel.research.portfolio import Position, portfolio_summary

BULLISH = {"add", "hold", "consider_buying"}
BEARISH = {"trim", "review_to_sell", "avoid"}
MIN_DAYS_TO_JUDGE = 7  # calendar days before a call is scored


def _r(v: float | None, n: int = 1) -> float | None:
    return round(v, n) if v is not None else None


def _close(con, symbol: str, day: dt.date) -> float | None:
    row = con.execute(
        "SELECT close FROM prices_daily WHERE symbol = ? AND trade_date <= ? "
        "AND close IS NOT NULL ORDER BY trade_date DESC LIMIT 1",
        [symbol, day],
    ).fetchone()
    return row[0] if row else None


def verdict(stance: str, excess_pts: float | None, days: int) -> str:
    """right / wrong for directional stances once a week has passed; watch is neutral."""
    if excess_pts is None:
        return "no_price"
    if days < MIN_DAYS_TO_JUDGE:
        return "too_early"
    if stance in BULLISH:
        return "right" if excess_pts > 0 else "wrong"
    if stance in BEARISH:
        return "right" if excess_pts < 0 else "wrong"
    return "neutral"


def scorecard(
    con: duckdb.DuckDBPyConnection, as_of: dt.date, window_days: int, benchmark: str
) -> dict[str, Any]:
    """Every stance from the last ``window_days``: return since the call vs the benchmark.
    Excess = stock return minus benchmark return, in points. A bullish call (add, hold,
    consider buying) is right when the stock beat the market; a bearish call when it
    lagged. Small samples: read as a trend, not proof."""
    rows = con.execute(
        "SELECT run_date, ticker, held, stance, confidence, close_at_stance, benchmark_close "
        "FROM stances WHERE run_date >= ? AND run_date <= ? ORDER BY run_date, ticker",
        [as_of - dt.timedelta(days=window_days), as_of],
    ).fetchall()
    bench_now = _close(con, benchmark, as_of)
    calls = []
    for day, ticker, held, stance, conf, c0, b0 in rows:
        c1 = _close(con, ticker, as_of)
        ret = 100 * (c1 / c0 - 1) if c0 and c1 else None
        bret = 100 * (bench_now / b0 - 1) if b0 and bench_now else None
        excess = ret - bret if ret is not None and bret is not None else None
        days = (as_of - day).days
        calls.append(
            {
                "run_date": str(day),
                "ticker": ticker,
                "held": bool(held),
                "stance": stance,
                "confidence": conf,
                "close_at_stance": _r(c0, 2),
                "last_close": _r(c1, 2),
                "return_pct": _r(ret),
                "benchmark_return_pct": _r(bret),
                "excess_pts": _r(excess),
                "days_since": days,
                "verdict": verdict(stance, excess, days),
            }
        )
    by_stance = []
    for stance in sorted({c["stance"] for c in calls}):
        mine = [c for c in calls if c["stance"] == stance]
        scored = [c for c in mine if c["verdict"] in ("right", "wrong")]
        ex = [c["excess_pts"] for c in mine if c["excess_pts"] is not None]
        by_stance.append(
            {
                "stance": stance,
                "calls": len(mine),
                "scored": len(scored),
                "right": sum(c["verdict"] == "right" for c in scored),
                "avg_excess_pts": _r(sum(ex) / len(ex)) if ex else None,
            }
        )
    return {
        "window_days": window_days,
        "benchmark": benchmark,
        "rule": "bullish calls are right when the stock beat the benchmark since the call, "
        f"bearish calls when it lagged; calls younger than {MIN_DAYS_TO_JUDGE} days "
        "aren't scored; watch is neutral",
        "calls": calls,
        "by_stance": by_stance,
    }


def _week_views(con, symbol: str, start: dt.date, end: dt.date) -> list[dict[str, Any]]:
    rows = con.execute(
        "SELECT run_date, report FROM agent_reports WHERE agent = 'cio' AND ticker = ? "
        "AND run_date > ? AND run_date <= ? ORDER BY run_date",
        [symbol, start, end],
    ).fetchall()
    out = []
    for day, report in rows:
        r = json.loads(report) if isinstance(report, str) else report
        out.append(
            {
                "run_date": str(day),
                "headline": r.get("headline"),
                "move": (r.get("move") or {}).get("text"),
                "stance": r.get("stance"),
                "confidence": r.get("confidence"),
                "thesis_status": (r.get("thesis_check") or {}).get("status"),
            }
        )
    return out


def build_weekly_run(
    con: duckdb.DuckDBPyConnection,
    securities: list[Security],
    positions: list[Position],
    settings: dict[str, Any],
    run_dir: Path,
    now: dt.datetime | None = None,
) -> dict[str, Any]:
    from market_intel.collectors.calendar import upcoming
    from market_intel.delivery.digest import _regime, latest_candidates

    now = now or dt.datetime.now(dt.UTC)
    cfg = report_settings(settings)["weekly"]
    bench_cfg = settings.get("benchmark", {})
    bench = bench_cfg.get("symbol", "SPY")
    row = con.execute(
        "SELECT max(trade_date) FROM prices_daily WHERE symbol = ?", [bench]
    ).fetchone()
    as_of = row[0] if row and row[0] else now.astimezone(dt.UTC).date()
    week_start = as_of - dt.timedelta(days=7)
    src = Sources()
    regime = _regime(con, settings)
    market = market_context(con, settings, as_of, regime, src)

    sectors = []
    for etf in dict.fromkeys(s.sector_etf for s in securities if s.sector_etf):
        st = price_stats(con, etf, as_of)
        if st:
            sid = src.add(
                f"prices:{etf}",
                "prices",
                f"{etf} sector fund prices (Yahoo)",
                date=as_of,
                group=f"prices:{etf}",
            )
            sectors.append(
                {
                    "symbol": etf,
                    "source_id": sid,
                    "change_5d_pct": st["change_5d_pct"],
                    "change_1m_pct": st["change_1m_pct"],
                }
            )
    market["sector_funds"] = sectors

    held = {p.symbol for p in positions}
    by_symbol = {s.symbol: s for s in securities}
    for p in positions:
        by_symbol.setdefault(p.symbol, Security(p.symbol, p.symbol))
    today = now.astimezone(dt.UTC).date()
    stocks = []
    upcoming_list = []
    for sym, sec in by_symbol.items():
        sid = src.add(
            f"prices:{sym}",
            "prices",
            f"{sym} daily prices (Yahoo)",
            date=as_of,
            group=f"prices:{sym}",
        )
        st = price_stats(con, sym, as_of)
        views = _week_views(con, sym, week_start, today)
        if views:
            src.add(
                f"research:{sym}",
                "research",
                f"{sym}: this week's daily report cards",
                date=views[-1]["run_date"],
                group=f"research:{sym}",
            )
        nxt = upcoming(con, sym, today)
        if nxt:
            nxt["source_id"] = src.add(
                f"calendar:{sym}",
                "calendar",
                f"{sym} next earnings date (Yahoo calendar)",
                date=nxt["fetched_utc"][:10],
                group=f"calendar:{sym}",
            )
            if nxt["days_away"] <= int(cfg["upcoming_days"]):
                upcoming_list.append({"ticker": sym, **nxt})
        stocks.append(
            {
                "ticker": sym,
                "name": sec.name,
                "held": sym in held,
                "source_id": sid,
                "price": {
                    k: (st or {}).get(k)
                    for k in (
                        "last_close",
                        "change_5d_pct",
                        "change_1m_pct",
                        "change_3m_pct",
                        "change_ytd_pct",
                        "pct_vs_sma_50",
                        "pct_vs_sma_200",
                        "pct_below_52w_high",
                    )
                }
                if st
                else None,
                "vs_market": move_vs_market(st, market),
                "week_views": views,
                "week_views_source_id": f"research:{sym}" if views else None,
                "next_earnings": nxt,
            }
        )

    portfolio = portfolio_summary(con, positions, as_of, bench) if positions else None
    for p in positions:
        src.add(
            f"portfolio:{p.symbol}",
            "portfolio",
            f"Luka's {p.symbol} position (config/portfolio.yaml)",
            group=f"portfolio:{p.symbol}",
        )

    score = scorecard(con, as_of, int(cfg["scorecard_days"]), bench)
    score["source_id"] = src.add(
        "scorecard", "computed", "Stance scorecard (past calls vs the S&P 500)", date=as_of
    )

    cands = latest_candidates(con, [s.symbol for s in securities], settings, now)
    candidates: dict[str, Any] = {"run_date": None, "picks": []}
    if cands and cands.run_date:
        csid = src.add(
            f"screen:{cands.run_date}",
            "screen",
            ("What changed in the" if cands.daily else "Weekly")
            + f" S&P 500 screen of {cands.run_date}",
            date=cands.run_date,
        )
        candidates = {
            "run_date": str(cands.run_date),
            "age_days": cands.age_days,
            "source_id": csid,
            "picks": [
                {
                    k: p.get(k)
                    for k in (
                        "rank",
                        "ticker",
                        "name",
                        "event",
                        "score",
                        "sector",
                        "reasons",
                        "warnings",
                        "new",
                        "on_watchlist",
                    )
                }
                for p in cands.picks[: int(cfg["candidates"])]
            ],
        }

    packet = {
        "kind": "weekly",
        "week_ending": str(as_of),
        "generated_at_utc": now.astimezone(dt.UTC).isoformat(timespec="seconds"),
        "run_dir": str(run_dir),
        "market": market,
        "stocks": stocks,
        "portfolio": portfolio,
        "scorecard": score,
        "candidates": candidates,
        "upcoming_earnings": sorted(upcoming_list, key=lambda u: u["earnings_date"]),
        "rules": {
            "held_stances": HELD_STANCES,
            "no_position_sizing": True,
            "no_price_targets": True,
        },
        "report": "reports/weekly.json",
        "sources": src.items,
    }
    (run_dir / "reports").mkdir(parents=True, exist_ok=True)
    (run_dir / "weekly.json").write_text(
        json.dumps(packet, indent=1, default=str, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return packet


# --------------------------------------------------------------------------- validate
CLAIM_LISTS = ("trends", "calls_review", "next_week")


def validate_weekly(run_dir: Path) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Same checks as the daily report: cited sources exist, numbers are copied, no
    sizing language. Writes ``reports/weekly.validated.json`` and ``validation.json``."""
    from market_intel.research.validate import (
        THESIS_STATUS,
        Context,
        Result,
        _check_prose,
        _claims,
        _collect_values,
    )

    packet = json.loads((run_dir / "weekly.json").read_text(encoding="utf-8"))
    nums: list[float] = []
    _collect_values({k: v for k, v in packet.items() if k != "sources"}, nums)
    ctx = Context(packet["sources"], nums)
    res = Result()
    path = run_dir / packet["report"]
    raw = None
    if not path.exists():
        res.add("weekly", "report missing")
    else:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as exc:
            res.add("weekly", f"report is not valid JSON: {exc}")
    out: dict[str, Any] | None = None
    if isinstance(raw, dict):
        out = {"week_ending": packet["week_ending"]}
        out["summary"] = _check_prose(raw.get("summary"), ctx, res, "weekly.summary")
        mw = raw.get("market_week")
        cleaned = _claims([mw], "text", ctx, res, "weekly.market_week") if mw else []
        out["market_week"] = cleaned[0] if cleaned else None
        for key in CLAIM_LISTS:
            out[key] = _claims(raw.get(key), "text", ctx, res, f"weekly.{key}")
        tickers = {s["ticker"] for s in packet["stocks"]}
        held = {s["ticker"] for s in packet["stocks"] if s["held"]}
        out["holdings"] = []
        for h in raw.get("holdings") or []:
            if not isinstance(h, dict) or h.get("ticker") not in held:
                res.add("weekly.holdings", "not one of Luka's holdings; removed", value=h)
                continue
            claims = _claims([h], "text", ctx, res, f"weekly.holdings.{h['ticker']}")
            if claims:
                c = claims[0]
                if c.get("status") not in THESIS_STATUS:
                    res.add(
                        f"weekly.holdings.{h['ticker']}", "unknown status", value=c.get("status")
                    )
                    c["status"] = None
                out["holdings"].append(c)
        picks = {p["ticker"] for p in packet["candidates"]["picks"]} | tickers
        out["candidates"] = []
        for c in raw.get("candidates") or []:
            if not isinstance(c, dict) or c.get("ticker") not in picks:
                res.add("weekly.candidates", "not in the screen or watchlist; removed", value=c)
                continue
            claims = _claims([c], "text", ctx, res, f"weekly.candidates.{c['ticker']}")
            if claims:
                claims[0]["check_next"] = _check_prose(
                    c.get("check_next"), ctx, res, f"weekly.candidates.{c['ticker']}.check_next"
                )
                out["candidates"].append(claims[0])
        used = set()
        for key in ("market_week",):
            if out.get(key):
                used |= set(out[key]["source_ids"])
        for key in (*CLAIM_LISTS, "holdings", "candidates"):
            for c in out[key]:
                used |= set(c["source_ids"])
        out["_sources"] = {sid: packet["sources"][sid] for sid in used}
    summary = res.summary()
    summary["publishable"] = bool(out and (out.get("summary") or out.get("trends")))
    validation = {"summary": summary, "issues": res.issues}
    (run_dir / "validation.json").write_text(
        json.dumps(validation, indent=1, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    if out is not None:
        out["validation"] = summary
        (run_dir / "reports" / "weekly.validated.json").write_text(
            json.dumps(out, indent=1, ensure_ascii=False) + "\n", encoding="utf-8"
        )
    return out, validation
