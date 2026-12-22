"""The daily "what changed" candidates: spikes, climbs after results, new reports, splits."""

import datetime as dt
import json

import pytest
from scenario import WATCH, build
from screener_helpers import companyfacts

from market_intel import cli, config, screener
from market_intel.collectors.prices import PriceBar
from market_intel.delivery import analysis, digest, render
from market_intel.delivery import report as report_render
from market_intel.screener import changes, facts, metrics, prices, screen

NOW = dt.datetime(2025, 11, 20, 12, 0, tzinfo=dt.UTC)  # Thursday, before the US open
LAST = dt.date(2025, 11, 19)
SPIKE = dt.date(2025, 11, 18)
SETTINGS = {
    "benchmark": {"symbol": "SPY"},
    "screener": {"changes": {"top_share": 0.5, "min_climb": 2}},
}


def bars(symbol, price=20.0, moves=None, volumes=None, last=LAST):
    """Half a year of bars wobbling by 1% a day, with bigger moves on chosen days."""
    out, day, n = [], last - dt.timedelta(days=180), 0
    while day <= last:
        if day.weekday() < 5:
            wobble = 0.0 if symbol == "SPY" else (0.01 if n % 2 else -0.01)
            price *= 1 + (moves or {}).get(day, wobble)
            volume = (volumes or {}).get(day, 1_000_000)
            out.append(PriceBar(symbol, day, price, price, price, price, price, volume))
            n += 1
        day += dt.timedelta(days=1)
    return out


def add(con, cik, ticker, growth, moves=None, volumes=None, **kw):
    doc = companyfacts(
        cik,
        [2022, 2023, 2024, 2025],
        revenue=lambda y, q: 100e6 * (1 + growth) ** ((y - 2022) + (q - 1) / 4),
        **kw,
    )
    facts.upsert_facts(con, facts.parse_companyfacts(doc))
    # Q4 2025 "filings" of the helper lie in the future; keep what is known by NOW.
    con.execute("DELETE FROM xbrl_facts WHERE filed_date > ?", [NOW.date()])
    con.execute(
        "INSERT INTO screen_universe (cik, ticker, name, sector) VALUES (?, ?, ?, 'Industrials')",
        [cik, ticker, f"{ticker} Inc"],
    )
    prices.upsert_bars_bulk(con, bars(ticker, moves=moves, volumes=volumes), "test")


@pytest.fixture
def scon(con):
    screener.init_schema(con)
    prices.upsert_bars_bulk(con, bars("SPY"), "test")
    add(con, 1, "DROP", 0.5, {SPIKE: -0.13}, {SPIKE: 3_500_000})
    add(con, 2, "CALM", 0.4)
    add(con, 3, "WEAK", 0.01, {SPIKE: 0.2}, {SPIKE: 5_000_000})
    add(con, 4, "THIN", 0.3, {SPIKE: 0.2})  # a big move nobody traded
    add(con, 5, "FLAT", 0.05)
    add(con, 6, "SLOW", 0.02)
    return con


def test_only_strong_companies_with_unusual_moves_are_listed(scon):
    got = changes.build(scon, SETTINGS, NOW)
    assert [c["ticker"] for c in got["changes"]] == ["DROP"]
    drop = got["changes"][0]
    assert drop["move"]["change_pct"] == -13.0 and drop["move"]["volume_ratio"] == 3.5
    assert drop["rank"] == 1 and got["price_date"] == LAST and got["leaders"][0] == "DROP"
    text = changes.describe(drop, got["ranked"])
    assert text.startswith("-13.0% on 18 Nov, 3.5x usual volume")
    assert text.endswith("Ranks 1 of 6 on fundamentals")


def test_known_stocks_are_left_out_and_events_expire(scon):
    assert changes.build(scon, SETTINGS, NOW, known={"DROP"})["changes"] == []
    one_day = {**SETTINGS, "screener": {"changes": {"top_share": 0.5, "window_days": 1}}}
    assert changes.build(scon, one_day, NOW)["changes"] == []


def test_todays_unfinished_bar_is_ignored(scon):
    today = NOW.date()
    for sym in ("SPY", "DROP", "CALM", "WEAK", "THIN", "FLAT", "SLOW"):
        bar = PriceBar(sym, today, 1.0, 1.0, 1.0, 1.0, 1.0, 9_000_000)
        prices.upsert_bars_bulk(scon, [bar], "test")
    assert changes.build(scon, SETTINGS, NOW)["price_date"] == LAST
    after_close = NOW.replace(hour=23)
    assert changes.build(scon, SETTINGS, after_close)["price_date"] == today


