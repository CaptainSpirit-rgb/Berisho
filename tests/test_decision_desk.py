"""The decision desk, the outdated-financials rule and the portfolio overlap labels."""

import datetime as dt
import json

import pytest
import scenario
from scenario import NOW, WATCH, trading_days

from market_intel.config import Security
from market_intel.delivery import report as report_render
from market_intel.delivery.digest import build_digest
from market_intel.delivery.telegram import split_html
from market_intel.research import packet, validate
from market_intel.research.compare import compare_with_index
from market_intel.research.exposure import portfolio_exposure

SETTINGS = {
    "benchmark": {"symbol": "SPY", "regime_ma_days": 200},
    "sentiment": {"enabled": False},
    "research": {"max_tickers": 1},
}
AS_OF = dt.date(2026, 11, 19)
FRESHNESS = packet.research_settings({})["freshness"]


def _load(con, symbol, closes):
    con.executemany(
        "INSERT OR REPLACE INTO prices_daily (symbol, trade_date, close, adj_close, volume, "
        "source) VALUES (?, ?, ?, ?, 1000, 't')",
        [(symbol, d, c, c) for d, c in zip(trading_days(len(closes)), closes, strict=True)],
    )


# ------------------------------------------------------------------ stock vs the index
def test_compare_with_index_uses_the_same_days(con):
    _load(con, "SPY", [100.0] * 100 + [110.0])
    _load(con, "KO", [50.0] * 40 + [60.0] * 30 + [45.0] * 10 + [60.0])  # shorter history
    c = compare_with_index(con, "KO", "SPY", AS_OF)
    assert (c["trading_days"], c["months"]) == (80, 4)
    assert (c["return_pct"], c["index_return_pct"], c["vs_index_pts"]) == (20.0, 10.0, 10.0)
    assert (c["largest_fall_pct"], c["index_largest_fall_pct"]) == (-25.0, 0.0)


def test_no_comparison_on_short_history_or_an_unadjusted_split(con):
    _load(con, "SPY", [100.0] * 100)
    _load(con, "NEW", [10.0] * 30)
    _load(con, "SPLIT", [800.0] * 50 + [100.0] * 50)
    assert compare_with_index(con, "NEW", "SPY", AS_OF) is None
    assert compare_with_index(con, "SPLIT", "SPY", AS_OF) is None


# ---------------------------------------------------------------- outdated financials
def _freshness(age, period_end, filings=()):
    f = {"available": True, "data_age_days": age, "period_end": period_end}
    if period_end is None:
        f = {"available": False}
    p = {
        "quant": {"stock": {"last_close_date": str(AS_OF)}},
        "fundamentals": f,
        "filings": [
            {"form": form, "period_of_report": period, "accepted_utc": filed + " 21:00:00"}
            for form, period, filed in filings
        ],
    }
    return packet.data_freshness(p, AS_OF, FRESHNESS)


def test_newer_report_not_loaded_is_outdated():
    f = _freshness(116, "2026-07-26", [("10-Q", "2026-10-25", "2026-11-18")])
    assert f["financials"]["status"] == f["overall"] == "outdated"
    ctx = validate.Context({}, [], f)
    assert validate._confidence_cap(ctx) == (
        "low",
        "the 10-Q filed 2026-11-18 isn't in the numbers yet",
    )


@pytest.mark.parametrize(
    "age,period,filings,status",
    [
        # The loaded quarter's own report, dated a few days off, and its amendment.
        (48, "2026-10-02", [("10-Q", "2026-09-30", "2026-10-28")], "fresh"),
        (48, "2026-10-02", [("10-Q/A", "2026-10-02", "2026-11-10")], "fresh"),
        (48, "2026-10-02", [("8-K", None, "2026-11-10")], "fresh"),
        (140, "2026-07-02", [], "stale"),
        (323, "2025-12-31", [], "outdated"),
        (None, None, [], "missing"),
        (None, None, [("10-Q", "2026-09-30", "2026-10-28")], "outdated"),
    ],
)
def test_financials_status(age, period, filings, status):
    assert _freshness(age, period, filings)["financials"]["status"] == status


# --------------------------------------------------------------------------- overlaps
def test_same_sector_is_not_a_different_risk(con):
    n = 130
    _load(con, "SPY", [100.0 + i % 3 for i in range(n)])
    _load(con, "KO", [100.0 + i % 5 for i in range(n)])
    _load(con, "AAPL", [100.0 + i % 7 for i in range(n)])
    _load(con, "MSFT", [100.0 + i % 11 for i in range(n)])
    _load(con, "JPM", [100.0 + i % 13 for i in range(n)])
    portfolio = {
        "total_value_usd": 8.63,
        "positions": [
            {"symbol": "KO", "value_usd": 6.58, "invested_usd": 5.0, "gain_usd": 1.58},
            {"symbol": "AAPL", "value_usd": 2.05, "invested_usd": 2.0, "gain_usd": 0.05},
        ],
    }
    etfs = {"KO": "XLP", "AAPL": "XLK", "MSFT": "XLK", "JPM": "XLF"}
    ex = portfolio_exposure(con, portfolio, etfs, list(etfs), AS_OF, SETTINGS)
    msft, jpm = ex["watchlist_vs_holdings"]
    assert msft["correlation"] < 0.6 and msft["same_kind_of_risk"]
    assert msft["overlaps"] == [
        {
            "holding": "AAPL",
            "why": ["same sector: Information Technology", "same theme: Big tech & AI"],
        }
    ]
    assert not jpm["same_kind_of_risk"] and jpm["overlaps"] == []
    lines = report_render.portfolio_lines({**portfolio, "exposure": ex})
    assert lines[0] == (
        "Concentration: KO is 76% of your money (2 holdings); biggest sector Consumer Staples 76%"
    )
    assert any(x.startswith("Watchlist, more of the same risk: MSFT (like AAPL") for x in lines)
    assert "Watchlist, little overlap: JPM" in lines


