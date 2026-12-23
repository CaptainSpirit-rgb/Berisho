"""Daily digest built from the raw tables.

The digest reads ``prices_daily``, ``filings`` and
``insider_transactions`` directly. Flags (price gap, volume spike, fresh 8-K, insider
buying, news signals) use thresholds from ``config/settings.yaml`` and add points
(``scoring.weights``) that rank "What matters". Times are stored in UTC and shown in Tbilisi time.
"""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any
from zoneinfo import ZoneInfo

import duckdb

from market_intel.collectors.filing_text import main_text
from market_intel.collectors.news import recent_headlines
from market_intel.config import Security
from market_intel.market_days import last_close_day
from market_intel.signals.filing_class import FilingClass, classify
from market_intel.signals.news_quality import NewsRules, same_story

# Plain-language names for common 8-K items (Form 8-K general instructions).
EIGHT_K_ITEMS = {
    "1.01": "material agreement",
    "1.02": "agreement terminated",
    "1.03": "bankruptcy",
    "2.01": "acquisition/disposition completed",
    "2.02": "results of operations",
    "2.03": "new financial obligation",
    "2.05": "exit/restructuring costs",
    "2.06": "material impairment",
    "3.01": "listing/delisting notice",
    "3.02": "unregistered equity sale",
    "4.01": "auditor change",
    "4.02": "prior financials unreliable",
    "5.01": "change in control",
    "5.02": "officer/director change",
    "5.03": "bylaws/charter amended",
    "5.07": "shareholder vote results",
    "7.01": "Reg FD disclosure",
    "8.01": "other events",
    "9.01": "exhibits",
}


@dataclass
class TickerRow:
    symbol: str
    trade_date: dt.date | None = None
    close: float | None = None
    change_1d_pct: float | None = None
    change_5d_pct: float | None = None
    gap_pct: float | None = None
    volume_ratio: float | None = None


DAILY_CANDIDATES_MAX_AGE_DAYS = 4  # the daily list is refreshed by every run-daily


@dataclass
class Candidates:
    """The daily "what changed" list (``daily``), or the latest saved weekly screen when
    there is no newer daily list."""

    run_date: dt.date | None  # None = the screener has never been run
    age_days: int = 0
    stale: bool = False  # older than digest.candidates_max_age_days
    picks: list[dict[str, Any]] = field(default_factory=list)  # best first
    total_saved: int = 0
    daily: bool = False
    price_date: dt.date | None = None
    window_days: int = 5
    more: list[str] = field(default_factory=list)  # changed too, but not shown
    leaders: list[str] = field(default_factory=list)  # top of the long-term screen


@dataclass
class MoveContext:
    """What the stored data says about why a stock made a big one-day move."""

    driver: dict[str, Any] | None = None  # headline naming the move and, ideally, its cause
    peer_news: dict[str, Any] | None = None  # a peer's earnings headline, if no driver
    sector: tuple[str, float] | None = None  # sector fund and its move that day, %
    peers: list[tuple[str, float]] = field(default_factory=list)  # peers' moves that day, %


