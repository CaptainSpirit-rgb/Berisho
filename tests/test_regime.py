"""Multi-indicator market regime: a near-flat SPY no longer reads as a bear market."""

import datetime as dt

from market_intel.signals import regime

SETTINGS = {"benchmark": {"symbol": "SPY", "regime_ma_days": 200}}


def _load(con, symbol, closes, end=dt.date(2026, 11, 27)):
    days, d = [], end
    while len(days) < len(closes):
        if d.weekday() < 5:
            days.append(d)
        d -= dt.timedelta(days=1)
    con.executemany(
        "INSERT INTO prices_daily (symbol, trade_date, close, adj_close, source) "
        "VALUES (?, ?, ?, ?, 't')",
        [(symbol, day, c, c) for day, c in zip(reversed(days), closes, strict=True)],
    )


def _wiggle(level, n, amp=0.5):
    return [level + (amp if i % 2 else -amp) for i in range(n)]


def test_slightly_below_the_average_is_not_bear(con):
    # The 29 Nov case: SPY 0.4% under a flat 200-day average, calm market.
    _load(con, "SPY", _wiggle(731.0, 239) + [728.3])
    _load(con, "^VIX", [16.0] * 5)
    r = regime.assess(con, SETTINGS)
    assert r["thesis_rule"] == "bear"
    votes = {i["name"]: i["vote"] for i in r["indicators"]}
    assert votes["trend"] == 0  # inside the ±2% band
    assert votes["volatility"] == 1 and r["indicators"][3]["label"] == "VIX"
    assert r["regime"] != "bear"
    assert "thesis rule BEAR" in regime.describe(r)


def test_bull_vote_below_the_average_is_mixed(con):
    # The 22 Dec case: 3 bullish, 0 bearish, 2 neutral, but SPY 0.4% under its average.
    ramp = [700 + i * 0.25 for i in range(239)]
    ma = sum(ramp[-199:]) / 199
    _load(con, "SPY", ramp + [ma * 0.996])
    _load(con, "^VIX", [16.0] * 5)
    r = regime.assess(con, SETTINGS)
    assert r["vote_regime"] == "bull" and r["thesis_rule"] == "bear"
    assert r["regime"] == "mixed"
    assert regime.describe(r).startswith("MIXED (signals disagree: vote BULL, 3 bullish")


def test_clear_downtrend_is_bear(con):
    closes = [800 - i * 0.5 for i in range(240)]  # falling for a year, ~ -15%
    _load(con, "SPY", closes)
    _load(con, "^VIX", [31.0] * 5)
    _load(con, "HYG", [80 - i * 0.02 for i in range(110)])
    _load(con, "IEF", [95.0] * 110)
    r = regime.assess(con, SETTINGS)
    assert r["regime"] == "bear"
    assert {i["name"] for i in r["indicators"]} == {
        "trend",
        "cross",
        "slope",
        "volatility",
        "credit",
    }
    assert all(i["vote"] == -1 for i in r["indicators"])


def test_uptrend_is_bull_and_thesis_method_still_available(con):
    _load(con, "SPY", [600 + i * 0.5 for i in range(240)])
    r = regime.assess(con, SETTINGS)
    assert r["regime"] == "bull" and r["method"] == "multi"
    assert r["indicators"][3]["label"] == "SPY 20-day volatility"  # no VIX collected
    thesis = regime.assess(con, {**SETTINGS, "regime": {"method": "thesis"}})
    assert thesis["regime"] == "bull" and "indicators" not in thesis


def test_breadth_from_screener_prices(con):
    con.execute("CREATE TABLE screen_universe (cik BIGINT, ticker VARCHAR, sector VARCHAR)")
    _load(con, "SPY", [600 + i * 0.5 for i in range(240)])
    for k in range(4):
        sym = f"S{k}"
        con.execute("INSERT INTO screen_universe VALUES (?, ?, 'x')", [k, sym])
        _load(con, sym, [100.0] * 199 + ([120.0] if k < 3 else [80.0]))
    r = regime.assess(con, {**SETTINGS, "regime": {"breadth_min_members": 4}})
    b = next(i for i in r["indicators"] if i["name"] == "breadth")
    assert b["value"] == 75.0 and b["vote"] == 1


def test_not_enough_history(con):
    _load(con, "SPY", [700.0] * 50)
    assert regime.assess(con, SETTINGS) == {"benchmark": "SPY", "history": 50, "needed": 200}


def test_regime_symbols_are_collected():
    assert regime.regime_symbols(SETTINGS) == ["^VIX", "HYG", "IEF"]
    assert regime.regime_symbols({"regime": {"method": "thesis"}}) == []