def test_old_or_partial_prices_give_no_list(scon):
    assert changes.build(scon, SETTINGS, NOW + dt.timedelta(days=9)) is None
    # Only the benchmark has the last days: the download failed, the market wasn't quiet.
    scon.execute("DELETE FROM prices_daily WHERE symbol <> 'SPY' AND trade_date > '2025-11-10'")
    assert changes.build(scon, SETTINGS, NOW) is None


def test_climb_after_results(scon):
    """SLOW's new report shows sales taking off, so it passes others in the ranking."""
    scon.execute("DELETE FROM xbrl_facts WHERE cik = 6 AND period_end > '2025-07-31'")
    before = [c.ticker for c in screen.run_screen(scon, dt.date(2025, 11, 17), SETTINGS).candidates]
    doc = companyfacts(
        6,
        [2025],
        revenue=lambda y, q: 400e6 if q == 3 else 103e6,
        op_margin=0.4,
    )
    new = [f for f in facts.parse_companyfacts(doc) if f.period_end == dt.date(2025, 9, 30)]
    new = [type(f)(**{**f.__dict__, "filed_date": SPIKE, "accession_no": "new"}) for f in new]
    facts.upsert_facts(scon, new)
    got = changes.build(scon, SETTINGS, NOW)
    slow = next(c for c in got["changes"] if c["ticker"] == "SLOW")
    assert slow["climb"]["from_rank"] == before.index("SLOW") + 1 > slow["rank"]
    assert "after its 10-Q of 18 Nov" in changes.describe(slow, got["ranked"])


# ------------------------------------------------------------------ new reports
INDEX = """Description:           Master Index of EDGAR Dissemination Feed
CIK|Company Name|Form Type|Date Filed|File Name
--------------------------------------------------------------------------------
1|DROP INC|10-Q|20251118|edgar/data/1/0000000001-25-000099.txt
1|DROP INC|8-K|20251118|edgar/data/1/0000000001-25-000098.txt
999|OTHER CO|10-K|2025-11-18|edgar/data/999/0000000999-25-000001.txt
"""


class Response(Exception):
    def __init__(self, status):
        self.response = type("R", (), {"status_code": status})()


class Sec:
    def __init__(self, failures=None):
        self.failures, self.days, self.companies = failures or {}, [], []

    def get_text(self, url):
        day = url.rsplit(".", 2)[1]
        self.days.append(day)
        if day in self.failures:
            raise Response(self.failures[day])
        return INDEX if day == "20251118" else ""

    def get_json(self, url):
        self.companies.append(int(url[-15:-5]))
        return {"cik": self.companies[-1], "facts": {}}


def test_index_lists_only_quarterly_and_annual_reports():
    assert changes.parse_index(INDEX) == [
        (1, "10-Q", SPIKE, "0000000001-25-000099"),
        (999, "10-K", SPIKE, "0000000999-25-000001"),
    ]


def test_only_companies_with_a_new_report_are_fetched(scon):
    scon.execute("INSERT INTO screen_index_days VALUES ('2025-11-14')")
    sec = Sec({"20251117": 404})  # a day without a list doesn't stop the later ones
    assert changes.refresh_reports(scon, sec, NOW.date())
    assert sec.days == ["20251117", "20251118", "20251119"]
    assert sec.companies == [1]
    # SEC hasn't added the numbers yet: asked again next time, without rereading the lists.
    sec = Sec()
    changes.refresh_reports(scon, sec, NOW.date())
    assert sec.days == [] and sec.companies == [1]


def test_sec_failure_is_resumed_from_the_same_day(scon):
    scon.execute("INSERT INTO screen_index_days VALUES ('2025-11-14')")
    assert not changes.refresh_reports(scon, Sec({"20251118": 503}), NOW.date())
    sec = Sec()
    assert changes.refresh_reports(scon, sec, NOW.date())
    assert sec.days == ["20251118", "20251119"]