@dataclass
class Digest:
    generated_at: dt.datetime  # aware, UTC
    display_tz: ZoneInfo
    regime: dict[str, Any] | None
    rows: list[TickerRow]
    flags: list[tuple[str, str]]  # (symbol, text)
    filings: list[dict[str, Any]]
    insiders: list[dict[str, Any]]
    windows: dict[str, int] = field(default_factory=dict)
    market: TickerRow | None = None  # the regime benchmark (SPY), for "vs the market"
    names: dict[str, str] = field(default_factory=dict)
    insider_trades: list[dict[str, Any]] = field(default_factory=list)  # largest first
    news: list[dict[str, Any]] = field(default_factory=list)  # newest first per symbol

    def headlines(self, symbol: str) -> list[dict[str, Any]]:
        return [n for n in self.news if n["symbol"] == symbol]

    sentiment: list[tuple[str, str]] = field(default_factory=list)  # (symbol, line); [] = no news
    sentiment_note: str = ""  # e.g. FinBERT not installed, or baselines still building
    candidates: Candidates | None = None  # latest saved weekly screen
    points: dict[str, float] = field(default_factory=dict)  # flag points per symbol
    news_weight: float = 1.0  # regime multiplier applied to news signals
    moves: dict[str, MoveContext] = field(default_factory=dict)  # big one-day moves
    problems: list[str] = field(default_factory=list)  # run problems, shown at the top
    code_commit: str | None = None  # the app version that built this digest

    def lagging(self) -> list[TickerRow]:
        """Rows whose last bar is older than the newest one: their price fetch failed or
        Yahoo hasn't published the day yet, so their "1D" is for an earlier day."""
        newest = self.as_of
        rows = list(self.rows) + ([self.market] if self.market else [])
        return [r for r in rows if r.trade_date and newest and r.trade_date < newest]

    @property
    def as_of(self) -> dt.date | None:
        dates = [r.trade_date for r in self.rows if r.trade_date]
        return max(dates) if dates else None

    def missing_close(self) -> dt.date | None:
        """The newest US close, when no stock has it yet: every move is a day (or more) old."""
        expected = last_close_day(self.generated_at)
        return expected if self.as_of and self.as_of < expected else None

    def warnings(self) -> list[str]:
        """Data problems to show before the analysis, so a thin digest says why."""
        out = list(self.problems)
        missing = self.missing_close()
        if missing:
            out.append(
                f"The {missing.day} {missing:%b} closing prices are missing: Yahoo didn't return "
                f"them. All prices and moves below are from {self.as_of.day} {self.as_of:%b}."
            )
        late = self.lagging()
        if late:
            by_day: dict[dt.date, list[str]] = {}
            for r in late:
                by_day.setdefault(r.trade_date, []).append(r.symbol)
            parts = [
                f"{', '.join(syms)} only to {day.day} {day:%b}"
                for day, syms in sorted(by_day.items())
            ]
            out.append(
                f"Prices are not up to date: the newest close is {self.as_of.day} "
                f"{self.as_of:%b}, but {'; '.join(parts)}. Their 1-day moves are for that "
                "earlier day. The price fetch probably failed; rerun run-daily."
            )
        return out


def describe_items(items: str | None) -> str:
    if not items:
        return ""
    parts = []
    for item in (i.strip() for i in items.split(",")):
        if not item or item == "9.01":  # exhibits only, not interesting on its own
            continue
        label = EIGHT_K_ITEMS.get(item)
        parts.append(f"{item} {label}" if label else item)
    return "; ".join(parts)


def _ticker_rows(
    con: duckdb.DuckDBPyConnection, symbols: list[str], lookback: int
) -> list[TickerRow]:
    sql = f"""
        WITH p AS (
            SELECT symbol, trade_date, open, close, volume,
                   lag(close, 1) OVER w AS prev_close,
                   lag(close, 5) OVER w AS close_5d,
                   avg(volume) OVER (PARTITION BY symbol ORDER BY trade_date
                       ROWS BETWEEN {lookback} PRECEDING AND 1 PRECEDING) AS avg_vol,
                   count(volume) OVER (PARTITION BY symbol ORDER BY trade_date
                       ROWS BETWEEN {lookback} PRECEDING AND 1 PRECEDING) AS n_vol,
                   row_number() OVER (PARTITION BY symbol ORDER BY trade_date DESC) AS rn
            FROM prices_daily
            WHERE symbol IN (SELECT unnest(?))
            WINDOW w AS (PARTITION BY symbol ORDER BY trade_date)
        )
        SELECT symbol, trade_date, close,
               100 * (close / prev_close - 1),
               100 * (close / close_5d - 1),
               100 * (open / prev_close - 1),
               CASE WHEN n_vol = {lookback} AND avg_vol > 0 THEN volume / avg_vol END
        FROM p WHERE rn = 1
    """
    found = {r[0]: TickerRow(*r) for r in con.execute(sql, [symbols]).fetchall()}
    return [found.get(s, TickerRow(s)) for s in symbols]


def _regime(con: duckdb.DuckDBPyConnection, settings: dict[str, Any]) -> dict[str, Any]:
    """The market regime with its indicators (see ``signals/regime.py``)."""
    from market_intel.signals.regime import assess

    return assess(con, settings)