# ------------------------------------------------------------------------------- desk
def _item(ticker, **kw):
    return {"ticker": ticker, "confidence": "medium", "headline": "x", **kw}


@pytest.fixture
def run(con, tmp_path):
    scenario.build(con)
    _load(con, "SPY", [100.0 + i * 0.05 for i in range(253)])
    _load(con, "AAPL", [200.0 + i * 0.4 for i in range(253)])
    run_dir = tmp_path / "2026-11-20"
    m = packet.build_run(con, WATCH, [], SETTINGS, run_dir, now=NOW, cover_watchlist=True)
    return con, run_dir, m


def _validated(run_dir, items):
    (run_dir / "reports" / "final.json").write_text(json.dumps({"items": items}))
    return validate.validate_run(run_dir)


def test_desk_compares_and_orders(run):
    con, run_dir, m = run
    check = {"text": "Whether iPhone sales grow in January", "source_ids": ["prices:AAPL"]}
    trade = {"text": "Trim it before earnings", "source_ids": ["prices:NVDA"]}
    outlook = {
        "text": "Outlook: revenue expected to decline",
        "significance": "critical",
        "source_ids": ["filing:0001045810-26-000088"],
    }
    watch = {"text": "The next results", "source_ids": ["prices:NVDA"]}
    final, validation = _validated(
        run_dir,
        [
            _item("AAPL", next_check=check),
            _item("NVDA", next_check=trade, reasons=[outlook], watch_next=[watch]),
        ],
    )
    assert "a trade instruction" in str(validation["issues"])
    d = build_digest(con, WATCH, SETTINGS, NOW)
    text = report_render.render(final, m, d, as_html=False)
    desk = text[text.index("Decision desk") : text.index("🌍 Market")]
    assert desk.index("NVDA") < desk.index("AAPL")  # a critical item comes first
    assert "AAPL    no view   +50%    +38    0%" in desk
    assert "S&P 500 -         +13%      -    0%" in desk
    assert "1. **NVDA:** The next results" in desk
    assert "2. **AAPL:** Whether iPhone sales grow in January" in desk
    assert "Trim it" not in text
    assert max(len(x) for x in desk.split("```")[1].splitlines()) <= 36  # fits a phone
    html = report_render.render(final, m, d, as_html=True)
    assert "<pre>" in html and "S&amp;P 500" in html
    assert all(x.count("<pre>") == x.count("</pre>") for x in split_html(html))


def test_outdated_financials_withhold_the_stance(run):
    con, run_dir, m = run
    con.execute(
        "INSERT INTO filings (accession_no, cik, subject_cik, symbol, form_type, filed_date, "
        "accepted_at, period_of_report) VALUES ('x-1', 1045810, 1045810, 'NVDA', '10-Q', "
        "'2026-11-18', '2026-11-18 21:00:00', '2026-10-25')"
    )
    m = packet.build_run(con, WATCH, [], SETTINGS, run_dir, now=NOW, cover_watchlist=True)
    src = ["prices:NVDA", "filing:0001045810-26-000088"]
    reasons = [{"text": "Outlook: revenue expected to decline", "source_ids": src}]
    final, _ = _validated(
        run_dir, [_item("NVDA", stance="watch", confidence="medium", reasons=reasons)]
    )
    nvda = final["items"][0]
    assert nvda["confidence"] == "low" and nvda["stance"] == "insufficient_evidence"
    assert "10-Q filed 2026-11-18" in nvda["stance_withheld_reason"]
    text = report_render.render(final, m, build_digest(con, WATCH, SETTINGS, NOW), as_html=False)
    assert "1. **NVDA:** the 10-Q filed 18 Nov isn't in the numbers yet" in text


def test_etf_only_sector_unknown_never_matches(con):
    n = 60
    for s in ("SPY", "A", "B"):
        _load(con, s, [100.0 + (i * (ord(s[0]) % 7 + 2)) % 5 for i in range(n)])
    portfolio = {"positions": [{"symbol": "A", "value_usd": 1.0, "invested_usd": 1.0}]}
    ex = portfolio_exposure(con, portfolio, {}, [Security("B", "B").symbol], AS_OF, SETTINGS)
    assert not any(
        "sector" in w for o in ex["watchlist_vs_holdings"] for x in o["overlaps"] for w in x["why"]
    )