# ------------------------------------------------------------------ splits
@pytest.mark.parametrize(
    ("ratio", "real"), [(8.0, True), (1.5, True), (0.1, True), (1.253, False), (1.05, False)]
)
def test_spin_off_ratios_are_not_share_splits(ratio, real):
    assert metrics.is_share_split(ratio) is real


def test_share_counts_filed_before_a_split_are_restated(scon):
    def cap():
        res = screen.run_screen(scon, NOW.date(), SETTINGS)
        return next(c for c in res.candidates if c.ticker == "CALM").metrics["shares"]

    before = cap()
    bar = PriceBar("CALM", LAST, 5.0, 5.0, 5.0, 5.0, 5.0, 1_000_000, split=8.0)
    prices.upsert_bars_bulk(scon, [bar], "test")  # the last report was filed on 9 Nov
    assert cap() == 8 * before
    scon.execute("UPDATE stock_splits SET ex_date = '2025-11-01'")  # already in that report
    assert cap() == before


# ------------------------------------------------------------------ in the report
def saved(con, run_date, **payload):
    base = {
        "price_date": dt.date(2026, 11, 19),
        "window_days": 5,
        "ranked": 297,
        "more": ["DLTR"],
        "leaders": ["SNDK", "MU"],
        "changes": [
            {
                "ticker": "INTU",
                "name": "Intuit <Inc>",
                "sector": "Information Technology",
                "market_cap": 90e9,
                "rank": 20,
                "score": 0.7,
                "date": dt.date(2026, 11, 19),
                "reasons": ["Operating margin 28%"],
                "warnings": [],
                "move": {
                    "date": dt.date(2026, 11, 19),
                    "change_pct": -12.8,
                    "volume_ratio": 3.5,
                    "since_pct": 0.0,
                    "report_filed": dt.date(2026, 11, 19),
                },
            }
        ],
    }
    changes.save(con, run_date, {**base, **payload})


def build_message(con):
    from scenario import NOW as DAY

    settings = config.load_settings()
    d = digest.build_digest(con, WATCH, settings, now=DAY)
    return d, render.render_html(d, analysis.rule_based(d, settings))


def test_daily_list_is_shown(con):
    build(con)
    screener.init_schema(con)
    saved(con, dt.date(2026, 11, 20))
    d, html = build_message(con)
    assert "1. <b>INTU</b> Intuit &lt;Inc&gt; ($90.0B, Information Technology)" in html
    assert "-12.8% on 19 Nov, 3.5x usual volume, around its report (filed 19 Nov)" in html
    assert "Also changed: DLTR. Still top on fundamentals: SNDK, MU." in html
    assert "run-weekly" not in html
    json.dumps(d.candidates.picks)


def test_quiet_days_and_failed_refreshes_are_said(con):
    build(con)
    screener.init_schema(con)
    saved(con, dt.date(2026, 11, 20), changes=[], more=[])
    d, html = build_message(con)
    assert "No strong company outside your watchlist" in html and "SNDK, MU" in html
    con.execute("DELETE FROM screen_daily")
    saved(con, dt.date(2026, 11, 13))
    d, _ = build_message(con)
    assert d.candidates.stale
    out = report_render._ReportOut(True)
    report_render._also_in_data(out, d, short=True)
    assert "not refreshed for 7 days" in out.text() and "INTU" not in out.text()


def test_daily_refresh_never_stops_the_report(scon, monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("Yahoo is down")

    monkeypatch.setattr(prices, "collect", boom)
    scon.execute("UPDATE screen_universe SET updated_at = current_timestamp")
    assert cli._refresh_candidates(scon, SETTINGS) is False
    scon.execute("DELETE FROM screen_universe")  # never set up: nothing to do, no error
    assert cli._refresh_candidates(scon, SETTINGS) is True


def test_bulk_download_reads_splits(monkeypatch):
    import pandas as pd
    import yfinance

    cols = ["Open", "High", "Low", "Close", "Adj Close", "Volume", "Stock Splits"]
    days = pd.to_datetime(["2025-11-18", "2025-11-19"])
    df = pd.DataFrame([[1.0] * 6 + [0.0], [1.0] * 6 + [8.0]], index=days, columns=cols)
    monkeypatch.setattr(yfinance, "download", lambda *a, **k: pd.concat({"CALM": df}, axis=1))
    got = prices.yfinance_bulk(["CALM"], SPIKE, NOW.date())
    assert [b.split for b in got] == [None, 8.0]