def build_digest(
    con: duckdb.DuckDBPyConnection,
    securities: list[Security],
    settings: dict[str, Any],
    now: dt.datetime | None = None,
) -> Digest:
    now = now or dt.datetime.now(dt.UTC)
    now_naive = now.astimezone(dt.UTC).replace(tzinfo=None)  # DB stores naive UTC
    tz = ZoneInfo(settings.get("timezone", {}).get("display", "Asia/Tbilisi"))
    sig = settings.get("signals", {})
    dig = settings.get("digest", {})
    bench = settings.get("benchmark", {})
    symbols = [s.symbol for s in securities]

    gap_thr = float(sig.get("price_gap_pct", 5.0))
    vol_thr = float(sig.get("volume_spike_multiple", 3.0))
    vol_lookback = int(sig.get("volume_lookback_days", 20))
    cluster = sig.get("insider_cluster", {})
    min_buyers = int(cluster.get("min_buyers", 3))
    cluster_days = int(cluster.get("window_days", 10))
    filings_days = int(dig.get("filings_days", 7))
    new_8k_days = int(dig.get("new_8k_days", 3))
    insider_days = int(dig.get("insider_days", 30))

    bench_symbol = bench.get("symbol", "SPY")
    all_rows = _ticker_rows(con, symbols + [bench_symbol], vol_lookback)
    rows, market = all_rows[:-1], all_rows[-1]
    if bench_symbol in symbols:
        market = rows[symbols.index(bench_symbol)]
    regime = _regime(con, settings)

    flags: list[tuple[str, str]] = []
    points: dict[str, float] = {}
    weights = settings.get("scoring", {}).get("weights", {})
    big_move = float(dig.get("big_move_pct", 5.0))

    def flag(symbol: str, text: str, weight: str, times: float = 1.0) -> None:
        """Add a flag and its points for the "What matters" ranking."""
        flags.append((symbol, text))
        points[symbol] = points.get(symbol, 0.0) + times * float(weights.get(weight, 1.0))

    for r in rows:
        if r.gap_pct is not None and abs(r.gap_pct) >= gap_thr:
            # A gap that is part of a big daily move already counts as that move.
            counted = r.change_1d_pct is not None and abs(r.change_1d_pct) >= big_move
            text = f"opened {r.gap_pct:+.1f}% vs prior close (gap)"
            flag(r.symbol, text, "price_gap", 0.0 if counted else 1.0)
        if r.volume_ratio is not None and r.volume_ratio >= vol_thr:
            text = f"volume {r.volume_ratio:.1f}x its {vol_lookback}-day average"
            flag(r.symbol, text, "volume_spike")

    filings = [
        dict(
            zip(
                (
                    "accession_no",
                    "symbol",
                    "form_type",
                    "accepted_at",
                    "filed_date",
                    "items",
                    "url",
                ),
                f,
                strict=True,
            )
        )
        for f in con.execute(
            """
            SELECT accession_no, symbol, form_type, accepted_at, filed_date, items,
                   primary_doc_url
            FROM filings
            WHERE symbol IN (SELECT unnest(?))
              AND form_type NOT IN ('4', '4/A')
              AND subject_cik = cik  -- skip filings the company made about other issuers
              AND coalesce(accepted_at, filed_date::TIMESTAMP) >= ?
            ORDER BY coalesce(accepted_at, filed_date::TIMESTAMP) DESC
            """,
            [symbols, now_naive - dt.timedelta(days=filings_days)],
        ).fetchall()
    ]
    for f in filings:
        if f["form_type"].startswith("8-K"):
            f["event"] = classify(f["items"], main_text(con, f["accession_no"]))
            points[f["symbol"]] = points.get(f["symbol"], 0.0) + filing_points(f["event"], weights)
            if f["event"].kind == "routine":
                continue  # listed, but not worth a flag
        when = f["accepted_at"] or dt.datetime.combine(f["filed_date"], dt.time())
        if f["form_type"].startswith("8-K") and when >= now_naive - dt.timedelta(days=new_8k_days):
            desc = f["event"].label or describe_items(f["items"])
            flags.append((f["symbol"], f"new {f['form_type']}" + (f" ({desc})" if desc else "")))
        elif "13D" in f["form_type"]:
            flag(f["symbol"], f"new {f['form_type']} (activist-size stake)", "stake_13d")

    insiders = [
        dict(
            zip(
                ("symbol", "buyers", "buy_value", "sellers", "sell_value", "cluster_buyers"),
                r,
                strict=True,
            )
        )
        for r in con.execute(
            """
            SELECT symbol,
                   count(DISTINCT insider_name) FILTER (WHERE transaction_code = 'P'),
                   sum(shares * price) FILTER (WHERE transaction_code = 'P'),
                   count(DISTINCT insider_name) FILTER (WHERE transaction_code = 'S'),
                   sum(shares * price) FILTER (WHERE transaction_code = 'S'),
                   count(DISTINCT insider_name) FILTER (
                       WHERE transaction_code = 'P' AND transaction_date >= ?)
            FROM insider_transactions
            WHERE symbol IN (SELECT unnest(?)) AND transaction_date >= ?
              AND transaction_code IN ('P', 'S')
            GROUP BY symbol ORDER BY symbol
            """,
            [
                (now_naive - dt.timedelta(days=cluster_days)).date(),
                symbols,
                (now_naive - dt.timedelta(days=insider_days)).date(),
            ],
        ).fetchall()
    ]
    for ins in insiders:
        if ins["cluster_buyers"] >= min_buyers:
            flag(
                ins["symbol"],
                f"insider cluster buy: {ins['cluster_buyers']} insiders bought "
                f"in the last {cluster_days} days",
                "insider_cluster_buy",
            )
        elif ins["buyers"]:
            points[ins["symbol"]] = points.get(ins["symbol"], 0.0) + float(
                weights.get("insider_buy", 0.75)
            )

    trade_keys = ("symbol", "insider", "title", "code", "date", "shares", "price", "value")
    insider_trades = [
        dict(zip(trade_keys, r, strict=True))
        for r in con.execute(
            """
            SELECT symbol, insider_name, insider_title, transaction_code, transaction_date,
                   shares, price, shares * price AS value
            FROM insider_transactions
            WHERE symbol IN (SELECT unnest(?)) AND transaction_date >= ?
              AND transaction_code IN ('P', 'S')
            QUALIFY row_number() OVER (PARTITION BY symbol ORDER BY shares * price DESC NULLS LAST)
                    <= 5
            ORDER BY symbol, value DESC NULLS LAST
            """,
            [symbols, (now_naive - dt.timedelta(days=insider_days)).date()],
        ).fetchall()
    ]

    rules = NewsRules(settings)
    stored = recent_headlines(
        con, symbols, now_naive - dt.timedelta(days=int(dig.get("news_days", 3)))
    )
    moves = _move_context(con, securities, rows, stored, rules, big_move)
    news = []
    for sec in securities:
        own = [n for n in stored if n["symbol"] == sec.symbol]
        picked = rules.rank(own, sec, int(dig.get("news_per_symbol", 3)))
        driver = moves[sec.symbol].driver if sec.symbol in moves else None
        if driver:  # shown on its own; don't repeat the story below it
            picked = [n for n in picked if not same_story(n["headline"], driver["headline"], sec)]
        news += picked
    sentiment_results = _sentiment(con, securities, settings, now, regime, flag)
    sentiment_lines = [(r.symbol, r.line) for r in sentiment_results]
    sentiment_note = (
        _sentiment_note(con, settings, sentiment_results, now) if sentiment_results else ""
    )
    candidates = latest_candidates(con, symbols, settings, now)

    order = {s: i for i, s in enumerate(symbols)}
    flags.sort(key=lambda f: order.get(f[0], len(order)))
    return Digest(
        generated_at=now.astimezone(dt.UTC),
        display_tz=tz,
        regime=regime,
        rows=rows,
        flags=flags,
        filings=filings,
        insiders=insiders,
        points=points,
        news_weight=_news_weight(settings, regime),
        moves=moves,
        windows={
            "filings": filings_days,
            "insiders": insider_days,
            "news": int(dig.get("news_days", 3)),
        },
        market=market if market.close is not None else None,
        names={sec.symbol: sec.name for sec in securities},
        insider_trades=insider_trades,
        news=news,
        sentiment=sentiment_lines,
        sentiment_note=sentiment_note,
        candidates=candidates,
    )


