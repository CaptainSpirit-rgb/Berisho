"""Every stock a day behind: the 23 Dec 2026 run had no 22 Dec close and called the
21 Dec moves "today" without a warning."""

import datetime as dt

import pytest
import scenario
from scenario import NOW, WATCH

from market_intel.collectors import prices
from market_intel.collectors.prices import PriceBar
from market_intel.delivery import report as report_render
from market_intel.delivery.digest import build_digest
from market_intel.market_days import holidays, last_close_day
from market_intel.research import packet

SETTINGS = {"benchmark": {"symbol": "SPY", "regime_ma_days": 200}, "sentiment": {"enabled": False}}


def utc(*args):
    return dt.datetime(*args, tzinfo=dt.UTC)


def test_nyse_holidays():
    assert sorted(holidays(2026)) == [
        dt.date(2026, 1, 1),
        dt.date(2026, 1, 19),
        dt.date(2026, 2, 16),
        dt.date(2026, 4, 3),
        dt.date(2026, 5, 25),
        dt.date(2026, 6, 19),
        dt.date(2026, 7, 3),
        dt.date(2026, 9, 7),
        dt.date(2026, 11, 26),
        dt.date(2026, 12, 25),
    ]
    assert dt.date(2021, 12, 31) not in holidays(2021) | holidays(2022)


@pytest.mark.parametrize(
    ("now", "day"),
    [
        (utc(2026, 12, 23, 13, 1), dt.date(2026, 12, 22)),  # the run in question
        (utc(2026, 12, 23, 21, 30), dt.date(2026, 12, 22)),  # just after the bell
        (utc(2026, 12, 23, 23, 30), dt.date(2026, 12, 23)),
        (utc(2026, 12, 21, 12, 0), dt.date(2026, 12, 18)),  # Monday morning
        (utc(2026, 12, 28, 12, 0), dt.date(2026, 12, 24)),  # after Christmas Friday
    ],
)
def test_last_close_day(now, day):
    assert last_close_day(now) == day


def test_a_missing_close_is_asked_for_again(con):
    old, new = dt.date(2026, 12, 21), dt.date(2026, 12, 22)
    calls, slept = [], []

    def fetch(symbol, start, end):
        calls.append(symbol)
        close = None if symbol == "KO" and calls.count("KO") == 1 else 92.0
        return [PriceBar(symbol, d, c, c, c, c, c, 1) for d, c in ((old, 92.78), (new, close))]

    out = prices.collect_prices(
        con, ["KO", "JPM"], fetch, today=dt.date(2026, 12, 23), sleep=slept.append, expected=new
    )
    assert calls == ["KO", "JPM", "KO"] and slept == [prices.LATE_CLOSE_WAIT_SECONDS]
    assert out == {"KO": 2, "JPM": 2}
    assert prices.latest_trade_date(con, "KO") == new


def test_report_says_when_every_price_is_a_day_old(con, tmp_path):
    scenario.build(con)
    assert build_digest(con, WATCH, SETTINGS, NOW).warnings() == []
    late = NOW + dt.timedelta(days=3)  # Monday, without Friday's close
    d = build_digest(con, WATCH, SETTINGS, late)
    [warning] = d.warnings()
    assert "The 20 Nov closing prices are missing" in warning and "from 19 Nov" in warning
    m = packet.build_run(con, WATCH, [], SETTINGS, tmp_path / "r", now=late, cover_watchlist=True)
    final = {"items": [{"ticker": "AAPL", "depth": "light"}]}
    text = report_render.render(final, m, d, as_html=False, short=True)
    assert "342.50 -1.0% on 19 Nov" in text and "S&P 500 -0.7% on 19 Nov" in text
    assert "% today" not in text
    aapl = (tmp_path / "r" / "packets" / "AAPL.json").read_text()
    assert '"status": "behind"' in aapl
