"""The daily "what changed" list: strong S&P 500 companies where something just happened.

The screen itself moves slowly (12-month sales, margins, debt, valuation), so its top
names stay the same for months. This keeps the screen as the quality check and lists only
companies in its top part that, in the last few trading days, either

* made an **unusual move**: much larger than the stock's own usual daily move relative to
  the S&P 500, on much higher volume than usual, up or down; or
* **climbed the ranking after results**: a new 10-Q or 10-K moved them up many places
  compared with the ranking on the day before it was filed.

An event leaves the list when it is older than the window. It is a reason to look, not a
buy signal: in a check on 13 months of prices (to Nov 2026), strong companies that spiked
did not reliably beat the average S&P 500 company over the next 20 or 60 trading days.

``refresh_reports`` keeps the financials current cheaply: SEC's daily list of all filings
says who filed a report, and only those companies are fetched again.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
from typing import Any
from zoneinfo import ZoneInfo

import duckdb

from market_intel.screener import facts
from market_intel.screener.screen import Candidate, run_screen

log = logging.getLogger(__name__)

DEFAULTS: dict[str, Any] = {
    "enabled": True,
    "max_items": 5,
    "window_days": 5,  # trading days an event stays on the list
    "top_share": 0.333,  # only the best third of the screen
    "min_sigma": 3.0,  # move vs the S&P 500, in the stock's own usual daily moves
    "min_move_pct": 3.0,
    "min_volume_ratio": 2.0,  # vs its 20-day average
    "min_climb": 25,  # places gained after results
    "leaders": 5,
}
SIGMA_DAYS, SIGMA_MIN_DAYS, VOLUME_DAYS = 60, 40, 20
MIN_COVERAGE = 0.8  # share of companies with a price before a day counts as loaded
MAX_PRICE_AGE_DAYS = 5  # calendar days: a long weekend

INDEX_URL = "https://www.sec.gov/Archives/edgar/daily-index/{y}/QTR{q}/master.{day:%Y%m%d}.idx"
REPORT_FORMS = {"10-Q", "10-K"}
MAX_INDEX_DAYS = 60
RETRY_REPORT_DAYS = 14  # SEC can take a day or more to add a report's numbers


def change_settings(settings: dict[str, Any] | None) -> dict[str, Any]:
    return {**DEFAULTS, **(((settings or {}).get("screener") or {}).get("changes") or {})}


# ------------------------------------------------------------------ new reports
def parse_index(text: str) -> list[tuple[int, str, dt.date, str]]:
    """(CIK, form, filed date, accession number) of the 10-Qs and 10-Ks in a daily index."""
    out = []
    for line in text.splitlines():
        parts = line.split("|")  # CIK|Company Name|Form Type|Date Filed|File Name
        if len(parts) != 5 or parts[2].strip() not in REPORT_FORMS:
            continue
        try:
            filed = dt.datetime.strptime(parts[3].strip().replace("-", ""), "%Y%m%d").date()
            cik = int(parts[0])
        except ValueError:
            continue
        accession = parts[4].strip().rsplit("/", 1)[-1].removesuffix(".txt")
        out.append((cik, parts[2].strip(), filed, accession))
    return out


def _read_new_indexes(con: duckdb.DuckDBPyConnection, client, today: dt.date) -> bool:
    """Record new reports from every daily index not read yet. False if SEC failed."""
    last = con.execute("SELECT max(day) FROM screen_index_days").fetchone()[0]
    if last is None:  # first time: from the last full load of the financials
        loaded = con.execute("SELECT max(filed_date) FROM xbrl_facts").fetchone()[0]
        last = (loaded or today) - dt.timedelta(days=3)
    day = max(last + dt.timedelta(days=1), today - dt.timedelta(days=MAX_INDEX_DAYS))
    members = {r[0] for r in con.execute("SELECT cik FROM screen_universe").fetchall()}
    while day < today:  # a day's list is complete only after midnight in New York
        if day.weekday() < 5:
            url = INDEX_URL.format(y=day.year, q=(day.month - 1) // 3 + 1, day=day)
            try:
                text = client.get_text(url)
            except Exception as exc:  # noqa: BLE001
                status = getattr(getattr(exc, "response", None), "status_code", None)
                if status not in (403, 404):
                    log.warning("SEC's list of filings for %s failed: %s", day, exc)
                    return False
                # No list: a holiday, or not published yet. Asked again until a later day loads.
                log.info("No SEC list of filings for %s", day)
            else:
                rows = [r for r in parse_index(text) if r[0] in members]
                if rows:
                    con.executemany(
                        "INSERT OR REPLACE INTO screen_reports "
                        "(cik, form_type, filed_date, accession_no) VALUES (?, ?, ?, ?)",
                        rows,
                    )
                con.execute("INSERT OR REPLACE INTO screen_index_days VALUES (?)", [day])
        day += dt.timedelta(days=1)
    return True


def refresh_reports(con: duckdb.DuckDBPyConnection, client, today: dt.date) -> bool:
    """Fetch financials again for companies with a report that isn't loaded yet, and for
    index members that have none. Returns whether SEC answered."""
    ok = _read_new_indexes(con, client, today)
    ciks = [
        r[0]
        for r in con.execute(
            """
            SELECT DISTINCT r.cik FROM screen_reports r JOIN screen_universe u USING (cik)
            WHERE NOT EXISTS (SELECT 1 FROM xbrl_facts f WHERE f.accession_no = r.accession_no)
              AND (r.filed_date >= ? OR r.filed_date > coalesce(
                    (SELECT max(ingested_at) FROM xbrl_facts f WHERE f.cik = r.cik),
                    TIMESTAMP '1900-01-01'))
            UNION
            SELECT cik FROM screen_universe
            WHERE cik NOT IN (SELECT cik FROM xbrl_facts)
            """,
            [today - dt.timedelta(days=RETRY_REPORT_DAYS)],
        ).fetchall()
    ]
    if not ciks:
        return ok
    rows, failed = facts.fetch_companies(con, client, ciks)
    log.info("New reports: %d companies fetched, %d facts, %d failed", len(ciks), rows, len(failed))
    return ok and len(failed) < len(ciks)


# ------------------------------------------------------------------ price moves
def _last_full_day(now: dt.datetime) -> dt.date:
    """Today in New York once the market has closed, else yesterday: during the day Yahoo
    returns a bar with part of the day's volume."""
    ny = now.astimezone(ZoneInfo("America/New_York"))
    return ny.date() if ny.hour >= 17 else ny.date() - dt.timedelta(days=1)