def filing_points(event: FilingClass, weights: dict[str, Any]) -> float:
    if event.kind == "routine":
        return 0.0
    if event.kind == "board":
        return float(weights.get("board_change", 0.5))
    return float(weights.get("new_8k", 1.0))


def _news_weight(settings: dict[str, Any], regime: dict[str, Any] | None) -> float:
    from market_intel.signals.sentiment import sentiment_settings

    multipliers = sentiment_settings(settings)["regime_multiplier"]
    return float(multipliers.get((regime or {}).get("regime"), 1.0))


def _move_context(
    con: duckdb.DuckDBPyConnection,
    securities: list[Security],
    rows: list[TickerRow],
    stored: list[dict[str, Any]],
    rules: NewsRules,
    big_move: float,
) -> dict[str, MoveContext]:
    """For each stock with a big one-day move: the headline that explains it, how its
    sector fund and peers moved the same day, and failing a headline, a peer's earnings."""
    out = {}
    for sec, row in zip(securities, rows, strict=True):
        if row.change_1d_pct is None or abs(row.change_1d_pct) < big_move:
            continue
        related = [sec.sector_etf] if sec.sector_etf else []
        related += [peer for peer, _ in sec.peers]
        same_day = {
            r.symbol: r.change_1d_pct
            for r in (_ticker_rows(con, related, 20) if related else [])
            if r.trade_date == row.trade_date and r.change_1d_pct is not None
        }
        # The cause may be reported in another stock's feed, so search all of them, from
        # the day of the move on.
        since = dt.datetime.combine(row.trade_date, dt.time())
        news = [n for n in stored if n["published_at"] >= since]
        driver = rules.find_driver(news, sec, row.change_1d_pct)
        out[sec.symbol] = MoveContext(
            driver=driver,
            peer_news=None if driver else rules.find_peer_news(news, sec),
            sector=(sec.sector_etf, same_day[sec.sector_etf])
            if sec.sector_etf in same_day
            else None,
            peers=[(p, same_day[p]) for p, _ in sec.peers if p in same_day],
        )
    return out


