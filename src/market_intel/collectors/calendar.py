"""Next earnings dates (free, Yahoo Finance via ``yfinance``), for the report's "what to
watch next". Best effort: Yahoo's calendar is unofficial and sometimes empty, so a failed
fetch keeps the stored date and the report says the date is unknown.

One row per symbol in ``earnings_calendar`` (upsert, safe to re-run). Dates that have
already passed are not shown as upcoming.
"""

from __future__ import annotations

import datetime as dt
import logging
from collections.abc import Callable, Iterable
from typing import Any

import duckdb

log = logging.getLogger(__name__)

CalendarFetcher = Callable[[str], Any]


def yfinance_calendar(symbol: str) -> Any:
    import yfinance as yf

    return yf.Ticker(symbol).calendar


def _as_date(value: Any) -> dt.date | None:
    if value is None:
        return None
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    if hasattr(value, "date") and callable(value.date):  # pandas Timestamp
        try:
            return value.date()
        except (TypeError, ValueError):
            return None
    try:
        return dt.date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def next_earnings_date(calendar: Any, today: dt.date) -> dt.date | None:
    """The first earnings date on or after ``today`` from a yfinance calendar (a dict with
    "Earnings Date": [dates], or an older DataFrame-like shape)."""
    if calendar is None:
        return None
    raw: Any = None
    if isinstance(calendar, dict):
        raw = calendar.get("Earnings Date")
    else:
        try:  # older yfinance: DataFrame with an "Earnings Date" row
            raw = list(calendar.loc["Earnings Date"])
        except (AttributeError, KeyError, TypeError):
            return None
    values = raw if isinstance(raw, list | tuple) else [raw]
    dates = sorted(d for d in (_as_date(v) for v in values) if d and d >= today)
    return dates[0] if dates else None


def collect_calendar(
    con: duckdb.DuckDBPyConnection,
    symbols: Iterable[str],
    fetch: CalendarFetcher | None = None,
    now: dt.datetime | None = None,
) -> dict[str, dt.date | None]:
    """Store the next earnings date per symbol. A symbol whose fetch fails keeps its old
    row; the result maps it to None."""
    fetch = fetch or yfinance_calendar
    now = (now or dt.datetime.now(dt.UTC)).astimezone(dt.UTC).replace(tzinfo=None)
    out: dict[str, dt.date | None] = {}
    for sym in symbols:
        try:
            day = next_earnings_date(fetch(sym), now.date())
        except Exception as exc:  # network / Yahoo shape changes: keep the stored row
            log.warning("Earnings date for %s not fetched: %s", sym, exc)
            out[sym] = None
            continue
        con.execute(
            "INSERT OR REPLACE INTO earnings_calendar (symbol, earnings_date, fetched_at) "
            "VALUES (?, ?, ?)",
            [sym, day, now],
        )
        out[sym] = day
    return out


def upcoming(con: duckdb.DuckDBPyConnection, symbol: str, today: dt.date) -> dict[str, Any] | None:
    """{"earnings_date", "days_away", "fetched_utc"} for a stored future date, else None."""
    row = con.execute(
        "SELECT earnings_date, fetched_at FROM earnings_calendar WHERE symbol = ?", [symbol]
    ).fetchone()
    if not row or row[0] is None or row[0] < today:
        return None
    return {
        "earnings_date": str(row[0]),
        "days_away": (row[0] - today).days,
        "fetched_utc": str(row[1]),
    }