def price_moves(
    con: duckdb.DuckDBPyConnection, until: dt.date, cfg: dict[str, Any], benchmark: str = "SPY"
) -> tuple[list[dt.date], list[dict[str, Any]]]:
    """(the window's trading days, unusual moves in it) for the whole universe.

    Days on which too few companies have a price are left out, so a failed download shows
    up as old data and not as a quiet market."""
    import pandas as pd

    df = con.execute(
        """
        SELECT trade_date, symbol, coalesce(adj_close, close) AS px, volume FROM prices_daily
        WHERE trade_date <= ? AND trade_date > ? AND close IS NOT NULL
          AND (symbol = ? OR symbol IN (SELECT ticker FROM screen_universe))
        """,
        [until, until - dt.timedelta(days=200), benchmark],
    ).df()
    if df.empty or benchmark not in set(df["symbol"]):
        return [], []
    px = df.pivot(index="trade_date", columns="symbol", values="px").sort_index()
    vol = df.pivot(index="trade_date", columns="symbol", values="volume").sort_index()
    members = con.execute("SELECT count(*) FROM screen_universe").fetchone()[0]
    keep = px[benchmark].notna() & (px.notna().sum(axis=1) >= MIN_COVERAGE * members)
    px, vol = px[keep], vol[keep]

    ret = px.pct_change(fill_method=None)
    rel = ret.sub(ret[benchmark], axis=0)
    usual = rel.rolling(SIGMA_DAYS, min_periods=SIGMA_MIN_DAYS).std().shift(1)
    sigma = rel / usual
    ratio = vol / vol.rolling(VOLUME_DAYS, min_periods=VOLUME_DAYS // 2).mean().shift(1)
    hit = (
        (sigma.abs() >= float(cfg["min_sigma"]))
        & (rel.abs() >= float(cfg["min_move_pct"]) / 100)
        & (ratio >= float(cfg["min_volume_ratio"]))
    ).drop(columns=benchmark)
    window = px.index[-int(cfg["window_days"]) :]
    moves = []
    for day in window:
        for sym in hit.columns[hit.loc[day]]:
            moves.append(
                {
                    "ticker": sym,
                    "date": pd.Timestamp(day).date(),
                    "change_pct": round(float(ret.at[day, sym]) * 100, 1),
                    "vs_index_pts": round(float(rel.at[day, sym]) * 100, 1),
                    "volume_ratio": round(float(ratio.at[day, sym]), 1),
                    "since_pct": round(float(px[sym].iloc[-1] / px.at[day, sym] - 1) * 100, 1),
                }
            )
    return [pd.Timestamp(d).date() for d in window], moves


# ------------------------------------------------------------------ the list
def _climbs(con, settings, ranks: dict[str, int], strong: set[str], since: dt.date, min_climb: int):
    """{ticker: (filed date, form, old rank)} for strong companies that a report moved up."""
    filed = con.execute(
        """
        SELECT u.ticker, f.filed_date, max(f.form_type)
        FROM xbrl_facts f JOIN screen_universe u USING (cik)
        WHERE f.filed_date >= ? AND f.form_type IN ('10-Q', '10-K')
        GROUP BY 1, 2
        """,
        [since],
    ).fetchall()
    by_day: dict[dt.date, list[tuple[str, str]]] = {}
    for ticker, day, form in filed:
        if ticker in strong:
            by_day.setdefault(day, []).append((ticker, form))
    out = {}
    for day, companies in by_day.items():
        before = run_screen(con, day - dt.timedelta(days=1), settings).candidates
        old = {c.ticker: i for i, c in enumerate(before, 1)}
        for ticker, form in companies:
            if ticker in old and old[ticker] - ranks[ticker] >= min_climb:
                out[ticker] = (day, form, old[ticker])
    return out


def build(
    con: duckdb.DuckDBPyConnection,
    settings: dict[str, Any] | None,
    now: dt.datetime,
    known: set[str] = frozenset(),
) -> dict[str, Any] | None:
    """Today's list, or None when the prices are too old to say what changed. Companies in
    ``known`` (watchlist and holdings) are left out: the report covers them already."""
    cfg = change_settings(settings)
    bench = ((settings or {}).get("benchmark") or {}).get("symbol") or "SPY"
    until = _last_full_day(now)
    window, moves = price_moves(con, until, cfg, bench)
    if not window or (until - window[-1]).days > MAX_PRICE_AGE_DAYS:
        log.error("S&P 500 prices are too old for the candidates (last day %s)", window[-1:])
        return None
    ranked = run_screen(con, now.astimezone(dt.UTC).date(), settings).candidates
    if not ranked:
        return None
    ranks = {c.ticker: i for i, c in enumerate(ranked, 1)}
    strong = {t for t, i in ranks.items() if i <= float(cfg["top_share"]) * len(ranked)} - known
    climbs = _climbs(con, settings, ranks, strong, window[0], int(cfg["min_climb"]))
    reports = dict(
        con.execute(
            "SELECT u.ticker, max(f.filed_date) FROM xbrl_facts f JOIN screen_universe u "
            "USING (cik) WHERE f.form_type IN ('10-Q', '10-K') GROUP BY 1"
        ).fetchall()
    )

    by_ticker: dict[str, dict[str, Any]] = {}
    for m in moves:  # oldest first, so the latest of several moves is the one kept
        if m["ticker"] in strong:
            filed = reports.get(m["ticker"])
            near = filed is not None and abs((filed - m["date"]).days) <= 3
            by_ticker[m["ticker"]] = {"move": {**m, "report_filed": filed if near else None}}
    for ticker, (day, form, old) in climbs.items():
        by_ticker.setdefault(ticker, {})["climb"] = {"date": day, "form": form, "from_rank": old}

    info: dict[str, Candidate] = {c.ticker: c for c in ranked}
    changes = []
    for ticker, events in by_ticker.items():
        c = info[ticker]
        changes.append(
            {
                "ticker": ticker,
                "name": c.name,
                "cik": c.cik,
                "sector": c.sector or c.sic_description,
                "market_cap": c.metrics.get("market_cap"),
                "rank": ranks[ticker],
                "score": c.score,
                "date": max(e["date"] for e in events.values()),
                "reasons": c.reasons,
                "warnings": c.warnings,
                **events,
            }
        )
    changes.sort(key=lambda x: (-x["date"].toordinal(), x["rank"]))
    n = int(cfg["max_items"])
    return {
        "price_date": window[-1],
        "window_days": len(window),
        "ranked": len(ranked),
        "changes": changes[:n],
        "more": [x["ticker"] for x in changes[n:]],
        "leaders": [c.ticker for c in ranked[: int(cfg["leaders"])]],
    }


def save(con: duckdb.DuckDBPyConnection, run_date: dt.date, payload: dict[str, Any]) -> None:
    con.execute(
        "INSERT OR REPLACE INTO screen_daily (run_date, price_date, payload) VALUES (?, ?, ?)",
        [run_date, payload["price_date"], json.dumps(payload, default=str)],
    )


def _day(value: Any) -> str:
    d = dt.date.fromisoformat(str(value)[:10])
    return f"{d.day} {d:%b}"


def describe(change: dict[str, Any], ranked: int) -> str:
    """What happened, in one line: "-12.8% on 20 Nov, 3.5x usual volume, around its report
    (filed 19 Nov); +0.6% since"."""
    parts = []
    move, climb = change.get("move"), change.get("climb")
    if move:
        text = f"{move['change_pct']:+.1f}% on {_day(move['date'])}, "
        text += f"{move['volume_ratio']:.1f}x usual volume"
        if move.get("report_filed"):
            text += f", around its report (filed {_day(move['report_filed'])})"
        if move["since_pct"]:
            text += f"; {move['since_pct']:+.1f}% since"
        parts.append(text)
    if climb:
        parts.append(
            f"rank {climb['from_rank']} → {change['rank']} of {ranked} after its {climb['form']} "
            f"of {_day(climb['date'])}"
        )
    else:
        parts.append(f"ranks {change['rank']} of {ranked} on fundamentals")
    return ". ".join(p[0].upper() + p[1:] for p in parts)