def _sentiment(
    con: duckdb.DuckDBPyConnection,
    securities: list[Security],
    settings: dict[str, Any],
    now: dt.datetime,
    regime: dict[str, Any] | None,
    flag: Callable[..., None],
) -> list[Any]:
    """Sentiment per ticker (each with a ``line`` for the digest), and flags for any shift
    or volume spike. Read-only (signals are written by `score-sentiment`); empty while no
    news has been collected."""
    from market_intel.signals import sentiment

    cfg = sentiment.sentiment_settings(settings)
    if not cfg["enabled"] or not con.execute("SELECT count(*) FROM news").fetchone()[0]:
        return []
    results = sentiment.detect(
        con,
        [s.symbol for s in securities],
        settings,
        now=now,
        regime=(regime or {}).get("regime"),
        write=False,
        securities=securities,
    )
    for r in results:
        for s in r.signals:
            flag(
                r.symbol,
                sentiment.flag_text(s),
                s["signal_type"],
                s["details"]["regime_multiplier"],
            )
        r.line = sentiment.describe(r, cfg)
    return results


def _sentiment_note(
    con: duckdb.DuckDBPyConnection, settings: dict[str, Any], results: list[Any], now: dt.datetime
) -> str:
    """Why the sentiment lines show raw tone or no scores, and when signals start."""
    from market_intel.signals import sentiment

    total, unscored = con.execute(
        "SELECT count(*), count(*) FILTER (WHERE sentiment_score IS NULL) FROM news"
    ).fetchone()
    need = int(sentiment.sentiment_settings(settings)["min_baseline_days"])
    if unscored and not sentiment.finbert_available():
        return (
            f"FinBERT isn't installed, so {unscored} of {total} collected headlines aren't "
            "scored. Install it once with: pip install -e .[sentiment]"
        )
    warming = [r for r in results if r.status == "warming_up" and r.history_days < need]
    if not warming:
        return ""
    days_left = need - max(min(r.history_days, need) for r in warming)
    start = (now + dt.timedelta(days=max(days_left, 0))).strftime("%d %b").lstrip("0")
    return (
        f"Baselines are still building: signals start after {need} days of headlines "
        f"(the first around {start}). Until then the number is today's raw FinBERT tone "
        "(-1 to +1), which on its own says little."
    )


def _daily_candidates(
    con: duckdb.DuckDBPyConnection, weekly: dt.date | None, watchlist: list[str], now: dt.datetime
) -> Candidates | None:
    from market_intel.screener.changes import describe

    try:
        row = con.execute(
            "SELECT run_date, price_date, payload FROM screen_daily ORDER BY run_date DESC LIMIT 1"
        ).fetchone()
    except duckdb.CatalogException:  # a database from before the daily list
        return None
    if row is None or (weekly and weekly > row[0]):
        return None
    run_date, price_date, payload = row[0], row[1], json.loads(row[2])
    age = (now.astimezone(dt.UTC).date() - run_date).days
    picks = [
        {
            **c,
            "event": describe(c, payload["ranked"]),
            "new": c["date"] == str(price_date),
            "on_watchlist": c["ticker"] in watchlist,
        }
        for c in payload["changes"]
    ]
    return Candidates(
        run_date=run_date,
        age_days=age,
        stale=age > DAILY_CANDIDATES_MAX_AGE_DAYS,
        picks=picks,
        total_saved=len(picks) + len(payload["more"]),
        daily=True,
        price_date=price_date,
        window_days=payload["window_days"],
        more=payload["more"],
        leaders=payload["leaders"],
    )


def latest_candidates(
    con: duckdb.DuckDBPyConnection,
    watchlist: list[str],
    settings: dict[str, Any],
    now: dt.datetime,
) -> Candidates | None:
    """The daily "what changed" list, or the newest weekly screen from ``screen_results``
    if that is more recent. ``run_date`` is None when neither has been saved yet."""
    exists = con.execute(
        "SELECT count(*) FROM information_schema.tables WHERE table_name = 'screen_results'"
    ).fetchone()[0]
    if not exists:
        return Candidates(run_date=None)  # screener never run on this database
    dig = settings.get("digest", {})
    top_n = int(dig.get("candidates_top_n", 5))
    max_age = int(dig.get("candidates_max_age_days", 10))
    run_date = con.execute("SELECT max(run_date) FROM screen_results").fetchone()[0]
    daily = _daily_candidates(con, run_date, watchlist, now)
    if daily:
        return daily
    if run_date is None:
        return Candidates(run_date=None)
    prev = con.execute(
        "SELECT max(run_date) FROM screen_results WHERE run_date < ?", [run_date]
    ).fetchone()[0]
    prev_tickers = (
        {
            r[0]
            for r in con.execute(
                "SELECT ticker FROM screen_results WHERE run_date = ?", [prev]
            ).fetchall()
        }
        if prev
        else set()
    )
    rows = con.execute(
        """
        SELECT r.rank, r.ticker, r.name, r.cik, r.score, r.metrics, r.reasons, r.warnings,
               coalesce(u.sector, u.sic_description)
        FROM screen_results r LEFT JOIN screen_universe u ON u.cik = r.cik
        WHERE r.run_date = ? ORDER BY r.rank
        """,
        [run_date],
    ).fetchall()
    watch = set(watchlist)
    picks = []
    for rank, ticker, name, cik, score, metrics, reasons, warnings, sector in rows[:top_n]:
        m = json.loads(metrics) if metrics else {}
        picks.append(
            {
                "rank": rank,
                "ticker": ticker,
                "name": name or "",
                "cik": cik,
                "score": score,
                "market_cap": m.get("market_cap"),
                "sector": sector,
                "reasons": json.loads(reasons) if reasons else [],
                "warnings": json.loads(warnings) if warnings else [],
                "new": bool(prev_tickers) and ticker not in prev_tickers,
                "on_watchlist": ticker in watch,
            }
        )
    age = (now.astimezone(dt.UTC).date() - run_date).days
    return Candidates(
        run_date=run_date,
        age_days=age,
        stale=age > max_age,
        picks=picks,
        total_saved=len(rows),
    )


def _pct(v: float | None) -> str:
    return f"{v:+.1f}%" if v is not None else "-"


def _money(v: float | None) -> str:
    if not v:
        return "$0"
    for div, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if abs(v) >= div:
            return f"${v / div:.1f}{suffix}"
    return f"${v:.0f}"


def _local(ts: dt.datetime, tz: ZoneInfo) -> str:
    return ts.replace(tzinfo=dt.UTC).astimezone(tz).strftime("%d %b %H:%M")
